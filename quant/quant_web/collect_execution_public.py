"""Cache BaoStock raw prices and observable distributions for historical research."""
import argparse
from concurrent.futures import ProcessPoolExecutor
import contextlib
import csv
import io
import json
from pathlib import Path
import signal
import socket
from time import sleep

from execution_backtest import BacktestDataError, date_key
from run_execution_backtest import selected_stocks, write_report


PRICE_FIELDS = "date,code,open,high,low,close,preclose,volume,tradestatus,isST"
ROOT = Path(__file__).resolve().parent.parent


def project_codes(root, start, end):
    return sorted({
        code
        for file in root.glob("20??/20??????.csv")
        if start <= file.stem <= end
        for code in selected_stocks(file.read_bytes(), file.stem)
    })


def dashed(date):
    return f"{date[:4]}-{date[4:6]}-{date[6:]}"


def _deadline(*_):
    raise TimeoutError("BaoStock request exceeded timeout")


def _connect(provider):
    result = provider.login()
    if result.error_code != "0":
        raise BacktestDataError(f"BaoStock login error {result.error_code}")


def _query(result):
    if result.error_code != "0":
        raise BacktestDataError(f"BaoStock query error {result.error_code}: {result.error_msg}")
    rows = []
    while result.next():
        rows.append(dict(zip(result.fields, result.get_row_data(), strict=True)))
    if result.error_code != "0":
        raise BacktestDataError(f"BaoStock paging error {result.error_code}")
    return rows


def collect_worker(mode, codes, start, end, path):
    import baostock as provider
    from baostock.common import context
    socket.setdefaulttimeout(16)
    signal.signal(signal.SIGALRM, _deadline)
    failures = []
    active = False
    for code in codes:
        stock, market = code.split(".")
        ticker = f"{market.lower()}.{stock}"
        target = path / f"{code}.json"
        if target.is_file():
            cached = json.loads(target.read_bytes())
            if cached.get("start") == start and cached.get("end") == end:
                continue
        try:
            for attempt in range(2):
                signal.alarm(22)
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        if not active:
                            _connect(provider)
                            active = True
                        if mode == "prices":
                            rows = _query(provider.query_history_k_data_plus(
                                ticker, PRICE_FIELDS, start_date=dashed(start), end_date=dashed(end),
                                frequency="d", adjustflag="3",
                            ))
                            if not rows:
                                raise BacktestDataError("no price records")
                        else:
                            rows = [
                                row for year in range(int(start[:4]), int(end[:4]) + 1)
                                for row in _query(provider.query_dividend_data(ticker, str(year), "operate"))
                            ]
                    break
                except (OSError, ValueError) as exc:
                    active = False
                    client = getattr(context, "default_socket", None)
                    if client:
                        client.close()
                    if attempt:
                        raise exc
                    sleep(0.75)
                finally:
                    signal.alarm(0)
            write_report(target, {"code": code, "start": start, "end": end, "rows": rows})
        except (OSError, ValueError) as exc:
            failures.append((code, str(exc)))
            if len(failures) >= 10:
                # A sustained provider outage or limit is surfaced for a later retry.
                break
        sleep(0.10)
    client = getattr(context, "default_socket", None)
    if client:
        client.close()
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prices", "actions"))
    parser.add_argument("--market-root", type=Path, default=ROOT / "data" / "market")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date_key, required=True)
    parser.add_argument("--end", type=date_key, required=True)
    parser.add_argument("--signal-start", type=date_key, default="20260331")
    parser.add_argument("--codes", type=Path, help="CSV with a code column")
    parser.add_argument("--workers", type=int, default=3, choices=(1, 2, 3))
    args = parser.parse_args()
    if args.codes:
        with args.codes.open(encoding="utf-8-sig") as stream:
            codes = sorted({row["code"] for row in csv.DictReader(stream)})
    else:
        codes = project_codes(args.market_root, args.signal_start, args.end)
    if not codes or args.start > args.end:
        parser.error("No codes or invalid dates")
    args.output.mkdir(parents=True, exist_ok=True)
    print(f"{args.mode}: {len(codes)} securities for {args.start} to {args.end}", flush=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        work = [
            pool.submit(collect_worker, args.mode, codes[i::args.workers], args.start, args.end, args.output)
            for i in range(args.workers)
        ]
        problems = [problem for future in work for problem in future.result()]
    available = len(list(args.output.glob("*.json")))
    print(f"{args.mode}: {available}/{len(codes)} cached; {len(problems)} errors", flush=True)
    for code, reason in problems:
        print(code, reason)
    return int(bool(problems) or available < len(codes))


if __name__ == "__main__":
    raise SystemExit(main())
