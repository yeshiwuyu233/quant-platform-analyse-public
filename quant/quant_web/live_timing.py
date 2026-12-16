"""Real-time intraday PnL comparison for the two published CSI 1000 strategies."""
from __future__ import annotations

from datetime import datetime
import json
import math
import time
import urllib.request
from zoneinfo import ZoneInfo

try:
    from . import data_service as ds, strategy_comparison as sc
except ImportError:
    import data_service as ds
    import strategy_comparison as sc

SHANGHAI = ZoneInfo("Asia/Shanghai")
QUOTE_TTL_SECONDS = 5.0
_QUOTE_CACHE = {"ts": 0.0, "today": None, "quote": None}


def _now_shanghai() -> datetime:
    return datetime.now(SHANGHAI)


def is_trading_day(date_str: str | None = None) -> bool:
    """Return True if ``date_str`` (YYYYMMDD, default Shanghai today) is an A-share session."""
    today = date_str or ds._shanghai_today()
    try:
        sessions = ds._get_exchange_sessions(today)
    except Exception:
        return False
    return today in set(sessions)


def market_phase(now: datetime | None = None) -> tuple[str, str, int]:
    """Return (phase_code, chinese_label, poll_seconds) for an A-share trading day."""
    ts = (now or _now_shanghai()).astimezone(SHANGHAI)
    hhmm = ts.hour * 100 + ts.minute
    if hhmm < 930:
        return "pre_open", "盘前待开盘", 30
    if hhmm < 1130:
        return "trading", "早盘交易中", 10
    if hhmm < 1300:
        return "midday", "午间休市", 30
    if hhmm < 1500:
        return "trading", "午盘交易中", 10
    return "closed", "今日已收盘", 0


def parse_sina_quote(raw: str) -> dict | None:
    if '"' not in raw:
        return None
    body = raw.split('"', 2)[1].strip()
    if not body:
        return None
    parts = body.split(",")
    if len(parts) < 32:
        return None
    try:
        opening = float(parts[1])
        prev_close = float(parts[2])
        price = float(parts[3])
        high = float(parts[4])
        low = float(parts[5])
    except (TypeError, ValueError):
        return None
    date_raw = parts[30].replace("-", "").strip()
    time_raw = parts[31].strip()
    if not (len(date_raw) == 8 and all(math.isfinite(v) for v in (opening, prev_close, price, high, low))):
        return None
    return {
        "source": "sina",
        "quote_date": date_raw,
        "quote_time": time_raw,
        "open": opening,
        "prev_close": prev_close,
        "price": price,
        "high": high,
        "low": low,
    }


def parse_tencent_quote(raw: str) -> dict | None:
    if '"' not in raw:
        return None
    body = raw.split('"', 2)[1].strip()
    if not body:
        return None
    parts = body.split("~")
    if len(parts) < 35:
        return None
    try:
        price = float(parts[3])
        prev_close = float(parts[4])
        opening = float(parts[5])
        high = float(parts[33])
        low = float(parts[34])
    except (TypeError, ValueError):
        return None
    stamp = parts[30].strip()
    if len(stamp) < 14:
        return None
    date_raw = stamp[:8]
    time_raw = f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}"
    if not all(math.isfinite(v) for v in (opening, prev_close, price, high, low)):
        return None
    return {
        "source": "tencent",
        "quote_date": date_raw,
        "quote_time": time_raw,
        "open": opening,
        "prev_close": prev_close,
        "price": price,
        "high": high,
        "low": low,
    }


def parse_eastmoney_quote(raw: str) -> dict | None:
    try:
        data = (json.loads(raw) or {}).get("data") or {}
        price = float(data["f43"]) / 100.0
        high = float(data["f44"]) / 100.0
        low = float(data["f45"]) / 100.0
        opening = float(data["f46"]) / 100.0
        prev_close = float(data["f60"]) / 100.0
        epoch = int(data["f86"])
    except (KeyError, TypeError, ValueError):
        return None
    dt = datetime.fromtimestamp(epoch, SHANGHAI)
    return {
        "source": "eastmoney",
        "quote_date": dt.strftime("%Y%m%d"),
        "quote_time": dt.strftime("%H:%M:%S"),
        "open": opening,
        "prev_close": prev_close,
        "price": price,
        "high": high,
        "low": low,
    }


def _http_text(url: str, *, headers: dict | None = None, encoding: str = "utf-8", timeout: float = 3.5) -> str:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(262_144).decode(encoding, errors="replace")


