"""
数据访问层 — 统一管理 xlsx/JSON 文件读取与缓存。
"""
import glob
import csv
import json
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache, wraps
from typing import Any, Optional

import numpy as np
import pandas as pd

try:
    from .report_paths import glob_reports, latest_report, resolve_report, full_report_date, report_date_prefix
except Exception:
    from report_paths import glob_reports, latest_report, resolve_report, full_report_date, report_date_prefix

try:
    from . import db_service as market_db
except Exception:
    try:
        import db_service as market_db
    except Exception:
        market_db = None

try:
    from . import market_store
except Exception:
    import market_store

try:
    from . import strategy_settings as strategy_config
except ImportError:
    import strategy_settings as strategy_config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── 轻量 TTL 缓存 ──

def ttl_cache(seconds: int, strategy_dependent: bool = False):
    """Simple TTL cache decorator — no external dependencies."""
    def decorator(func):
        cache = {}

        def wrapper(*args, **kwargs):
            config = strategy_config.get_settings() if strategy_dependent else None
            key = (args, tuple(sorted(kwargs.items())), json.dumps(config, sort_keys=True) if strategy_dependent else None)
            now = datetime.now().timestamp()
            if key in cache:
                val, ts = cache[key]
                if now - ts < seconds:
                    return val
            if strategy_dependent:
                with strategy_config.using_settings(config):
                    result = func(*args, **kwargs)
                if len(cache) > 8:
                    cache.clear()
            else:
                result = func(*args, **kwargs)
            cache[key] = (result, now)
            return result
        return wrapper
    return decorator

_TIMING_INPUT_CACHE = ContextVar('timing_input_cache', default=None)


@contextmanager
def timing_input_session():
    """Reuse raw inputs within one page request, never between requests."""
    token = _TIMING_INPUT_CACHE.set({})
    try:
        yield
    finally:
        _TIMING_INPUT_CACHE.reset(token)


