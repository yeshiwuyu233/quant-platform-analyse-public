"""Replay project signals against versioned prices, corporate actions and execution inputs."""
import argparse
from collections import Counter
import csv
import io
import math
from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
import json
import os
import signal_proof
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from execution_backtest import (
    BacktestDataError, ContractSelection, CorporateAction, D, ExecutionModel,
    FuturesBar, FuturesTerms, Quote, StockCosts, date_key, number, quantity,
    check_actions, simulate_futures, simulate_stock,
)


ROOT = Path(__file__).resolve().parent.parent
REPORT_DIRECTORY = ROOT / "reports" / "execution_backtest"
FUTURES_SPECS = {
    "IF": (D(300), D("0.2"), "沪深300"),
    "IC": (D(200), D("0.2"), "中证500"),
    "IM": (D(200), D("0.2"), "中证1000"),
}
MODES = ("stock", "im-daily", "im-weekly", "if-daily", "ic-daily")
DAILY_FUTURES_MODES = ("im-daily", "if-daily", "ic-daily")
TIMEZONE = ZoneInfo("Asia/Shanghai")
TIMING_SIGNAL_SOURCE = "timing_history"
DAILY_POSITION_SIZING = "fixed_one_contract"
DAILY_SIGNAL_SOURCE = "daily_timing_states"


def _csv_records(stream, fields, name):
    reader = csv.DictReader(stream)
    if (not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames))
            or not set(fields.split()) <= set(reader.fieldnames)):
        raise BacktestDataError(f"{name} 缺少字段，须包含 {fields}")
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise BacktestDataError(f"{name}:{reader.line_num} CSV 列数错误")
        yield {key: value.strip() for key, value in row.items()}


