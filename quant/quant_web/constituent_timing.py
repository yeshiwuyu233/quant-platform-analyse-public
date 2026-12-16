"""Six-state daily replay using index-constituent accuracy and market breadth.

Computes both the spot-index gross research curve and an actual CFFEX futures
(IF/IC/IM) replay selected strictly from prior-session open interest with
explicit round-trip fee and slippage cost scenarios.
"""

from bisect import bisect_left
import calendar
import csv
import math
from pathlib import Path
import re
from statistics import median

try:
    from . import constituent_screen, data_service
except ImportError:
    import constituent_screen
    import data_service

FUTURES_PREFIX = {"000300": "IF", "000905": "IC", "000852": "IM"}
CSI1000_POOL_CODE = "000852"
CSI1000_DROP_MAX_COUNT = 7
CSI1000_SURGE_MIN_COUNT = 33
CSI1000_REBOUND_MAX_MARKET_COUNT = 60
CSI1000_PULLBACK_MIN_MARKET_COUNT = 150
CSI1000_DOWN_BELOW_WIN_RATE = 40.0
CSI1000_RULE_ROWS = (
    {
        "id": 1,
        "name": "系统性暴跌模式",
        "condition": f"第一层 · 中证1000信号日入选 < {CSI1000_DROP_MAX_COUNT + 1}只（≤ {CSI1000_DROP_MAX_COUNT}只）",
        "direction": -1,
        "allocation_pct": 100,
        "position": "做空100%",
    },
    {
        "id": 2,
        "name": "系统性暴涨模式",
        "condition": f"第一层 · 中证1000信号日入选 > {CSI1000_SURGE_MIN_COUNT - 1}只（≥ {CSI1000_SURGE_MIN_COUNT}只）",
        "direction": 1,
        "allocation_pct": 100,
        "position": "做多100%",
    },
    {
        "id": 3,
        "name": "超跌反弹模式",
        "condition": (
            f"第二层 · 中证1000入选 {CSI1000_DROP_MAX_COUNT + 1}~{CSI1000_SURGE_MIN_COUNT - 1}只"
            f" 且 全市场入选 ≤ {CSI1000_REBOUND_MAX_MARKET_COUNT}只"
        ),
        "direction": 1,
        "allocation_pct": 80,
        "position": "做多80%",
    },
    {
        "id": 4,
        "name": "超涨回调模式",
        "condition": (
            f"第二层 · 中证1000入选 {CSI1000_DROP_MAX_COUNT + 1}~{CSI1000_SURGE_MIN_COUNT - 1}只"
            f" 且 全市场入选 ≥ {CSI1000_PULLBACK_MIN_MARKET_COUNT}只"
        ),
        "direction": -1,
        "allocation_pct": 100,
        "position": "做空100%",
    },
    {
        "id": 5,
        "name": "下行模式",
        "condition": (
            f"第三层 · 中证1000入选 {CSI1000_DROP_MAX_COUNT + 1}~{CSI1000_SURGE_MIN_COUNT - 1}只、"
            f"全市场 {CSI1000_REBOUND_MAX_MARKET_COUNT + 1}~{CSI1000_PULLBACK_MIN_MARKET_COUNT - 1}只"
            f" 且 胜率 < {CSI1000_DOWN_BELOW_WIN_RATE:g}%"
        ),
        "direction": -1,
        "allocation_pct": 50,
        "position": "做空50%",
    },
    {
        "id": 6,
        "name": "上行模式",
        "condition": (
            f"第三层 · 中证1000入选 {CSI1000_DROP_MAX_COUNT + 1}~{CSI1000_SURGE_MIN_COUNT - 1}只、"
            f"全市场 {CSI1000_REBOUND_MAX_MARKET_COUNT + 1}~{CSI1000_PULLBACK_MIN_MARKET_COUNT - 1}只"
            f" 且 胜率 ≥ {CSI1000_DOWN_BELOW_WIN_RATE:g}%"
        ),
        "direction": 1,
        "allocation_pct": 50,
        "position": "做多50%",
    },
)
CSI1000_RULES_BY_ID = {rule["id"]: rule for rule in CSI1000_RULE_ROWS}
# Round-trip exchange/broker fee baseline (2.53 bps) + one-way slippage * 2
FUTURES_COST_SCENARIOS = {
    "gross": 0.0,
    "net_low": 6.53,     # 2 bps one-way slippage + 2.53 bps round-trip fee
    "net_base": 12.53,   # 5 bps one-way slippage + 2.53 bps round-trip fee
    "net_high": 22.53,   # 10 bps one-way slippage + 2.53 bps round-trip fee
}
SMALL_SAMPLE_THRESHOLD = 10
DAILY_NAV_FEE_RATE = 0.002
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CFFEX_DIRS = (
    PROJECT_ROOT / "data" / "execution_backtest" / "public-2026" / "raw" / "cffex",
    PROJECT_ROOT / "data" / "futures_cffex",
)


