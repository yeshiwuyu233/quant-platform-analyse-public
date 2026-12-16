"""Fetch missing raw A-share daily candles using the public Sina Finance chart feed."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collect_execution_public import ROOT, project_codes
from execution_backtest import date_key
from run_execution_backtest import write_report


URL = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"


def download(code, start, end, out):
    stock, market = code.split(".")
    query = urlencode(dict(symbol=market.lower() + stock, scale=240, ma="no", datalen=360))
    path = out / f"{code}.json"
    if path.is_file():
        return code, None
    request = Request(f"{URL}?{query}", headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
    try:
        with urlopen(request, timeout=10) as response:
            raw = json.load(response)
        if not isinstance(raw, list) or not raw:
            return code, "no daily candles"
        rows = [r for r in raw if start <= r["day"].replace("-", "") <= end]
        if not rows or not all({"day","open","close","high","low","volume"} <= set(r) for r in rows):
            return code, "requested period absent or incomplete fields"
        write_report(path, dict(code=code, start=start, end=end, rows=rows))
        return code, None
    except HTTPError as exc:
        if exc.code in {403, 429}:
            raise
        return code, f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return code, str(exc)
    finally:
        sleep(.25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--existing", type=Path, required=True)
    parser.add_argument("--start", type=date_key, required=True)
    parser.add_argument("--end", type=date_key, required=True)
    parser.add_argument("--force", type=Path, help="newline-delimited tickers to reconcile")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    codes = project_codes(ROOT / "data" / "market", "20260331", args.end)
    work = ([line.strip() for line in args.force.read_text().splitlines() if line.strip()] if args.force
            else [code for code in codes if not (args.existing / f"{code}.json").is_file()])
    print(f"Requesting {len(work)} tickers", flush=True)
    errors = []
    # Submit small batches so access denials promptly stop the request stream.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(work), 20):
            results = [pool.submit(download, code, args.start, args.end, args.output) for code in work[start:start+20]]
            for future in as_completed(results):
                code, error = future.result()
                if error:
                    errors.append((code, error))
    for code, error in errors:
        print(code, error)
    print("Finished",len(work)-len(errors),"errors",len(errors))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
