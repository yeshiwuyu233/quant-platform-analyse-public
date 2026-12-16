"""Cache public dividend payment dates and documented stock suspensions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import gzip
import json
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collect_execution_public import ROOT, dashed, project_codes
from execution_backtest import date_key
from run_execution_backtest import write_report


F10 = "https://emweb.eastmoney.com/PC_HSF10/BonusFinancing/PageAjax"
DATA = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def _get(url, **params):
    request = Request(f"{url}?{urlencode(params)}", headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=8) as response:
        content = response.read()
        if response.headers.get("Content-Encoding") == "gzip" or content.startswith(b"\x1f\x8b"):
            content = gzip.decompress(content)
        return json.loads(content)


def fetch_payout(code):
    number, market = code.split(".")
    return _get(F10, code=market + number).get("fhyx") or []


def fetch_suspensions(day):
    result = _get(DATA, reportName="RPT_CUSTOM_SUSPEND_DATA_INTERFACE", columns="ALL",
                  filter=f'(MARKET="全部")(DATETIME=\'{dashed(day)}\')', pageSize=500,
                  pageNumber=1, sortColumns="SUSPEND_START_DATE", sortTypes=-1, source="WEB", client="WEB")
    if not result["success"]:
        raise ValueError(f"Eastmoney returned code {result['code']}")
    page = result.get("result") or {}
    if page.get("pages", 0) > 1:
        raise ValueError(f"Paginated suspension results for {day}")
    return page.get("data") or []


def collect_dividends(raw, start, end):
    def page(number):
        response = _get(DATA, reportName="RPT_SHAREBONUS_DET", columns="ALL",
                        filter=f"(EX_DIVIDEND_DATE>='{dashed(start)}')(EX_DIVIDEND_DATE<='{dashed(end)}')",
                        pageSize=500, pageNumber=number, sortColumns="EX_DIVIDEND_DATE,SECUCODE,REPORT_DATE",
                        sortTypes="1,1,1", source="WEB", client="WEB")
        if not response["success"]:
            raise ValueError(f"Eastmoney returned code {response['code']}")
        return response["result"]

    first = page(1)
    rows = list(first["data"])
    for index in range(2, first["pages"] + 1):
        sleep(.25)
        next_page = page(index)
        if next_page["count"] != first["count"]:
            raise ValueError("Dividend data changed during download")
        rows.extend(next_page["data"])
    keys = {(r["SECUCODE"], r["EX_DIVIDEND_DATE"], r["REPORT_DATE"], r["NOTICE_DATE"]) for r in rows}
    if len(rows) != first["count"] or len(rows) != len(keys):
        raise ValueError("Dividend data was truncated or contained duplicate rows")
    universe = set(project_codes(ROOT / "data" / "market", start, end))
    filtered = [r for r in rows if r["SECUCODE"] in universe]
    write_report(raw / "eastmoney-actions.json", filtered)
    with (raw / "action-codes.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["code"])
        writer.writerows((c,) for c in sorted({r["SECUCODE"] for r in filtered}))
    print(f"{len(rows)} public events; {len(filtered)} relevant to the strategy universe", flush=True)


def cache(job, key, path):
    target = path / f"{key}.json"
    if target.exists():
        return None
    try:
        rows = job(key)
        write_report(target, dict(key=key, rows=rows))
    except HTTPError as exc:
        if exc.code in {403, 429}:
            raise
        return key, f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return key, str(exc)
    finally:
        sleep(.25)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("suspensions", "payouts", "dividends"))
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--start", type=date_key)
    parser.add_argument("--end", type=date_key)
    args = parser.parse_args()
    raw = args.raw
    if args.mode == "dividends":
        if not args.start or not args.end or args.start > args.end:
            parser.error("dividends requires an ordered --start and --end")
        collect_dividends(raw, args.start, args.end)
        return
    if args.mode == "payouts":
        with (raw / "action-codes.csv").open() as f:
            tasks = [r["code"] for r in csv.DictReader(f) if not (raw / "actions" / f'{r["code"]}.json').exists()]
        fetch = fetch_payout
    else:
        tasks = ["20260330", *sorted(p.stem for p in (ROOT / "data" / "market" / "2026").glob("*.csv"))]
        fetch = fetch_suspensions
    output = raw / args.mode
    output.mkdir(parents=True, exist_ok=True)
    print(args.mode,len(tasks),"requests",flush=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for offset in range(0, len(tasks), 15):
            for error in pool.map(lambda key: cache(fetch, key, output), tasks[offset:offset+15]):
                if error:
                    print(*error,flush=True)
    print(args.mode,len(list(output.glob("*.json"))),"files",flush=True)


if __name__ == "__main__":
    main()
