"""Add CFFEX IM contract prices and prior-session contract selection to a new dataset."""
import argparse
from bisect import bisect_right
import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
from shutil import copytree
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from execution_backtest import BacktestDataError, date_key, number, quantity
from run_execution_backtest import QUOTE_FIELDS, csv_rows


CFFEX_ARCHIVE = "http://www.cffex.com.cn/sj/historysj/{month}/zip/{month}.zip"
CFFEX_DAILY = "http://www.cffex.com.cn/fzjy/mrhq/{month}/{day}/{date}_1.csv"
TERMS_FIELDS = ("expiry margin open_bps close_today_bps close_bps delivery_bps "
                "upper lower open_volume close_volume delivery_settlement known_date")


def _month_prices(month, sessions):
    try:
        link = CFFEX_ARCHIVE.format(month=month)
        with urlopen(link, timeout=20) as response, ZipFile(BytesIO(response.read(24_000_000))) as archive:
            members = set(archive.namelist())
            return {date: archive.read(f"{date}_1.csv") for date in sessions if f"{date}_1.csv" in members}
    except (OSError, BadZipFile):
        return {}


def exchange_rows(sessions):
    """Read price data only. Fees, limits, expiry and auction volume come from terms."""
    for month in sorted({date[:6] for date in sessions}):
        dates = [date for date in sessions if date.startswith(month)]
        raw_prices = _month_prices(month, dates)
        for date in dates:
            raw = raw_prices.get(date)
            if raw is None:
                url = CFFEX_DAILY.format(month=month, day=date[6:], date=date)
                with urlopen(url, timeout=15) as response:
                    raw = response.read(4_000_000)
            table = csv.DictReader(StringIO(raw.decode("gb18030")))
            expected = set("合约代码 今开盘 今收盘 今结算 前结算 成交量 持仓量".split())
            if not expected <= set(table.fieldnames or []):
                raise BacktestDataError(f"中金所 {date} 行情字段不完整")
            for item in table:
                code = item["合约代码"].strip()
                if re.fullmatch(r"IM\d{4}", code):
                    yield (date, code), item


def prior_contracts(sessions, quotes):
    codes = {}
    for (date, code), details in quotes.items():
        if details["oi"] > 0:
            codes.setdefault(date, []).append((code, details))
    mode_specs = (
        ("IM", "im-daily", 1),
        ("IM", "im-weekly", 5),
        ("IF", "if-daily", 1),
        ("IC", "ic-daily", 1),
    )
    for i, date in enumerate(sessions[1:], 1):
        previous = sessions[i - 1]
        earlier = codes.get(previous, ())
        for prefix, mode, hold in mode_specs:
            # Require the documented expiry to accommodate the full holding period.
            # At the end of a window, require this much remaining calendar history.
            eligible = (
                (code, details) for code, details in earlier
                if code.startswith(prefix) and (
                    bisect_right(sessions, details["expiry"]) >= i + hold or
                    (i + hold > len(sessions) and details["expiry"] > sessions[-1])
                )
            )
            best = max(eligible, key=lambda row: (row[1]["oi"], row[1]["volume"], row[0]), default=None)
            if best:
                yield date, mode, best[0], previous


def prepare(inputs, broker_terms, output):
    if output.resolve().is_relative_to(inputs.resolve()):
        raise BacktestDataError("期货行情包目录必须位于原股票行情包之外")
    if output.exists():
        raise BacktestDataError("请为股票和期货合并行情包指定一个新目录")
    sessions = [date_key(row["date"]) for row in csv_rows(inputs / "sessions.csv", "date")]
    if not sessions or sessions != sorted(set(sessions)):
        raise BacktestDataError("日历须有序且无重复")
    positions = {date: index for index, date in enumerate(sessions)}
    terms = {}
    expiries = {}
    for row in csv_rows(broker_terms, "date code " + TERMS_FIELDS):
        key = (date_key(row["date"]), row["code"])
        if key in terms:
            raise BacktestDataError(f"合约参数重复: {key}")
        expiry = date_key(row["expiry"])
        if expiries.setdefault(key[1], expiry) != expiry:
            raise BacktestDataError(f"同一合约的最后交易日不一致: {key[1]}")
        terms[key] = row
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".execution-futures-", dir=output.parent) as temp:
        bundle = Path(temp) / "bundle"
        copytree(inputs, bundle)
        quotes = {}
        with (bundle / "futures_bars.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow((QUOTE_FIELDS + " settlement expiry delivery_settlement rates_known multiplier tick "
                             "margin open_bps close_today_bps close_bps delivery_bps").split())
            for key, row in exchange_rows(sessions):
                date, code = key
                details = terms.get(key)
                if details is None:
                    raise BacktestDataError(f"缺少合约参数: {date} {code}。不能在不完整的合约池里选择主力")
                if key in quotes:
                    raise BacktestDataError(f"中金所原始行情内合约重复: {key}")
                expiry = date_key(details["expiry"])
                known_on = date_key(details["known_date"])
                volume = quantity(row["成交量"])
                oi = quantity(row["持仓量"])
                # All ranking inputs are from the preceding session's published file.
                quotes[key] = dict(expiry=expiry, oi=oi, volume=volume)
                open_price = number(row["今开盘"], allow_zero=True)
                close_price = number(row["今收盘"], allow_zero=True)
                tradable = open_price > 0 and close_price > 0 and volume > 0
                limits_known = bool(details["upper"] and details["lower"])
                # Date granularity is conservative. A same-date rule is only accepted
                # if the caller supplies an earlier verified publication date.
                position = positions[date]
                approved = known_on <= sessions[position - 1] if position else known_on < date
                writer.writerow((date, code, open_price, close_price, row["前结算"],
                                 details["upper"], details["lower"], details["open_volume"],
                                 details["close_volume"], volume, "trading" if tradable else "suspended",
                                 int(limits_known), row["今结算"], expiry, details["delivery_settlement"],
                                 int(approved), 200, "0.2", details["margin"], details["open_bps"],
                                 details["close_today_bps"], details["close_bps"], details["delivery_bps"]))
        if not quotes:
            raise BacktestDataError("中金所行情与提供的合约参数无匹配记录")
        with (bundle / "contracts.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("date", "mode", "contract", "known_date"))
            writer.writerows(prior_contracts(sessions, quotes))
        sources = bundle / "sources.json"
        provenance = json.loads(sources.read_text(encoding="utf-8"))
        provenance["futures"] = f"中金所月度归档 {CFFEX_ARCHIVE}，合约参数与费用文件 {broker_terms.name}"
        sources.write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
        bundle.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stock-data", required=True, type=Path)
    parser.add_argument("--broker-terms", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        prepare(args.stock_data, args.broker_terms, args.output)
    except (BadZipFile, BacktestDataError, OSError, KeyError, ValueError) as exc:
        parser.exit(1, f"期货行情准备失败：{exc}\n")


if __name__ == "__main__":
    main()
