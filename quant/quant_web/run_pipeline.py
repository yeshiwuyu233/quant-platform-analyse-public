"""每日量化流水线 —— 供 Docker 定时任务调用。

运行顺序:
  1. daily_spider.py  爬取今日数据（URL 自动按日期构造）
  2. batch_backtest.py  批量回测所有新日期
  3. batch_weekly.py    批量生成所有新礼拜攻势
  4. 刷新中证1000指数缓存（供历史收益图使用）

用法:
  docker exec quant-web python /app/quant_web/run_pipeline.py
"""
import datetime
import logging
import smtplib
import subprocess
import sys
import os
import json
import glob
import re
from email.mime.text import MIMEText

try:
    from .report_paths import glob_reports, resolve_report, full_report_date, report_date_prefix
except Exception:
    from report_paths import glob_reports, resolve_report, full_report_date, report_date_prefix

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_trading_day() -> bool:
    import pandas as pd
    import akshare as ak

    today = datetime.datetime.now().date()
    try:
        log.info(">>> 核对A股交易日历...")
        calendar_df = ak.tool_trade_date_hist_sina()
        trade_dates = pd.to_datetime(calendar_df["trade_date"]).dt.date.tolist()
        return today in trade_dates
    except Exception as e:
        log.warning(f"[!] 获取交易日历失败: {e}，按工作日判断")
        return today.weekday() < 5


def crawl_today() -> str:
    """爬取今日数据。

    Returns:
        'ok' — Chrome 抓取成功
        'degraded' — Chrome 失败，Direct-IP 兜底成功
        （异常时 raise，由调用方处理）
    """
    log.info(">>> 爬取今日数据...")
    crawler = os.path.join(PROJECT_ROOT, "quant_web", "daily_spider.py")
    env = os.environ.copy()
    env['PYTHONPATH'] = os.path.join(PROJECT_ROOT, 'quant_web')
    result = subprocess.run(
        [sys.executable, crawler],
        capture_output=True, text=True,
        cwd=PROJECT_ROOT, env=env,
    )
    # 输出到日志
    for line in (result.stdout + result.stderr).split('\n'):
        line = line.strip()
        if line:
            log.info(f"[爬虫] {line}")
    if result.returncode != 0:
        raise RuntimeError(f"爬虫退出码 {result.returncode}")
    if "降级" in result.stdout:
        log.warning("爬虫降级至 Direct-IP 兜底")
        return "degraded"
    return "ok"


def run_backtest():
    log.info(">>> 批量回测...")
    script = os.path.join(PROJECT_ROOT, "quant_web", "batch_backtest.py")
    env = os.environ.copy()
    env['PYTHONPATH'] = os.path.join(PROJECT_ROOT, 'quant_web')
    subprocess.run([sys.executable, script], check=True, cwd=PROJECT_ROOT, env=env)


def run_weekly():
    log.info(">>> 批量礼拜攻势...")
    script = os.path.join(PROJECT_ROOT, "quant_web", "batch_weekly.py")
    env = os.environ.copy()
    env['PYTHONPATH'] = os.path.join(PROJECT_ROOT, 'quant_web')
    subprocess.run([sys.executable, script], check=True, cwd=PROJECT_ROOT, env=env)


def refresh_market_cache(full_date: str) -> bool:
    """Best-effort refresh of the SQLite market cache after market data changes."""
    try:
        try:
            from .market_store import get_storage_mode
            from .refresh_market_cache import refresh_market_cache as refresh
        except Exception:
            from market_store import get_storage_mode
            from refresh_market_cache import refresh_market_cache as refresh
        mode = get_storage_mode().value
        rows = refresh(full_date)
        log.info(">>> SQLite market cache refreshed: mode=%s date=%s rows=%s", mode, full_date, rows)
        return True
    except Exception as e:
        log.warning("[!] SQLite market cache refresh failed: %s", e)
        return False


def refresh_cffex_futures_cache(full_date: str) -> bool:
    """Best-effort download of CFFEX daily IF/IC/IM quotes and settlement terms."""
    import csv
    from io import StringIO
    from pathlib import Path
    from tempfile import NamedTemporaryFile
    from urllib.request import Request, urlopen

    if not re.fullmatch(r"20\d{6}", str(full_date or "")):
        return False
    out_dir = Path(PROJECT_ROOT) / "data" / "futures_cffex"
    target = out_dir / f"{full_date}.csv"
    ok = target.is_file()
    if not ok:
        url = f"http://www.cffex.com.cn/fzjy/mrhq/{full_date[:6]}/{full_date[6:]}/{full_date}_1.csv"
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=15) as resp:
                data = resp.read(3_000_000)
            rows = list(csv.DictReader(StringIO(data.decode("gb18030"))))
            counts = {p: 0 for p in ("IF", "IC", "IM")}
            for row in rows:
                code = (row.get("合约代码") or "").strip()
                if re.fullmatch(r"(?:IF|IC|IM)\d{4}", code):
                    if all((row.get(k) or "").strip() not in ("", "--") for k in ("今开盘", "今收盘", "持仓量", "前结算")):
                        counts[code[:2]] += 1
            if all(counts[p] >= 4 for p in ("IF", "IC", "IM")):
                out_dir.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=out_dir, prefix=".cffex-", delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                    try:
                        tmp.write(data)
                        tmp.close()
                        tmp_path.replace(target)
                    finally:
                        tmp_path.unlink(missing_ok=True)
                log.info(">>> 中金所期货日行情已缓存: %s (%s)", target.name, counts)
                ok = True
            else:
                log.warning("[!] 中金所 %s 行情合约不完整: %s", full_date, counts)
        except Exception as e:
            log.warning("[!] 中金所期货日行情拉取失败 (%s): %s", full_date, e)

    # Best-effort archive of official settlement/margin terms when published
    terms_dir = Path(PROJECT_ROOT) / "data" / "futures_cffex_terms"
    terms_target = terms_dir / f"{full_date}.csv"
    if not terms_target.is_file():
        terms_url = f"http://www.cffex.com.cn/sj/jycs/{full_date[:6]}/{full_date[6:]}/{full_date}_1.csv"
        try:
            req = Request(terms_url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=10) as resp:
                tdata = resp.read(2_000_000)
            if "期货合约" in tdata.decode("gb18030", errors="ignore"):
                terms_dir.mkdir(parents=True, exist_ok=True)
                terms_target.write_bytes(tdata)
                log.info(">>> 中金所结算参数已归档: %s", terms_target.name)
        except Exception:
            pass
    return ok


