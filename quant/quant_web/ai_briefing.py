"""每日量化邮件 AI 自动分析模块。

支持任意 OpenAI 兼容 API（DeepSeek / OpenAI / 硅基流动 / 通义千问 / OpenRouter / 中转站）、
Anthropic Claude API 以及 Google Gemini API。未配置 Key 或请求异常时自动优雅降级，不影响发信。
"""
import json
import logging
import os
from typing import Optional
import requests

LOG = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是一名A股量化策略研究员，正在为交易员撰写每日收盘后的邮件核心点评。
要求：
1. 严禁编造任何未提供的数字、新闻或政策，所有结论必须基于给定的当日量化数据。
2. 语言精炼、直接给观点，不写客套话，不使用 Markdown 标题符号（#）或加粗星号（**），用纯文本序号排版，方便纯文本邮件阅读。
3. 严格按以下 3 部分输出，总字数控制在 280~420 字：
   【盘面定性】1 句话总结今日风格、量价与情绪特征。
   【深度拆解】2~3 点，结合指数上影/量能、胜率变化、达标池拥挤度（≥150过热/≤60冰点）、冷门Alpha与5日结仓盈亏，解释资金真实行为。
   【未来预判】明确给出明日（T+1）及未来 3~5 日的多空倾向、关键观察位/触发条件，并与「启蒙科技 / 文艺复兴科技」系统信号做对照。"""


def _read_dotenv_vars() -> dict:
    """兜底读取项目根目录 .env，方便无需重建容器即可生效。"""
    result = {}
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.isfile(env_path):
        return result
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v:
                    result[k] = v
    except OSError:
        pass
    return result


def resolve_llm_config(env: Optional[dict] = None) -> Optional[dict]:
    """从环境变量（及 .env 兜底）解析 LLM 配置；未配置任何 Key 时返回 None。"""
    if env is not None:
        src = env
    else:
        src = _read_dotenv_vars()
        src.update({k: v for k, v in os.environ.items() if v})
    provider = (src.get("LLM_PROVIDER") or "").strip().lower()
    api_key = (src.get("LLM_API_KEY") or "").strip()
    base_url = (src.get("LLM_BASE_URL") or "").strip().rstrip("/")
    model = (src.get("LLM_MODEL") or "").strip()

    if not api_key:
        for env_name, p_name, default_url, default_model in (
            ("DEEPSEEK_API_KEY", "openai_compat", "https://api.deepseek.com/v1", "deepseek-chat"),
            ("OPENAI_API_KEY", "openai_compat", "https://api.openai.com/v1", "gpt-4o-mini"),
            ("ANTHROPIC_API_KEY", "anthropic", "https://api.anthropic.com", "claude-sonnet-4-5"),
            ("GEMINI_API_KEY", "gemini", "https://generativelanguage.googleapis.com", "gemini-2.5-flash"),
        ):
            val = (src.get(env_name) or "").strip()
            if val:
                api_key = val
                provider = provider or p_name
                base_url = base_url or default_url
                model = model or default_model
                break

    if not api_key:
        return None

    if not provider:
        if "anthropic" in base_url:
            provider = "anthropic"
        elif "generativelanguage.googleapis.com" in base_url:
            provider = "gemini"
        else:
            provider = "openai_compat"

    if not base_url:
        base_url = {
            "anthropic": "https://api.anthropic.com",
            "gemini": "https://generativelanguage.googleapis.com",
        }.get(provider, "https://api.deepseek.com/v1")

    if not model:
        model = {
            "anthropic": "claude-sonnet-4-5",
            "gemini": "gemini-2.5-flash",
        }.get(provider, "deepseek-chat")

    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "timeout": int(src.get("LLM_TIMEOUT") or 25),
    }


def _build_compact_context(data: dict) -> dict:
    """将 _gather_email_data() 精简为适合 LLM 阅读的结构化上下文。"""
    bt = data.get("bt") or {}
    bt_prev = data.get("bt_prev") or {}
    ind_rows = (data.get("bt_sheets") or {}).get("industry_dist", {}).get("rows", [])
    sorted_ind = sorted(ind_rows, key=lambda r: float(r.get("今日收益率", 0) or 0), reverse=True)
    top5 = [
        {"行业": r.get("行业名称"), "只数": int(float(r.get("入选数量", 0))), "涨跌幅%": round(float(r.get("今日收益率", 0)) * 100, 2)}
        for r in sorted_ind[:5]
    ]
    bot3 = [
        {"行业": r.get("行业名称"), "只数": int(float(r.get("入选数量", 0))), "涨跌幅%": round(float(r.get("今日收益率", 0)) * 100, 2)}
        for r in sorted_ind[-3:]
    ]

    pk_today = data.get("pk_today") or {}
    pk_next = data.get("pk_next") or {}
    wk_settle = data.get("wk_settle") or {}
    std_settle = (wk_settle.get("standard") or {}).get("summary", [])

    return {
        "日期": data.get("today_full"),
        "核心指数": {
            v["label"]: {
                "收盘": round(v["close"], 2),
                "全天%": round(v["pct_chg"], 2),
                "日内开到收%": round(v["intraday_pct"], 2),
                "振幅%": round(v["amp_pct"], 2),
                "上影%": round(v["upper_shadow_pct"], 2),
                "量能变化%": round(v["vol_chg_pct"], 1) if v.get("vol_chg_pct") is not None else None,
            }
            for v in (data.get("indices") or {}).values()
        },
        "全市场回测": {
            "今日10分胜率": bt.get("all_raw"),
            "昨日10分胜率": bt_prev.get("all_raw"),
            "今日冷门胜率": bt.get("nc_raw"),
            "今日冷门Alpha": bt.get("cold_alpha_raw"),
            "昨日冷门Alpha": bt_prev.get("cold_alpha_raw"),
            "明日达标数_10分": bt.get("next_10"),
            "昨日达标数_10分": bt_prev.get("next_10"),
            "明日达标数_08分": bt.get("next_08"),
            "明日达标数_12分": bt.get("next_12"),
        },
        "行业强弱": {"领涨TOP5": top5, "偏弱TOP3": bot3},
        "双策略今日结算": {
            "交易日": pk_today.get("trade_date"),
            "中证1000日内%": round(pk_today["index_return"] * 100, 2) if pk_today.get("index_return") is not None else None,
            "启蒙科技": {
                "信号": ((pk_today.get("decisions") or {}).get("enlightenment") or {}).get("position"),
                "净收益%": round(((pk_today.get("results") or {}).get("enlightenment") or {}).get("net_return", 0) * 100, 2),
                "净值": round(((pk_today.get("results") or {}).get("enlightenment") or {}).get("nav", 0), 4),
            } if pk_today else None,
            "文艺复兴科技": {
                "信号": ((pk_today.get("decisions") or {}).get("renaissance") or {}).get("position"),
                "净收益%": round(((pk_today.get("results") or {}).get("renaissance") or {}).get("net_return", 0) * 100, 2),
                "净值": round(((pk_today.get("results") or {}).get("renaissance") or {}).get("nav", 0), 4),
            } if pk_today else None,
        },
        "明日盘前信号状态": {
            "已锁定": bool(data.get("signal_locked")),
            "启蒙科技": (pk_next.get("decisions") or {}).get("enlightenment") if data.get("signal_locked") else "待晚间中证1000成份股G值锁定",
            "文艺复兴科技": (pk_next.get("decisions") or {}).get("renaissance") if data.get("signal_locked") else "按今日全市场胜率可前瞻推演",
        },
        "礼拜攻势D5结仓": [
            {"分组": s.get("策略分组"), "只数": s.get("入选股票数"), "胜率": s.get("策略胜率(>0%)"), "均回报": s.get("平均持仓回报")}
            for s in std_settle[:3]
        ],
    }


def _call_openai_compat(cfg: dict, user_prompt: str) -> str:
    url = f"{cfg['base_url']}/chat/completions"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
        json={
            "model": cfg["model"],
            "temperature": 0.3,
            "max_tokens": 700,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        },
        timeout=cfg["timeout"],
    )
    resp.raise_for_status()
    payload = resp.json()
    return (payload["choices"][0]["message"]["content"] or "").strip()


def _call_anthropic(cfg: dict, user_prompt: str) -> str:
    url = f"{cfg['base_url']}/v1/messages"
    resp = requests.post(
        url,
        headers={
            "x-api-key": cfg["api_key"],
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        json={
            "model": cfg["model"],
            "max_tokens": 700,
            "temperature": 0.3,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        },
        timeout=cfg["timeout"],
    )
    resp.raise_for_status()
    blocks = resp.json().get("content") or []
    return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


def _call_gemini(cfg: dict, user_prompt: str) -> str:
    url = f"{cfg['base_url']}/v1beta/models/{cfg['model']}:generateContent"
    resp = requests.post(
        url,
        params={"key": cfg["api_key"]},
        headers={"Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": 700},
        },
        timeout=cfg["timeout"],
    )
    resp.raise_for_status()
    cands = resp.json().get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    return "".join(p.get("text", "") for p in parts).strip()


def generate_ai_analysis(data: dict, env: Optional[dict] = None) -> tuple[Optional[str], Optional[str]]:
    """生成每日 AI 市场分析与展望。

    Returns:
        (analysis_text, model_label) — 未配置或失败时返回 (None, None)。
    """
    cfg = resolve_llm_config(env)
    if not cfg:
        return None, None
    ctx = _build_compact_context(data)
    user_prompt = "以下是今日A股量化系统实盘数据，请按要求输出简明研判与未来预判：\n" + json.dumps(ctx, ensure_ascii=False)
    try:
        provider = cfg["provider"]
        if provider == "anthropic":
            text = _call_anthropic(cfg, user_prompt)
        elif provider == "gemini":
            text = _call_gemini(cfg, user_prompt)
        else:
            text = _call_openai_compat(cfg, user_prompt)
        if not text:
            return None, None
        return text, cfg["model"]
    except Exception as exc:
        LOG.warning("[AI分析] 调用失败（已自动降级为规则研判）: %s", exc)
        return None, None