def _index_marks(rows):
    marks = {}
    for row in rows:
        try:
            opening, closing = float(row["open"]), float(row["close"])
            if all(math.isfinite(value) and value > 0 for value in (opening, closing)):
                marks[str(row["date"])] = (opening, closing)
        except (KeyError, TypeError, ValueError):
            continue
    return marks


def _contract_expiry(symbol, sessions):
    """Return the settlement/expiry date (third Friday, shifted to next session)."""
    year = 2000 + int(symbol[2:4])
    month = int(symbol[4:6])
    fridays = [week[calendar.FRIDAY] for week in calendar.monthcalendar(year, month) if week[calendar.FRIDAY]]
    target = f"{year:04d}{month:02d}{fridays[2]:02d}"
    if sessions and target <= sessions[-1]:
        return sessions[bisect_left(sessions, target)]
    return target


def _load_cffex_day(path):
    rows = {}
    try:
        with path.open(encoding="gb18030", newline="") as stream:
            for row in csv.DictReader(stream):
                contract = (row.get("合约代码") or "").strip()
                if not re.fullmatch(r"(?:IF|IC|IM)\d{4}", contract):
                    continue
                raw_open = (row.get("今开盘") or "").strip()
                raw_close = (row.get("今收盘") or "").strip()
                raw_oi = (row.get("持仓量") or "").strip()
                raw_prev = (row.get("前结算") or "").strip()
                if any(v in ("", "--") for v in (raw_open, raw_close, raw_oi)):
                    continue
                opening, closing, oi = float(raw_open), float(raw_close), float(raw_oi)
                prev_settle = float(raw_prev) if raw_prev not in ("", "--") else None
                if prev_settle is not None and (not math.isfinite(prev_settle) or prev_settle <= 0):
                    prev_settle = None
                if opening > 0 and closing > 0 and math.isfinite(opening) and math.isfinite(closing) and oi >= 0:
                    rows[contract] = (opening, closing, oi, prev_settle)
    except (OSError, UnicodeError, ValueError):
        return {}
    return rows


def _futures_price_limits(prev_settle, is_expiry):
    """Compute CFFEX index futures upper/lower price limits (0.2 tick inward)."""
    if prev_settle is None or prev_settle <= 0:
        return None, None
    ratio = 0.20 if is_expiry else 0.10
    tick = 0.2
    upper = math.floor(prev_settle * (1.0 + ratio) / tick + 1e-9) * tick
    lower = math.ceil(prev_settle * (1.0 - ratio) / tick - 1e-9) * tick
    return round(upper, 4), round(lower, 4)


def load_futures_quotes(dates, cffex_dirs=DEFAULT_CFFEX_DIRS):
    """Load CFFEX daily futures quotes for ``dates`` from available cache directories."""
    quotes = {}
    dirs = [Path(d) for d in cffex_dirs if Path(d).is_dir()]
    if not dirs:
        return quotes
    for date in dates:
        for directory in dirs:
            path = directory / f"{date}.csv"
            if path.is_file():
                day_rows = _load_cffex_day(path)
                if day_rows:
                    quotes[date] = day_rows
                break
    return quotes


def _select_futures_contract(prefix, signal_date, trade_date, futures_quotes, sessions):
    """Select the dominant contract using strictly signal-date open interest."""
    prior_rows = futures_quotes.get(signal_date)
    if not prior_rows:
        return None
    viable = [
        (values[2], contract)
        for contract, values in prior_rows.items()
        if contract.startswith(prefix) and _contract_expiry(contract, sessions) >= trade_date
    ]
    if not viable:
        return None
    _, contract = max(viable)
    return contract