def archive_session_inputs(full_date):
    try:
        from .signal_audit import record_daily_signal
        from .strategy_comparison import record as record_comparison
    except ImportError:
        from signal_audit import record_daily_signal
        from strategy_comparison import record as record_comparison
    try:
        # Validate & record published comparison first so signal_audit never locks
        # an incomplete "数据不足" snapshot before evening constituent files publish.
        record_comparison(full_date)
        result = record_daily_signal(full_date)
        log.info("交易信号已归档: %s", result)
    finally:
        futures_ready = refresh_cffex_futures_cache(full_date)
    if not futures_ready:
        raise RuntimeError(f"{full_date} 中金所行情尚未归档，可重试")


def refresh_index_cache(constituents_date=None) -> bool:
    """Refresh the index quote caches and, when dated, the constituent snapshot."""
    try:
        try:
            from . import index_service
        except Exception:
            import index_service
    except Exception as e:
        log.warning("[!] 指数缓存模块加载失败: %s", e)
        return False
    success = True
    symbols = [("sh000905", "中证500"), ("sh000852", "中证1000")]
    if constituents_date:
        symbols.append(("sh000300", "沪深300"))
    for symbol, name in symbols:
        try:
            counts = index_service.update_index_cache(symbols=[symbol])
            log.info(">>> %s指数缓存已刷新: %s rows", name, counts.get(symbol, 0))
        except Exception as e:
            log.warning("[!] %s指数缓存刷新失败: %s", name, e)
            success = False
    if constituents_date:
        try:
            from .refresh_constituents import refresh as refresh_constituents
        except ImportError:
            from refresh_constituents import refresh as refresh_constituents
        refresh_constituents(constituents_date)
    return success


# ═══════════════════════════════════════════════
# 邮件通知系统（自媒体风格标题 + 极简正文）
# ═══════════════════════════════════════════════

