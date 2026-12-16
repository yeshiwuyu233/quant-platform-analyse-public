"""Normalize archived public stock and CFFEX data into a versioned research bundle."""
import argparse
import calendar
from collections import Counter, defaultdict
import csv
from datetime import date, timedelta
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from collect_execution_public import dashed, project_codes
from execution_backtest import BacktestDataError, CENT, date_key, money
from prepare_execution_futures import prior_contracts
from run_execution_backtest import QUOTE_FIELDS, csv_rows


ZERO = D(0)
ONE = D(1)
ACTION_FIELDS = "code record_date ex_date pay_date list_date shares_per_share cash_per_share"
FUTURE_FIELDS = QUOTE_FIELDS + (" settlement expiry delivery_settlement rates_known multiplier tick "
                               "margin open_bps close_today_bps close_bps delivery_bps")


def _book(path, writerows, headers):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers.split())
        writer.writerows(writerows)


def _day(value):
    if not value:
        return None
    return date_key(str(value).split()[0].replace("-", ""))


def _d(value):
    return D(str(value or 0))


def _normalize_eastmoney(path):
    events = defaultdict(list)
    for row in json.loads(path.read_bytes()):
        if row["ASSIGN_PROGRESS"] == "实施分配":
            events[row["SECUCODE"], _day(row["EX_DIVIDEND_DATE"])].append(row)
    return events


def public_actions(raw, codes, sessions, issues):
    available = set(sessions)
    index = _normalize_eastmoney(raw / "eastmoney-actions.json")
    payouts = {
        (row["SECUCODE"], _day(row["EX_DIVIDEND_DATE"]), _day(row["EQUITY_RECORD_DATE"])):
        _day(row["PAY_CASH_DATE"])
        for path in (raw / "payouts").glob("*.json")
        for row in json.loads(path.read_bytes())["rows"]
        if _day(row["EX_DIVIDEND_DATE"]) in available and row["ASSIGN_PROGRESS"] == "实施方案"
    }
    listing_dates = {}
    if (raw / "verified-listings.csv").is_file():
        for row in csv_rows(raw / "verified-listings.csv", "code ex_date list_date source"):
            listing_dates[row["code"], date_key(row["ex_date"])] = date_key(row["list_date"])
    detail = {}
    for path in sorted((raw / "actions").glob("*.json")):
        payload = json.loads(path.read_bytes())
        code = payload["code"]
        if code not in codes:
            continue
        for row in payload["rows"]:
            if _day(row["dividOperateDate"]) in available:
                detail.setdefault((code, _day(row["dividOperateDate"])), []).append(row)
    all_events = {key for key in set(index) | set(detail) if key[0] in codes and key[1] in available}
    for key in sorted(all_events):
        code, ex = key
        records = detail.get(key, [])
        confirmations = index.get(key, [])
        economic = {
            (_d(r["dividStocksPs"]) + _d(r["dividReserveToStockPs"]), _d(r["dividCashPsBeforeTax"]),
             _day(r["dividRegistDate"]), _day(r["dividPayDate"]), _day(r["dividStockMarketDate"]))
            for r in records
        }
        if len(economic) > 1:
            issues.append(("action_detail_duplicate", ex, code))
        primary = next(iter(economic)) if len(economic) == 1 else None
        if confirmations:
            exchange_shares = sum((_d(item["BONUS_IT_RATIO"]) for item in confirmations), ZERO) / 10
            exchange_cash = sum((_d(item["PRETAX_BONUS_RMB"]) for item in confirmations), ZERO) / 10
            records_dates = {_day(item["EQUITY_RECORD_DATE"]) for item in confirmations}
            if len(records_dates) != 1 or None in records_dates:
                issues.append(("action_dates_missing", ex, code))
                continue
            shares, cash, record = exchange_shares, exchange_cash, records_dates.pop()
            if primary and (abs(shares - primary[0]) > D(".00001") or abs(cash - primary[1]) > D(".00001")
                            or record != primary[2]):
                issues.append(("action_source_mismatch", ex, code))
                primary = None
        elif primary:
            shares, cash, record, _, _ = primary
            issues.append(("action_single_source", ex, code))
        else:
            issues.append(("action_detail_missing", ex, code))
            continue
        payment = ((primary[3] if primary else None) or payouts.get((code, ex, record))) if cash else ex
        listing = ((primary[4] if primary else None) or listing_dates.get((code, ex))) if shares else ex
        if cash and payment is None:
            issues.append(("action_payment_modeled", ex, code))
            payment = ex
        if shares and listing is None:
            # Day after ex date is a conservative execution assumption in this research setup.
            issues.append(("action_listing_modeled", ex, code))
            later = next((d for d in sessions if d > ex), None)
            listing = later or (date.fromisoformat(dashed(ex)) + timedelta(days=7)).strftime("%Y%m%d")
        if record is None:
            issues.append(("action_dates_missing", ex, code))
            continue
        if shares or cash:
            yield code, record, ex, payment, listing, shares, cash