def csi1000_timing_signal(selected_count, market_count, accuracy):
    """Three-layer, six-regime CSI 1000 timing signal (G-col, C-col, settled win rate)."""
    if selected_count is None:
        return {
            "state_id": None,
            "market_state": "数据不足",
            "direction": 0,
            "allocation": 0.0,
            "state_reason": "缺少信号日中证1000入选股数",
        }
    if accuracy is not None and (not math.isfinite(accuracy) or not 0 <= accuracy <= 100):
        return {
            "state_id": None,
            "market_state": "数据不足",
            "direction": 0,
            "allocation": 0.0,
            "state_reason": "前日成份股胜率无效",
        }
    if selected_count <= CSI1000_DROP_MAX_COUNT:
        state_id = 1
        reason = f"中证1000入选 {selected_count}只 < {CSI1000_DROP_MAX_COUNT + 1}只"
    elif selected_count >= CSI1000_SURGE_MIN_COUNT:
        state_id = 2
        reason = f"中证1000入选 {selected_count}只 > {CSI1000_SURGE_MIN_COUNT - 1}只"
    elif market_count is None:
        return {
            "state_id": None,
            "market_state": "数据不足",
            "direction": 0,
            "allocation": 0.0,
            "state_reason": "缺少信号日全市场入选股数",
        }
    elif market_count <= CSI1000_REBOUND_MAX_MARKET_COUNT:
        state_id = 3
        reason = f"中证1000入选 {selected_count}只，全市场入选 {market_count}只 ≤ {CSI1000_REBOUND_MAX_MARKET_COUNT}只"
    elif market_count >= CSI1000_PULLBACK_MIN_MARKET_COUNT:
        state_id = 4
        reason = f"中证1000入选 {selected_count}只，全市场入选 {market_count}只 ≥ {CSI1000_PULLBACK_MIN_MARKET_COUNT}只"
    elif accuracy is None:
        return {
            "state_id": None,
            "market_state": "数据不足",
            "direction": 0,
            "allocation": 0.0,
            "state_reason": "缺少中证1000已结算胜率",
        }
    elif accuracy < CSI1000_DOWN_BELOW_WIN_RATE:
        state_id = 5
        reason = (
            f"中证1000入选 {selected_count}只、全市场 {market_count}只，"
            f"胜率 {accuracy:.2f}% < {CSI1000_DOWN_BELOW_WIN_RATE:g}%"
        )
    else:
        state_id = 6
        reason = (
            f"中证1000入选 {selected_count}只、全市场 {market_count}只，"
            f"胜率 {accuracy:.2f}% ≥ {CSI1000_DOWN_BELOW_WIN_RATE:g}%"
        )
    rule = CSI1000_RULES_BY_ID[state_id]
    return {
        "state_id": state_id,
        "market_state": rule["name"],
        "direction": rule["direction"],
        "allocation": rule["allocation_pct"] / 100.0,
        "state_reason": reason,
    }


def pool_timing_signal(code, selected, scored, market_count, config):
    """Compute next-session timing signal for a constituent pool."""
    inputs_known = bool(selected and selected.get("covered") and scored and scored.get("covered"))
    accuracy = scored.get("win_rate") if scored and scored.get("covered") else None
    if code == CSI1000_POOL_CODE:
        if not inputs_known:
            decision = csi1000_timing_signal(None, None, None)
            decision["state_reason"] = "缺少信号日或前一交易日的成份股筛选数据"
            return decision
        return csi1000_timing_signal(selected.get("count"), market_count, accuracy)
    decision = data_service._market_timing_signal(
        market_count if inputs_known else None, accuracy, settings=config
    )
    if not inputs_known:
        decision["state_reason"] = "缺少信号日或前一交易日的成份股筛选数据"
    return decision


def position_label(code, decision, default_positions, pending):
    """Return display label for a pool's next-session position."""
    state_id = decision.get("state_id")
    if code == CSI1000_POOL_CODE:
        rule = CSI1000_RULES_BY_ID.get(state_id)
        return rule["position"] if rule else ("—" if pending else "空仓")
    return default_positions.get(state_id, "—" if pending else "空仓")