def fetch_csi1000_quote(today: str, *, force: bool = False) -> dict | None:
    """Fetch live CSI 1000 (sh000852) quote with 5s memory cache and 3-source fallback."""
    now_mono = time.monotonic()
    if (
        not force
        and _QUOTE_CACHE["today"] == today
        and _QUOTE_CACHE["quote"] is not None
        and (now_mono - _QUOTE_CACHE["ts"]) < QUOTE_TTL_SECONDS
    ):
        return _QUOTE_CACHE["quote"]

    providers = (
        (
            "https://hq.sinajs.cn/list=sh000852",
            {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
            "gbk",
            parse_sina_quote,
        ),
        (
            "https://qt.gtimg.cn/q=sh000852",
            {"User-Agent": "Mozilla/5.0"},
            "gbk",
            parse_tencent_quote,
        ),
        (
            "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000852&fields=f43,f44,f45,f46,f60,f86",
            {"User-Agent": "Mozilla/5.0"},
            "utf-8",
            parse_eastmoney_quote,
        ),
    )

    quote = None
    for url, headers, encoding, parser in providers:
        try:
            raw = _http_text(url, headers=headers, encoding=encoding)
            parsed = parser(raw)
        except Exception:
            continue
        if parsed and parsed["quote_date"] == today and parsed["open"] > 0 and parsed["price"] > 0:
            quote = parsed
            break

    if quote is not None:
        _QUOTE_CACHE.update(ts=now_mono, today=today, quote=quote)
    return quote


def compute_live_snapshot(
    *,
    today: str,
    now: datetime,
    rows: list[dict],
    quote: dict | None,
    trading_day: bool,
) -> dict:
    """Pure computation of live dual-strategy PnL comparison payload."""
    if not trading_day:
        return {"is_trading_day": False, "trade_date": today}

    phase_code, phase_label, poll_seconds = market_phase(now)
    today_row = next((row for row in reversed(rows) if row.get("trade_date") == today), None)

    prev_navs = {key: 1.0 for key in sc.STRATEGIES}
    for row in reversed(rows):
        if row.get("trade_date") == today:
            continue
        if all(row.get("results", {}).get(key, {}).get("nav") is not None for key in sc.STRATEGIES):
            prev_navs = {key: float(row["results"][key]["nav"]) for key in sc.STRATEGIES}
            break

    # After 17:20 official settlement, prefer settled open/close if live quote unavailable.
    if quote is None and today_row and today_row.get("settled") and today_row.get("index_open") and today_row.get("index_close"):
        quote = {
            "source": "settled",
            "quote_date": today,
            "quote_time": "15:00:00",
            "open": float(today_row["index_open"]),
            "prev_close": None,
            "price": float(today_row["index_close"]),
            "high": None,
            "low": None,
        }

    quote_ready = bool(quote and quote["open"] > 0 and quote["price"] > 0)
    intraday_return = (quote["price"] / quote["open"] - 1.0) if quote_ready else None
    prev_close_return = (
        (quote["price"] / quote["prev_close"] - 1.0)
        if (quote_ready and quote.get("prev_close") and quote["prev_close"] > 0)
        else None
    )

    strategies = []
    for key, name in sc.STRATEGIES.items():
        decision = (today_row or {}).get("decisions", {}).get(key) or {}
        state_id = decision.get("state_id")
        direction = int(decision.get("direction") or 0)
        exposure = float(decision.get("exposure") or 0.0)
        prev_nav = prev_navs[key]

        gross_return = net_return = est_nav = pnl_per_million = None
        if quote_ready and state_id is not None:
            gross_return = exposure * intraday_return
            fee = sc.FEE if exposure else 0.0
            net_return = gross_return - fee
            est_nav = max(0.0, prev_nav * (1.0 + net_return)) if prev_nav > 0 else 0.0
            pnl_per_million = net_return * 1_000_000.0

        strategies.append({
            "key": key,
            "name": name,
            "state_id": state_id,
            "market_state": decision.get("market_state") or "待信号",
            "position": decision.get("position") or "空仓",
            "direction": direction,
            "exposure": exposure,
            "prev_nav": prev_nav,
            "gross_return": gross_return,
            "net_return": net_return,
            "est_nav": est_nav,
            "pnl_per_million": pnl_per_million,
            "fee_rate": sc.FEE if exposure else 0.0,
        })

    comparison = None
    if len(strategies) == 2 and all(item["net_return"] is not None for item in strategies):
        a, b = strategies
        diff = a["net_return"] - b["net_return"]
        if abs(diff) < 1e-9:
            leader_key, leader_name, spread = None, None, 0.0
        elif diff > 0:
            leader_key, leader_name, spread = a["key"], a["name"], diff
        else:
            leader_key, leader_name, spread = b["key"], b["name"], -diff
        comparison = {
            "leader_key": leader_key,
            "leader_name": leader_name,
            "spread": spread,
            "same_direction": bool(a["direction"] and a["direction"] == b["direction"]),
        }

    return {
        "is_trading_day": True,
        "trade_date": today,
        "signal_date": (today_row or {}).get("signal_date"),
        "verified": bool((today_row or {}).get("verified")),
        "settled": bool((today_row or {}).get("settled")),
        "phase": phase_code,
        "phase_label": "已收盘结算" if (today_row and today_row.get("settled")) else phase_label,
        "poll_seconds": 0 if (today_row and today_row.get("settled")) else poll_seconds,
        "updated_at": now.strftime("%H:%M:%S"),
        "quote": {
            "ready": quote_ready,
            "open": quote["open"] if quote_ready else None,
            "price": quote["price"] if quote_ready else None,
            "prev_close": quote.get("prev_close") if quote_ready else None,
            "high": quote.get("high") if quote_ready else None,
            "low": quote.get("low") if quote_ready else None,
            "intraday_return": intraday_return,
            "prev_close_return": prev_close_return,
            "quote_time": quote.get("quote_time") if quote_ready else None,
            "source": quote.get("source") if quote_ready else None,
        },
        "strategies": strategies,
        "comparison": comparison,
    }


def build_live_payload(*, force_quote: bool = False) -> dict:
    """Return full real-time intraday PnL payload for today's trading session."""
    now = _now_shanghai()
    today = now.strftime("%Y%m%d")
    trading_day = is_trading_day(today)
    if not trading_day:
        return {"is_trading_day": False, "trade_date": today}
    rows = sc.history()
    phase_code, _, _ = market_phase(now)
    quote = None if phase_code == "pre_open" else fetch_csi1000_quote(today, force=force_quote)
    return compute_live_snapshot(
        today=today,
        now=now,
        rows=rows,
        quote=quote,
        trading_day=True,
    )