def _timing_input_cached(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        cache = _TIMING_INPUT_CACHE.get()
        if cache is None:
            return function(*args, **kwargs)
        key = (function.__name__, args, tuple(sorted(kwargs.items())))
        if key not in cache:
            cache[key] = function(*args, **kwargs)
        return cache[key]
    return wrapper


# 追踪表列位置 (Excel col 0 是 index)
_COL = {
    "date": 1, "acc_08": 2, "acc_12": 3, "all": 4,
    "nc": 5, "t3": 6, "cold_alpha": 7,
    "cold_count": 8, "top3_count": 9,
    "next_08": 10, "next_10": 11, "next_12": 12,
}


# ── 底层 IO ──

def _latest(pattern):
    return latest_report(pattern)


def _read_safe(path, sheet_name=0, **kwargs):
    try:
        return pd.read_excel(path, sheet_name=sheet_name, **kwargs)
    except Exception:
        return None


def _table(df):
    if df is None or df.empty:
        return None

    def clean(v):
        if pd.isna(v):
            return ""
        if isinstance(v, float) and v == int(v):
            return int(v)
        return v

    rows = [{k: clean(v) for k, v in row.items()}
            for row in df.to_dict(orient="records")]
    return {"cols": list(rows[0].keys()), "rows": rows}


def _first_row(df):
    if df is None or df.empty:
        return None
    clean = df.dropna(how="all")
    return clean.iloc[0] if not clean.empty else None


def _parse_pct(s):
    if pd.isna(s) or not str(s).strip():
        return None
    m = re.search(r"([-+]?\d+\.?\d*)%", str(s))
    return float(m.group(1)) if m else None


def _parse_ratio(s):
    if pd.isna(s) or not str(s).strip():
        return None, None
    m = re.search(r"\((\d+)/(\d+)\)", str(s))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


# ── 公开工具函数（供 batch 脚本复用） ──

def df_to_table(df):
    """Convert DataFrame → {{cols, rows}} for JSON serialization."""
    return _table(df)


def parse_pct(s):
    """Extract percentage value from string like '49.25%(33/67)' → 49.25"""
    return _parse_pct(s)


def parse_ratio(s):
    """Extract (success, total) from string like '49.25%(33/67)' → (33, 67)"""
    return _parse_ratio(s)


def native_type(v):
    """Convert numpy types to native Python types for JSON serialization."""
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return float(v) if not np.isnan(v) else None
    return v


def get_adjacent_dates(date, all_dates):
    """Return (prev_date, next_date) for date navigation."""
    if not all_dates or date not in all_dates:
        return None, None
    idx = all_dates.index(date)
    prev_date = all_dates[idx - 1] if idx > 0 else None
    next_date = all_dates[idx + 1] if idx < len(all_dates) - 1 else None
    return prev_date, next_date


def _to_scalar(v):
    if pd.isna(v):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v == int(v) else v
    return v


def _mmdd_label(mmdd):
    if not mmdd:
        return mmdd
    if len(mmdd) == 8:
        return f"{mmdd[:4]}/{mmdd[4:6]}/{mmdd[6:]}"
    if len(mmdd) == 4:
        return f"{mmdd[:2]}/{mmdd[2:]}"
    return mmdd


def _xlsx_to_json(path):
    if not path:
        return None
    return path.rsplit('.', 1)[0] + '.json'


def _try_json(path):
    """Read JSON report if available; returns (full_dict, True) or (None, False)."""
    jp = _xlsx_to_json(path)
    if jp and os.path.exists(jp):
        try:
            with open(jp, 'r', encoding='utf-8') as f:
                return json.load(f), True
        except Exception:
            pass
    return None, False


def _read_tracking_from_xlsx(path):
    """Fallback xlsx reading for tracking data."""
    df = _read_safe(path, sheet_name="0.每日追踪总表", header=[0, 1])
    row = _first_row(df)
    if row is None:
        return None

    def v(pos):
        try:
            return _to_scalar(row.iloc[pos])
        except Exception:
            return None

    date_val = v(_COL["date"])
    full = str(int(float(date_val))) if date_val is not None else ""
    date_str = full

    return {
        "date_raw": date_str,
        "date": _mmdd_label(date_str),
        "acc_08_raw": v(_COL["acc_08"]),
        "acc_12_raw": v(_COL["acc_12"]),
        "all_raw": v(_COL["all"]),
        "nc_raw": v(_COL["nc"]),
        "t3_raw": v(_COL["t3"]),
        "cold_alpha_raw": v(_COL["cold_alpha"]),
        "cold_stock_count": v(_COL["cold_count"]),
        "top3_stock_count": v(_COL["top3_count"]),
        "next_08": v(_COL["next_08"]),
        "next_10": v(_COL["next_10"]),
        "next_12": v(_COL["next_12"]),
    }


def _read_tracking_from_path(path):
    if not path:
        return None

    # Try JSON first
    report, ok = _try_json(path)
    if ok and report and 'tracking' in report:
        return report['tracking']

    return _read_tracking_from_xlsx(path)


# -- SQLite market cache helpers (phase 1: read-through cache) --

def _db_available_dates() -> list[str]:
    if not market_db:
        return []
    try:
        return market_db.get_market_dates()
    except Exception:
        return []


def _db_read_market_sheet(date: str):
    if not market_db or not date:
        return None
    try:
        df = market_db.read_market_sheet(date)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if '准确率' in df.columns:
        df['准确率'] = pd.to_numeric(df['准确率'], errors='coerce')
    if '今日指标' in df.columns:
        df['今日指标'] = pd.to_numeric(df['今日指标'], errors='coerce')
    return df


def _db_market_count(date: str) -> Optional[int]:
    if not market_db or not date:
        return None
    try:
        return market_db.count_market_rows(date)
    except Exception:
        return None


def _db_industries(date: str) -> list[str]:
    if not market_db or not date:
        return []
    try:
        return market_db.get_industries(date)
    except Exception:
        return []


# ── 公开 API ──

@ttl_cache(60)
def get_available_dates() -> list[str]:
    """返回所有交易日日期列表；优先 SQLite，缺失时回退 CSV。"""
    db_dates = _db_available_dates()
    if db_dates:
        return db_dates

    try:
        return market_store.list_full_dates()
    except Exception:
        return []


@ttl_cache(30)
def get_latest_tracking() -> Optional[dict[str, Any]]:
    return _read_tracking_from_path(_latest("*量化复盘报告*.xlsx"))


@ttl_cache(60)
def get_tracking_data(date: str) -> Optional[dict[str, Any]]:
    prefix = report_date_prefix(date)
    exact = resolve_report(f"{prefix}量化复盘报告.xlsx")
    if os.path.exists(exact):
        return _read_tracking_from_path(exact)
    files = glob_reports(f"*{prefix}*量化复盘报告*")
    if files:
        return _read_tracking_from_path(max(files, key=os.path.getmtime))
    return None


@ttl_cache(60)
def get_backtest_sheets(date: Optional[str] = None) -> dict[str, Any]:
    """读取指定日期的复盘报告。date=None 则取最新。"""
    path = None
    if date:
        prefix = report_date_prefix(date)
        exact = resolve_report(f"{prefix}量化复盘报告.xlsx")
        if os.path.exists(exact):
            path = exact
        else:
            files = glob_reports(f"*{prefix}*量化复盘报告*")
            if files:
                path = max(files, key=os.path.getmtime)
    if not path:
        path = _latest("*量化复盘报告*.xlsx")
    if not path:
        return {}

    # Try JSON first
    report, ok = _try_json(path)
    if ok and report and 'sheets' in report:
        return {k: v for k, v in report['sheets'].items() if v is not None}

    # Fall back to xlsx
    raw = {
        "backtest": _read_safe(path, "1.回测明细(跨日合并)"),
        "win_rates": _read_safe(path, "2.三阶胜率全景对比"),
        "industry_dist": _read_safe(path, "3.回测行业分布(含名单)"),
        "hot_split": _read_safe(path, "4.并列热门拆分对比"),
        "today_dist": _read_safe(path, "5.当日最新策略分布"),
        "today_industry": _read_safe(path, "6.当日最新行业热度"),
    }
    return {k: _table(v) for k, v in raw.items() if _table(v) is not None}


@ttl_cache(60)
def get_available_weekly_dates() -> list[str]:
    """返回所有礼拜攻势报告对应的 YYYYMMDD 日期列表。"""
    dates: set[str] = set()
    for f in glob_reports("*的选股策略礼拜攻势.xlsx"):
        d = full_report_date(f)
        if d:
            dates.add(d)
    return sorted(dates)


def _extract_trend_record(mmdd, summary_rows):
    """从 summary 行列表提取单条趋势记录。"""
    record = {"date": _mmdd_label(mmdd), "date_raw": mmdd}
    for row in summary_rows:
        group = row.get("策略分组", "")
        suffix = group.replace("指标大于", "gt_").replace(".", "_")
        count = int(row.get("入选股票数", 0))
        ret_str = str(row.get("平均持仓回报", "0%"))
        win_str = str(row.get("策略胜率(>0%)", "0%"))

        try:
            ret_val = float(ret_str.replace("%", ""))
        except ValueError:
            ret_val = 0.0
        try:
            win_val = float(win_str.replace("%", ""))
        except ValueError:
            win_val = 0.0

        record[f"{suffix}_回报"] = ret_val
        record[f"{suffix}_胜率"] = win_val
        record[f"{suffix}_股票数"] = count
    return record


@ttl_cache(120)
def get_weekly_trend_data() -> list[dict[str, Any]]:
    """聚合所有日期的礼拜攻势数据，生成趋势图用时间序列。
    优先读 batch_weekly.py 生成的缓存文件 weekly_trend.json。
    """
    cache_path = os.path.join(PROJECT_ROOT, 'weekly_trend.json')
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                records = json.load(f)
            for record in records:
                if len(str(record.get('date_raw', ''))) == 4:
                    record['date_raw'] = '2026' + record['date_raw']
                    record['date'] = _mmdd_label(record['date_raw'])
            return records
        except Exception:
            pass

    # 缓存不存在时回退：逐文件解析
    records = []
    files = sorted(glob_reports("*的选股策略礼拜攻势.json"))
    for f in files:
        full_date = full_report_date(f)
        if not full_date:
            continue
        try:
            with open(f, 'r', encoding='utf-8') as jf:
                data = json.load(jf)
        except Exception:
            continue

        if 'standard' in data:
            std_summary = data.get('standard', {}).get('summary', [])
            if std_summary:
                records.append(_extract_trend_record(full_date, std_summary))
        else:
            summary = data.get("整体回报总结")
            if not summary or not summary.get("rows"):
                continue
            records.append(_extract_trend_record(full_date, summary["rows"]))

    return records


@ttl_cache(60)
def get_weekly_data(date: Optional[str] = None) -> dict[str, Any]:
    path = None
    if date:
        exact = resolve_report(f"{report_date_prefix(date)}的选股策略礼拜攻势.xlsx")
        if os.path.exists(exact):
            path = exact
    if not path:
        path = _latest("*选股策略礼拜攻势*.xlsx")
    if not path:
        return {}

    # Try JSON first
    report, ok = _try_json(path)
    if ok and report:
        return _normalize_weekly_report_counts(report)

    # Fall back to xlsx
    try:
        xls = pd.ExcelFile(path)
    except Exception:
        return {}
    sheets = {}
    for name in xls.sheet_names:
        t = _table(_read_safe(path, name))
        if t:
            sheets[name] = t
    return sheets


@lru_cache(maxsize=3)
def _weekly_open_orders(path, version):
    with open(path, encoding="utf-8") as stream:
        report = json.load(stream)
    cohorts = {}
    for order in report.get("orders", []):
        if order["phase"] != "open":
            continue
        shares = order["filled"]
        mark = order.get("session_close")
        pnl = round(shares * (mark - order["price"]) - order["fee"], 2) if shares and mark else None
        if not shares and order.get("reason") in {
            "limit_up", "suspended", "liquidity_cap", "board_lot_cash_or_liquidity"
        }:
            pnl = 0.0
        cohorts.setdefault(order["signal_date"], {})[order["code"]] = {
            "filled": shares, "reason": order.get("reason"), "pnl": pnl,
        }
    return cohorts


def weekly_open_orders(date):
    groups = {}
    for group, file in (("standard", "stock-standard"), ("top_industries", "stock"), ("cold_industry", "stock-cold")):
        path = os.path.join(PROJECT_ROOT, "reports", "execution_backtest", file + ".json")
        try:
            groups[group] = _weekly_open_orders(path, os.stat(path).st_mtime_ns).get(_full_trade_date(date), {})
        except FileNotFoundError:
            groups[group] = {}
    return groups


def extract_weekly_view(report, strategy='standard'):
    """从双轨 report 中提取指定策略的 sheets + chart_data。

    支持新旧两种 JSON 格式，返回 (sheets: dict, chart_data: list | None).
    """
    if not report:
        return {}, None

    # ── 新格式：嵌套结构 ──
    if 'standard' in report:
        strat = report.get(strategy, report.get('standard', {}))
        sheets = strat.get('sheets', {})
        chart_data = strat.get('summary', [])
        return sheets, chart_data

    # ── 旧格式：扁平结构 ──
    chart_data = None
    if "整体回报总结" in report:
        chart_data = report["整体回报总结"].get("rows", [])
    return report, chart_data


def _normalize_weekly_report_counts(report):
    """Correct legacy count labels in memory using the original stock details.

    Older reports called the final valid-return count 'selected'. Retain the
    original JSON and its reported return, while exposing selected/valid/missing
    counts separately. No unavailable stock return is replaced or inferred.
    """
    if not isinstance(report, dict):
        return report
    available = min(5, max(0, int((report.get('meta') or {}).get('n_available', 0))))
    corrections = []
    for section_name in ('standard', 'top_industries', 'cold_industry'):
        section = report.get(section_name) or {}
        sheets = section.get('sheets') or {}
        for row in section.get('summary') or []:
            group = str(row.get('策略分组') or '')
            matches = [table for name, table in sheets.items() if name == group or str(name).startswith(group + '(')]
            if not group or not matches:
                continue
            details = (matches[0] or {}).get('rows', [])
            selected = len(details)
            valid = sum(all(_parse_pct(stock.get(f'T+{day}回报')) is not None
                            for day in range(1, available + 1)) for stock in details) if available else 0
            old_selected = row.get('入选股票数')
            if old_selected != selected:
                corrections.append({'section': section_name, 'group': group, 'reported': old_selected, 'selected': selected, 'valid': valid})
            row['入选股票数'] = selected
            row['有效收益股票数'] = valid
            row['缺失收益股票数'] = selected - valid
    if corrections:
        report.setdefault('meta', {})['count_corrections'] = corrections
    return report


def _weighted_weekly_return(summary_rows: list[dict[str, Any]]) -> tuple[Optional[float], int]:
    """Return weighted average weekly return as decimal plus total valid count."""
    weighted_sum = 0.0
    total = 0
    for row in summary_rows or []:
        ret = _parse_pct(row.get('平均持仓回报'))
        if ret is None:
            continue
        try:
            count = int(row['有效收益股票数'] if row.get('有效收益股票数') is not None else (row.get('入选股票数') or 0))
        except Exception:
            count = 0
        if count <= 0:
            continue
        weighted_sum += (ret / 100.0) * count
        total += count
    if total <= 0:
        return None, 0
    return weighted_sum / total, total


def _standard_gt1_summary(report: dict[str, Any]) -> tuple[Optional[float], int]:
    for row in (report.get('standard') or {}).get('summary', []):
        group = str(row.get('策略分组') or '')
        if group == '指标大于1.0' or '1.0' in group:
            ret = _parse_pct(row.get('平均持仓回报'))
            try:
                count = int(row.get('入选股票数') or 0)
            except Exception:
                count = 0
            return (ret / 100.0 if ret is not None else None), count
    return None, 0


def _market_timing_signal(count: Optional[int], accuracy: Optional[float], min_count: Optional[int] = None, settings=None) -> dict[str, Any]:
    """First matching state wins; all thresholds, directions and sizes are configurable."""
    config = settings if settings is not None else strategy_config.get_settings()
    t = config['thresholds']
    minimum = config['systemic_count'] if min_count is None else min_count
    if count is None:
        return {"state_id": None, "market_state": "数据不足", "direction": 0, "allocation": 0.0,
                "state_reason": "缺少股票数"}
    if accuracy is not None and (not math.isfinite(accuracy) or not 0 <= accuracy <= 100):
        return {"state_id": None, "market_state": "数据不足", "direction": 0, "allocation": 0.0,
                "state_reason": "前日准确率无效"}
    if accuracy is not None and accuracy < t['rebound_below']:
        state_id, reason = 1, f"前日预测准确率 <{t['rebound_below']:g}%"
    elif accuracy is not None and accuracy > t['pullback_above']:
        state_id, reason = 2, f"前日预测准确率 >{t['pullback_above']:g}%"
    elif count < minimum:
        state_id, reason = 3, f"合格股票数 <{minimum}只"
    elif accuracy is None:
        return {"state_id": None, "market_state": "数据不足", "direction": 0, "allocation": 0.0,
                "state_reason": "缺少前日准确率"}
    elif accuracy < t['down_below']:
        state_id, reason = 4, f"{t['rebound_below']:g}% ≤前日预测准确率 <{t['down_below']:g}%"
    elif accuracy <= t['range_ceiling']:
        state_id, reason = 5, f"{t['down_below']:g}% ≤前日预测准确率 ≤{t['range_ceiling']:g}%"
    else:
        state_id, reason = 6, f"{t['range_ceiling']:g}% <前日预测准确率 ≤{t['pullback_above']:g}%"
    state = config['states'][str(state_id)]
    direction = state['direction'] if state['allocation_pct'] else 0
    return {"state_id": state_id, "market_state": strategy_config.STATE_NAMES[state_id - 1],
            "direction": direction, "allocation": state['allocation_pct'] / 100 if direction else 0.0,
            "state_reason": reason}


def _timing_positions(gt1_count: int, accuracy: Optional[float], min_count: Optional[int] = None) -> tuple[float, bool]:
    """Apply the same ordered six states to the independent weekly strategies."""
    signal = _market_timing_signal(gt1_count, accuracy, min_count)
    return signal["direction"] * signal["allocation"], signal["direction"] > 0


def _pct_value(v: Optional[float]) -> Optional[float]:
    return round(v * 100.0, 4) if v is not None else None


def _index_close(index_by_date: dict[str, dict[str, Any]], full_date: str) -> Optional[float]:
    row = index_by_date.get(full_date)
    if not row:
        return None
    try:
        close = float(row.get('close'))
    except Exception:
        return None
    return close if close > 0 else None


def _index_open(index_by_date: dict[str, dict[str, Any]], full_date: str) -> Optional[float]:
    row = index_by_date.get(full_date)
    if not row:
        return None
    try:
        opening = float(row.get('open'))
    except Exception:
        return None
    return opening if opening > 0 else None


def _index_entry_price(
    index_by_date: dict[str, dict[str, Any]],
    date_sequence: list[str],
    signal_pos: int,
) -> tuple[Optional[float], bool]:
    """Return executable entry price for a post-close signal on ``signal_pos``.

    Signals are generated after the close of day T, so the earliest executable
    price is the T+1 opening price (excluding the unavailable T close -> T+1 open
    overnight gap). Returns ``(price, used_next_open)``. Falls back to day T
    close only when historical fixture rows omit ``open``.
    """
    if signal_pos + 1 < len(date_sequence):
        next_open = _index_open(index_by_date, date_sequence[signal_pos + 1])
        if next_open is not None:
            return next_open, True
    return _index_close(index_by_date, date_sequence[signal_pos]), False


def _build_index_sleeve_nav(
    signal_dates: list[str],
    index_by_date: dict[str, dict[str, Any]],
    date_sequence: list[str],
    hold_days: int = 5,
    sleeve_weight: float = 0.2,
) -> dict[str, tuple[float, float]]:
    """Build benchmark NAV by applying the same rolling sleeve schedule.

    Each signal opens one index sleeve after the signal date and holds it for
    the next ``hold_days`` trading days. This avoids compounding overlapping
    5-day benchmark windows as if they were independent full-capital trades.
    """
    if not signal_dates or not date_sequence:
        return {}

    date_pos = {d: i for i, d in enumerate(date_sequence)}
    signal_positions = [date_pos[d] for d in signal_dates if d in date_pos]
    if not signal_positions:
        return {}

    first_i = min(signal_positions) + 1
    last_i = min(max(signal_positions) + hold_days, len(date_sequence) - 1)

    nav = 1.0
    peak = 1.0
    by_exit_date: dict[str, tuple[float, float]] = {}
    sleeve_allocations: dict[int, float] = {}

    for i in range(first_i, last_i + 1):
        today = date_sequence[i]
        pnl = 0.0

        for pos in signal_positions:
            day_offset = i - pos
            if not (1 <= day_offset <= hold_days):
                continue
            if pos not in sleeve_allocations:
                sleeve_allocations[pos] = sleeve_weight * nav

            entry_price, used_next_open = _index_entry_price(index_by_date, date_sequence, pos)
            today_close = _index_close(index_by_date, today)
            if entry_price and today_close:
                if day_offset == 1 and used_next_open:
                    prev_gross = 1.0
                else:
                    prev_close = _index_close(index_by_date, date_sequence[i - 1])
                    prev_gross = (prev_close / entry_price) if prev_close else None
                if prev_gross is not None:
                    today_gross = today_close / entry_price
                    pnl += sleeve_allocations[pos] * (today_gross - prev_gross)

        nav += pnl

        peak = max(peak, nav)
        drawdown = nav / peak - 1.0 if peak else 0.0
        by_exit_date[today] = (nav, drawdown)

    return by_exit_date


def _weekly_detail_rows(report: dict[str, Any], strategy_key: str) -> list[dict[str, Any]]:
    if strategy_key == 'top':
        sheets = (report.get('top_industries') or {}).get('sheets', {})
        rows = []
        for table in sheets.values():
            rows.extend((table or {}).get('rows', []))
        return rows

    if strategy_key == 'standard':
        sheets = (report.get('standard') or {}).get('sheets', {})
        for name, table in sheets.items():
            if '1.0' in str(name):
                return (table or {}).get('rows', [])
        return []

    if strategy_key == 'cold':
        sheets = (report.get('cold_industry') or {}).get('sheets', {})
        rows = []
        for name, table in sheets.items():
            if str(name) == 'combined_trajectory':
                continue
            rows.extend((table or {}).get('rows', []))
        return rows

    return []


def _average_gross_path(rows: list[dict[str, Any]], hold_days: int = 5) -> list[Optional[float]]:
    gross_by_stock = []
    for row in rows:
        gross = 1.0
        path: list[Optional[float]] = []
        has_value = False
        for day in range(1, hold_days + 1):
            ret = _parse_pct(row.get(f'T+{day}回报'))
            if ret is None:
                path.extend([None] * (hold_days - day + 1))
                break
            gross *= 1.0 + ret / 100.0
            path.append(gross)
            has_value = True
        if has_value:
            gross_by_stock.append(path)

    avg_path: list[Optional[float]] = []
    for day in range(1, hold_days + 1):
        vals = []
        for path in gross_by_stock:
            gross = path[day - 1]
            if gross is not None:
                vals.append(gross)
        avg_path.append(sum(vals) / len(vals) if vals else None)
    return avg_path


def _gross_path_or_summary(
    rows: list[dict[str, Any]],
    summary_return: Optional[float],
    hold_days: int = 5,
) -> list[Optional[float]]:
    path = _average_gross_path(rows, hold_days)
    if any(v is not None for v in path):
        return path
    if summary_return is None:
        return path
    return [None] * (hold_days - 1) + [1.0 + summary_return]


def _build_strategy_sleeve_nav(
    reports: list[tuple[str, dict[str, Any]]],
    index_by_date: dict[str, dict[str, Any]],
    date_sequence: list[str],
    accuracy_by_date: dict[str, float],
    min_gt1_count: int = 60,
    hold_days: int = 5,
    sleeve_weight: float = 0.2,
) -> dict[str, dict[str, tuple[float, float]]]:
    """Build real rolling-sleeve NAVs for weekly strategy history charts."""
    result = {
        'top': {},
        'filtered_top': {},
        'stock_timing': {},
        'futures_timing': {},
        'cold': {},
        'standard': {},
    }
    if not reports or not date_sequence:
        return result

    date_pos = {d: i for i, d in enumerate(date_sequence)}
    sleeves = []
    for mmdd, report in reports:
        if (report.get('meta') or {}).get('n_available') != hold_days:
            continue
        if mmdd not in date_pos:
            continue
        start_pos = date_pos[mmdd]
        if start_pos + hold_days >= len(date_sequence):
            continue

        top_ret, _top_count = _weighted_weekly_return(
            (report.get('top_industries') or {}).get('summary', [])
        )
        cold_ret, _cold_count = _weighted_weekly_return(
            (report.get('cold_industry') or {}).get('summary', [])
        )
        standard_ret, gt1_count = _standard_gt1_summary(report)
        passes_filter = gt1_count >= min_gt1_count
        futures_weight, stock_long = _timing_positions(
            gt1_count, accuracy_by_date.get(mmdd)
        )

        sleeves.append({
            'start_pos': start_pos,
            'exit_date': date_sequence[start_pos + hold_days],
            'passes_filter': passes_filter,
            'futures_weight': futures_weight,
            'stock_long': stock_long,
            'top_path': _gross_path_or_summary(_weekly_detail_rows(report, 'top'), top_ret, hold_days),
            'standard_path': _gross_path_or_summary(_weekly_detail_rows(report, 'standard'), standard_ret, hold_days),
            'cold_path': _gross_path_or_summary(_weekly_detail_rows(report, 'cold'), cold_ret, hold_days),
        })

    if not sleeves:
        return result

    nav = {key: 1.0 for key in result}
    peak = dict(nav)
    allocations: dict[tuple[int, str], float] = {}
    first_i = min(s['start_pos'] for s in sleeves) + 1
    last_i = min(max(s['start_pos'] for s in sleeves) + hold_days, len(date_sequence) - 1)
    sleeves_by_exit = {}
    for sleeve in sleeves:
        sleeves_by_exit.setdefault(sleeve['exit_date'], []).append(sleeve)

    for i in range(first_i, last_i + 1):
        today = date_sequence[i]
        yesterday = date_sequence[i - 1]

        day_ret = {key: 0.0 for key in result}
        for sleeve in sleeves:
            day_offset = i - sleeve['start_pos']
            if not (1 <= day_offset <= hold_days):
                continue
            idx = day_offset - 1
            index_delta = None
            entry_price, used_next_open = _index_entry_price(index_by_date, date_sequence, sleeve['start_pos'])
            today_close = _index_close(index_by_date, today)
            if entry_price and today_close:
                if day_offset == 1 and used_next_open:
                    prev_gross = 1.0
                else:
                    prev_close = _index_close(index_by_date, yesterday)
                    prev_gross = (prev_close / entry_price) if prev_close else None
                if prev_gross is not None:
                    index_delta = today_close / entry_price - prev_gross

            prev_idx = idx - 1

            def path_delta(path):
                today_gross = path[idx]
                if today_gross is None:
                    return None
                prev_gross = 1.0
                for j in range(prev_idx, -1, -1):
                    if path[j] is not None:
                        prev_gross = path[j]
                        break
                return today_gross - prev_gross

            top_delta = path_delta(sleeve['top_path'])
            standard_delta = path_delta(sleeve['standard_path'])
            cold_delta = path_delta(sleeve['cold_path'])

            sleeve_id = sleeve['start_pos']
            if top_delta is not None:
                alloc_key = (sleeve_id, 'top')
                allocations.setdefault(alloc_key, sleeve_weight * nav['top'])
                day_ret['top'] += allocations[alloc_key] * top_delta
                if sleeve['passes_filter']:
                    alloc_key = (sleeve_id, 'filtered_top')
                    allocations.setdefault(alloc_key, sleeve_weight * nav['filtered_top'])
                    day_ret['filtered_top'] += allocations[alloc_key] * top_delta
                if sleeve['stock_long']:
                    alloc_key = (sleeve_id, 'stock_timing')
                    allocations.setdefault(alloc_key, sleeve_weight * nav['stock_timing'])
                    day_ret['stock_timing'] += allocations[alloc_key] * top_delta
            if standard_delta is not None:
                alloc_key = (sleeve_id, 'standard')
                allocations.setdefault(alloc_key, sleeve_weight * nav['standard'])
                day_ret['standard'] += allocations[alloc_key] * standard_delta
            if cold_delta is not None:
                alloc_key = (sleeve_id, 'cold')
                allocations.setdefault(alloc_key, sleeve_weight * nav['cold'])
                day_ret['cold'] += allocations[alloc_key] * cold_delta

            if index_delta is not None and sleeve['futures_weight']:
                alloc_key = (sleeve_id, 'futures_timing')
                allocations.setdefault(alloc_key, sleeve_weight * nav['futures_timing'])
                day_ret['futures_timing'] += (
                    allocations[alloc_key] * sleeve['futures_weight'] * index_delta
                )

        for key, pnl in day_ret.items():
            nav[key] += pnl
            peak[key] = max(peak[key], nav[key])

        for _sleeve in sleeves_by_exit.get(today, []):
            for key in result:
                drawdown = nav[key] / peak[key] - 1.0 if peak[key] else 0.0
                result[key][today] = (nav[key], drawdown)

    return result


def _build_weekly_strategy_history(
    reports: list[tuple[str, dict[str, Any]]],
    min_gt1_count: int = 60,
    index_rows: Optional[list[dict[str, Any]]] = None,
    date_sequence: Optional[list[str]] = None,
    accuracy_by_date: Optional[dict[str, float]] = None,
) -> list[dict[str, Any]]:
    """Build weekly strategy history rows with NAV and drawdown.

    Input reports must be sorted by MMDD. Only completed 5-day weekly reports
    participate. The filtered strategy treats non-passing dates as cash, i.e.
    return 0%.
    """
    nav = {
        'top': 1.0,
        'filtered_top': 1.0,
        'stock_timing': 1.0,
        'futures_timing': 1.0,
        'cold': 1.0,
        'standard': 1.0,
        'csi1000': 1.0,
    }
    peak = dict(nav)
    rows = []
    index_by_date = {str(row.get('date')): row for row in (index_rows or [])}
    accuracy_by_date = accuracy_by_date or {}
    date_pos = {d: i for i, d in enumerate(date_sequence or [])}
    completed_signal_dates = [
        mmdd for mmdd, report in reports
        if (report.get('meta') or {}).get('n_available') == 5
        and mmdd in date_pos
        and date_pos[mmdd] + 5 < len(date_sequence or [])
    ]
    csi1000_sleeve_nav = _build_index_sleeve_nav(
        completed_signal_dates,
        index_by_date,
        date_sequence or [],
    )
    strategy_sleeve_nav = _build_strategy_sleeve_nav(
        reports,
        index_by_date,
        date_sequence or [],
        accuracy_by_date,
        min_gt1_count=min_gt1_count,
    )

    for mmdd, report in reports:
        if (report.get('meta') or {}).get('n_available') != 5:
            continue
        if mmdd not in date_pos or date_pos[mmdd] + 5 >= len(date_sequence or []):
            continue

        top_ret, top_count = _weighted_weekly_return(
            (report.get('top_industries') or {}).get('summary', [])
        )
        cold_ret, cold_count = _weighted_weekly_return(
            (report.get('cold_industry') or {}).get('summary', [])
        )
        standard_ret, gt1_count = _standard_gt1_summary(report)
        passes_filter = gt1_count >= min_gt1_count
        filtered_top_ret = top_ret if passes_filter and top_ret is not None else 0.0
        prediction_accuracy = accuracy_by_date.get(mmdd)
        futures_weight, stock_long = _timing_positions(
            gt1_count, prediction_accuracy
        )

        returns = {
            'top': top_ret or 0.0,
            'filtered_top': filtered_top_ret,
            'stock_timing': top_ret if stock_long and top_ret is not None else 0.0,
            'cold': cold_ret or 0.0,
            'standard': standard_ret or 0.0,
        }
        csi1000_ret = None
        csi1000_nav = None
        csi1000_drawdown = None
        strategy_exit_date = None
        if mmdd in date_pos and date_sequence:
            end_idx = date_pos[mmdd] + 5
            if end_idx < len(date_sequence):
                strategy_exit_date = date_sequence[end_idx]
                entry_price, _ = _index_entry_price(index_by_date, date_sequence, date_pos[mmdd])
                end_close = _index_close(index_by_date, strategy_exit_date)
                if entry_price and end_close:
                    csi1000_ret = end_close / entry_price - 1.0
                nav_tuple = csi1000_sleeve_nav.get(date_sequence[end_idx])
                if nav_tuple is not None:
                    csi1000_nav, csi1000_drawdown = nav_tuple

        index_ret = csi1000_ret or 0.0
        futures_ret = futures_weight * index_ret
        returns['futures_timing'] = futures_ret

        for key, ret in returns.items():
            nav[key] *= (1.0 + ret)
            peak[key] = max(peak[key], nav[key])
        if strategy_exit_date is not None:
            for key in ['top', 'filtered_top', 'stock_timing', 'futures_timing', 'cold', 'standard']:
                nav_tuple = strategy_sleeve_nav.get(key, {}).get(strategy_exit_date)
                if nav_tuple is not None:
                    nav[key] = nav_tuple[0]
                    peak[key] = max(peak[key], nav[key])
        if csi1000_nav is not None:
            nav['csi1000'] = csi1000_nav
            peak['csi1000'] = max(peak['csi1000'], nav['csi1000'])

        row = {
            'date_raw': mmdd,
            'date': _mmdd_label(mmdd),
            'exit_date_raw': strategy_exit_date,
            'exit_date': _mmdd_label(strategy_exit_date) if strategy_exit_date else None,
            'gt1_count': gt1_count,
            'prediction_accuracy': prediction_accuracy,
            'count_corrections': [item for item in (report.get('meta') or {}).get('count_corrections', []) if item['section'] == 'standard' and '1.0' in item['group']],
            **{key: value for key, value in _market_timing_signal(gt1_count, prediction_accuracy).items() if key != 'direction'},
            'stock_position': '做多100%' if stock_long else '空仓',
            'futures_position': (f'做多{futures_weight * 100:g}%' if futures_weight > 0 else (f'做空{-futures_weight * 100:g}%' if futures_weight < 0 else '空仓')),
            'futures_exposure': futures_weight,
            'passes_filter': passes_filter,
            'top_count': top_count,
            'cold_count': cold_count,
            'top_return': _pct_value(top_ret),
            'filtered_top_return': _pct_value(filtered_top_ret),
            'stock_timing_return': _pct_value(returns['stock_timing']),
            'futures_timing_return': _pct_value(futures_ret) if csi1000_ret is not None else None,
            'cold_return': _pct_value(cold_ret),
            'standard_return': _pct_value(standard_ret),
            'csi1000_return': _pct_value(csi1000_ret),
        }
        for key in ['top', 'filtered_top', 'stock_timing', 'futures_timing', 'cold', 'standard', 'csi1000']:
            row[f'{key}_nav'] = round(nav[key], 6)
            strategy_drawdown = None
            if strategy_exit_date is not None and key != 'csi1000':
                nav_tuple = strategy_sleeve_nav.get(key, {}).get(strategy_exit_date)
                if nav_tuple is not None:
                    strategy_drawdown = nav_tuple[1]
            if strategy_drawdown is not None:
                drawdown = strategy_drawdown
            elif key == 'csi1000' and csi1000_drawdown is not None:
                drawdown = csi1000_drawdown
            else:
                drawdown = nav[key] / peak[key] - 1.0 if peak[key] else 0.0
            row[f'{key}_drawdown'] = round(drawdown * 100.0, 4)
        rows.append(row)

    return rows


def _read_index_cache_rows(symbol: str) -> list[dict[str, Any]]:
    path = os.path.join(PROJECT_ROOT, "index_cache", f"{symbol}.csv")
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                rows.append(row)
    except Exception:
        return []
    return rows


def get_history_index_trend(records: list[dict[str, Any]]) -> dict[str, list[Optional[float]]]:
    """Align index closes to the history chart's exact trading dates."""
    trend = {}
    for key, symbol in (("csi500", "sh000905"), ("csi1000", "sh000852")):
        closes = {}
        for row in _read_index_cache_rows(symbol):
            try:
                closes[str(row["date"])] = float(row["close"])
            except (KeyError, TypeError, ValueError):
                continue
        trend[key] = [closes.get(str(record.get("date_raw", ""))) for record in records]
    return trend


@_timing_input_cached
def _read_previous_prediction_accuracy(sessions: tuple[str, ...] = ()) -> dict[str, float]:
    """Read accuracy known at each signal close from that day's daily review."""
    accuracy_by_date = {}
    previous = dict(zip(sessions[1:], sessions))
    for path in glob_reports("*量化复盘报告.json"):
        full_date = full_report_date(path)
        if not full_date:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                entry = (json.load(f).get("history_entry") or {})
            if str(entry.get("date_raw", "")) != full_date or not entry.get("prev_date"):
                continue
            if full_date in previous and _full_trade_date(entry["prev_date"]) != previous[full_date]:
                continue
            accuracy = float(entry["all_pct"])
            if 0 <= accuracy <= 100:
                accuracy_by_date[full_date] = accuracy
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            continue
    return accuracy_by_date


def get_daily_timing_signals(dates, sessions, settings):
    """Classify prior-session inputs for IM without depending on spot-index marks."""
    accuracy_by_date = _read_previous_prediction_accuracy(tuple(sessions))
    for signal_date, trade_date in zip(dates, dates[1:]):
        count = _count_qualified_stocks(signal_date)
        accuracy = accuracy_by_date.get(signal_date)
        # The accuracy extremes take precedence over the stock-count rule.
        decision = _market_timing_signal(count, accuracy, settings=settings) if accuracy is not None else {
            "state_id": None, "market_state": "数据不足", "state_reason": "缺少前日准确率",
        }
        state = decision["state_id"]
        yield dict(
            signal_date=signal_date, trade_date=trade_date, planned_exit=trade_date,
            state_id=state, market_state=decision["market_state"], state_reason=decision["state_reason"],
            direction=settings["states"][str(state)]["direction"] if state else None,
            gt1_count=count, prediction_accuracy=accuracy,
        )


@ttl_cache(120, strategy_dependent=True)
def get_weekly_strategy_history(min_gt1_count: int = 60) -> list[dict[str, Any]]:
    files = sorted(glob_reports("*的选股策略礼拜攻势.json"))
    reports: list[tuple[str, dict[str, Any]]] = []
    for f in files:
        full_date = full_report_date(f)
        if not full_date:
            continue
        try:
            with open(f, 'r', encoding='utf-8') as jf:
                reports.append((full_date, _normalize_weekly_report_counts(json.load(jf))))
        except Exception:
            continue
    date_sequence = []
    try:
        if market_db:
            date_sequence = market_db.get_market_dates()
    except Exception:
        date_sequence = []
    return _build_weekly_strategy_history(
        reports,
        min_gt1_count=min_gt1_count,
        index_rows=_read_index_cache_rows("sh000852"),
        date_sequence=date_sequence,
        accuracy_by_date=_read_previous_prediction_accuracy(),
    )


@_timing_input_cached
def _count_qualified_stocks(trade_date: str) -> Optional[int]:
    """Count stocks with accuracy >60% and indicator >1 on one market snapshot."""
    if not market_db:
        return None
    stored_date = trade_date[4:] if len(trade_date) == 8 and trade_date.startswith("2026") else trade_date
    fast_count = getattr(market_db, 'count_qualified_stocks', None)
    if callable(fast_count):
        try:
            return fast_count(stored_date)
        except (ValueError, TypeError):
            pass
    frame = market_db.read_market_sheet(stored_date)
    if frame is None or frame.empty:
        return None
    try:
        accuracy = pd.to_numeric(frame["准确率"], errors="coerce")
        indicator = pd.to_numeric(frame["今日指标"], errors="coerce")
        return int(((accuracy > 0.60) & (indicator > 1.0)).sum())
    except (KeyError, TypeError, ValueError):
        return None


def _daily_index_position(count: Optional[int], accuracy: Optional[float]) -> tuple[int, str]:
    """Return the shared six-state direction and its 80%/50% allocation label."""
    signal = _market_timing_signal(count, accuracy)
    direction = signal["direction"]
    allocation_pct = signal["allocation"] * 100
    position = f"做多{allocation_pct:g}%" if direction > 0 else (f"做空{allocation_pct:g}%" if direction < 0 else ("空仓" if signal["state_id"] else f"空仓（{signal['state_reason']}）"))
    return direction, position


def _full_trade_date(value: str) -> str:
    value = str(value)
    return '2026' + value if len(value) == 4 else value


def _full_date_label(value: str) -> str:
    value = _full_trade_date(value)
    return f'{value[:4]}/{value[4:6]}/{value[6:]}'


def _shanghai_today() -> str:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')


@ttl_cache(3600)
def _get_exchange_sessions(today: str) -> list[str]:
    try:
        from . import trading_calendar
    except ImportError:
        import trading_calendar
    try:
        return trading_calendar.load_sessions(today)
    except Exception:
        # Cached index dates only confirm sessions actually present in the cache.
        # A failed calendar fetch never guesses that a weekday is a session.
        return sorted({str(row['date']) for row in _read_index_cache_rows('sh000852') if row.get('date')})


def _current_signal_inputs(today: str) -> Optional[dict[str, Any]]:
    dates = _get_exchange_sessions(today)
    if today not in dates:
        return None
    pos = dates.index(today)
    if pos == 0:
        return None
    signal_date = dates[pos - 1]
    count = _count_qualified_stocks(signal_date)
    accuracy = {_full_trade_date(d): v for d, v in _read_previous_prediction_accuracy().items()}.get(signal_date)
    decision = _market_timing_signal(count, accuracy)
    _, position = _daily_index_position(count, accuracy)
    return {
        'date_raw': today, 'date': _full_date_label(today),
        'signal_date_raw': signal_date, 'signal_date': _full_date_label(signal_date),
        'gt1_count': count, 'prediction_accuracy': accuracy,
        **{key: value for key, value in decision.items() if key != 'direction'},
        'position': position if decision['state_id'] else '-',
    }


def get_daily_index_prediction(today: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Today's prior-session decision exists before today's returns are published."""
    if not market_db:
        return None
    signal = _current_signal_inputs(today or _shanghai_today())
    if signal is None or signal['gt1_count'] is None or signal['prediction_accuracy'] is None:
        return None
    return signal


def _next_daily_index_prediction(today: str) -> Optional[dict[str, Any]]:
    """Use the latest completed signal session for the next exchange session."""
    if not market_db:
        return None
    next_date = next((date for date in _get_exchange_sessions(today) if date > today), None)
    if next_date is None:
        return None
    signal = _current_signal_inputs(next_date)
    if (signal is None or signal['signal_date_raw'] > today
            or signal['gt1_count'] is None or signal['prediction_accuracy'] is None
            or not signal['state_id']):
        return None
    return {**signal, 'is_forecast': True}


def get_latest_daily_index_prediction(today: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Show the next session once its inputs arrive; otherwise show today's signal."""
    today = today or _shanghai_today()
    return _next_daily_index_prediction(today) or get_daily_index_prediction(today)


def get_daily_index_strategy_details(today: Optional[str] = None, history=None) -> list[dict[str, Any]]:
    today = today or _shanghai_today()
    rows = [dict(row, is_pending=False, status='已结算') for row in
            (get_daily_index_strategy_history() if history is None else history)]
    known = {row['date_raw'] for row in rows}
    latest = max(known) if known else today
    candidates = [date for date in _get_exchange_sessions(today) if latest <= date <= today and date not in known]
    forecast = _next_daily_index_prediction(today)
    if forecast and forecast['date_raw'] not in known:
        candidates.append(forecast['date_raw'])
    for date in candidates:
        is_forecast = forecast is not None and date == forecast['date_raw']
        signal = forecast if is_forecast else _current_signal_inputs(date)
        if signal is None:
            continue
        if is_forecast:
            status = '待开盘'
        elif signal['state_id']:
            status = '待今日行情' if date == today else '数据待补齐'
        else:
            status = '待信号数据'
        pending = {**signal, 'is_pending': True, 'status': status,
                   'leverage': strategy_config.get_settings()['daily_leverage']}
        for key in ('index_open', 'index_close', 'index_return', 'strategy_return', 'nav', 'drawdown', 'effective_exposure'):
            pending[key] = None
        rows.append(pending)
    return sorted(rows, key=lambda row: row['date_raw'])


def get_weekly_strategy_details(today: Optional[str] = None, history=None) -> list[dict[str, Any]]:
    """Keep unsettled signals in details without adding fabricated chart points."""
    today = today or _shanghai_today()
    dates = _get_exchange_sessions(today)
    date_pos = {date: i for i, date in enumerate(dates)}
    finished = get_weekly_strategy_history() if history is None else history
    rows = []
    seen = set()
    for source in finished:
        signal_date = _full_trade_date(source['date_raw'])
        pos = date_pos.get(signal_date)
        trade_date = dates[pos + 1] if pos is not None and pos + 1 < len(dates) else None
        rows.append({**source, 'date': _full_date_label(signal_date), 'signal_date_raw': signal_date,
                     'trade_date_raw': trade_date, 'trade_date': _full_date_label(trade_date) if trade_date else None,
                     'exit_date': _full_date_label(source['exit_date_raw']) if source.get('exit_date_raw') else None,
                     'is_pending': False, 'status': '已结算'})
        seen.add(signal_date)
    try:
        market_dates = market_db.get_market_dates() if market_db else []
    except Exception:
        market_dates = []
    candidates = {_full_trade_date(date): str(date) for date in market_dates}
    if today in date_pos and date_pos[today] > 0:
        previous = dates[date_pos[today] - 1]
        candidates.setdefault(previous, previous)
    accuracy_by_date = {_full_trade_date(d): value for d, value in _read_previous_prediction_accuracy().items()}
    for signal_date, report_date in sorted(candidates.items()):
        pos = date_pos.get(signal_date)
        if signal_date in seen or pos is None or pos + 1 >= len(dates) or dates[pos + 1] > today:
            continue
        trade_date = dates[pos + 1]
        count = _count_qualified_stocks(signal_date)
        accuracy = accuracy_by_date.get(signal_date)
        decision = _market_timing_signal(count, accuracy)
        _, position = _daily_index_position(count, accuracy)
        exit_date = dates[pos + 5] if pos + 5 < len(dates) else None
        row = {'date_raw': signal_date, 'date': _full_date_label(signal_date), 'report_date_raw': report_date,
               'signal_date_raw': signal_date, 'trade_date_raw': trade_date, 'trade_date': _full_date_label(trade_date),
               'exit_date_raw': exit_date, 'exit_date': _full_date_label(exit_date) if exit_date else None,
               'gt1_count': count, 'prediction_accuracy': accuracy,
               **{key: value for key, value in decision.items() if key != 'direction'},
               'futures_position': position if decision['state_id'] else '-',
               'futures_exposure': decision['direction'] * decision['allocation'],
               'stock_position': ('做多100%' if decision['direction'] > 0 else '空仓') if decision['state_id'] else '-',
               'is_pending': True, 'status': '待今日行情' if trade_date == today else ('数据待补齐' if exit_date and exit_date <= today else '待五日结算')}
        for series in ('top', 'filtered_top', 'futures_timing', 'stock_timing', 'cold', 'standard', 'csi1000'):
            for metric in ('return', 'nav', 'drawdown'):
                row[f'{series}_{metric}'] = None
        rows.append(row)
    return sorted(rows, key=lambda row: row['signal_date_raw'])


DAILY_NAV_FEE_RATE = 0.002


@ttl_cache(120, strategy_dependent=True)
def get_daily_index_strategy_history(daily_nav_fee: float = DAILY_NAV_FEE_RATE) -> list[dict[str, Any]]:
    """Daily CSI1000 spot-proxy strategy: prior-day signal, same-day open-close, 0.2% daily NAV deduction."""
    if not market_db:
        return []
    try:
        market_dates = market_db.get_market_dates()
    except Exception:
        return []
    # The currently deployed market DB stores legacy 2026 keys as MMDD;
    # normalize only this strategy's date window for alignment to index CSVs.
    market_dates = ["2026" + str(d) if len(str(d)) == 4 else str(d) for d in market_dates]
    if len(market_dates) < 2:
        return []

    index_rows = _read_index_cache_rows("sh000852")
    index_by_date = {}
    for row in index_rows:
        try:
            open_price = float(row["open"])
            close_price = float(row["close"])
            if math.isfinite(open_price) and math.isfinite(close_price) and open_price > 0 and close_price > 0:
                index_by_date[str(row["date"])] = {"open": open_price, "close": close_price}
        except (KeyError, TypeError, ValueError):
            continue
    first_snapshot = min(market_dates)
    last_snapshot = max(market_dates)
    # Use the index's exchange calendar so a missed stock snapshot does not
    # silently make us reuse older-than-prior-day signals.
    dates = sorted({
        str(row.get("date")) for row in index_rows
        if first_snapshot <= str(row.get("date", "")) <= last_snapshot
    })
    if len(dates) < 2:
        return []
    accuracy_by_date = {
        ("2026" + str(date) if len(str(date)) == 4 else str(date)): value
        for date, value in _read_previous_prediction_accuracy().items()
    }

    nav = 1.0
    peak = 1.0
    nav_valid = True
    leverage = strategy_config.get_settings()["daily_leverage"]
    rows = []
    for idx in range(1, len(dates)):
        signal_date = dates[idx - 1]
        trade_date = dates[idx]
        count = _count_qualified_stocks(signal_date)
        accuracy = accuracy_by_date.get(signal_date)
        decision = _market_timing_signal(count, accuracy)
        direction, signal = _daily_index_position(count, accuracy)

        market = index_by_date.get(trade_date)
        underlying_return = None
        strategy_return = None
        if market and market["open"]:
            underlying_return = market["close"] / market["open"] - 1.0
            effective_exposure = direction * decision["allocation"] * leverage
            strategy_return = effective_exposure * underlying_return - (daily_nav_fee if effective_exposure else 0.0)
            if nav_valid:
                nav *= 1.0 + strategy_return
                peak = max(peak, nav)
        elif nav_valid:
            # Once a day's mark is missing, later cumulative NAV/DD cannot be
            # reconstructed reliably; keep the series visibly unknown.
            nav_valid = False

        rows.append({
            "date_raw": trade_date,
            "date": f"{trade_date[:4]}/{trade_date[4:6]}/{trade_date[6:]}" if len(trade_date) == 8 else _mmdd_label(trade_date),
            "signal_date_raw": signal_date,
            "signal_date": f"{signal_date[:4]}/{signal_date[4:6]}/{signal_date[6:]}" if len(signal_date) == 8 else _mmdd_label(signal_date),
            "gt1_count": count,
            "prediction_accuracy": accuracy,
            **{key: value for key, value in _market_timing_signal(count, accuracy).items() if key != "direction"},
            "position": signal,
            "index_open": market["open"] if market else None,
            "index_close": market["close"] if market else None,
            "index_return": _pct_value(underlying_return),
            "strategy_return": _pct_value(strategy_return),
            "nav": round(nav, 6) if nav_valid else None,
            "drawdown": round((nav / peak - 1.0) * 100.0, 4) if nav_valid and peak else (0.0 if nav_valid else None),
            "leverage": leverage,
            "effective_exposure": round(direction * decision["allocation"] * leverage, 4),
        })
    return rows


def _normalize_history(raw_list: list) -> list:
    """Convert raw tracking format (acc_08_raw strings) → parsed history format."""
    result = []
    for r in raw_list:
        # Already in parsed format — pass through
        if 'acc_08' in r and 'all_pct' in r:
            result.append(r)
            continue

        all_raw = r.get('all_raw', '')
        all_pct = _parse_pct(all_raw)
        all_s, all_t = _parse_ratio(all_raw)

        result.append({
            'date': r.get('date', ''),
            'date_raw': r.get('date_raw', ''),
            'acc_08': _parse_pct(r.get('acc_08_raw', '')),
            'acc_12': _parse_pct(r.get('acc_12_raw', '')),
            'all_pct': all_pct,
            'all_success': all_s,
            'all_total': all_t,
            'cold_alpha': _parse_pct(r.get('cold_alpha_raw', '')),
            'next_10': int(r.get('next_10', 0)),
        })
    return result


@ttl_cache(120)
def get_history_data() -> list[dict[str, Any]]:
    # Try history.json first
    history_path = os.path.join(PROJECT_ROOT, 'history.json')
    if os.path.exists(history_path):
        try:
            with open(history_path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            return _normalize_history(raw)
        except Exception:
            pass

    # Fall back to xlsx aggregation
    files = glob_reports("*量化复盘报告*.xlsx")
    records = []
    for f in files:
        df = _read_safe(f, sheet_name="0.每日追踪总表", header=[0, 1])
        row = _first_row(df)
        if row is None:
            continue

        def v(pos):
            try:
                return row.iloc[pos]
            except Exception:
                return None

        date_raw = v(_COL["date"])
        try:
            date_str = str(int(float(str(date_raw))))
            dt = datetime.strptime(date_str, "%Y%m%d")
            date_label = dt.strftime("%m/%d")
        except Exception:
            date_label = str(date_raw)

        acc_08 = _parse_pct(v(_COL["acc_08"]))
        acc_12 = _parse_pct(v(_COL["acc_12"]))
        all_str = v(_COL["all"])
        all_pct = _parse_pct(all_str)
        all_s, all_t = _parse_ratio(all_str)
        cold_alpha = _parse_pct(v(_COL["cold_alpha"]))
        next_10 = v(_COL["next_10"])

        records.append({
            "date": date_label,
            "date_raw": date_str,
            "acc_08": acc_08,
            "acc_12": acc_12,
            "all_pct": all_pct,
            "all_success": all_s,
            "all_total": all_t,
            "cold_alpha": cold_alpha,
            "next_10": int(next_10) if pd.notna(next_10) else 0,
        })
    records.sort(key=lambda r: r["date_raw"])
    seen = set()
    deduped = []
    for r in records:
        if r["date_raw"] not in seen:
            seen.add(r["date_raw"])
            deduped.append(r)
    return deduped


# ── 筛选器（全市场股票） ──

def get_screener_data(date: Optional[str] = None) -> list[dict[str, Any]]:
    """返回 Whole Market 中指定日期的全量股票数据。"""
    return _query_market(date, acc_min=0, ind_min=-999, industry="")


@ttl_cache(300)
def get_screener_count(date: Optional[str] = None) -> int:
    """返回全市场股票总数（只读单列统计行数）。"""
    if not date:
        dates = get_available_dates()
        date = dates[-1] if dates else None
    if not date:
        return 0
    db_count = _db_market_count(date)
    if db_count is not None:
        return db_count

    try:
        df = market_store.read_snapshot(date)
        return len(df)
    except Exception:
        return 0


def query_screener(date: str, acc_min: float = 0, ind_min: float = -999,
                   industry: str = "", page: int = 1, per_page: int = 100) -> dict:
    """分页查询全市场股票。返回 {rows, total, page, per_page, pages}。"""
    rows = _query_market(date, acc_min=acc_min, ind_min=ind_min, industry=industry)
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    start = (page - 1) * per_page
    end = start + per_page
    return {
        "rows": rows[start:end],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
    }


@ttl_cache(120)
def _read_market_sheet(date: str):
    """读取单日市场快照，返回 cleaned DataFrame（2min 缓存）。"""
    if not date:
        dates = get_available_dates()
        date = dates[-1] if dates else None
    if not date:
        return None
    db_df = _db_read_market_sheet(date)
    if db_df is not None:
        return db_df

    try:
        df = market_store.read_snapshot(date)
    except Exception:
        return None
    df['准确率'] = pd.to_numeric(df['准确率'], errors='coerce')
    df['今日指标'] = pd.to_numeric(df['今日指标'], errors='coerce')
    return df


def _query_market(date: str, acc_min: float = 0, ind_min: float = -999,
                  industry: str = "") -> list[dict[str, Any]]:
    """按条件筛选全市场股票，返回 dict 列表。"""
    df = _read_market_sheet(date)
    if df is None:
        return []

    mask = (df['准确率'] >= acc_min) & (df['今日指标'] >= ind_min)
    if industry:
        mask &= (df['行业'].astype(str).str.strip() == industry)
    df = df[mask]

    def _extract_return(h):
        if pd.isna(h):
            return ""
        matches = re.findall(r'\(([+-]?\d+\.?\d*)%\)', str(h))
        if not matches:
            return ""
        return f"{float(matches[-1]):+.2f}%"

    df = df.copy()
    df['今日收益率'] = df['指标历史'].apply(_extract_return)

    display_cols = ['代码', '全称', '行业', '准确率', '今日指标', '今日收益率']
    rows: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        d = {}
        for c in display_cols:
            v = row.get(c)
            if pd.isna(v):
                d[c] = ""
            elif isinstance(v, (np.floating, float)):
                d[c] = round(float(v), 2)
            elif isinstance(v, (np.integer,)):
                d[c] = int(v)
            else:
                d[c] = str(v)
        rows.append(d)

    return rows


@ttl_cache(300)
def get_all_industries() -> list[str]:
    """从最新单日市场快照获取行业列表。"""
    dates = get_available_dates()
    if not dates:
        return []
    db_inds = _db_industries(dates[-1])
    if db_inds:
        return db_inds

    try:
        df = market_store.read_snapshot(dates[-1])
    except Exception:
        return []
    inds = [str(v).strip() for v in df['行业'].dropna().unique() if str(v).strip()]
    return sorted(inds)
