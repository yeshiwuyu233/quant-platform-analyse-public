"""Read-only online IM daily replay, served separately under /ceshi."""
from collections import Counter
import csv
from datetime import datetime, time
from decimal import Decimal
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import signal_proof
from shutil import copyfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, redirect, render_template, request

from build_execution_public import prepare_futures
import data_service as ds
from execution_backtest import BacktestDataError, D, ExecutionModel, simulate_futures
from prepare_execution_futures import CFFEX_DAILY
from run_execution_backtest import (
    DAILY_POSITION_SIZING, DAILY_SIGNAL_SOURCE, _encode, daily_replay_details, daily_signal_rules, read_futures,
)


APP_DIR = Path(__file__).resolve().parent
PROJECT = Path(os.environ.get("EXECUTION_LAB_PROJECT", APP_DIR.parent))
SEED = Path(os.environ.get("EXECUTION_LAB_SEED", APP_DIR.parent / "data/execution_backtest/public-2026/raw"))
CACHE = Path(os.environ.get("EXECUTION_LAB_CACHE", "/tmp/quant-execution-lab"))
VERIFIED_REPORT = Path(os.environ.get("EXECUTION_LAB_VERIFIED",
                                      PROJECT / "reports/execution_backtest/im-daily.json"))
AUTH_URL = os.environ.get("EXECUTION_LAB_AUTH_URL", "http://web:5000/api/dates")
ZONE = ZoneInfo("Asia/Shanghai")
START = "20260331"
SLIPPAGE = (0,)
INITIAL = D(2000000)
REFRESH_SECONDS = 60
app = Flask(__name__)
app.url_map.strict_slashes = False
app.jinja_env.filters["yj"] = lambda value: json.dumps(value, default=_encode, allow_nan=False)
_cache_lock = Lock()
_last_replay = None
_last_stale = False
_last_checked = float("-inf")
_market_counts = {}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def site_authorized():
    cookie = request.headers.get("Cookie")
    if not cookie:
        return False
    try:
        with build_opener(NoRedirect()).open(Request(AUTH_URL, headers={
            "Cookie": cookie, "X-Forwarded-Proto": "https",
        }), timeout=5) as response:
            return response.status == 200 and response.headers.get_content_type() == "application/json"
    except HTTPError as exc:
        if exc.code in (302, 303, 401):
            return False
        if exc.code == 403:
            abort(403, "此账号尚未开通量化服务")
        abort(503, "站点登录校验暂不可用")
    except OSError:
        abort(503, "站点登录校验暂不可用")


def _day_price_file(day, prior=None):
    for directory in (SEED / "cffex", PROJECT / "data/futures_cffex", CACHE):
        path = directory / f"{day}.csv"
        if path.is_file():
            return path
    try:
        url = CFFEX_DAILY.format(month=day[:6], day=day[6:], date=day)
        with urlopen(url, timeout=6) as response:
            data = response.read(2_000_000)
        reader = csv.DictReader(StringIO(data.decode("gb18030")))
        bars = [r for r in reader if re.fullmatch(r"IM\d{4}", r.get("合约代码") or "")]
        if len(bars) != 4 or len({r["合约代码"] for r in bars}) != 4 or not all(
            all(Decimal(r[field]).is_finite() and Decimal(r[field]) > 0
                for field in ("今开盘", "今收盘", "前结算", "今结算"))
            and int(r["成交量"]) > 0 and int(r["持仓量"]) >= 0
            for r in bars
        ):
            return None
        if prior:
            with prior.open(encoding="gb18030") as stream:
                settlements = {r["合约代码"]: r["今结算"] for r in csv.DictReader(stream)
                               if re.fullmatch(r"IM\d{4}", r.get("合约代码") or "")}
            if any(Decimal(r["前结算"]) != Decimal(settlements[r["合约代码"]])
                   for r in bars if r["合约代码"] in settlements):
                return None
    except (OSError, UnicodeError, ArithmeticError, ValueError, KeyError):
        return None
    CACHE.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=CACHE, prefix=".cffex-", delete=False) as tmp:
        candidate = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            candidate.replace(path)
        finally:
            candidate.unlink(missing_ok=True)
    return path


