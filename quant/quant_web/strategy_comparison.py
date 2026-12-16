"""The two published daily strategies and their common point-in-time comparison."""
import hashlib
import json
from datetime import datetime
from pathlib import Path

try:
    from . import constituent_screen, constituent_timing, data_service as ds, signal_proof
except ImportError:
    import constituent_screen
    import constituent_timing
    import data_service as ds
    import signal_proof

ROOT = Path(__file__).resolve().parent.parent / "data/strategy_comparison"
VERSION = "v1"
STRATEGIES = {"renaissance": "文艺复兴科技", "enlightenment": "启蒙科技"}
LEVERAGE = 6
FEE = 0.002
POOL = "000852"
ACTIONS = {
    "系统性暴跌模式": (-1, 1.0),
    "系统性暴涨模式": (1, 1.0),
    "超涨回调模式": (-1, 0.8),
    "超跌反弹模式": (1, 0.8),
    "下行模式": (-1, 0.5),
    "振荡模式": (1, 0.5),
    "上行模式": (1, 0.5),
}


def publication():
    path = ROOT / VERSION / "start.json"
    if path.is_file():
        return json.loads(path.read_bytes())
    return {}


def position(direction, allocation):
    if not direction:
        return "空仓"
    return f"{'做多' if direction > 0 else '做空'}{allocation:.0%}"


def apply_action(decision):
    direction, allocation = ACTIONS.get(decision["market_state"], (0, 0.0))
    return dict(decision, direction=direction, allocation=allocation,
                position=position(direction, allocation), exposure=round(direction * allocation * LEVERAGE, 4))


def rules():
    whole = ds.strategy_config.rule_rows(ds.strategy_config.initial_settings())
    csi = constituent_timing.CSI1000_RULE_ROWS
    return {
        key: [dict(id=r["id"], name=r["name"], condition=r["condition"],
                   position=position(*ACTIONS[r["name"]])) for r in rows]
        for key, rows in zip(STRATEGIES, (whole, csi))
    }


def _whole_review_counts(sessions):
    previous = dict(zip(sessions[1:], sessions))
    counts = {}
    for path in ds.glob_reports("*量化复盘报告.json"):
        date = ds.full_report_date(path)
        if date not in previous:
            continue
        try:
            entry = json.loads(Path(path).read_bytes())["history_entry"]
            if entry["date_raw"] == date and ds._full_trade_date(entry["prev_date"]) == previous[date]:
                counts[date] = (int(entry["all_success"]), int(entry["all_total"]))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return counts


def _signal(signal, trade, previous, snapshots, reviews, reviewed_counts):
    pools = snapshots[signal].get("pools") or {}
    prior = snapshots.get(previous) or {}
    prior_pools = (prior.get("pools") or {}) if prior.get("next_date") == signal else {}
    selected = pools.get(POOL)
    scored = prior_pools.get(POOL)
    count = ds._count_qualified_stocks(signal)
    accuracy = reviews.get(signal)
    config = ds.strategy_config.initial_settings()
    whole = ds._market_timing_signal(count, accuracy, settings=config)
    csi = constituent_timing.pool_timing_signal(POOL, selected, scored, count, config)
    return {
        "signal_date": signal, "trade_date": trade, "market_count": count,
        "market_accuracy": accuracy, "market_review": reviewed_counts.get(signal),
        "selected": selected, "scored": scored,
        "decisions": dict(zip(STRATEGIES, (apply_action(whole), apply_action(csi)))),
    }


def build_signal(signal_date):
    """Build the pair for one close for immutable publication."""
    sessions = tuple(ds._get_exchange_sessions(signal_date))
    i = sessions.index(signal_date)
    if i == 0 or i + 1 == len(sessions):
        raise ValueError("交易日历缺少相邻交易日")
    rows, _ = constituent_screen.screen_history(POOL, today=signal_date)
    snapshots = {r["date"]: r for r in rows}
    if signal_date not in snapshots:
        raise ValueError("缺少信号日市场快照")
    return _signal(signal_date, sessions[i+1], sessions[i-1], snapshots,
                   ds._read_previous_prediction_accuracy(sessions), _whole_review_counts(sessions))


