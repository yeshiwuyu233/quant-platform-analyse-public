<div align="center">

# Quant Platform Analyse · A 股量化研究与模拟执行平台源码快照

**覆盖点时成分选股、中金所股指期货择时、实盘规则模拟执行与开盘前信号审计的脱敏源码快照**

[English](README.md) · **简体中文**

[![Market](https://img.shields.io/badge/市场-中国A股_%26_中金所期货-1B365D?style=flat-square)](#项目概览)
[![Stack](https://img.shields.io/badge/技术栈-Python_%2B_Flask_%2B_Pandas-2A7B88?style=flat-square)](quant/quant_web/requirements.txt)
[![Audit](https://img.shields.io/badge/留痕校验-追加式日志_%2B_双文件_SHA--256-C8962E?style=flat-square)](#核心模块总览)
[![Status](https://img.shields.io/badge/范围-脱敏审阅源码快照-64748B?style=flat-square)](#权利说明免责声明与作者)

[项目概览](#项目概览) · [执行约束示例](#执行约束示例) · [系统架构](#系统架构) · [核心模块](#核心模块总览) · [目录结构](#仓库目录结构)

</div>

---

> [!IMPORTANT]
> **范围与权利说明**
> 本仓库为用于代码审阅与作品展示的**脱敏研究源码快照**。原始行情数据、实盘信号记录、账号密钥、站点入口、基础设施与部署配置均已刻意剥离，**不作为独立生产环境直接部署运行**。本仓库原创代码保留版权、仅公开供作品审阅；所依赖的第三方库与材料沿用各自许可条款。

## 项目概览

**Quant Platform Analyse** 沉淀了一套面向 A 股多策略研究与复盘平台的底层工程模块，核心围绕**点时严谨性（Point-in-Time）**与**贴近实盘的执行仿真**展开：集成中证指数点时成分股筛选、基于市场宽度与成分准确率的六态日频择时（含中金所 `IF` / `IC` / `IM` 真实期货合约回放）、除权除息与涨跌停收益校正，以及基于追加式日志与双独立文件 SHA-256 校验的开盘前信号留痕机制。

---

## 执行约束示例

在 [`quant/quant_web/execution_backtest.py`](quant/quant_web/execution_backtest.py) 中，`Ledger.capacity()` 在成交前会依次校验停牌状态、涨跌停边界与集合竞价流动性。当买入信号遇到一字涨停（`quote.open >= quote.upper`）时，引擎拒绝虚构成交，并将拒单原样记入账本：

```python
# 当 side > 0 且 reference >= quote.upper 时，Ledger.capacity() 返回 (None, 0, "limit_up")
# Ledger.order() 将未成交记录写入 Ledger.orders，并在 execution_stats["reasons"] 中汇总：
{
    "date": "20260610", "code": "601128.SH", "signal_date": "20260609",
    "phase": "open", "side": "buy", "requested": 1000, "filled": 0,
    "reference": Decimal("..."), "price": None, "fee": Decimal("0"),
    "reason": "limit_up",
}
```

同样，[`quant/quant_web/return_adjuster.py`](quant/quant_web/return_adjuster.py) 会基于交易所盘前除权参考价（`stock_bars.csv`）校正除权除息日的虚假跌幅，并将已知停牌日标记为缺失而非零收益。

---

## 系统架构

```mermaid
flowchart LR
  subgraph Ingest["1. 多源数据采集与存储"]
    SPIDER["daily_spider.py<br/>collect_execution_*"]
    CONST["refresh_constituents.py<br/>trading_calendar.py"]
    STORE["market_store.py<br/>db_service.py · data_service.py"]
  end

  subgraph Research["2. 选股、择时与策略回测"]
    SCREEN["constituent_screen.py<br/>batch_backtest.py · batch_weekly.py"]
    TIMING["constituent_timing.py<br/>live_timing.py · strategy_comparison.py"]
    ADJ["return_adjuster.py<br/>（除权除息与涨跌停状态校正）"]
  end

  subgraph Execution["3. 模拟执行回放与信号审计"]
    EXEC["execution_backtest.py<br/>execution_lab.py · comparison_execution.py"]
    AUDIT["signal_audit.py · signal_proof.py<br/>（追加式日志与双文件 SHA-256 校验）"]
  end

  subgraph Surface["4. 可视化报表与 AI 简报"]
    UI["templates/ · static/<br/>（交互式择时与执行对比视图）"]
    AI["ai_briefing.py<br/>（多模型 LLM 每日研报摘要）"]
  end

  SPIDER --> STORE
  CONST --> STORE
  STORE --> ADJ
  ADJ --> SCREEN
  ADJ --> TIMING
  SCREEN --> EXEC
  TIMING --> EXEC
  TIMING --> AUDIT
  EXEC --> UI
  SCREEN --> AI
```

---

## 核心模块总览

全部核心源码位于 [`quant/quant_web/`](quant/quant_web/) 目录下：

| 子系统 | 核心文件 | 功能职责 |
| :--- | :--- | :--- |
| **点时成分筛选与六态择时** | `constituent_screen.py`, `constituent_timing.py`, `live_timing.py`, `refresh_constituents.py` | 基于发布日归档的官方中证指数成分股进行点时选股；结合成分股准确率与市场宽度构建六态日频择时，同步计算现货指数曲线与中金所 `IF` / `IC` / `IM` 期货合约回放。 |
| **批量复盘与双轨策略对比** | `batch_backtest.py`, `batch_weekly.py`, `strategy_comparison.py`, `strategy_settings.py` | 连续交易日批量复盘、前向视角 `T → T+1..T+5` 周度选股验证（全市场标准策略 + 冷门行业双轨制），以及多 Worker 共享的版本化策略参数管理。 |
| **真实规则模拟执行引擎** | `execution_backtest.py`, `execution_lab.py`, `run_execution_backtest.py`, `comparison_execution.py`, `return_adjuster.py` | 结合除权除息校正、涨跌停可交易性约束、历史停复牌状态与股指期货合约到期换月规则，回放策略在真实市场约束下的可执行收益。 |
| **盘前信号留痕与文件校验** | `signal_audit.py`, `signal_proof.py` | 写入追加式日志（`signal_times.csv`）与单日信号 JSON 文件（`signals/<date>.json`），回放时核验两个独立文件 SHA-256（行情 CSV 摘要 `market_csv_sha256` 与信号文件 `sha256`）、记录的 `Asia/Shanghai` 盘前时间窗（前日 `15:00` 至次日 `09:15`）及一致的 `strategy_settings`。*（属内部文件完整性校验；若主张第三方可验证盘前存证，需另附外部权威时间戳。）* |
| **多源采集与规范存储** | `build_execution_public.py`, `collect_execution_{cffex,eastmoney,public,sina}.py`, `prepare_execution_{futures,stocks}.py`, `market_store.py`, `db_service.py`, `data_service.py`, `migrate_market_xlsx_to_csv.py`, `validate_market_csv.py` | 整合中金所、BaoStock、东方财富、新浪财经与 Tushare 公开行情及分红停牌数据；支持工作簿到规范 CSV 迁移、SQLite 缓存刷新与数据一致性校验。 |
| **定时流水线与并发控制** | `run_pipeline.py`, `today_update.py`, `refresh_market_cache.py`, `trading_calendar.py`, `report_paths.py`, `xlsx_lock.py` | 面向定时任务的每日全链路调度，通过文件锁（`fcntl`）串行化手动更新、文件上传与定时任务，避免并发读写冲突。 |
| **前端交互与 AI 简报** | `templates/*.html`, `static/*.js`, `ai_briefing.py` | 提供择时回测、成分股择时与执行对比交互界面；支持 OpenAI 兼容接口、Anthropic Claude 与 Google Gemini 的每日 AI 简报分析（异常时优雅降级）。 |

---

## 核心工程亮点

- **严格点时防前视设计：** 成分股名单按官方发布日期独立缓存（`refresh_constituents.py`）；`signal_proof.py` 仅在追加式日志（`signal_times.csv`）、原始行情 CSV 与信号 JSON 的双独立 SHA-256、记录的盘前时间窗（`15:00` 至 `09:15`）以及 `strategy_settings` 全部匹配时才回放归档决策。
- **贴近真实市场的执行摩擦建模：** 完整处理 A 股除权除息收益偏差、一字涨跌停无法成交、停复牌约束以及中金所股指期货合约切换与结算参数。
- **并发安全的日常调度机制：** 策略配置更新、工作簿写入与一键日常刷新均通过原子替换和文件锁保护，保障多进程环境下的状态一致。

---

## 仓库目录结构

```text
quant-platform-analyse-public/
├── README.md                                  # 英文说明文档
├── README.zh-CN.md                            # 中文说明文档（本文件）
└── quant/
    └── quant_web/
        ├── requirements.txt                   # 核心 Python 依赖清单（Flask、Pandas、NumPy、AkShare 等）
        ├── constituent_*.py / live_timing.py  # 点时成分筛选与六态中金所期货择时
        ├── batch_*.py / strategy_*.py         # 日度/周度批量回测与多策略横向对比
        ├── *execution*.py / return_adjuster.py# 实盘规则执行回放与除权/涨跌停校正
        ├── signal_audit.py / signal_proof.py  # 追加式盘前日志与双文件 SHA-256 校验
        ├── market_*.py / *_service.py         # 规范 CSV / SQLite 存储引擎与校验工具
        ├── run_pipeline.py / today_update.py  # 每日自动化数据与回测流水线
        ├── ai_briefing.py                     # 多模型 LLM 每日分析简报模块
        ├── static/                            # 前端图表主题、时间轴控件与对比脚本
        └── templates/                         # Jinja2 HTML 报表与看板模板
```

---

## 权利说明、免责声明与作者

- **快照边界：** 数据库文件、行情数据、在线入口、密钥及部署脚本均已从本公开仓库中移除。
- **版权与权利范围：** 本仓库原创代码保留全部版权，仅公开供作品与技术审阅（未授予开源再分发许可）；第三方依赖库与材料沿用各自许可条款。
- **研究用途：** 本仓库仅用于量化工程架构与研究方法交流，不构成任何投资建议或实盘交易系统。
- **作者：** 奚晨皓（NYU Stern 量化金融理学硕士在读）。