def _gather_email_data() -> dict:
    """收集当日回测 + 礼拜攻势 + 指数行情 + 双策略PK数据，用于邮件排版。"""
    today_full = datetime.datetime.now().strftime("%Y%m%d")
    today_mmdd = today_full[4:]
    data: dict = {"today_full": today_full, "today_mmdd": today_mmdd}

    # ── 回测数据 ──
    bt_files = sorted(glob_reports("*量化复盘报告.json"), key=lambda path: full_report_date(path) or "")
    if bt_files:
        try:
            with open(bt_files[-1], 'r', encoding='utf-8') as f:
                bt = json.load(f)
            data['bt'] = bt.get('tracking', {})
            data['bt_sheets'] = bt.get('sheets', {})
            latest_bt_date = full_report_date(bt_files[-1]) or today_full
            data['today_full'] = latest_bt_date
            data['today_mmdd'] = latest_bt_date[4:]
        except Exception:
            data['bt'] = {}
            data['bt_sheets'] = {}

        # 前一日（用于趋势对比）
        if len(bt_files) >= 2:
            try:
                with open(bt_files[-2], 'r', encoding='utf-8') as f:
                    data['bt_prev'] = json.load(f).get('tracking', {})
            except Exception:
                data['bt_prev'] = {}
        else:
            data['bt_prev'] = {}
    else:
        data['bt'] = data['bt_prev'] = data['bt_sheets'] = {}

    # ── 礼拜攻势数据 ──
    wk_files = sorted(glob_reports("*选股策略礼拜攻势.json"), key=lambda path: full_report_date(path) or "")
    if wk_files:
        try:
            with open(wk_files[-1], 'r', encoding='utf-8') as f:
                data['wk'] = json.load(f)
        except Exception:
            data['wk'] = {}
        data['wk_settle'] = _find_settle_weekly(bt_files, wk_files, data['today_full'])
    else:
        data['wk'] = data['wk_settle'] = {}

    # ── 指数日线行情 ──
    indices = {}
    try:
        try:
            from . import index_service
        except ImportError:
            import index_service
        for sym, label in (("sh000852", "中证1000"), ("sh000905", "中证500"), ("sh000300", "沪深300")):
            rows = index_service.read_cache(sym) or []
            if rows:
                cur = rows[-1]
                prev = rows[-2] if len(rows) >= 2 else None
                open_p = float(cur.get("open") or 0)
                close_p = float(cur.get("close") or 0)
                high_p = float(cur.get("high") or 0)
                low_p = float(cur.get("low") or 0)
                vol = float(cur.get("volume") or 0)
                prev_vol = float(prev.get("volume") or 0) if prev else 0.0
                intraday_pct = ((close_p - open_p) / open_p * 100.0) if open_p > 0 else 0.0
                amp_pct = ((high_p - low_p) / open_p * 100.0) if open_p > 0 else 0.0
                upper_shadow_pct = ((high_p - max(open_p, close_p)) / open_p * 100.0) if open_p > 0 else 0.0
                vol_chg_pct = ((vol - prev_vol) / prev_vol * 100.0) if prev_vol > 0 else None
                indices[sym] = {
                    "label": label,
                    "date": cur.get("date", ""),
                    "open": open_p,
                    "close": close_p,
                    "high": high_p,
                    "low": low_p,
                    "pct_chg": float(cur.get("pct_chg") or 0.0),
                    "intraday_pct": intraday_pct,
                    "amp_pct": amp_pct,
                    "upper_shadow_pct": upper_shadow_pct,
                    "vol_chg_pct": vol_chg_pct,
                }
    except Exception as e:
        log.warning("[通知] 读取指数行情失败: %s", e)
    data["indices"] = indices

    # ── 双策略 PK（当日结算 + 次日盘前信号）──
    data["pk_today"] = None
    data["pk_next"] = None
    try:
        try:
            from . import strategy_comparison as sc
        except ImportError:
            import strategy_comparison as sc
        hist_rows = sc.history() or []
        tdate = data["today_full"]
        for row in reversed(hist_rows):
            if row.get("trade_date") == tdate and row.get("settled") and data["pk_today"] is None:
                data["pk_today"] = row
            if row.get("signal_date") == tdate and data["pk_next"] is None:
                data["pk_next"] = row
            if data["pk_today"] is not None and data["pk_next"] is not None:
                break
        if data["pk_today"] is None:
            settled = [r for r in hist_rows if r.get("settled")]
            if settled:
                data["pk_today"] = settled[-1]
    except Exception as e:
        log.warning("[通知] 读取双策略PK数据失败: %s", e)

    # ── 当日归档 & 流水线状态 ──
    tdate = data["today_full"]
    data["constituents_ready"] = os.path.isfile(
        os.path.join(PROJECT_ROOT, "data", "index_cache", "constituents", f"{tdate}.json")
    )
    data["signal_locked"] = os.path.isfile(
        os.path.join(PROJECT_ROOT, "data", "strategy_comparison", "v1", "signals", f"{tdate}.json")
    )
    data["futures_ready"] = os.path.isfile(
        os.path.join(PROJECT_ROOT, "data", "futures_cffex", f"{tdate}.csv")
    )
    try:
        with open(os.path.join(PROJECT_ROOT, "pipeline_status.json"), "r", encoding="utf-8") as f:
            data["pipeline_status"] = json.load(f)
    except Exception:
        data["pipeline_status"] = {}

    return data