def price_limits(code, day, preclose, is_st, ipo_age):
    if ipo_age < 5:
        return None, None
    if code.startswith(("30", "68")):
        ratio = D(".20")
    elif is_st and day < "20260706":
        ratio = D(".05")
    else:
        ratio = D(".10")
    return money(preclose * (ONE + ratio)), money(preclose * (ONE - ratio))


def project_statuses(market, sessions, codes):
    remembered = {}
    for day in sessions:
        file = market / day[:4] / f"{day}.csv"
        if file.is_file():
            for row in csv_rows(file, "代码 全称"):
                code = row["代码"]
                if code in codes:
                    name = row["全称"].upper().replace(" ", "")
                    remembered[code] = name.startswith(("ST", "*ST", "SST", "S*ST"))
        yield day, remembered.copy()


def _documented_suspensions(raw):
    result = set()
    for p in (raw / "suspensions").glob("*.json"):
        current = p.stem
        for row in json.loads(p.read_bytes())["rows"]:
            start, end = row["SUSPEND_START_TIME"], row["SUSPEND_END_TIME"]
            first, last = _day(start), _day(end)
            if first is None or first > current or (last and last < current):
                continue
            if first == current and start[11:19] > "09:30:00":
                continue
            if last == current and end[11:19] < "15:00:00":
                continue
            resume = _day(row.get("PREDICT_RESUME_DATE"))
            if resume is None or resume > current:
                result.add((row["SECUCODE"], current))
    return result


def _sina_rows(raw, states, code, actions):
    path = raw / "sina-prices" / f"{code}.json"
    if not path.is_file():
        return []
    result = []
    prior = None
    for row in json.loads(path.read_bytes())["rows"]:
        day = _day(row["day"])
        close = _d(row["close"])
        event = actions.get((code, day))
        reference = prior
        if prior and event:
            shares, cash = event[-2:]
            reference = money((prior - cash) / (ONE + shares))
        result.append(dict(row, date=row["day"], preclose=str(reference or close), tradestatus="1",
                           isST="1" if states.get(day, {}).get(code, False) else "0"))
        prior = close
    return result