def _read_reviews(previous):
    reports = {}
    for path in sorted((PROJECT / "reports").glob("*量化复盘报告.json")):
        day = ds._full_trade_date(path.name.removesuffix("量化复盘报告.json"))
        if day not in previous:
            continue
        try:
            entry = json.loads(path.read_bytes())["history_entry"]
            if entry["date_raw"] != day or ds._full_trade_date(entry["prev_date"]) != previous[day]:
                continue
            accuracy = float(entry["all_pct"])
            if 0 <= accuracy <= 100:
                reports[day] = accuracy
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return reports


def _qualified(day):
    path = PROJECT / "data" / "market" / day[:4] / f"{day}.csv"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _market_counts.get(day)
        if cached and cached[0] == stamp:
            return cached[1]
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.DictReader(stream)
            if not {"准确率", "今日指标"} <= set(rows.fieldnames or []):
                return None
            total, count = 0, 0
            for row in rows:
                total += 1
                try:
                    count += float(row["准确率"]) > .60 and float(row["今日指标"]) > 1.0
                except (TypeError, ValueError):
                    continue
        if total and path.stat().st_mtime_ns == stamp[0]:
            _market_counts[day] = (stamp, count)
            return count
    except (OSError, UnicodeError):
        pass
    return None


def _signal_rows(trade_dates, previous, reviews, settings):
    for day in trade_dates:
        signal = previous[day]
        accuracy = reviews.get(signal)
        count = _qualified(signal)
        if accuracy is None:
            decision = {"state_id": None, "market_state": "数据不足", "state_reason": "缺少前日准确率"}
        else:
            decision = ds._market_timing_signal(count, accuracy, settings=settings)
        state = decision["state_id"]
        yield dict(signal_date=signal, trade_date=day, planned_exit=day, state_id=state,
                   market_state=decision["market_state"], state_reason=decision["state_reason"],
                   direction=settings["states"][str(state)]["direction"] if state else None,
                   gt1_count=count, prediction_accuracy=accuracy)


def available_market_files(now, *, allow_download=True):
    calendar = json.loads((PROJECT / "index_cache/trading_calendar.json").read_bytes())["dates"]
    calendar = sorted({d for d in calendar if d >= "20260330"})
    if START not in calendar:
        raise BacktestDataError("交易日历缺少样本起点")
    today = now.strftime("%Y%m%d")
    previous = dict(zip(calendar[1:], calendar))
    wanted = [d for d in calendar if d < today or (d == today and now.time() >= time(15))]
    files = {}
    for day in wanted:
        price = (_day_price_file(day, files.get(previous.get(day))) if allow_download else
                 next((directory / f"{day}.csv" for directory in
                       (SEED / "cffex", PROJECT / "data/futures_cffex", CACHE)
                       if (directory / f"{day}.csv").is_file()), None))
        if price is None:
            break
        files[day] = price
    return calendar, files, wanted


def prepare_market(files, calendar):
    with TemporaryDirectory(prefix="im-online-") as scratch:
        temp = Path(scratch)
        (temp / "cffex").mkdir()
        terms = temp / "cffex-terms"
        terms.mkdir()
        for directory in (SEED / "cffex-terms", PROJECT / "data/futures_cffex_terms"):
            for path in directory.glob("*.csv"):
                if not (terms / path.name).exists():
                    (terms / path.name).symlink_to(path)
        for day, file in files.items():
            (temp / "cffex" / f"{day}.csv").symlink_to(file)
        term_counts = Counter()
        prepare_futures(temp, list(files), calendar, temp, term_counts)
        bars, selections = read_futures(temp, "im-daily")
        market_hashes = {name: hashlib.sha256((temp / name).read_bytes()).hexdigest()
                         for name in ("futures_bars.csv", "contracts.csv")}
    return bars, selections, market_hashes, term_counts


