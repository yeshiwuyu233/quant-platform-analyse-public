"""Unified corporate-action return adjustment, limit-up/down status, and coverage helpers.

Upstream snapshots (data.example.com) compute daily stock returns in ``指标历史``
against the unadjusted prior close, which turns ex-dividend / ex-rights drops
into false losses (e.g. 601128.SH on 2026-06-09: -9.09% raw vs +1.75% ex-rights).
This module overrides returns on known corporate-action ex-dates using the
exchange pre-open ex-rights reference price from ``stock_bars.csv``, marks known
suspended sessions as missing, and exposes known open/close price-limit flags
(e.g. T+1 open limit-up unbuyable, T+N close limit-down unsellable).
"""
from __future__ import annotations

import csv
import math
import os
from pathlib import Path
from threading import Lock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SEARCH_DIRS = (
    PROJECT_ROOT / "data" / "corporate_actions",
    PROJECT_ROOT / "data" / "execution_backtest" / "public-2026" / "canonical-v2",
)
DEFAULT_CANONICAL_DIR = DEFAULT_SEARCH_DIRS[1]
LIMIT_EPS = 1e-6

_CACHE_LOCK = Lock()
_CACHE_KEY = None
_CACHE_DATA: tuple[
    dict[tuple[str, str], float],
    set[tuple[str, str]],
    dict[tuple[str, str], dict[str, bool]],
] = ({}, set(), {})