def public_stock_bars(raw, market, codes, sessions, actions, issues):
    available = set(sessions)
    suspensions = _documented_suspensions(raw)
    states = dict(project_statuses(market, sessions, codes))
    by_event_date = {(row[0], row[2]): row for row in actions}
    overrides = defaultdict(dict)
    if (raw / "verified-price-limits.csv").is_file():
        fields = "code start end limit_pct source"
        for row in csv_rows(raw / "verified-price-limits.csv", fields):
            for day in sessions:
                if row["start"] <= day <= row["end"]:
                    key = day
                    code_limits = overrides[row["code"]]
                    if key in code_limits:
                        raise BacktestDataError(f"重叠的证券涨跌停复核规则：{row['code']} {day}")
                    code_limits[key] = _d(row["limit_pct"]) / 100 if row["limit_pct"] else None
    for code in sorted(codes):
        path = raw / "prices" / f"{code}.json"
        use_sina = not path.is_file()
        rows = (_sina_rows(raw, states, code, by_event_date) if use_sina
                else json.loads(path.read_bytes())["rows"])
        if not rows:
            issues.append(("stock_history_missing", "", code))
            continue
        seen = set()
        # Suspended bars are still valid rows. Track the first five actual listing sessions
        # using the warm-up history from before this backtest's earliest signal.
        for i, row in enumerate(rows):
            day = _day(row["date"])
            if day in seen:
                raise BacktestDataError(f"重复个股行情：{code} {day}")
            seen.add(day)
            if day not in available:
                continue
            if row["tradestatus"] == "0":
                yield day, code, "", "", "", "", "", 0, 0, 0, "suspended", 0
                continue
            if row["tradestatus"] != "1" or row["isST"] not in {"0", "1"}:
                issues.append(("stock_status_unknown", day, code))
                continue
            opening, close, high, low, ref, volume = (_d(row[k]) for k in
                ("open", "close", "high", "low", "preclose", "volume"))
            if min(ref, low, opening, close) <= ZERO or high < max(close, opening) or low > min(close, opening):
                issues.append(("stock_invalid_ohlc", day, code))
                continue
            upper, lower = price_limits(code, day, ref, row["isST"] == "1", i)
            if day in overrides[code]:
                rate = overrides[code][day]
                upper, lower = ((money(ref * (ONE + rate)), money(ref * (ONE - rate)))
                                if rate is not None else (None, None))
            known = True
            if upper is not None and (high > upper or low < lower):
                if use_sina and (code, day) in by_event_date and high <= upper + CENT and low >= lower - CENT:
                    # Keep the adverse-direction fill conservative when the documented
                    # entitlement and the exchange's reference differ by a rounding tick.
                    upper, lower = max(upper, high), min(lower, low)
                else:
                    issues.append(("stock_limit_disagreement", day, code))
                    if high > upper and (opening > upper or close > upper) or low < lower and (opening < lower or close < lower):
                        upper, lower, known = None, None, False
            yield (day, code, opening, close, ref, upper, lower, "", "", int(volume),
                   "trading", int(known))
        for day in available - seen:
            if (code, day) in suspensions:
                yield day, code, "", "", "", "", "", 0, 0, 0, "suspended", 0


def _expiry(code, open_dates):
    year, month = int(code[2:4]) + 2000, int(code[4:])
    first = date(year, month, 1)
    third_friday = first + timedelta(days=(calendar.FRIDAY - first.weekday()) % 7 + 14)
    key = third_friday.strftime("%Y%m%d")
    if key <= open_dates[-1]:
        return next(d for d in open_dates if d >= key)
    return key


FUTURES_MULTIPLIERS = {"IF": 300, "IC": 200, "IM": 200}


def _official_terms(raw, products=("IM",)):
    prefixes = tuple(products)
    records = {}
    for path in sorted((raw / "cffex-terms").glob("*.csv")):
        with path.open(encoding="gb18030") as stream:
            # First row is the dated title. File represents close-of-day terms.
            next(stream)
            for row in csv.DictReader(stream):
                code = row.get("期货合约") or ""
                if not code.startswith(prefixes) or len(code) != 6:
                    continue
                if not row["交易手续费标准"].startswith("万分之") or not row["交割手续费标准"].startswith("万分之"):
                    continue
                margin = max(_d(row["合约多头保证金标准"].rstrip("%")),
                             _d(row["合约空头保证金标准"].rstrip("%"))) / 100
                fee = _d(row["交易手续费标准"].removeprefix("万分之"))
                delivery = _d(row["交割手续费标准"].removeprefix("万分之"))
                same_day = fee * _d(row["平今仓收取率"].rstrip("%")) / 100
                records[path.stem, code] = margin, fee, same_day, delivery
    return records


