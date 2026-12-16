"""Helpers for locating generated backtest and weekly report files."""
from __future__ import annotations

import glob
import os
import re
from typing import Iterable

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS_DIR = os.path.join(PROJECT_ROOT, "reports")
LEGACY_REPORT_YEAR = "2026"


def full_report_date(path: str) -> str | None:
    """Return a full date from an 8-digit filename or a legacy 2026 MMDD name."""
    name = os.path.basename(path)
    if re.match(r"^20\d{6}", name):
        return name[:8]
    if re.match(r"^\d{4}", name):
        return LEGACY_REPORT_YEAR + name[:4]
    return None


def report_date_prefix(full_date: str) -> str:
    """Preserve existing 2026 report names; future years use YYYYMMDD."""
    if re.fullmatch(r"\d{4}", full_date):
        return full_date
    if not re.fullmatch(r"20\d{6}", full_date):
        raise ValueError(f"report date must be YYYYMMDD: {full_date!r}")
    return full_date[4:] if full_date.startswith(LEGACY_REPORT_YEAR) else full_date


def ensure_reports_dir() -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    return REPORTS_DIR


def _dedupe(paths: Iterable[str]) -> list[str]:
    by_name: dict[str, str] = {}
    for path in paths:
        base = os.path.basename(path)
        existing = by_name.get(base)
        if existing and os.path.getmtime(existing) >= os.path.getmtime(path):
            continue
        by_name[base] = path
    return list(by_name.values())


def glob_reports(pattern: str) -> list[str]:
    """Return matching report files from reports/ and legacy root paths."""
    report_matches = glob.glob(os.path.join(REPORTS_DIR, pattern))
    legacy_matches = glob.glob(os.path.join(PROJECT_ROOT, pattern))
    return sorted(_dedupe(sorted(report_matches) + sorted(legacy_matches)))


def latest_report(pattern: str) -> str | None:
    files = glob_reports(pattern)
    return max(files, key=os.path.getmtime) if files else None


def resolve_report(filename: str) -> str:
    """Resolve a report filename for reading, preferring reports/."""
    report_path = os.path.join(REPORTS_DIR, filename)
    if os.path.exists(report_path):
        return report_path
    return os.path.join(PROJECT_ROOT, filename)


def output_report(filename: str) -> str:
    """Return the canonical path for newly generated reports."""
    return os.path.join(ensure_reports_dir(), filename)