def _canonical_dir(data_dir: Path | str | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env_dir = os.environ.get("QUANT_CORPORATE_ACTIONS_DIR")
    if env_dir:
        return Path(env_dir)
    for candidate in DEFAULT_SEARCH_DIRS:
        if (candidate / "corporate_actions.csv").is_file() and (candidate / "stock_bars.csv").is_file():
            return candidate
    return DEFAULT_CANONICAL_DIR


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _parse_positive(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) and num > 0 else None
    except (TypeError, ValueError):
        return None


def load_adjustments(
    data_dir: Path | str | None = None,
) -> tuple[dict[tuple[str, str], float], set[tuple[str, str]], dict[tuple[str, str], dict[str, bool]]]:
    """Return ``(ex_date_return_pct_map, suspended_pairs, limit_flags_map)``."""
    base = _canonical_dir(data_dir)
    actions_path = base / "corporate_actions.csv"
    bars_path = base / "stock_bars.csv"
    key = (str(base), _file_stamp(actions_path), _file_stamp(bars_path))

    with _CACHE_LOCK:
        global _CACHE_KEY, _CACHE_DATA
        if _CACHE_KEY == key:
            return _CACHE_DATA

    ex_pairs: set[tuple[str, str]] = set()
    if actions_path.is_file():
        with actions_path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                ex_date = (row.get("ex_date") or "").strip()
                code = (row.get("code") or "").strip()
                if ex_date and code:
                    ex_pairs.add((ex_date, code))

    ex_returns: dict[tuple[str, str], float] = {}
    suspended: set[tuple[str, str]] = set()
    limit_flags: dict[tuple[str, str], dict[str, bool]] = {}
    if bars_path.is_file():
        with bars_path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                date = (row.get("date") or "").strip()
                code = (row.get("code") or "").strip()
                if not date or not code:
                    continue
                pair = (date, code)
                status = (row.get("status") or "").strip().lower()
                if status == "suspended":
                    suspended.add(pair)
                    continue

                opening = _parse_positive(row.get("open"))
                close = _parse_positive(row.get("close"))
                reference = _parse_positive(row.get("reference"))
                upper = _parse_positive(row.get("upper"))
                lower = _parse_positive(row.get("lower"))

                if pair in ex_pairs and close is not None and reference is not None:
                    ex_returns[pair] = round(100.0 * (close / reference - 1.0), 4)

                if (row.get("limits_known") or "").strip() == "1":
                    open_lu = bool(opening is not None and upper is not None and opening >= upper - LIMIT_EPS)
                    open_ld = bool(opening is not None and lower is not None and opening <= lower + LIMIT_EPS)
                    close_lu = bool(close is not None and upper is not None and close >= upper - LIMIT_EPS)
                    close_ld = bool(close is not None and lower is not None and close <= lower + LIMIT_EPS)
                    if opening is not None and close is not None:
                        limit_flags[pair] = {
                            "open_limit_up": open_lu,
                            "open_limit_down": open_ld,
                            "close_limit_up": close_lu,
                            "close_limit_down": close_ld,
                        }

    result = (ex_returns, suspended, limit_flags)
    with _CACHE_LOCK:
        _CACHE_KEY = key
        _CACHE_DATA = result
    return result


def get_trade_limit_status(
    trade_date: str | None,
    code: str | None,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, object]:
    """Return known suspension and price-limit execution constraints for ``(trade_date, code)``."""
    base_status = {
        "suspended": False,
        "open_limit_up": False,
        "open_limit_down": False,
        "close_limit_up": False,
        "close_limit_down": False,
        "unbuyable_open": False,
        "unsellable_close": False,
        "label": "行情未核验",
    }
    if not trade_date or not code:
        return base_status
    pair = (str(trade_date), str(code))
    _, suspended, limit_flags = load_adjustments(data_dir)
    if pair in suspended:
        return {**base_status, "suspended": True, "unbuyable_open": True, "unsellable_close": True, "label": "停牌"}
    flags = limit_flags.get(pair)
    if flags is None:
        return base_status
    tags = []
    if flags["open_limit_up"]:
        tags.append("开盘涨停(买不进)")
    if flags["open_limit_down"]:
        tags.append("开盘跌停")
    if flags["close_limit_down"]:
        tags.append("收盘跌停(卖不出)")
    elif flags["close_limit_up"] and not flags["open_limit_up"]:
        tags.append("收盘涨停")
    return {
        **base_status,
        **flags,
        "unbuyable_open": flags["open_limit_up"],
        "unsellable_close": flags["close_limit_down"],
        "label": "、".join(tags) if tags else "正常",
    }


def adjust_return_pct(
    trade_date: str | None,
    code: str | None,
    raw_return_pct: float | None,
    *,
    data_dir: Path | str | None = None,
) -> tuple[float | None, bool, str]:
    """Adjust a percentage return (e.g. +1.75 for +1.75%) for known ex-dates/suspensions."""
    if raw_return_pct is not None and (not isinstance(raw_return_pct, (int, float)) or not math.isfinite(raw_return_pct)):
        raw_return_pct = None
    if not trade_date or not code:
        return raw_return_pct, False, "raw"
    pair = (str(trade_date), str(code))
    ex_returns, suspended, _ = load_adjustments(data_dir)
    if pair in suspended:
        return None, raw_return_pct is not None, "suspended"
    if pair in ex_returns:
        adjusted = ex_returns[pair]
        changed = raw_return_pct is None or abs(adjusted - raw_return_pct) > 0.020001
        return adjusted, changed, "corporate_action"
    return raw_return_pct, False, "raw"


def adjust_return_decimal(
    trade_date: str | None,
    code: str | None,
    raw_return_dec: float | None,
    *,
    data_dir: Path | str | None = None,
) -> tuple[float | None, bool, str]:
    """Adjust a decimal return (e.g. 0.0175 for +1.75%) for known ex-dates/suspensions."""
    raw_pct = None
    if raw_return_dec is not None and isinstance(raw_return_dec, (int, float)) and math.isfinite(raw_return_dec):
        raw_pct = raw_return_dec * 100.0
    adj_pct, changed, reason = adjust_return_pct(trade_date, code, raw_pct, data_dir=data_dir)
    if adj_pct is None:
        return None, changed, reason
    return adj_pct / 100.0, changed, reason


def is_star_board(code: str) -> bool:
    """Return True for SSE STAR Market (科创板, 688xxx.SH) tickers."""
    return str(code).startswith("688") and str(code).endswith(".SH")


def coverage_summary(member_codes, covered_codes) -> dict[str, int | float]:
    """Summarize constituent coverage and STAR-board structural gap."""
    members = frozenset(member_codes)
    covered = frozenset(covered_codes) & members
    star_members = {c for c in members if is_star_board(c)}
    star_covered = star_members & covered
    total = len(members)
    cov_n = len(covered)
    return {
        "index_size": total,
        "covered": cov_n,
        "missing": total - cov_n,
        "coverage_pct": round(cov_n / total * 100.0, 2) if total else 0.0,
        "star_board_total": len(star_members),
        "star_board_covered": len(star_covered),
    }
