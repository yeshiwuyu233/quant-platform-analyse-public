"""Build a stock execution dataset from Tushare Pro. Requires TUSHARE_TOKEN."""
import argparse
import csv
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from execution_backtest import BacktestDataError, D, date_key
from run_execution_backtest import QUOTE_FIELDS


API = "https://api.tushare.pro"


class Tushare:
    def __init__(self, token, interval):
        self.token = token
        self.interval = interval

    def query(self, api_name, fields, **params):
        cols = fields.split()
        body = json.dumps(dict(api_name=api_name, token=self.token, params=params,
                               fields=",".join(cols))).encode()
        request = Request(API, data=body, headers={"Content-Type": "application/json"})
        for attempt in range(3):
            sleep(self.interval if attempt == 0 else max(self.interval, 2 ** attempt))
            try:
                with urlopen(request, timeout=30) as response:
                    payload = json.load(response)
                break
            except HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise BacktestDataError(f"Tushare {api_name} HTTP {exc.code}") from exc
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise BacktestDataError(f"Tushare {api_name} 网络请求超时或失败")
        if payload.get("code") != 0:
            raise BacktestDataError(f"Tushare {api_name} 返回错误代码 {payload.get('code')}，请核对账户权限及频率限制")
        result = payload.get("data") or {}
        actual, items = result.get("fields", []), result.get("items")
        if items == []:
            return []
        if not isinstance(items, list) or not set(cols) <= set(actual) or any(len(row) != len(actual) for row in items):
            raise BacktestDataError(f"Tushare {api_name} 返回的字段或记录不完整")
        return [dict(zip(actual, row)) for row in items]


def _group(rows, endpoint, maximum):
    if len(rows) >= maximum:
        raise BacktestDataError(f"{endpoint} 记录触及单次上限，须使用分证券导出并复核完整性")
    result = {}
    for row in rows:
        code = row["ts_code"]
        if code in result:
            raise BacktestDataError(f"{endpoint} 重复证券记录: {code}")
        result[code] = row
    return result


def stock_rows(provider, date):
    quotes = _group(provider.query("daily", "ts_code open close pre_close vol", trade_date=date),
                    "daily", 6000)
    limits = _group(provider.query("stk_limit", "ts_code up_limit down_limit", trade_date=date),
                    "stk_limit", 5800)
    if not quotes or not limits:
        raise BacktestDataError(f"{date} 行情或涨跌停表为空")
    suspensions = provider.query("suspend_d", "ts_code suspend_timing", trade_date=date, suspend_type="S")
    if len(suspensions) >= 5000:
        raise BacktestDataError(f"{date} 停牌记录触及单次上限")
    for code, row in sorted(quotes.items()):
        limit = limits.get(code, {})
        upper, lower = limit.get("up_limit"), limit.get("down_limit")
        limits_known = upper is not None and lower is not None and D(str(upper)) > 0 and D(str(lower)) > 0
        share_volume = D(str(row["vol"])) * 100
        if share_volume != int(share_volume):
            raise BacktestDataError(f"{date} {code} 成交量无法转换为整数股")
        # Bounds with zero on either side cannot prove this is a genuine no-limit session.
        yield (date, code, row["open"], row["close"], row["pre_close"],
               upper if limits_known else None, lower if limits_known else None,
               "", "", int(share_volume), "trading", int(limits_known))
    suspended = {row["ts_code"] for row in suspensions if not row["suspend_timing"]}
    for code in sorted(suspended - quotes.keys()):
        yield (date, code, "", "", "", "", "", 0, 0, 0, "suspended", 0)


def action_rows(provider, date):
    fields = "ts_code div_proc stk_div cash_div_tax record_date ex_date pay_date div_listdate"
    records = provider.query("dividend", fields, ex_date=date, div_proc="实施")
    if len(records) >= 2000:
        raise BacktestDataError(f"{date} 分红记录触及单次上限")
    for row in records:
        if row["ex_date"] != date or row["div_proc"] != "实施":
            raise BacktestDataError(f"{date} 分红记录日期或状态异常")
        shares, cash = D(str(row["stk_div"] or 0)), D(str(row["cash_div_tax"] or 0))
        if not shares and not cash:
            continue
        yield (row["ts_code"], row["record_date"], date, row["pay_date"] if cash else date,
               row["div_listdate"] if shares else date, shares, cash)


def prepare(provider, start, end, output):
    # Include a previous session for liquidity and signal-return calculations.
    before = (datetime.strptime(start, "%Y%m%d") - timedelta(days=31)).strftime("%Y%m%d")
    calendar = provider.query("trade_cal", "cal_date is_open", exchange="SSE",
                              start_date=before, end_date=end, is_open="1")
    sessions = sorted(date_key(row["cal_date"]) for row in calendar if str(row["is_open"]) == "1")
    if (len(sessions) != len(set(sessions)) or start not in sessions or end not in sessions
            or start >= end or sessions[0] == start):
        raise BacktestDataError("日历须包含前置交易日与有效的起止交易日")
    sessions = sessions[sessions.index(start) - 1:]
    if output.exists():
        raise BacktestDataError("请为本次行情快照指定一个新目录")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".execution-input-", dir=output.parent) as temp:
        bundle = Path(temp) / "bundle"
        bundle.mkdir()
        with (bundle / "sessions.csv").open("w", newline="") as stream:
            csv.writer(stream).writerows([("date",), *((date,) for date in sessions)])
        with (bundle / "stock_bars.csv").open("w", newline="") as stocks, \
                (bundle / "corporate_actions.csv").open("w", newline="") as actions:
            stock, action = csv.writer(stocks), csv.writer(actions)
            stock.writerow(QUOTE_FIELDS.split())
            action.writerow("code record_date ex_date pay_date list_date shares_per_share cash_per_share".split())
            for date in sessions:
                stock.writerows(stock_rows(provider, date))
                action.writerows(action_rows(provider, date))
                print(f"行情已校验 {date}", flush=True)
        (bundle / "sources.json").write_text(json.dumps({
            "calendar": "Tushare Pro trade_cal",
            "stocks": "Tushare Pro daily + stk_limit + suspend_d",
            "corporate_actions": "Tushare Pro dividend。复核异常权益分派与可用日期。",
            "liquidity": "只有日汇总成交量。需补充竞价成交量，或用于 prior_daily_proxy 研究。",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        bundle.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date_key)
    parser.add_argument("--end", required=True, type=date_key)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--interval", type=float, default=1.5, help="API 请求最小间隔（秒）")
    args = parser.parse_args()
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        parser.exit(1, "缺少 TUSHARE_TOKEN。也可使用说明中的券商或行情商 CSV。\n")
    if args.interval < 0.5:
        parser.error("请求间隔至少 0.5 秒")
    try:
        prepare(Tushare(token, args.interval), args.start, args.end, args.output)
    except (BacktestDataError, OSError, ValueError) as exc:
        parser.exit(1, f"行情准备失败：{exc}\n")


if __name__ == "__main__":
    main()