def _read_verified(directory, journal, signal, trade):
    entry = journal.get(signal) or {}
    if not entry:
        return None
    market = ROOT.parent / "market" / signal[:4] / f"{signal}.csv"
    try:
        digest = _source_sha(market)
    except OSError:
        return None
    doc = signal_proof.verified_artifact(directory, entry, signal, trade, digest)
    if (doc and doc.get("version") == VERSION
            and doc.get("pair", {}).get("signal_date") == signal
            and doc["pair"].get("trade_date") == trade
            and doc.get("rule_table") == publication().get("rules") == rules()):
        return doc


def _unavailable(row):
    return dict(row, decisions={key: apply_action({
        "state_id": None, "market_state": "待盘前留痕", "state_reason": "缺少此版本的有效盘前原件",
    }) for key in STRATEGIES})


def direction_agreement(rows):
    """Count directional hits by cohort on non-flat, eligible same-side sessions."""
    phases = {
        phase: {key: {"hits": 0, "days": 0} for key in ("all", "long", "short")}
        for phase in ("historical", "forward")
    }
    for row in rows:
        move = row["index_return"]
        if not move or (row["phase"] == "forward" and not row["verified"]):
            continue
        first, second = (row["decisions"][key]["direction"] for key in STRATEGIES)
        if not first or first != second:
            continue
        phase = phases[row["phase"]]
        for bucket in (phase["all"], phase["long" if first > 0 else "short"]):
            bucket["days"] += 1
            bucket["hits"] += first * move > 0
    return phases


_HISTORY_MEM_CACHE = {"key": None, "rows": None}


def _stat_sig(path):
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _dir_sig(path, pattern="*"):
    p = Path(path)
    try:
        entries = sorted((item.name, _stat_sig(item)) for item in p.glob(pattern))
        return hashlib.sha256(repr(entries).encode()).hexdigest()
    except OSError:
        return None


def _history_fingerprint(today):
    proj = ROOT.parent.parent
    return json.dumps([
        today,
        VERSION,
        _stat_sig(proj / "market.db"),
        _stat_sig(proj / "market.db-wal"),
        _stat_sig(proj / "index_cache" / "sh000852.csv"),
        _stat_sig(proj / "index_cache" / "constituents_history.json"),
        _dir_sig(proj / "index_cache" / "constituents", "*.json"),
        _stat_sig(ROOT / VERSION / "start.json"),
        _dir_sig(ROOT / VERSION / "signals", "*.json"),
        _dir_sig(proj / "data" / "market", "[0-9][0-9][0-9][0-9]/*.csv"),
        rules(),
        _stat_sig(ROOT / VERSION / "signal_times.csv"),
        _dir_sig(proj / "reports", "*量化复盘报告.json"),
    ], separators=(",", ":"))


def _read_history_disk_cache(key):
    cache_path = ROOT / VERSION / ".history_cache.json"
    try:
        doc = json.loads(cache_path.read_bytes())
        if doc.get("key") == key and isinstance(doc.get("rows"), list):
            return doc["rows"]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_history_disk_cache(key, rows):
    import os
    from tempfile import NamedTemporaryFile

    cache_dir = ROOT / VERSION
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"key": key, "rows": rows}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with NamedTemporaryFile(dir=cache_dir, prefix=".hist-", delete=False) as tmp:
            tmp.write(raw)
            tmp_name = tmp.name
        try:
            os.replace(tmp_name, cache_dir / ".history_cache.json")
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError:
        pass