def _settle(track, asset_return, exposure, round_trip_bps=0.0, daily_nav_fee=0.0):
    nav, peak = track
    if asset_return is None:
        return (None, peak), (None, None, None)
    fee = (daily_nav_fee if exposure else 0.0) + abs(exposure) * (round_trip_bps / 10000.0)
    gain = asset_return * exposure - fee
    if nav is None:
        return track, (gain * 100, None, None)
    nav *= 1 + gain
    peak = max(peak, nav)
    return (nav, peak), (gain * 100, nav, (nav / peak - 1) * 100)


def build_history(rows, sessions, marks, counts, market_accuracy, config, today,
                  futures_quotes=None, daily_nav_fee=DAILY_NAV_FEE_RATE):
    """Pair S-1 selections with S results, then trade the index on S+1."""
    snapshots = {row["date"]: row for row in rows}
    signal_dates = [date for date in sessions if date in snapshots and date <= today]
    if not signal_dates:
        return []
    latest_signal = signal_dates[-1]
    leverage = config["daily_leverage"]
    positions = {rule["id"]: rule["position"] for rule in data_service.strategy_config.rule_rows(config)}
    tracks = {code: ((1.0, 1.0), (1.0, 1.0)) for code in marks}
    futures_tracks = {
        code: {scenario: (1.0, 1.0) for scenario in FUTURES_COST_SCENARIOS}
        for code in marks
    }
    futures_quotes = futures_quotes or {}
    ready = False
    history = []
    for previous, signal, trade in zip(sessions, sessions[1:], sessions[2:]):
        if signal > latest_signal:
            break
        current = snapshots.get(signal, {}).get("pools")
        prior = snapshots.get(previous, {})
        prior_pools = prior.get("pools") if prior.get("next_date") == signal else None
        if not ready:
            if not (current and prior_pools):
                continue
            ready = True
        market_count = counts.get(signal)
        reference = data_service._market_timing_signal(market_count, market_accuracy.get(signal), settings=config)
        reference_exposure = reference["direction"] * reference["allocation"] * leverage
        day = {"date_raw": trade, "date": data_service._full_date_label(trade),
               "signal_date_raw": signal, "signal_date": data_service._full_date_label(signal),
               "market_count": market_count, "pools": {}}
        for code, quotes in marks.items():
            selected = current.get(code) if current else None
            scored = prior_pools.get(code) if prior_pools else None
            inputs_known = bool(selected and selected["covered"] and scored and scored["covered"])
            accuracy = scored["win_rate"] if scored and scored["covered"] else None
            small_sample = bool(scored and scored.get("valid", 0) < SMALL_SAMPLE_THRESHOLD)
            decision = pool_timing_signal(code, selected, scored, market_count, config)
            exposure = decision["direction"] * decision["allocation"] * leverage
            opening, closing = quotes.get(trade, (None, None)) if trade <= today else (None, None)
            index_return = closing / opening - 1 if opening is not None else None
            pending = trade > today or (trade == today and index_return is None)

            prefix = FUTURES_PREFIX.get(code)
            contract = _select_futures_contract(prefix, signal, trade, futures_quotes, sessions) if prefix else None
            f_bar = futures_quotes.get(trade, {}).get(contract) if (contract and trade <= today) else None
            futures_open = f_bar[0] if f_bar else None
            futures_close = f_bar[1] if f_bar else None
            futures_prev_settle = f_bar[3] if (f_bar and len(f_bar) > 3) else None
            futures_return = (futures_close / futures_open - 1) if f_bar else None
            futures_limit_status = None
            futures_exec_exposure = exposure
            if f_bar and exposure != 0 and futures_prev_settle is not None:
                is_exp = (_contract_expiry(contract, sessions) == trade)
                f_upper, f_lower = _futures_price_limits(futures_prev_settle, is_exp)
                if (exposure > 0 and f_upper is not None and futures_open >= f_upper - 1e-6) or (
                    exposure < 0 and f_lower is not None and futures_open <= f_lower + 1e-6
                ):
                    futures_exec_exposure = 0.0
                    futures_limit_status = "开盘封板跳过"
                elif (exposure > 0 and f_lower is not None and futures_close <= f_lower + 1e-6) or (
                    exposure < 0 and f_upper is not None and futures_close >= f_upper - 1e-6
                ):
                    futures_limit_status = "收盘封板(递延风险)"

            if pending:
                strategy_return = nav = drawdown = reference_nav = reference_drawdown = None
                futures_results = {scenario: (None, None, None) for scenario in FUTURES_COST_SCENARIOS}
                if not inputs_known or (
                    market_count is None
                    and (code != CSI1000_POOL_CODE or decision["state_id"] is None)
                ):
                    status = "待信号数据"
                else:
                    status = "待开盘" if trade > today else "待今日行情"
            else:
                primary_track, reference_track = tracks[code]
                primary_track, (strategy_return, nav, drawdown) = _settle(
                    primary_track, index_return, exposure, daily_nav_fee=daily_nav_fee
                )
                reference_track, (_, reference_nav, reference_drawdown) = _settle(
                    reference_track, index_return, reference_exposure, daily_nav_fee=daily_nav_fee
                )
                tracks[code] = primary_track, reference_track
                futures_results = {}
                for scenario, bps in FUTURES_COST_SCENARIOS.items():
                    f_track = futures_tracks[code][scenario]
                    f_track, f_res = _settle(f_track, futures_return, futures_exec_exposure, round_trip_bps=bps)
                    futures_tracks[code][scenario] = f_track
                    futures_results[scenario] = f_res
                status = "行情缺失" if index_return is None else ("已结算" if decision["state_id"] else "缺信号，空仓")
            day["pools"][code] = {
                "selected": selected, "scored": scored, "accuracy": accuracy,
                "small_sample": small_sample,
                "position": position_label(code, decision, positions, pending),
                "decision": decision,
                "exposure": exposure, "open": opening, "close": closing,
                "index_return": None if index_return is None else index_return * 100,
                "strategy_return": strategy_return, "nav": nav, "drawdown": drawdown,
                "reference_nav": reference_nav, "reference_drawdown": reference_drawdown,
                "futures_contract": contract,
                "futures_open": futures_open,
                "futures_close": futures_close,
                "futures_return": None if futures_return is None else futures_return * 100,
                "futures_limit_status": futures_limit_status,
                "futures_gross_return": futures_results["gross"][0],
                "futures_gross_nav": futures_results["gross"][1],
                "futures_gross_drawdown": futures_results["gross"][2],
                "futures_net_low_nav": futures_results["net_low"][1],
                "futures_net_low_drawdown": futures_results["net_low"][2],
                "futures_net_return": futures_results["net_base"][0],
                "futures_net_nav": futures_results["net_base"][1],
                "futures_net_drawdown": futures_results["net_base"][2],
                "futures_net_high_nav": futures_results["net_high"][1],
                "futures_net_high_drawdown": futures_results["net_high"][2],
                "status": status, "pending": pending,
            }
        history.append(day)
    return history


