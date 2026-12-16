"""Exchange-contract replay for the published strategy comparison."""
from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import data_service as ds
import execution_lab
from execution_backtest import D, ExecutionModel, simulate_futures
from run_execution_backtest import daily_replay_details
import strategy_comparison as comparison

FEE_PER_SIDE = D(200)
_REPORTS_MEM_CACHE = {"key": None, "value": None}


def _encode_cached(obj):
    if isinstance(obj, type(FEE_PER_SIDE)):
        return {"__d__": str(obj)}
    raise TypeError(type(obj))


def _decode_cached(obj):
    if len(obj) == 1 and "__d__" in obj:
        return D(obj["__d__"])
    return obj


def _reports_fingerprint(today):
    proj = comparison.ROOT.parent.parent
    return json.dumps([
        "v3-forward-200w",
        comparison._history_fingerprint(today),
        comparison._dir_sig(proj / "data" / "futures_cffex", "*.csv"),
        comparison._dir_sig(execution_lab.SEED / "cffex", "*.csv"),
    ], separators=(",", ":"))


def _read_disk_cache(key):
    cache_path = comparison.ROOT / comparison.VERSION / ".execution_cache.json"
    try:
        doc = json.loads(cache_path.read_bytes(), object_hook=_decode_cached)
        if doc.get("key") == key and isinstance(doc.get("value"), dict):
            return doc["value"]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_disk_cache(key, value):
    cache_dir = comparison.ROOT / comparison.VERSION
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(
            {"key": key, "value": value},
            default=_encode_cached,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        with NamedTemporaryFile(dir=cache_dir, prefix=".exec-", delete=False) as tmp:
            tmp.write(raw)
            tmp_name = tmp.name
        try:
            os.replace(tmp_name, cache_dir / ".execution_cache.json")
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError:
        pass


def _simulate_window(sample, bars, selections, model):
    dates = [sample[0]["signal_date"], *(row["trade_date"] for row in sample)]
    strategies = {}
    for key in comparison.STRATEGIES:
        exposures, signals = {}, []
        for row in sample:
            decision = row["decisions"][key]
            exposures[row["signal_date"]] = D(str(decision["exposure"]))
            signals.append(dict(decision, signal_date=row["signal_date"], trade_date=row["trade_date"],
                                phase=row["phase"], verified=row["verified"]))
        ledger = simulate_futures(dates, exposures, bars, selections, execution_lab.INITIAL, model,
                                  fixed_fee_per_side=FEE_PER_SIDE)
        fees_by_date = defaultdict(lambda: D(0))
        for order in ledger["orders"]:
            fees_by_date[order["date"]] += order["fee"]
        for event in ledger["events"]:
            if event["event"] == "delivery":
                fees_by_date[event["date"]] += event["fee"]
        details = daily_replay_details(signals, bars, selections, ledger)
        for row in details:
            row["daily_fee"] = fees_by_date[row["trade_date"]]
        strategies[key] = dict(ledger, details=details)
    return dict(strategies=strategies, start=dates[1], end=dates[-1])


def reports():
    today = ds._shanghai_today()
    fp = _reports_fingerprint(today)
    if _REPORTS_MEM_CACHE["key"] == fp and _REPORTS_MEM_CACHE["value"] is not None:
        return _REPORTS_MEM_CACHE["value"]
    cached = _read_disk_cache(fp)
    if cached is not None:
        _REPORTS_MEM_CACHE["key"] = fp
        _REPORTS_MEM_CACHE["value"] = cached
        return cached
    calendar, files, _ = execution_lab.available_market_files(
        datetime.now(execution_lab.ZONE), allow_download=False)
    if len(files) < 3:
        return {}
    sample = [row for row in comparison.history() if row["trade_date"] in files and row["signal_date"] in files]
    if not sample:
        return {}
    bars, selections, market_hashes, _ = execution_lab.prepare_market(files, calendar)
    model = ExecutionModel(D(".01"), D(0), "prior_daily_proxy")
    if any(row["phase"] == "forward" and not row["verified"] for row in sample):
        raise ValueError("盘前存证缺失或不匹配，暂停生成成交模拟")
    full_window = _simulate_window(sample, bars, selections, model)
    first_forward_trade = comparison.publication().get("first_trade_date")
    forward_sample = [row for row in sample if row.get("phase") == "forward"]
    forward_window = (
        dict(_simulate_window(forward_sample, bars, selections, model),
             scope="forward", first_forward_trade=first_forward_trade,
             fee_per_side=FEE_PER_SIDE, fee_per_round_trip=FEE_PER_SIDE * 2)
        if forward_sample else None
    )
    result = dict(strategies=full_window["strategies"], start=full_window["start"], end=full_window["end"],
                  scope="all", forward=forward_window,
                  first_forward_trade=first_forward_trade,
                  fee_per_side=FEE_PER_SIDE, fee_per_round_trip=FEE_PER_SIDE * 2, market_sha256=market_hashes)
    _REPORTS_MEM_CACHE["key"] = fp
    _REPORTS_MEM_CACHE["value"] = result
    _write_disk_cache(fp, result)
    return result