def prepare_futures(raw, sessions, open_dates, stage, stats, products=("IM",)):
    prefixes = tuple(products)
    parameters = _official_terms(raw, products=prefixes)
    quotes = {}
    rows = []
    for i, day in enumerate(sessions):
        path = raw / "cffex" / f"{day}.csv"
        if not path.is_file():
            raise BacktestDataError(f"缺少中金所 {day} 原始行情归档")
        with path.open(encoding="gb18030") as f:
            all_rows = list(csv.DictReader(f))
        day_rows = []
        for prefix in prefixes:
            prod_rows = [row for row in all_rows if row["合约代码"].startswith(prefix)
                         and len(row["合约代码"]) == 6]
            if len(prod_rows) != 4:
                raise BacktestDataError(f"中金所 {day} 缺少完整 {prefix} 月份合约: {len(prod_rows)}")
            day_rows.extend(prod_rows)
        for row in day_rows:
            code = row["合约代码"]
            prefix = code[:2]
            expiry = _expiry(code, open_dates)
            opening, close, ref, settle = (_d(row[key]) for key in ("今开盘", "今收盘", "前结算", "今结算"))
            oi, volume = int(row["持仓量"]), int(row["成交量"])
            ratio = D(".20") if day == expiry else D(".10")
            tick = D(".2")
            upper = (ref * (ONE + ratio) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
            lower = (ref * (ONE - ratio) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
            previous = parameters.get((sessions[i-1], code)) if i else None
            if previous:
                margin, fee, same_day, delivery = previous
                stats["futures_terms_explicit_previous_day"] += 1
            else:
                margin, fee, same_day, delivery = D(".12"), D(".23"), D("2.3"), D("1.0")
                stats["futures_terms_research_schedule"] += 1
            broker_margin = margin + D(".04")
            quotes[day, code] = dict(expiry=expiry, oi=oi, volume=volume)
            rows.append((day, code, opening, close, ref, upper, lower, "", "", volume,
                         "trading" if volume else "suspended", 1, settle, expiry,
                         settle if expiry == day else "", 1, FUTURES_MULTIPLIERS[prefix], tick, broker_margin,
                         fee, same_day, fee, delivery))
    _book(stage / "futures_bars.csv", rows, FUTURE_FIELDS)
    _book(stage / "contracts.csv", prior_contracts(sessions, quotes), "date mode contract known_date")


def build(root, raw, output, start, end):
    with (root / "index_cache" / "trading_calendar.json").open() as f:
        open_dates = sorted(set(json.load(f)["dates"]))
    sessions = [d for d in open_dates if start <= d <= end]
    if not sessions or sessions[0] != start or sessions[-1] != end:
        raise BacktestDataError("起止日期须是交易日")
    codes = project_codes(root / "data" / "market", sessions[1], end)
    issues = []
    stats = Counter()
    if output.exists():
        raise BacktestDataError("请指定新的行情包目录")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        stage = Path(temporary) / "bundle"
        stage.mkdir()
        _book(stage / "sessions.csv", ((d,) for d in sessions), "date")
        actions = list(public_actions(raw, codes, sessions, issues))
        _book(stage / "stock_bars.csv", public_stock_bars(raw, root / "data" / "market",
                                                        codes, sessions, actions, issues), QUOTE_FIELDS)
        _book(stage / "corporate_actions.csv", actions, ACTION_FIELDS)
        for extra in ("verified-listings.csv", "verified-price-limits.csv", "reference_adjustments.csv"):
            if (raw / extra).is_file():
                (stage / extra).write_bytes((raw / extra).read_bytes())
        prepare_futures(raw, sessions, open_dates, stage, stats)
        _book(stage / "input_coverage.csv", sorted(issues), "type date code")
        counts = Counter(issue for issue, _, _ in issues)
        (stage / "sources.json").write_text(json.dumps({
            "calendar": "项目保存的交易日历，与中金所逐日档案核对",
            "stocks": "BaoStock 与新浪未复权日线；参考价、历史 ST 和停复牌来自 BaoStock、项目每日名称快照和东方财富；依分板块交易规则计算价格限制",
            "corporate_actions": "东方财富分配清单和派息信息，优先使用 BaoStock 上市日。红股上市日缺失时推迟到除权后下一交易日开放卖出并保留清单",
            "futures": "中金所具体合约日行情和可获得的盘前结算参数；参数缺失时使用公开标准的成本情景，保证金额外加 4 个百分点",
            "research_assumptions": [
                "以日线开盘、收盘和上一交易日成交量估计成交，没有逐笔排队与真实账户交割单",
                "券商费率、期货公司加收费用及红利税采用模拟设置",
                "缺少逐日盘前快照签名，当前报告用于历史研究"
            ],
            "input_coverage": dict(counts),
            "futures_parameter_coverage": dict(stats),
            "candidate_securities": len(codes),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        stage.rename(output)
    print("Data bundle",output, "stocks",len(codes), "sessions",len(sessions),
          "issues", dict(counts), "IM parameters",dict(stats))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date_key, required=True)
    parser.add_argument("--end", type=date_key, required=True)
    args = parser.parse_args()
    build(args.root, args.raw, args.output, args.start, args.end)


if __name__ == "__main__":
    main()