def summarize_history(history, codes):
    """Build per-index comparison summary across spot gross and CFFEX futures scenarios."""
    summary = {}
    for code in codes:
        settled = [row["pools"][code] for row in history if code in row["pools"] and not row["pools"][code]["pending"]]
        if not settled:
            continue
        spot_navs = [r["nav"] for r in settled if r["nav"] is not None]
        spot_dds = [r["drawdown"] for r in settled if r["drawdown"] is not None]
        traded = [r for r in settled if r.get("strategy_return") is not None and r.get("exposure")]
        win_days = sum(1 for r in traded if r["strategy_return"] > 0)
        f_gross_navs = [r["futures_gross_nav"] for r in settled if r["futures_gross_nav"] is not None]
        f_gross_dds = [r["futures_gross_drawdown"] for r in settled if r["futures_gross_drawdown"] is not None]
        f_low_navs = [r["futures_net_low_nav"] for r in settled if r["futures_net_low_nav"] is not None]
        f_base_navs = [r["futures_net_nav"] for r in settled if r["futures_net_nav"] is not None]
        f_base_dds = [r["futures_net_drawdown"] for r in settled if r["futures_net_drawdown"] is not None]
        f_high_navs = [r["futures_net_high_nav"] for r in settled if r["futures_net_high_nav"] is not None]
        covered_vals = [r["selected"]["covered"] for r in settled if r.get("selected") and r["selected"].get("covered") is not None]
        star_totals = [r["selected"].get("star_board_total", 0) for r in settled if r.get("selected")]
        star_covered = [r["selected"].get("star_board_covered", 0) for r in settled if r.get("selected")]
        small_days = sum(1 for r in settled if r.get("small_sample"))
        limit_days = sum(1 for r in settled if r.get("futures_limit_status"))
        adjusted_total = sum((r.get("scored") or {}).get("adjusted_count", 0) for r in settled)
        summary[code] = {
            "futures_prefix": FUTURES_PREFIX.get(code, ""),
            "trade_days": len(settled),
            "active_days": len(traded),
            "win_days": win_days,
            "win_rate_pct": (win_days / len(traded) * 100.0) if traded else None,
            "latest_nav": spot_navs[-1] if spot_navs else None,
            "futures_days": len(f_gross_navs),
            "spot_return_pct": (spot_navs[-1] - 1) * 100 if spot_navs else None,
            "spot_max_drawdown_pct": min(spot_dds) if spot_dds else None,
            "futures_gross_return_pct": (f_gross_navs[-1] - 1) * 100 if f_gross_navs else None,
            "futures_gross_max_drawdown_pct": min(f_gross_dds) if f_gross_dds else None,
            "futures_net_low_return_pct": (f_low_navs[-1] - 1) * 100 if f_low_navs else None,
            "futures_net_base_return_pct": (f_base_navs[-1] - 1) * 100 if f_base_navs else None,
            "futures_net_base_max_drawdown_pct": min(f_base_dds) if f_base_dds else None,
            "futures_net_high_return_pct": (f_high_navs[-1] - 1) * 100 if f_high_navs else None,
            "small_sample_days": small_days,
            "futures_limit_blocked_days": limit_days,
            "median_covered": int(median(covered_vals)) if covered_vals else None,
            "star_board_total": max(star_totals) if star_totals else 0,
            "star_board_covered": max(star_covered) if star_covered else 0,
            "corp_action_adjusted": adjusted_total,
        }
    return summary


