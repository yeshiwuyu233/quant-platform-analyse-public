"""Read the append-only production signal journal and check its two independent hashes."""
import csv
from datetime import datetime, time
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")


def journal(directory):
    path = Path(directory) / "signal_times.csv"
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        entries = {}
        for row in csv.DictReader(stream):
            date = row["date"]
            if date in entries:
                raise ValueError(f"{date} 信号留痕重复")
            entries[date] = row
        return entries


def verified_artifact(directory, row, date, next_session, market_digest):
    if not row or row.get("pre_open_verified") != "1" or row.get("market_csv_sha256") != market_digest:
        return None
    path = Path(directory) / "signals" / f"{date}.json"
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != row["sha256"]:
            return None
        doc = json.loads(raw)
        stamp = datetime.fromisoformat(row["available_at"])
        close = datetime.combine(datetime.strptime(date, "%Y%m%d"), time(15), ZONE)
        cutoff = datetime.combine(datetime.strptime(next_session, "%Y%m%d"), time(9, 15), ZONE)
        if (stamp.tzinfo and close <= stamp < cutoff and doc["signal_date"] == date
                and doc["next_trade_date"] == next_session and doc["pre_open_verified"] is True
                and doc["recorded_at"] == row["available_at"] and doc["market_csv_sha256"] == market_digest):
            return doc
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return None


def use_daily_artifacts(rows, market_root, settings):
    """Replay the archived decision when it proves the same session, data and rules."""
    directory = market_root.parent / "signal_audit"
    entries = journal(directory)
    missing = []
    for r in rows:
        date = r["signal_date"]
        entry = entries.get(date)
        doc = None
        if entry:
            path = market_root / date[:4] / (date + ".csv")
            if path.is_file():
                doc = verified_artifact(directory, entry, date, r["trade_date"], sha256(path.read_bytes()).hexdigest())
        if not doc or doc.get("strategy_settings") != settings:
            missing.append(date)
            continue
        signal = doc["whole_market"]
        decision = signal["decision"]
        # A fixed-lot IM order requires a scored prior prediction.
        state = decision["state_id"] if signal["accuracy"] is not None else None
        r.update(gt1_count=signal["qualified_count"], prediction_accuracy=signal["accuracy"],
                 state_id=state, direction=settings["states"][str(state)]["direction"] if state else None,
                 market_state=decision["market_state"] if state else "数据不足",
                 state_reason=decision["state_reason"] if state else "缺少可判定的盘前信号",
                 signal_artifact_sha256=entry["sha256"])
    return missing