def csv_rows(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from _csv_records(stream, fields, path.name)


def _put(target, key, value, label):
    if key in target:
        raise BacktestDataError(f"{label} 重复记录: {key}")
    target[key] = value


def _optional(row, column, parser):
    return parser(row[column]) if row.get(column) else None


def _enum(value, choices):
    if value not in choices:
        raise BacktestDataError(f"无效状态 {value!r}，须为 {', '.join(choices)}")
    return value


def _binary(value):
    return _enum(value, ("1", "0")) == "1"


QUOTE_FIELDS = "date code open close reference upper lower open_volume close_volume volume status limits_known"


def _quote(row):
    optional_quantity = lambda column: _optional(row, column, quantity)
    return Quote(
        *(number(row[field] or 0, allow_zero=True) for field in ("open", "close", "reference")),
        _optional(row, "upper", number), _optional(row, "lower", number),
        optional_quantity("open_volume"), optional_quantity("close_volume"),
        quantity(row["volume"]), row["status"], _binary(row["limits_known"]),
    )


def read_stock_bars(data_directory):
    result = {}
    for row in csv_rows(data_directory / "stock_bars.csv", QUOTE_FIELDS):
        _put(result, (date_key(row["date"]), row["code"]), _quote(row), "股票行情")
    return result


def read_actions(data_directory):
    path = data_directory / "corporate_actions.csv"
    fields = "code record_date ex_date pay_date list_date shares_per_share cash_per_share"
    for row in csv_rows(path, fields):
        yield CorporateAction(
            row["code"], *(date_key(row[key]) for key in fields.split()[1:5]),
            number(row["shares_per_share"], allow_zero=True),
            number(row["cash_per_share"], allow_zero=True),
        )


def read_futures(data_directory, mode):
    bars, selections = {}, {}
    prefix = mode.split("-", 1)[0].upper()
    if prefix not in FUTURES_SPECS:
        raise BacktestDataError(f"不支持的期货回测模式: {mode}")
    expected_mult, expected_tick, label = FUTURES_SPECS[prefix]
    terms_fields = "multiplier tick margin open_bps close_today_bps close_bps delivery_bps"
    for row in csv_rows(data_directory / "futures_bars.csv",
                        QUOTE_FIELDS + f" settlement expiry delivery_settlement rates_known {terms_fields}"):
        fields = [number(row[key], allow_zero=key.endswith("_bps")) for key in terms_fields.split()]
        key = (date_key(row["date"]), row["code"])
        if not key[1].startswith(prefix):
            if any(key[1].startswith(p) for p in FUTURES_SPECS):
                continue
            raise BacktestDataError(f"{prefix} 模式仅接受{label}期货合约: {key[1]}")
        terms = FuturesTerms(*fields)
        if terms.multiplier != expected_mult or terms.tick != expected_tick:
            raise BacktestDataError(f"{prefix} 合约乘数或最小变动价位错误: {key[1]}")
        _put(bars, key, FuturesBar(
            _quote(row), number(row["settlement"]), terms, date_key(row["expiry"]),
            _optional(row, "delivery_settlement", number), _binary(row["rates_known"]),
        ), "期货行情")
    for row in csv_rows(data_directory / "contracts.csv", "date mode contract known_date"):
        trade_date, known_date = date_key(row["date"]), date_key(row["known_date"])
        if row["mode"] == mode:
            _put(selections, trade_date, ContractSelection(row["contract"], known_date), "期货合约选择")
    return bars, selections


def selected_stocks(raw, signal_day):
    candidates = {}
    stream = io.StringIO(raw.decode("utf-8-sig"), newline="")
    for line_number, row in enumerate(_csv_records(stream, "代码 行业 准确率 今日指标", signal_day), 2):
        if not row["准确率"] or not row["今日指标"]:
            continue
        accuracy, score = float(row["准确率"]), float(row["今日指标"])
        if not math.isfinite(accuracy) or not math.isfinite(score):
            raise BacktestDataError(f"{signal_day} 信号数值无效")
        if accuracy > 0.6 and score > 1:
            sector = row["行业"]
            # The weekly strategy treats every missing industry as a separate group.
            sector = (True, line_number) if sector in {"", "空"} else (False, sector)
            _put(candidates, row["代码"], sector, f"{signal_day} 选股")
    return candidates


def read_signals(market_root, sessions, simulation_dates, data_directory):
    proof = {}
    path = data_directory / "signal_times.csv"
    if path.is_file():
        for row in csv_rows(path, "date available_at sha256"):
            _put(proof, date_key(row["date"]), row, "信号版本")
    audit_dir = market_root.parent / "signal_audit"
    audited = signal_proof.journal(audit_dir)
    by_date, fingerprints, unverified = {}, {}, []
    first = sessions.index(simulation_dates[0])
    last = sessions.index(simulation_dates[-1])
    for i in range(first, last):
        date = sessions[i]
        file = market_root / date[:4] / f"{date}.csv"
        try:
            raw = file.read_bytes()
        except FileNotFoundError:
            raw = None
        original = selected_stocks(raw, date) if raw is not None else None
        if original is not None:
            digest = sha256(raw).hexdigest()
            fingerprints[date] = digest
            row = proof.get(date)
            if not row and date in audited:
                row = audited[date]
                if not signal_proof.verified_artifact(audit_dir, row, date, sessions[i + 1], digest):
                    original = None
            elif row and "market_csv_sha256" in row:
                if not signal_proof.verified_artifact(data_directory, row, date, sessions[i + 1], digest):
                    original = None
            elif row:
                available = datetime.fromisoformat(row["available_at"])
                if available.tzinfo is None:
                    raise BacktestDataError("信号可用时间须带时区")
                close = datetime.combine(datetime.strptime(date, "%Y%m%d").date(),
                                         time(15), tzinfo=TIMEZONE)
                next_open = datetime.combine(datetime.strptime(sessions[i + 1], "%Y%m%d").date(),
                                             time(9, 15), tzinfo=TIMEZONE)
                if row["sha256"] != digest or not close <= available < next_open:
                    original = None
            if not row or original is None:
                unverified.append(date)
        else:
            unverified.append(date)
        by_date[date] = original
    return by_date, fingerprints, unverified


def stock_signals(candidates, group, symbol, signal_date):
    result = {}
    for date, pool in candidates.items():
        if pool is None:
            continue
        if signal_date and date != signal_date:
            result[date] = ()
            continue
        counts = Counter(pool.values())
        cut = sorted(counts.values(), reverse=True)[min(3, len(counts)) - 1] if counts else 0
        result[date] = tuple(sorted(
            code for code, sector in pool.items()
            if (symbol is None or code == symbol)
            and (group == "standard" or group == "top" and counts[sector] >= cut
                 or group == "cold" and counts[sector] == 1)
        ))
    return result


def weekly_timing_exposures(dates, rows):
    """Pair each existing timing decision with the immediate execution session."""
    expected = dict(zip(dates[1:], dates[:-1]))
    by_trade = {}
    for row in rows:
        trade_date = row.get("trade_date_raw")
        if trade_date in expected:
            _put(by_trade, trade_date, row, "择时交易日")

    exposures, audit = {}, []
    for i, (trade_date, prior) in enumerate(expected.items(), 1):
        row = by_trade.get(trade_date)
        exposure = None
        planned_exit = row.get("exit_date_raw") if row else None
        if row:
            if row["signal_date_raw"] != prior:
                raise BacktestDataError(f"择时信号不是前一交易日: {trade_date}")
            if i + 4 < len(dates) and planned_exit != dates[i + 4]:
                raise BacktestDataError(f"择时五日退出日期不一致: {trade_date}")
            if row.get("state_id") and row.get("futures_exposure") is not None:
                exposure = D(str(row["futures_exposure"]))
                if not exposure.is_finite():
                    raise BacktestDataError(f"择时目标敞口无效: {trade_date}")
                exposures[prior] = exposure
        audit.append(dict(
            signal_date=prior, trade_date=trade_date,
            state_id=row.get("state_id") if row else None,
            position=row.get("futures_position") if row else None,
            allocation=row.get("allocation") if row else None,
            exposure=exposure, planned_exit=planned_exit,
        ))
    return exposures, audit


def daily_signal_rules(settings):
    return dict(thresholds=settings["thresholds"], systemic_count=settings["systemic_count"],
                directions={key: state["direction"] for key, state in settings["states"].items()})


def read_timing_inputs(dates, sessions, settings, mode):
    import data_service as ds

    with ds.strategy_config.using_settings(settings), ds.timing_input_session():
        if mode in DAILY_FUTURES_MODES:
            rows = list(ds.get_daily_timing_signals(dates, sessions, settings))
            # A session with insufficient inputs has a recorded no-trade decision.
            return {row["signal_date"]: D(row["direction"] or 0) for row in rows}, rows
        rows = ds.get_weekly_strategy_details(today=dates[-1])
    return weekly_timing_exposures(dates, rows)


def daily_replay_details(audit, bars, selections, result):
    daily_pnl = {}
    for prev, current in zip(result["daily"], result["daily"][1:]):
        if current["equity"] is not None and prev["equity"] is not None:
            daily_pnl[current["date"]] = current["equity"] - prev["equity"]
    opening, closing = {}, {}
    for order in result["orders"]:
        signal = order["signal_date"]
        if order["phase"] == "open":
            opening[signal] = order
        elif order["filled"]:
            closing[signal] = order
    blocked_entries = set()
    for event in result["events"]:
        if event["event"] == "delivery":
            closing[event["signal_date"]] = event
        elif event["event"] == "entry_skipped_open_position":
            blocked_entries.add(event["signal_date"])
    rows = []
    for row in audit:
        signal, trade = row["signal_date"], row["trade_date"]
        selection = selections.get(trade)
        bar = bars.get((trade, selection.contract)) if selection else None
        entry, exit_ = opening.get(signal, {}), closing.get(signal, {})
        rows.append(dict(
            **row, contract=selection.contract if selection else None,
            reference_open=bar.quote.open if bar else None, reference_close=bar.quote.close if bar else None,
            filled_contracts=entry.get("filled", 0), entry_fill=entry.get("price"), exit_fill=exit_.get("price"),
            actual_exit=exit_.get("date"), daily_pnl=daily_pnl.get(trade),
            entry_reason="prior_position" if signal in blocked_entries else entry.get("reason"),
        ))
    return rows


def _hashes(data_directory, files):
    return {file: sha256((data_directory / file).read_bytes()).hexdigest() for file in files}


def _encode(value):
    # Decimal arithmetic is retained in the book. JSON numbers are for reporting.
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"Cannot encode {type(value).__name__}")


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".execution-",
                            delete=False) as stream:
        try:
            json.dump(report, stream, ensure_ascii=False, default=_encode, allow_nan=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            if os.path.exists(stream.name):
                os.unlink(stream.name)


def run(args):
    data = args.data_dir
    sessions = [date_key(row["date"]) for row in csv_rows(data / "sessions.csv", "date")]
    if sessions != sorted(set(sessions)) or args.start not in sessions or args.end not in sessions:
        raise BacktestDataError("日历必须按交易日排序、无重复，并包含起止交易日")
    dates = [date for date in sessions if args.start <= date <= args.end]
    if len(dates) < 2:
        raise BacktestDataError("至少需要两个交易日")
    config_bytes = args.config.read_bytes()
    config = json.loads(config_bytes)
    stock = args.mode == "stock"
    inputs = ("sessions.csv", "sources.json")
    stock_inputs = ("stock_bars.csv", "corporate_actions.csv")
    if stock:
        optional = ("signal_times.csv", "input_coverage.csv", "verified-listings.csv",
                    "verified-price-limits.csv", "reference_adjustments.csv")
        inputs += stock_inputs + tuple(file for file in optional if (data / file).is_file())
    else:
        inputs += ("futures_bars.csv", "contracts.csv")
    fingerprints = _hashes(data, inputs)
    provenance = json.loads((data / "sources.json").read_text(encoding="utf-8"))
    for key in (("calendar", "stocks", "corporate_actions") if stock else ("calendar", "futures")):
        if not isinstance(provenance.get(key), str) or not provenance[key].strip():
            raise BacktestDataError(f"sources.json 缺少 {key} 数据来源")
    execution = ExecutionModel(number(config["participation"]), number(config["slippage_bps"], allow_zero=True),
                               config.get("liquidity", "auction"))
    initial = number(config["initial_cash"])
    audits, snapshot_hashes = [], {}
    settings = None
    report_details = {}
    signal_source = "stock_snapshots" if stock else TIMING_SIGNAL_SOURCE
    if stock:
        unresolved_events = set()
        if "input_coverage.csv" in inputs:
            unresolved_events = {
                (row["date"], row["code"]) for row in csv_rows(data / "input_coverage.csv", "type date code")
                if row["type"] in {"action_dates_missing", "action_detail_missing"}
            }
        reference_adjustments = {}
        if "reference_adjustments.csv" in inputs:
            for row in csv_rows(data / "reference_adjustments.csv", "date code policy source"):
                if row["policy"] != "skip_subscription" or not row["source"]:
                    raise BacktestDataError("配股处理须注明固定的放弃认购规则与公告来源")
                _put(reference_adjustments, (date_key(row["date"]), row["code"]), row["source"], "公司行为参考价")
        quotes = read_stock_bars(data)
        actions = list(read_actions(data))
        check_actions(actions, sessions)
        candidates, snapshot_hashes, unverified = read_signals(args.market_root, sessions, dates, data)
        cost_values = {key: number(value, allow_zero=True) for key, value in config["stock_costs"].items()}
        costs = StockCosts(**cost_values)
        signals = stock_signals(candidates, args.group, args.symbol, args.signal_date)
        if args.signal_date and not signals.get(args.signal_date):
            raise BacktestDataError("所选股票在指定信号日不属于该策略组")
        result = simulate_stock(dates, signals, quotes, actions, initial, costs, execution,
                                fractional_shares=config.get("fractional_shares", "reject"),
                                unresolved_events=unresolved_events,
                                reference_adjustments=reference_adjustments)
    else:
        from strategy_settings import STATE_NAMES, get_settings, validate_settings

        settings = validate_settings(config["strategy_settings"]) if "strategy_settings" in config else get_settings()
        bars, selections = read_futures(data, args.mode)
        exposures, audits = read_timing_inputs(dates, sessions, settings, args.mode)
        unverified = [row["signal_date"] for row in audits]
        provenance = {key: value for key, value in provenance.items()
                      if key in {"calendar", "futures", "futures_parameter_coverage"}}
        provenance["timing_signal"] = "择时回测当期设置下的历史方向、仓位和交易日期"
        if args.mode in DAILY_FUTURES_MODES:
            unverified = signal_proof.use_daily_artifacts(audits, args.market_root, settings)
            exposures = {row["signal_date"]: D(row["direction"] or 0) for row in audits}
            signal_source = DAILY_SIGNAL_SOURCE
            provenance["timing_signal"] = "前一交易日六状态判断，使用状态对应方向"
            state_counts = Counter(row["state_id"] for row in audits if row["state_id"] is not None)
            if not state_counts:
                raise BacktestDataError("日频窗口内没有可判定的六状态信号")
            result = simulate_futures(dates, exposures, bars, selections, initial, execution, fixed_contracts=1)
            rules = daily_signal_rules(settings)
            report_details = dict(
                position_sizing=DAILY_POSITION_SIZING, daily_signal_rules=rules,
                skipped_signal_dates=[row["trade_date"] for row in audits if row["direction"] is None],
                daily_replay=daily_replay_details(audits, bars, selections, result),
                state_summary=[dict(name=name, direction=rules["directions"][str(i)], count=state_counts[i])
                               for i, name in enumerate(STATE_NAMES, 1)],
            )
        else:
            result = simulate_futures(dates, exposures, bars, selections, initial, execution,
                                      hold_days=5, sleeve_weight=D("0.20"))
    if args.require_point_in_time and unverified:
        raise BacktestDataError(f"缺少已核验的盘前信号版本: {', '.join(unverified[:8])}")
    if _hashes(data, inputs) != fingerprints:
        raise BacktestDataError("行情包在运行期间被修改，请重新运行")
    report = dict(schema_version=1, mode=args.mode, start=args.start, end=args.end,
                  group=args.group if args.mode == "stock" else None, sample_symbol=args.symbol,
                  sample_signal_date=args.signal_date, configuration=config, strategy_settings=settings,
                  sources=provenance, configuration_sha256=sha256(config_bytes).hexdigest(),
                  data_sha256=fingerprints, snapshot_sha256=snapshot_hashes,
                  unverified_signal_dates=unverified, signal_source=signal_source, signal_audit=audits,
                  **report_details, **result)
    if not stock:
        report["fill_model"] = "reference_plus_separate_impact"
    if audits:
        report["timing_signal_sha256"] = sha256(json.dumps(audits, ensure_ascii=False, sort_keys=True,
                                                            default=_encode, allow_nan=False).encode()).hexdigest()
    write_report(args.output or REPORT_DIRECTORY / f"{args.mode}.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--start", required=True, type=date_key)
    parser.add_argument("--end", required=True, type=date_key)
    parser.add_argument("--market-root", type=Path, default=ROOT / "data" / "market")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--group", choices=("standard", "top", "cold"), default="top")
    parser.add_argument("--symbol", help="只回放信号池中这一个证券")
    parser.add_argument("--signal-date", type=date_key, help="只回放这一天的信号")
    parser.add_argument("--require-point-in-time", action="store_true")
    args = parser.parse_args()
    if (args.symbol or args.signal_date) and args.mode != "stock":
        parser.error("样本筛选参数仅用于股票模式")
    if (args.symbol or args.signal_date) and (
        args.output is None or args.output.resolve() == (REPORT_DIRECTORY / "stock.json").resolve()
    ):
        parser.error("样本回放须指定独立的报告路径")
    try:
        report = run(args)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"回测失败：{exc}\n")
    print(json.dumps({key: report[key] for key in ("mode", "complete", "net_profit", "fees")},
                     default=_encode, ensure_ascii=False))
    return 0 if report["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