def load_history(pool, date, config):
    today = data_service._shanghai_today()
    rows, stocks = constituent_screen.screen_history(pool, date, today=today)
    if not rows:
        return [], rows, stocks
    sessions = tuple(data_service._get_exchange_sessions(today))
    codes = (pool,) if pool else constituent_screen.INDEX_POOLS
    marks = {code: _index_marks(data_service._read_index_cache_rows(f"sh{code}")) for code in codes}
    counts = {row["date"]: data_service._count_qualified_stocks(row["date"]) for row in rows}
    accuracy = data_service._read_previous_prediction_accuracy(sessions)
    futures_quotes = load_futures_quotes(sessions)
    return build_history(rows, sessions, marks, counts, accuracy, config, today, futures_quotes=futures_quotes), rows, stocks


def _sparkline_svg_points(values, width=120.0, height=28.0, pad=2.5, max_points=48):
    """Build normalized SVG polyline coordinates for a compact Bento card sparkline."""
    cleaned = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if len(cleaned) < 2:
        return ""
    if len(cleaned) > max_points:
        step = (len(cleaned) - 1) / (max_points - 1)
        cleaned = [cleaned[round(i * step)] for i in range(max_points)]
    lo, hi = min(cleaned), max(cleaned)
    span = hi - lo
    inner_h = height - pad * 2
    pts = []
    n = len(cleaned)
    for idx, val in enumerate(cleaned):
        x = (idx / (n - 1)) * width
        y = height / 2.0 if span < 1e-9 else pad + inner_h * (1.0 - (val - lo) / span)
        pts.append(f"{x:.1f},{y:.1f}")
    return " ".join(pts)


def _load_all_pools_history(config, codes=None):
    today = data_service._shanghai_today()
    target_codes = tuple(codes) if codes else tuple(constituent_screen.INDEX_POOLS)
    pool_arg = target_codes[0] if len(target_codes) == 1 else None
    rows, _ = constituent_screen.screen_history(pool_arg, None, today=today)
    if not rows:
        return []
    sessions = tuple(data_service._get_exchange_sessions(today))
    marks = {code: _index_marks(data_service._read_index_cache_rows(f"sh{code}")) for code in target_codes}
    counts = {row["date"]: data_service._count_qualified_stocks(row["date"]) for row in rows}
    accuracy = data_service._read_previous_prediction_accuracy(sessions)
    futures_quotes = load_futures_quotes(sessions)
    return build_history(rows, sessions, marks, counts, accuracy, config, today, futures_quotes=futures_quotes)


