"""Immutable pre-open signal artifact & timestamp audit logger.

Writes an append-only ``signal_times.csv`` and immutable per-day signal JSON
artifacts under ``data/signal_audit/`` so future live/forward evaluations have
verifiable point-in-time evidence before the next session's 09:15 open.
"""
from __future__ import annotations

import csv
import fcntl
import os
from tempfile import NamedTemporaryFile
from datetime import datetime, time
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from . import constituent_screen, constituent_timing, data_service
except ImportError:
    import constituent_screen
    import constituent_timing
    import data_service

PROJECT_ROOT = Path(__file__).resolve().parent.parent
AUDIT_ROOT = PROJECT_ROOT / "data" / "signal_audit"
SIGNALS_DIR = AUDIT_ROOT / "signals"
SIGNAL_TIMES_CSV = AUDIT_ROOT / "signal_times.csv"
SHANGHAI = ZoneInfo("Asia/Shanghai")
SIGNAL_TIMES_FIELDS = ("date", "available_at", "sha256", "market_csv_sha256", "pre_open_verified")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _sha256_bytes(path.read_bytes())


def _is_pre_open_verified(recorded_at: datetime, next_trade_date: str | None) -> bool:
    """Return True if ``recorded_at`` is strictly before ``next_trade_date 09:15 +08:00``."""
    if not next_trade_date or len(next_trade_date) != 8:
        return False
    cutoff = datetime(
        int(next_trade_date[:4]),
        int(next_trade_date[4:6]),
        int(next_trade_date[6:8]),
        9, 15, 0,
        tzinfo=SHANGHAI,
    )
    return recorded_at.astimezone(SHANGHAI) < cutoff


def _ensure_journal(path, artifact, raw):
    row = {
        "date": artifact["signal_date"], "available_at": artifact["recorded_at"],
        "sha256": _sha256_bytes(raw), "market_csv_sha256": artifact["market_csv_sha256"],
        "pre_open_verified": "1" if artifact["pre_open_verified"] else "0",
    }
    entries = []
    if path.exists():
        with path.open(encoding="utf-8", newline="") as src:
            entries = list(csv.DictReader(src))
        for entry in entries:
            if entry["date"] == row["date"]:
                if entry != row:
                    raise ValueError("已有留痕与盘前原件不一致")
                return
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as tmp:
        writer = csv.DictWriter(tmp, fieldnames=SIGNAL_TIMES_FIELDS)
        writer.writeheader()
        writer.writerows([*entries, row])
    os.replace(tmp.name, path)


def record_daily_signal(
    signal_date: str,
    *,
    audit_root: Path | str | None = None,
    project_root: Path | str | None = None,
    now: datetime | None = None,
) -> dict:
    """Persist an immutable signal artifact and append a row to ``signal_times.csv``.

    If an artifact for ``signal_date`` already exists, it is NEVER overwritten
    so point-in-time integrity is preserved.
    """
    proj = Path(project_root) if project_root else PROJECT_ROOT
    root = Path(audit_root) if audit_root else (proj / "data" / "signal_audit")
    signals_dir = root / "signals"
    times_csv = root / "signal_times.csv"
    signals_dir.mkdir(parents=True, exist_ok=True)

    with (root / ".write.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _record(signal_date, proj, signals_dir, times_csv, now)


def _record(signal_date, proj, signals_dir, times_csv, now):
    artifact_path = signals_dir / f"{signal_date}.json"
    if artifact_path.is_file():
        existing_bytes = artifact_path.read_bytes()
        artifact = json.loads(existing_bytes)
        _ensure_journal(times_csv, artifact, existing_bytes)
        return {
            "pre_open_verified": artifact["pre_open_verified"],
            "status": "already_recorded",
            "signal_date": signal_date,
            "artifact_path": str(artifact_path),
            "sha256": _sha256_bytes(existing_bytes),
        }

    market_csv = proj / "data" / "market" / signal_date[:4] / f"{signal_date}.csv"
    market_csv_sha = _sha256_file(market_csv)

    if not market_csv_sha:
        raise ValueError(f"{signal_date} 缺少原始股票快照")

    config = data_service.strategy_config.get_settings()
    config_sha = _sha256_bytes(json.dumps(config, sort_keys=True, ensure_ascii=False).encode("utf-8"))

    sessions = tuple(data_service._get_exchange_sessions(signal_date))
    next_sessions = dict(zip(sessions, sessions[1:]))
    next_trade_date = next_sessions.get(signal_date)

    market_count = data_service._count_qualified_stocks(signal_date)
    accuracy_map = data_service._read_previous_prediction_accuracy(sessions)
    whole_accuracy = accuracy_map.get(signal_date)
    whole_decision = data_service._market_timing_signal(market_count, whole_accuracy, settings=config)

    rows, _ = constituent_screen.screen_history(pool=None, detail_date=signal_date, today=signal_date)
    by_date = {r["date"]: r for r in rows}
    current_snap = by_date.get(signal_date) or {}
    prev_date = next((s for s, nxt in next_sessions.items() if nxt == signal_date), None)
    prior_snap = by_date.get(prev_date) if prev_date else None
    prior_pools = (prior_snap or {}).get("pools") if (prior_snap or {}).get("next_date") == signal_date else None

    pool_signals = {}
    for code, (name, size) in constituent_screen.INDEX_POOLS.items():
        selected = (current_snap.get("pools") or {}).get(code)
        scored = (prior_pools or {}).get(code)
        decision = constituent_timing.pool_timing_signal(code, selected, scored, market_count, config)
        pool_signals[code] = {
            "name": name,
            "index_size": size,
            "futures_prefix": constituent_timing.FUTURES_PREFIX.get(code),
            "selected": selected,
            "scored": scored,
            "decision": decision,
        }

    recorded_at = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    close = datetime.strptime(signal_date, "%Y%m%d").replace(hour=15, tzinfo=SHANGHAI)
    if recorded_at < close or not next_trade_date or market_count is None:
        raise ValueError("收盘后行情、交易日历或选股数量尚未就绪")
    if _sha256_file(market_csv) != market_csv_sha:
        raise ValueError("留痕过程中股票快照已发生变化，请重试")
    pre_open_verified = _is_pre_open_verified(recorded_at, next_trade_date)
    payload = {
        "schema_version": 1,
        "signal_date": signal_date,
        "next_trade_date": next_trade_date,
        "recorded_at": recorded_at.isoformat(timespec="seconds"),
        "pre_open_verified": pre_open_verified,
        "market_csv": str(market_csv.relative_to(proj)) if market_csv.is_file() else None,
        "market_csv_sha256": market_csv_sha,
        "strategy_settings_sha256": config_sha,
        "strategy_settings": config,
        "whole_market": {
            "qualified_count": market_count,
            "accuracy": whole_accuracy,
            "decision": whole_decision,
        },
        "constituent_pools": pool_signals,
    }
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    artifact_sha = _sha256_bytes(encoded)
    with NamedTemporaryFile(dir=signals_dir, delete=False) as tmp:
        tmp.write(encoded)
    try:
        os.link(tmp.name, artifact_path)
    finally:
        os.unlink(tmp.name)
    _ensure_journal(times_csv, payload, encoded)

    return {
        "status": "recorded",
        "signal_date": signal_date,
        "artifact_path": str(artifact_path),
        "sha256": artifact_sha,
        "pre_open_verified": pre_open_verified,
    }