def history():
    today = ds._shanghai_today()
    fp = _history_fingerprint(today)
    if _HISTORY_MEM_CACHE["key"] == fp and _HISTORY_MEM_CACHE["rows"] is not None:
        return _HISTORY_MEM_CACHE["rows"]
    cached = _read_history_disk_cache(fp)
    if cached is not None:
        _HISTORY_MEM_CACHE["key"] = fp
        _HISTORY_MEM_CACHE["rows"] = cached
        return cached
    sessions = tuple(ds._get_exchange_sessions(today))
    snapshots, _ = constituent_screen.screen_history(POOL, today=today)
    snapshots = {row["date"]: row for row in snapshots}
    if not snapshots:
        return []
    quotes = constituent_timing._index_marks(ds._read_index_cache_rows("sh000852"))
    reviews = ds._read_previous_prediction_accuracy(sessions)
    counts = _whole_review_counts(sessions)
    first_forward = publication().get("first_trade_date")
    directory = ROOT / VERSION
    journal = signal_proof.journal(directory)
    nav = dict.fromkeys(STRATEGIES, 1.0)
    peak = dict(nav)
    ready = False
    rows = []
    last_signal = max(snapshots)
    for previous, signal, trade in zip(sessions, sessions[1:], sessions[2:]):
        if signal > last_signal:
            break
        prior = snapshots.get(previous) or {}
        if not ready:
            ready = bool(prior.get("pools") and (snapshots.get(signal) or {}).get("pools"))
            if not ready:
                continue
        forward = bool(first_forward and trade >= first_forward)
        phase = "forward" if forward else "historical"
        available = signal in snapshots
        pair = _signal(signal, trade, previous, snapshots, reviews, counts) if available else {
            "signal_date": signal, "trade_date": trade, "market_count": None, "market_accuracy": None,
            "market_review": None, "selected": None, "scored": None,
        }
        doc = _read_verified(directory, journal, signal, trade) if forward else None
        if doc:
            pair = doc["pair"]
        elif forward or not available:
            pair = _unavailable(pair)
        opening, closing = quotes.get(trade, (None, None)) if trade <= today else (None, None)
        r = closing / opening - 1 if opening is not None else None
        row = dict(pair, phase=phase, verified=doc is not None, recorded_at=doc["recorded_at"] if doc else None,
                   index_open=opening, index_close=closing, index_return=r, results={}, settled=r is not None)
        for key, decision in pair["decisions"].items():
            exposure = decision["exposure"]
            if r is None or (forward and not doc):
                row["results"][key] = dict(net_return=None, nav=None, drawdown=None)
                continue
            net = exposure * r - (FEE if exposure else 0)
            value = nav[key] * (1 + net)
            # A strategy account cannot re-enter after losing all equity.
            if value <= 0 or nav[key] <= 0:
                value = 0
                net = -1 if nav[key] else 0
            nav[key] = value
            peak[key] = max(peak[key], value)
            row["results"][key] = dict(net_return=net, nav=value, drawdown=value / peak[key] - 1)
        rows.append(row)
    _HISTORY_MEM_CACHE["key"] = fp
    _HISTORY_MEM_CACHE["rows"] = rows
    _write_history_disk_cache(fp, rows)
    return rows


def _source_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def record(signal_date, *, now=None):
    """Write each versioned pair once using the existing audit journal format."""
    import fcntl
    import os
    from tempfile import NamedTemporaryFile
    try:
        from .signal_audit import SHANGHAI, _ensure_journal, _is_pre_open_verified
    except ImportError:
        from signal_audit import SHANGHAI, _ensure_journal, _is_pre_open_verified

    release = publication()
    if not release or signal_date < release["first_signal_date"]:
        return
    directory = ROOT / VERSION
    signals = directory / "signals"
    signals.mkdir(parents=True, exist_ok=True)
    path = signals / f"{signal_date}.json"
    journal = directory / "signal_times.csv"
    with (directory / ".write.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_file():
            raw = path.read_bytes()
            _ensure_journal(journal, json.loads(raw), raw)
            return
        market = ROOT.parent / "market" / signal_date[:4] / f"{signal_date}.csv"
        digest = _source_sha(market)
        pair = build_signal(signal_date)
        # Withhold the pair until both models can make a decision from available data.
        if not all(d["state_id"] is not None for d in pair["decisions"].values()):
            raise ValueError("两套策略的盘前输入尚未齐全，可重试")
        stamp = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
        close = datetime.strptime(signal_date, "%Y%m%d").replace(hour=15, tzinfo=SHANGHAI)
        if stamp < close or _source_sha(market) != digest:
            raise ValueError("收盘快照尚未稳定，可重试")
        verified = _is_pre_open_verified(stamp, pair["trade_date"])
        if not verified:
            raise ValueError("已过盘前留痕截止时点")
        payload = dict(version=VERSION, signal_date=signal_date, next_trade_date=pair["trade_date"],
                       recorded_at=stamp.isoformat(timespec="seconds"), market_csv_sha256=digest,
                       pre_open_verified=True, pair=pair, rule_table=rules())
        raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
        with NamedTemporaryFile(dir=signals, delete=False) as tmp:
            tmp.write(raw)
        try:
            os.link(tmp.name, path)
        finally:
            os.unlink(tmp.name)
        _ensure_journal(journal, payload, raw)