def build_overview_cards(config, whole_daily=None, whole_prediction=None,
                         constituent_history=None, constituent_summary=None):
    """Assemble live Bento overview cards for whole-market (V1) + CSI 1000 (V3)."""
    all_codes = (CSI1000_POOL_CODE,)
    hist = constituent_history
    if hist is None or (hist and any(c not in hist[0].get("pools", {}) for c in all_codes)):
        try:
            hist = _load_all_pools_history(config, codes=all_codes)
        except Exception:
            hist = hist or []
    summary = constituent_summary
    if not summary or any(c not in summary for c in all_codes):
        summary = summarize_history(hist, all_codes) if hist else {}

    if whole_daily is None:
        try:
            whole_daily = data_service.get_daily_index_strategy_history()
        except Exception:
            whole_daily = []
    if whole_prediction is None:
        try:
            whole_prediction = data_service.get_latest_daily_index_prediction()
        except Exception:
            whole_prediction = None

    # Whole-market card metrics
    whole_navs = [row.get("nav") for row in (whole_daily or []) if row.get("nav") is not None]
    whole_dds = [row.get("drawdown") for row in (whole_daily or []) if row.get("drawdown") is not None]
    whole_ret = (whole_navs[-1] - 1.0) * 100.0 if whole_navs else None
    whole_mdd = min(whole_dds) if whole_dds else None
    whole_dir = 0
    whole_pos = "—"
    whole_state = ""
    whole_signal_date = ""
    if whole_prediction:
        whole_pos = whole_prediction.get("position") or "空仓"
        whole_dir = 1 if whole_pos.startswith("做多") else (-1 if whole_pos.startswith("做空") else 0)
        whole_state = whole_prediction.get("market_state") or ""
        whole_signal_date = whole_prediction.get("date") or ""

    cards = [{
        "key": "whole",
        "pool": None,
        "title": "全市场择时",
        "subtitle": "全市场基准",
        "badge": "六状态原版",
        "accent": "primary",
        "metric_label": "累计收益 · 日扣0.2%",
        "metric_value": whole_ret,
        "secondary_label": "最大回撤",
        "secondary_value": whole_mdd,
        "position": whole_pos,
        "direction": whole_dir,
        "state_name": whole_state,
        "signal_date": whole_signal_date,
        "sparkline": _sparkline_svg_points(whole_navs),
    }]

    meta_map = {
        "000852": ("中证1000", "000852", "三层六状态", "featured"),
    }
    for code in all_codes:
        title, subtitle, badge, accent = meta_map[code]
        item = summary.get(code) or {}
        # Latest active row (prefer pending with known decision, else last settled)
        latest_run = None
        latest_date = ""
        for row in reversed(hist or []):
            run = (row.get("pools") or {}).get(code)
            if not run:
                continue
            if run.get("decision", {}).get("state_id") is not None or not run.get("pending"):
                latest_run = run
                latest_date = row.get("date", "")
                break
        nav_series = [
            (row.get("pools") or {}).get(code, {}).get("nav")
            for row in (hist or [])
            if code in (row.get("pools") or {}) and not row["pools"][code].get("pending")
        ]
        spot_ret = item.get("spot_return_pct")
        mdd_val = item.get("spot_max_drawdown_pct")
        decision = (latest_run or {}).get("decision") or {}
        cards.append({
            "key": code,
            "pool": code,
            "title": title,
            "subtitle": subtitle,
            "badge": badge,
            "accent": accent,
            "metric_label": "累计收益 · 日扣0.2%",
            "metric_value": spot_ret,
            "secondary_label": "最大回撤",
            "secondary_value": mdd_val,
            "position": (latest_run or {}).get("position") or "—",
            "direction": decision.get("direction", 0),
            "state_name": decision.get("market_state") or "",
            "signal_date": latest_date,
            "sparkline": _sparkline_svg_points(nav_series),
        })
    return cards