def _find_settle_weekly(bt_files: list, wk_files: list, today_full: str) -> dict:
    """查找 5 交易日前（结仓日）的礼拜攻势报告。"""
    bt_dates = [full_report_date(f) for f in bt_files]
    if today_full in bt_dates:
        idx = bt_dates.index(today_full)
        settle_idx = idx - 5
        if settle_idx >= 0:
            settle_date = bt_dates[settle_idx]
            settle_path = resolve_report(f"{report_date_prefix(settle_date)}的选股策略礼拜攻势.json")
            try:
                with open(settle_path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


def _pct_str(value) -> str:
    """将百分比值转为显示字符串，如 +2.1%。"""
    try:
        v = float(value)
        return f"{v:+.1f}%" if v != 0 else "0.0%"
    except (ValueError, TypeError):
        return str(value) if value else "?"


def _extract_num(s) -> float:
    """从 '45.57%(72/158)' 或 '0.24%' 或 111 中提取数值。"""
    if s is None:
        return 0.0
    try:
        return float(s)  # 已经是数字
    except (ValueError, TypeError):
        pass
    s = str(s).strip()
    m = re.match(r'([+-]?\d+\.?\d*)', s)
    return float(m.group(1)) if m else 0.0


def _pct_from_str(s: str) -> float:
    """从 '3.20%' 或 '0.24%' 字符串提取浮点数。"""
    return _extract_num(s)


def _trend_str_bt(data, field) -> str:
    """回测指标趋势简写，如 ↑1.2。"""
    cur = data.get('bt', {}).get(field)
    prev = data.get('bt_prev', {}).get(field)
    cur_n = _extract_num(cur)
    prev_n = _extract_num(prev)
    diff = cur_n - prev_n
    if abs(diff) < 0.005:
        return ""
    return f"↑{diff:.1f}" if diff > 0 else f"↓{abs(diff):.1f}"


def _compact_pos(pos: str) -> str:
    return (pos or "待定").replace("做多", "多").replace("做空", "空")


def _summarize_day_headline(data: dict) -> str:
    """用 8~14 个字高度概括当日盘面与情绪，供手机推送前几个字一眼读懂。"""
    indices = data.get("indices") or {}
    idx1000 = indices.get("sh000852") or {}
    idx300 = indices.get("sh000300") or {}
    bt = data.get("bt") or {}
    wr = _extract_num(bt.get("all_raw"))
    next_10 = int(_extract_num(bt.get("next_10")))

    if not idx1000:
        if wr >= 75:
            return f"情绪偏热 胜率{wr:.0f}%"
        if wr <= 35:
            return f"情绪偏冷 胜率{wr:.0f}%"
        return f"平稳收官 胜率{wr:.0f}%"

    pct = float(idx1000.get("pct_chg") or 0.0)
    spread = pct - float(idx300.get("pct_chg") or pct)
    if pct >= 1.8:
        lead = "小盘大涨" if spread >= 0.4 else "全线大涨"
    elif pct >= 0.6:
        lead = "小盘反弹" if spread >= 0.4 else "震荡走强"
    elif pct <= -1.8:
        lead = "小盘大跌" if spread <= -0.4 else "全线回调"
    elif pct <= -0.6:
        lead = "小盘走弱" if spread <= -0.4 else "震荡走弱"
    else:
        lead = "窄幅震荡"

    tag = ""
    if next_10 >= 150 or wr > 78:
        tag = "偏热防回吐"
    elif next_10 <= 60 or wr < 30:
        tag = "冰点待修复"
    elif float(idx1000.get("upper_shadow_pct") or 0.0) >= 1.2:
        tag = "冲高回落"
    return f"{lead}{pct:+.2f}%{tag}"


def _build_subject(data: dict, status_emoji: str, error_type: str = "") -> str:
    """前几个字直接概括当日盘面/明日方向，方便在手机推送通知里一眼读懂。"""
    bt = data.get('bt', {})
    today_mmdd = data.get('today_mmdd', '????')
    date_label = f"{today_mmdd[:2]}/{today_mmdd[2:]}"

    # 流水线失败 — 故障摘要放最前
    if status_emoji == '❌':
        if error_type:
            return f'❌流水线异常：{error_type[:48]} | {date_label}'
        return f'❌流水线异常待排查 | {date_label}'

    if data.get("archive_followup"):
        pk_next = data.get("pk_next") or {}
        dec = pk_next.get("decisions") or {}
        enl = dec.get("enlightenment") or {}
        ren = dec.get("renaissance") or {}
        e_dir, r_dir = enl.get("direction", 0), ren.get("direction", 0)
        if e_dir > 0 and r_dir > 0:
            consensus = "明日双多共振"
        elif e_dir < 0 and r_dir < 0:
            consensus = "明日双空共振"
        elif e_dir != 0 and r_dir != 0:
            consensus = "明日多空分歧"
        else:
            consensus = "明日信号已锁定"
        return f"🔒{consensus} 启蒙{_compact_pos(enl.get('position'))} 文艺{_compact_pos(ren.get('position'))} | {date_label}锁定"

    headline = _summarize_day_headline(data)
    wr = _extract_num(bt.get('all_raw'))
    next_10 = bt.get('next_10', 0)

    pk_today = data.get("pk_today") or {}
    res = pk_today.get("results") or {}
    enl_r = (res.get("enlightenment") or {}).get("net_return")
    ren_r = (res.get("renaissance") or {}).get("net_return")
    pk_s = ""
    if enl_r is not None and ren_r is not None:
        pk_s = f" 启蒙{enl_r*100:+.2f}%/文艺{ren_r*100:+.2f}%"

    wait_tag = "(待成份股)" if not data.get("signal_locked") else ""
    return f"{status_emoji}{headline} | {date_label}{pk_s} 胜率{wr:.0f}% 明日{next_10}只{wait_tag}"


def _avg_settle_return(wk_settle: dict):
    """计算结仓日的综合平均回报（百分比）。"""
    std = (wk_settle.get('standard') or {}).get('summary', [])
    rets = []
    for s in std:
        ret = s.get('平均持仓回报', '')
        p = _pct_from_str(ret)
        if p:
            rets.append(p)
    return (sum(rets) / len(rets)) if rets else None


def _find_highlight_industry(data: dict):
    """找出当日收益率最高的行业。"""
    rows = data.get('bt_sheets', {}).get('industry_dist', {}).get('rows', [])
    if not rows:
        return None, None
    best = max(rows, key=lambda r: float(r.get('今日收益率', 0) or 0))
    name = best.get('行业名称', '')
    try:
        ret = float(best.get('今日收益率', 0)) * 100  # 转百分比
    except (ValueError, TypeError):
        ret = 0
    return name, ret


def _preview_renaissance_signal(acc_pct: float) -> tuple[str, str]:
    """根据全市场准确率预判文艺复兴科技明日方向（无需等待中证成份股）。"""
    if acc_pct > 78:
        return "超涨回调模式 · 做空80%（-4.8x）", f"全市场胜率 {acc_pct:.2f}% > 78%"
    if acc_pct >= 45:
        return "上行模式 · 做多50%（+3.0x）", f"45% ≤ 胜率 {acc_pct:.2f}% ≤ 78%"
    if acc_pct >= 22:
        return "下行模式 · 做空50%（-3.0x）", f"22% ≤ 胜率 {acc_pct:.2f}% < 45%"
    return "超跌反弹模式 · 做多80%（+4.8x）", f"胜率 {acc_pct:.2f}% < 22%"


def _build_outlook_lines(data: dict) -> list[str]:
    """结合指数结构、情绪指标、达标池拥挤度与双策略信号生成系统研判与明日展望。"""
    lines = []
    indices = data.get("indices") or {}
    idx1000 = indices.get("sh000852") or {}
    idx300 = indices.get("sh000300") or {}
    bt = data.get("bt") or {}
    bt_prev = data.get("bt_prev") or {}
    pk_next = data.get("pk_next") or {}

    # 1. 风格与量价结构
    if idx1000 and idx300:
        spread = idx1000["pct_chg"] - idx300["pct_chg"]
        if spread >= 0.4:
            style = f"小盘明显占优（中证1000 跑赢沪深300 {spread:+.2f}%）"
        elif spread <= -0.4:
            style = f"大盘防御占优（沪深300 跑赢中证1000 {-spread:+.2f}%）"
        else:
            style = f"大小盘走势均衡（中证1000 相对沪深300 {spread:+.2f}%）"
        extra = []
        if idx1000.get("upper_shadow_pct", 0) >= 1.2:
            extra.append(f"盘中冲高回落留 {idx1000['upper_shadow_pct']:.2f}% 长上影，上方存在短期获利抛压")
        if idx1000.get("vol_chg_pct") is not None:
            vc = idx1000["vol_chg_pct"]
            extra.append(f"成交量较昨日{'放大' if vc >= 0 else '萎缩'} {abs(vc):.1f}%")
        lines.append(f"  1) 风格与量价：{style}" + (f"；{'，'.join(extra)}。" if extra else "。"))

    # 2. 情绪与拥挤度
    wr = _extract_num(bt.get("all_raw"))
    prev_wr = _extract_num(bt_prev.get("all_raw"))
    next_10 = int(_extract_num(bt.get("next_10")))
    prev_next_10 = int(_extract_num(bt_prev.get("next_10")))
    ca = _extract_num(bt.get("cold_alpha_raw"))
    if wr > 78:
        mood = f"短线情绪快速升温至高位区（胜率 {wr:.1f}%，较昨日 {wr - prev_wr:+.1f}%），历史统计次日易出现冲高分化或获利回吐"
    elif wr < 35:
        mood = f"短线情绪处于低位承压区（胜率 {wr:.1f}%，较昨日 {wr - prev_wr:+.1f}%），需警惕惯性下探同时观察超跌修复"
    else:
        mood = f"短线情绪处于常态区间（胜率 {wr:.1f}%，较昨日 {wr - prev_wr:+.1f}%），结构性机会为主"
    if next_10 >= 150:
        crowd = f"明日达标池骤增至 {next_10} 只（昨日 {prev_next_10} 只，≥150 过热警戒线），信号偏拥挤，追高胜率边际下降"
    elif next_10 <= 60:
        crowd = f"明日达标池收缩至 {next_10} 只（昨日 {prev_next_10} 只，≤60 冰点阈值），往往对应筹码出清后的修复窗口"
    else:
        crowd = f"明日达标池 {next_10} 只（昨日 {prev_next_10} 只），处于中性区间"
    alpha_note = f"，冷门 Alpha {ca:+.2f}%（{'冷门扩散有效' if ca > 0 else '资金仍抱团热门'}）"
    lines.append(f"  2) 情绪与拥挤度：{mood}；{crowd}{alpha_note}。")

    # 3. 明日双策略系统预测
    dec = pk_next.get("decisions") or {}
    if data.get("signal_locked") and dec:
        enl = dec.get("enlightenment") or {}
        ren = dec.get("renaissance") or {}
        e_dir = enl.get("direction", 0)
        r_dir = ren.get("direction", 0)
        if e_dir == r_dir and e_dir != 0:
            consensus = "双策略同向共振（高置信度）"
        elif e_dir != 0 and r_dir != 0:
            consensus = "双策略方向分歧（明日重点观察多空博弈）"
        else:
            consensus = "以已触发仓位策略为准"
        lines.append(
            f"  3) 明日系统预测：{consensus} — "
            f"启蒙科技【{enl.get('market_state','?')} · {enl.get('position','?')}】，"
            f"文艺复兴科技【{ren.get('market_state','?')} · {ren.get('position','?')}】。"
        )
    else:
        ren_pos, ren_why = _preview_renaissance_signal(wr)
        if next_10 >= 150:
            enl_preview = f"全市场达标 {next_10} 只 ≥ 150（除非晚间中证1000入选 G > 32 触发 L1 做多100%，否则大概率命中 L2 超涨回调·做空100%）"
        elif next_10 <= 60:
            enl_preview = f"全市场达标 {next_10} 只 ≤ 60（除非 G < 8 触发 L1 做空100%，否则大概率命中 L2 超跌反弹·做多80%）"
        else:
            enl_preview = f"全市场达标 {next_10} 只（中性区间），最终方向待晚间中证1000成份股 G 值发布后确定"
        lines.append(f"  3) 明日系统前瞻（待晚间成份股锁定）：文艺复兴科技已指向【{ren_pos}】（{ren_why}）；启蒙科技：{enl_preview}。")

    # 4. 操作与风控提示
    if next_10 >= 150 or wr > 78:
        lines.append("  4) 明日风控提示：情绪与达标数双双偏热，若早盘高开切忌盲目追高，重点防守冲高回落与兑现盘波动。")
    elif next_10 <= 60 or wr < 30:
        lines.append("  4) 明日风控提示：市场处于情绪冰点附近，恐慌杀跌后反而容易孕育反弹，注意分批观察承接力度。")
    else:
        lines.append("  4) 明日风控提示：保持纪律执行既定择时信号，关注领涨行业持续性与午盘量能配合。")
    return lines


def _build_body(data: dict, elapsed: float, status_emoji: str, degraded: bool, error_type: str = "") -> str:
    """排版全面、具体的每日量化复盘邮件正文。"""
    bt = data.get('bt', {})
    bt_prev = data.get('bt_prev', {})
    wk = data.get('wk', {})
    wk_settle = data.get('wk_settle', {})
    indices = data.get('indices', {})
    pk_today = data.get('pk_today')
    pk_next = data.get('pk_next')
    today_mmdd = data.get('today_mmdd', '????')
    date_label = f"{today_mmdd[:2]}/{today_mmdd[2:]}"

    lines = []

    # ── 顶部总览 ──
    wr = bt.get('all_raw', '?')
    cold = bt.get('cold_alpha_raw', '?')
    settle_ret = _avg_settle_return(wk_settle)
    settle_str = f"{settle_ret:+.1f}%" if settle_ret is not None else "?"
    wr_trend = _trend_str_bt(data, 'all_raw')
    header_tag = "晚间信号锁定补充" if data.get("archive_followup") else f"{status_emoji} 耗时 {elapsed:.0f}s"
    lines.append(f"📊 量化每日复盘简报 · {date_label} ({header_tag})")
    lines.append("═" * 72)

    # ── 异常诊断（仅失败时）──
    if status_emoji == '❌' and error_type:
        lines.append("🔍 异常诊断")
        lines.append(f"  问题：{error_type}")
        lines.append(f"  耗时：{elapsed:.0f}s")
        lines.append("  排查：tail -40 /var/log/quant/pipeline.log")
        lines.append("─" * 72)

    # ── 当日系统更新清单 ──
    const_s = "✅ 已归档" if data.get("constituents_ready") else "⏳ 待中证晚间发布（18:15-22:15自动补齐）"
    sig_s = "🔒 已锁定" if data.get("signal_locked") else "⏳ 待成份股就绪后自动锁定"
    fut_s = "✅ 已归档" if data.get("futures_ready") else "⏳ 待归档"
    lines.append("📦 当日系统更新状态")
    lines.append(f"  行情/回测/周报/指数：✅ 已全部更新   |   中金所期货：{fut_s}")
    lines.append(f"  中证成份股快照：{const_s}   |   明日盘前信号：{sig_s}")
    lines.append("")

    # ── 一、大盘与核心指数 ──
    if indices:
        lines.append("📈 一、核心指数表现")
        for sym in ("sh000852", "sh000905", "sh000300"):
            info = indices.get(sym)
            if not info:
                continue
            vol_s = f"量能{info['vol_chg_pct']:+.1f}%" if info.get("vol_chg_pct") is not None else ""
            lines.append(
                f"  {info['label']:<6} 收 {info['close']:.2f}  "
                f"全天 {info['pct_chg']:+.2f}%  日内(开→收) {info['intraday_pct']:+.2f}%  "
                f"振幅 {info['amp_pct']:.2f}%  {vol_s}"
            )
        lines.append("")

    # ── 二、双策略 PK 战报（样本外留痕）──
    lines.append("⚔️ 二、双策略 PK 战报（6x杠杆 · 日扣0.2% · 样本外留痕）")
    if pk_today:
        t_date = pk_today.get("trade_date", "")
        s_date = pk_today.get("signal_date", "")
        idx_ret = pk_today.get("index_return")
        idx_ret_s = f"{idx_ret*100:+.2f}%" if idx_ret is not None else "?"
        dec_t = pk_today.get("decisions") or {}
        res_t = pk_today.get("results") or {}
        lines.append(f"  【今日结算 {s_date[4:]}→{t_date[4:]} | 中证1000日内 {idx_ret_s}】")
        for key, name in (("enlightenment", "启蒙科技"), ("renaissance", "文艺复兴科技")):
            d_i = dec_t.get(key) or {}
            r_i = res_t.get(key) or {}
            nr = r_i.get("net_return")
            nav = r_i.get("nav")
            nr_s = f"{nr*100:+.2f}%" if nr is not None else "?"
            nav_s = f"{nav:.4f}" if nav is not None else "?"
            lines.append(f"    · {name:<6}：{d_i.get('market_state','?')}({d_i.get('position','?')}) → 今日 {nr_s} | 累计净值 {nav_s}")
        er = (res_t.get("enlightenment") or {}).get("net_return")
        rr = (res_t.get("renaissance") or {}).get("net_return")
        if er is not None and rr is not None:
            diff_pct = (er - rr) * 100
            winner = "启蒙科技领先" if diff_pct > 0 else ("文艺复兴科技领先" if diff_pct < 0 else "双方打平")
            lines.append(f"    · 今日胜负：{winner} {abs(diff_pct):.2f}%")

    if pk_next:
        n_sig = pk_next.get("signal_date", "")
        n_trd = pk_next.get("trade_date", "")
        if data.get("signal_locked"):
            dec_n = pk_next.get("decisions") or {}
            lines.append(f"  【明日正式盘前信号 {n_sig[4:]}→{n_trd[4:]}（🔒已留痕锁定）】")
            for key, name in (("enlightenment", "启蒙科技"), ("renaissance", "文艺复兴科技")):
                d_i = dec_n.get(key) or {}
                lines.append(f"    · {name:<6}：{d_i.get('market_state','?')} · {d_i.get('position','?')}（{d_i.get('state_reason','')}）")
        else:
            wr_num = _extract_num(bt.get("all_raw"))
            n10 = int(_extract_num(bt.get("next_10")))
            ren_pos, ren_why = _preview_renaissance_signal(wr_num)
            lines.append(f"  【明日信号前瞻 {n_sig[4:]}→{n_trd[4:]}（⏳等待晚间中证成份股锁定）】")
            lines.append(f"    · 文艺复兴科技：{ren_pos}（{ren_why}）")
            lines.append(f"    · 启蒙科技    ：全市场 C={n10} 只，待中证1000入选 G 值就绪后自动锁定并补发邮件")
    lines.append("")

    # ── 三、全市场选股回测与行业热度 ──
    lines.append("🎯 三、全市场选股回测与情绪")
    ca_t = _trend_str_bt(data, 'cold_alpha_raw')
    n08 = bt.get('next_08', '?')
    n10 = bt.get('next_10', '?')
    n12 = bt.get('next_12', '?')
    p10 = bt_prev.get('next_10', '?')
    lines.append(f"  10分主胜率：{wr} {wr_trend}  |  0.8分：{bt.get('acc_08_raw','?')}  |  1.2分：{bt.get('acc_12_raw','?')}")
    lines.append(f"  冷门胜率  ：{bt.get('nc_raw','?')}  |  冷门Alpha：{cold} {ca_t}  |  前三行业胜率：{bt.get('t3_raw','?')}")
    lines.append(f"  明日达标池：≥0.8分 {n08}只  |  ≥1.0分 {n10}只（昨日 {p10}只） |  ≥1.2分 {n12}只")
    lines.append("")

    rows_industry = data.get('bt_sheets', {}).get('industry_dist', {}).get('rows', [])
    if rows_industry:
        sorted_ind = sorted(rows_industry, key=lambda r: float(r.get('今日收益率', 0) or 0), reverse=True)
        lines.append("🏭 四、行业强弱分布")
        top_str = "  |  ".join(
            f"{r.get('行业名称','?')}({int(float(r.get('入选数量',0)))}只 {float(r.get('今日收益率',0))*100:+.2f}%)"
            for r in sorted_ind[:5]
        )
        bot_str = "  |  ".join(
            f"{r.get('行业名称','?')}({int(float(r.get('入选数量',0)))}只 {float(r.get('今日收益率',0))*100:+.2f}%)"
            for r in sorted_ind[-3:]
        )
        lines.append(f"  领涨 TOP5：{top_str}")
        lines.append(f"  偏弱 TOP3：{bot_str}")
        lines.append("")

    # ── 五、礼拜攻势（结仓 + 新建仓）──
    if wk_settle or wk:
        lines.append(f"💰 五、礼拜攻势（5日周期 · 结仓综合 {settle_str}）")
        if wk_settle:
            std = (wk_settle.get('standard') or {}).get('summary', [])
            total_stocks = sum(s.get('入选股票数', 0) for s in std)
            wrs = [_pct_from_str(s.get('策略胜率(>0%)', '')) for s in std if s.get('策略胜率(>0%)')]
            avg_wr = f"{sum(wrs)/len(wrs):.0f}%" if wrs else "?"
            lines.append(f"  D-5 结仓全市场：{total_stocks}只  平均胜率 {avg_wr}")
            top = (wk_settle.get('top_industries') or {}).get('summary', [])
            top_parts = [f"{s['策略分组']} {_pct_str(s.get('平均持仓回报', 0))}" for s in top[:3]]
            if top_parts:
                lines.append(f"  D-5 前三行业  ：{'  |  '.join(top_parts)}")
            cold_wk = (wk_settle.get('cold_industry') or {}).get('summary', [])
            cold_parts = [f"{s['策略分组']} {_pct_str(s.get('平均持仓回报', 0))}" for s in cold_wk[:3]]
            if cold_parts:
                lines.append(f"  D-5 冷门行业  ：{'  |  '.join(cold_parts)}")
        if wk:
            n_avail = (wk.get('meta') or {}).get('n_available', 0)
            std_new = (wk.get('standard') or {}).get('summary', [])
            parts = [f"{s['策略分组']} {s['入选股票数']}只" for s in std_new if s.get('入选股票数', 0) > 0]
            if parts:
                lines.append(f"  今日新建仓({n_avail}/5天)：{'  |  '.join(parts)}")
        lines.append("")

    # ── 六、系统研判与明日展望 ──
    outlook = _build_outlook_lines(data)
    if outlook:
        lines.append("🔮 六、系统综合研判与明日展望")
        lines.extend(outlook)
        lines.append("")

    # ── 七、AI 每日深度点评（已配置 LLM API 时自动生成）──
    ai_text = data.get("ai_analysis")
    ai_model = data.get("ai_model")
    if ai_text:
        lines.append(f"🤖 七、AI 每日深度点评（模型：{ai_model}）")
        for ln in ai_text.splitlines():
            lines.append(f"  {ln}" if ln.strip() else "")
        lines.append("")

    # ── 底栏 ──
    lines.append("═" * 72)
    notes = []
    if not ai_text and status_emoji != '❌':
        notes.append("* AI 每日深度点评未启用（在 /var/www/quant/.env 配置 LLM_API_KEY 或 DEEPSEEK_API_KEY 后自动生效）")
    if degraded:
        notes.append("* 爬虫降级至 Direct-IP 兜底（Chrome 未获取完整数据）")
    if elapsed > 300:
        notes.append(f"* 耗时 {elapsed:.0f}s，建议关注流水线性能")
    for n in notes:
        lines.append(n)
    lines.append(f"在线看板：https://example.com  |  量化分析系统 · {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")

    return "\n".join(lines)


def send_notification(success: bool, degraded: bool, data: dict, elapsed: float, error_type: str = ""):
    """流水线结束后发送邮件通知。"""
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_host = os.environ.get("SMTP_HOST", "smtp.qq.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))

    if not smtp_user or not smtp_pass:
        log.info("[通知] SMTP 未配置，跳过邮件通知")
        return

    notify_to = (os.environ.get("NOTIFY_EMAIL") or smtp_user).strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", notify_to):
        log.warning("[通知] SMTP 收件人未配置或格式无效，跳过邮件通知")
        return

    # 确定状态 emoji
    if not success:
        status_emoji = '❌'
    elif degraded:
        status_emoji = '⚠️'
    else:
        status_emoji = '✅'

    # 成功时自动调用 AI API 生成深度点评（未配置或超时自动跳过）
    if success and not data.get("ai_analysis"):
        try:
            try:
                from .ai_briefing import generate_ai_analysis
            except ImportError:
                from ai_briefing import generate_ai_analysis
            ai_text, ai_model = generate_ai_analysis(data)
            if ai_text:
                data["ai_analysis"] = ai_text
                data["ai_model"] = ai_model
        except Exception as exc:
            log.warning("[通知] AI 深度点评加载跳过: %s", exc)

    subject = _build_subject(data, status_emoji, error_type)
    body = _build_body(data, elapsed, status_emoji, degraded, error_type)

    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = smtp_user
        msg["To"] = notify_to
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as s:
            s.login(smtp_user, smtp_pass)
            s.send_message(msg)
        log.info(f"[通知] 邮件已发送至 {notify_to}")
        log.info(f"[通知] 标题: {subject}")
    except Exception as e:
        log.warning(f"[通知] 邮件发送失败: {e}")


def main():
    if not is_trading_day():
        date_str = datetime.datetime.now().strftime("%Y-%m-%d")
        log.info(f"[{date_str}] 非交易日，跳过。")
        return

    start = datetime.datetime.now()
    log.info(f"\n[{start.strftime('%Y-%m-%d %H:%M:%S')}] 开始量化流水线\n")

    success = True
    degraded = False
    error_type = None

    try:
        crawl_status = crawl_today()
        degraded = (crawl_status == "degraded")
        full_date = datetime.datetime.now().strftime("%Y%m%d")
    except Exception as e:
        error_msg = str(e)
        log.error(f"爬取失败: {error_msg}")
        success = False
        error_type = f"爬取失败 — {error_msg}"

    if success and not refresh_market_cache(full_date):
        log.error("SQLite market cache refresh failed; reports not started")
        success = False
        error_type = "SQLite market cache refresh failed"

    if success:
        try:
            run_backtest()
        except Exception as e:
            error_msg = str(e)
            log.error(f"回测失败: {error_msg}")
            success = False
            error_type = f"回测失败 — {error_msg}"

    if success:
        try:
            run_weekly()
        except Exception as e:
            error_msg = str(e)
            log.error(f"礼拜攻势失败: {error_msg}")
            success = False
            error_type = f"礼拜攻势失败 — {error_msg}"

    if success:
        refresh_index_cache(full_date)
        try:
            archive_session_inputs(full_date)
        except Exception as exc:
            success = False
            error_type = f"盘后归档失败: {exc}"
            log.exception(error_type)

    elapsed = (datetime.datetime.now() - start).total_seconds()
    data = _gather_email_data()

    log.info(f"\n流水线{'完成' if success else '异常'}！耗时 {elapsed:.0f}s")
    send_notification(success, degraded, data, elapsed, error_type or "")
    return 0 if success else 1  # 返回码供调用方（pipeline_wrapper）判断


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
