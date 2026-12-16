"""Cache the public CFFEX daily prices and published settlement parameter files."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from time import sleep
from urllib.request import urlopen

from collect_execution_public import ROOT
from execution_backtest import date_key
from prepare_execution_futures import CFFEX_DAILY, _month_prices


PARAMETERS = "http://www.cffex.com.cn/sj/jscs/{month}/{day}/{date}_1.csv"


def _download(pattern, date):
    url = pattern.format(month=date[:6], day=date[6:], date=date)
    with urlopen(url, timeout=12) as response:
        return response.read(5_000_000)


def _terms(date, terms):
    file = terms / f"{date}.csv"
    if not file.is_file():
        try:
            blob = _download(PARAMETERS, date)
            if "合约多头保证金标准" in blob.decode("gb18030"):
                file.write_bytes(blob)
        except (OSError, UnicodeError):
            pass  # The bundle counts fallback term rows separately.
        finally:
            sleep(.25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--start", type=date_key, required=True)
    parser.add_argument("--end", type=date_key, required=True)
    args = parser.parse_args()
    raw = args.raw
    prices, terms = raw / "cffex", raw / "cffex-terms"
    for folder in (prices, terms):
        folder.mkdir(parents=True, exist_ok=True)
    data = json.loads((ROOT / "index_cache" / "trading_calendar.json").read_bytes())
    dates = [d for d in data["dates"] if args.start <= d <= args.end]
    if not dates or dates[0] != args.start or dates[-1] != args.end:
        parser.error("CFFEX date bounds must be trading sessions")
    months = sorted({d[:6] for d in dates if not (prices / f"{d}.csv").exists()})
    for month in months:
        needed = [d for d in dates if d.startswith(month) and not (prices / f"{d}.csv").exists()]
        archive = _month_prices(month, needed)
        for date in needed:
            blob = archive.get(date)
            if blob is None:
                blob = _download(CFFEX_DAILY, date)
            if "合约代码,今开盘" not in blob.decode("gb18030"):
                raise ValueError(f"CFFEX missing price data on {date}")
            (prices / f"{date}.csv").write_bytes(blob)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda date: _terms(date, terms), dates))
    print("Price dates:",len(dates),"Parameter files:",len(list(terms.glob("*.csv"))))


if __name__ == "__main__":
    main()
