<div align="center">

# Quant Platform Analyse

**Sanitized Research Source Snapshot for China A-Share Stock Selection, CFFEX Futures Timing, Simulated Execution & Signal Auditing**

**English** · [简体中文](README.zh-CN.md)

[![Market](https://img.shields.io/badge/Market-China_A--Shares_%26_CFFEX-1B365D?style=flat-square)](#overview)
[![Stack](https://img.shields.io/badge/Stack-Python_%2B_Flask_%2B_Pandas-2A7B88?style=flat-square)](quant/quant_web/requirements.txt)
[![Audit](https://img.shields.io/badge/Audit-Dual_SHA--256_Journal-C8962E?style=flat-square)](#core-modules)
[![Status](https://img.shields.io/badge/Scope-Sanitized_Research_Snapshot-64748B?style=flat-square)](#scope--sanitization-notice)

[Overview](#overview) · [System Architecture](#system-architecture) · [Core Modules](#core-modules) · [Engineering Highlights](#engineering-highlights) · [Repository Structure](#repository-structure)

</div>

---

> [!IMPORTANT]
> **Scope & Sanitization Notice**
> This repository is a **sanitized research source snapshot** extracted for code inspection and methodological review. Proprietary market datasets, live trading signals, credentials, web entry points, infrastructure, and deployment configurations are intentionally excluded. It is **not** a standalone production deployment.

## Overview

**Quant Platform Analyse** encapsulates the core quantitative research, execution-replay, and daily pipeline modules powering an A-share multi-strategy analytics workbench. The codebase emphasizes point-in-time integrity and institutional execution realism—combining constituent-level screening, six-state index-timing with actual CFFEX futures (`IF` / `IC` / `IM`) contract replay, corporate-action and price-limit return adjustments, and an append-only pre-open signal audit journal.

---

## System Architecture

```mermaid
flowchart LR
  subgraph Ingest["1. Data Ingestion & Caching"]
    SPIDER["daily_spider.py<br/>collect_execution_*"]
    CONST["refresh_constituents.py<br/>trading_calendar.py"]
    STORE["market_store.py<br/>db_service.py · data_service.py"]
  end

  subgraph Research["2. Screening, Timing & Backtesting"]
    SCREEN["constituent_screen.py<br/>batch_backtest.py · batch_weekly.py"]
    TIMING["constituent_timing.py<br/>live_timing.py · strategy_comparison.py"]
    ADJ["return_adjuster.py<br/>(Corporate Actions & Price Limits)"]
  end

  subgraph Execution["3. Execution Replay & Audit"]
    EXEC["execution_backtest.py<br/>execution_lab.py · comparison_execution.py"]
    AUDIT["signal_audit.py · signal_proof.py<br/>(Append-Only Dual SHA-256 Journal)"]
  end

  subgraph Surface["4. Analytics UI & Briefing"]
    UI["templates/ · static/<br/>(Interactive Charts & Comparisons)"]
    AI["ai_briefing.py<br/>(Multi-Provider LLM Summary)"]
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

## Core Modules

All source files reside under [`quant/quant_web/`](quant/quant_web/).

| Subsystem | Key Modules | Responsibility |
| :--- | :--- | :--- |
| **Point-in-Time Screening & Timing** | `constituent_screen.py`, `constituent_timing.py`, `live_timing.py`, `refresh_constituents.py` | Point-in-time CSI constituent membership screening and six-state daily timing replay covering both spot indices and actual CFFEX (`IF` / `IC` / `IM`) futures contracts. |
| **Batch Backtest & Strategy Comparison** | `batch_backtest.py`, `batch_weekly.py`, `strategy_comparison.py`, `strategy_settings.py` | Consecutive-day market review generation, forward `T → T+1..T+5` weekly strategy evaluation (broad market + cold-sector dual track), and versioned shared strategy parameters. |
| **Simulated Execution & Adjustments** | `execution_backtest.py`, `execution_lab.py`, `run_execution_backtest.py`, `comparison_execution.py`, `return_adjuster.py` | Exchange-contract execution replay with corporate-action return adjustment, limit-up/limit-down tradability checks, suspension handling, and contract rollover rules. |
| **Immutable Signal Audit** | `signal_audit.py`, `signal_proof.py` | Append-only pre-open signal journal (`signal_times.csv`) paired with immutable per-day signal JSON artifacts verified via dual independent SHA-256 hashes. |
| **Data Ingestion & Storage** | `build_execution_public.py`, `collect_execution_{cffex,eastmoney,public,sina}.py`, `prepare_execution_{futures,stocks}.py`, `market_store.py`, `db_service.py`, `data_service.py`, `migrate_market_xlsx_to_csv.py`, `validate_market_csv.py` | Multi-source public market data collection (CFFEX, BaoStock, Eastmoney, Sina, Tushare), Excel-to-canonical-CSV migration, SQLite caching, and workbook/CSV validation. |
| **Pipeline & Daily Orchestration** | `run_pipeline.py`, `today_update.py`, `refresh_market_cache.py`, `trading_calendar.py`, `report_paths.py`, `xlsx_lock.py` | Serialized daily scheduled pipeline with file locking, exchange session calendars, and cache refresh routines. |
| **Interactive Views & AI Briefing** | `templates/*.html`, `static/*.js`, `ai_briefing.py` | Interactive timing, constituent, and execution comparison views plus an optional LLM daily briefing engine (OpenAI-compatible, Anthropic Claude, and Google Gemini APIs with graceful fallback). |

---

## Engineering Highlights

- **Strict Point-in-Time Discipline:** Constituent pools (`refresh_constituents.py`) are cached under their official publication dates, and `signal_audit.py` enforces pre-open timestamp verification against an append-only hash-chained journal.
- **Realistic A-Share & Futures Friction:** `return_adjuster.py` and `constituent_timing.py` account for dividend/corporate-action adjustments, daily price-limit lockups, stock suspensions, and CFFEX contract expiry/selection.
- **Concurrency-Safe Daily Operations:** `today_update.py`, `strategy_settings.py`, and `xlsx_lock.py` coordinate atomic file writes and file locks (`fcntl`) across scheduled pipelines and web workers.

---

## Repository Structure

```text
quant-platform-analyse-public/
├── README.md                                  # English overview (this file)
├── README.zh-CN.md                            # Simplified Chinese documentation
└── quant/
    └── quant_web/
        ├── requirements.txt                   # Core Python dependencies (Flask, Pandas, NumPy, AkShare, etc.)
        ├── constituent_*.py / live_timing.py  # Point-in-time screening & 6-state CFFEX timing
        ├── batch_*.py / strategy_*.py         # Daily/weekly backtests & strategy comparison
        ├── *execution*.py / return_adjuster.py# Simulated execution replay & corporate-action adjustments
        ├── signal_audit.py / signal_proof.py  # Immutable pre-open SHA-256 signal audit trail
        ├── market_*.py / *_service.py         # Canonical CSV / SQLite storage & validation
        ├── run_pipeline.py / today_update.py  # Scheduled daily refresh pipeline
        ├── ai_briefing.py                     # Multi-provider LLM daily analysis module
        ├── static/                            # Frontend chart themes, time controls & comparison views
        └── templates/                         # Jinja2 HTML templates for timing & execution reports
```

---

## Disclaimer & Scope

- **Non-Deployment Snapshot:** Database files, raw market feeds, live site entry points, secrets, and deployment manifests are excluded by design.
- **Research Only:** Provided strictly for quantitative engineering and methodological reference. Nothing in this repository constitutes investment advice or a live trading system.
- **Author:** Chenhao Xi (NYU Stern MS in Quantitative Finance).