def build_replays(now):
    calendar, files, wanted = available_market_files(now)
    previous = dict(zip(calendar[1:], calendar))
    if len(files) < 3:
        raise BacktestDataError("可用的连续 IM 日行情不足")
    settled = list(files)[-1]
    next_day = next((day for day in calendar if day > settled), None)
    settings = ds.strategy_config.get_settings()
    reviews = _read_reviews(previous)
    dates = [d for d in files if d >= START]
    audit = list(_signal_rows(dates[1:], previous, reviews, settings))
    if not any(row["state_id"] is not None for row in audit):
        raise BacktestDataError("样本期没有可判定的六状态信号")
    pending = next(_signal_rows([next_day], previous, reviews, settings), None) if next_day else None
    unverified = signal_proof.use_daily_artifacts(audit, PROJECT / "data/market", settings)
    if pending:
        signal_proof.use_daily_artifacts([pending], PROJECT / "data/market", settings)
    exposures = {row["signal_date"]: D(row["direction"] or 0) for row in audit}
    bars, selections, market_hashes, term_counts = prepare_market(files, calendar)
    counts = Counter(row["state_id"] for row in audit)
    rules = daily_signal_rules(settings)
    summary = [dict(name=name, direction=rules["directions"][str(i)], count=counts[i])
               for i, name in enumerate(ds.strategy_config.STATE_NAMES, 1)]
    checked = json.loads(VERIFIED_REPORT.read_bytes())
    reports = {}
    for bps in SLIPPAGE:
        model = ExecutionModel(D(".01"), D(bps), "prior_daily_proxy")
        ledger = simulate_futures(dates, exposures, bars, selections, INITIAL, model, fixed_contracts=1)
        reports[bps] = dict(
            **ledger, schema_version=1, mode="im-daily", position_sizing=DAILY_POSITION_SIZING,
            signal_source=DAILY_SIGNAL_SOURCE, signal_audit=audit, strategy_settings=settings,
            configuration={"slippage_bps": bps, "liquidity": "prior_daily_proxy", "participation": "0.01"},
            daily_replay=daily_replay_details(audit, bars, selections, ledger), state_summary=summary,
            start=dates[0], end=settled, daily_signal_rules=rules, market_sha256=market_hashes,
            checked_at=now.isoformat(timespec="seconds"), slippage_bps=bps, pending=pending,
            missing_price_day=wanted[len(files)] if len(files) < len(wanted) else None,
            skipped_signal_dates=[r["trade_date"] for r in audit if r["state_id"] is None],
            unverified_signal_dates=unverified, fill_model="reference_plus_separate_impact",
            futures_parameter_coverage=dict(term_counts), verified_through=checked["end"],
        )
    baseline = reports[0]
    match = (
        [r for r in audit if r["trade_date"] <= checked["end"]] == checked["signal_audit"]
        and json.loads(json.dumps([r for r in baseline["daily"] if r["date"] <= checked["end"]],
                                  default=_encode)) == checked["daily"]
    )
    for report in reports.values():
        report["historical_verification_matches"] = match
        report["sensitivity"] = []
    return {bps: json.loads(json.dumps(report, default=_encode, allow_nan=False)) for bps, report in reports.items()}


def active_replays():
    global _last_checked, _last_replay, _last_stale
    with _cache_lock:
        if monotonic() - _last_checked < REFRESH_SECONDS:
            return _last_replay, _last_stale
        try:
            _last_replay = build_replays(datetime.now(ZONE))
            _last_stale = False
            _last_checked = monotonic()
            return _last_replay, False
        except (OSError, ValueError, TypeError, KeyError):
            app.logger.exception("IM test inputs are temporarily unavailable")
            if _last_replay is None:
                abort(503, "测试所需数据暂不可用，请稍后重试")
            _last_stale = True
            _last_checked = monotonic()
            return _last_replay, True


@app.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.get("/ceshi")
@app.get("/ceshi/report.json")
def execution_lab():
    if not site_authorized():
        return redirect("/ceshi/login")
    if request.path.rstrip("/") == "/ceshi/report.json" and request.args.get("view") == "verified":
        return Response(VERIFIED_REPORT.read_bytes(), mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=IM-verified.json"})
    replay, stale = active_replays()
    report = replay[0]
    if request.path.rstrip("/") == "/ceshi/report.json":
        return Response(json.dumps(report, ensure_ascii=False, default=_encode, allow_nan=False),
                        mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=IM-ceshi.json"})
    return render_template("execution_lab.html", report=report, stale=stale)


@app.get("/health")
def lab_health():
    return {"status": "ok"}
