"""Daily stock selection using point-in-time CSI membership."""

import json
import math
import re
from pathlib import Path

try:
    from . import data_service, db_service, return_adjuster
    from .batch_backtest import extract_ret
except ImportError:
    import data_service
    import db_service
    import return_adjuster
    from batch_backtest import extract_ret


INDEX_POOLS = {'000300': ('沪深300', 300), '000905': ('中证500', 500), '000852': ('中证1000', 1000)}
CACHE_ROOT = Path(__file__).resolve().parent.parent / 'index_cache'
HISTORY_PATH = CACHE_ROOT / 'constituents_history.json'
DAILY_DIRECTORY = CACHE_ROOT / 'constituents'


def validate_members(members):
    """Reject incomplete or duplicate codes and cross-index overlap."""
    if members.keys() != INDEX_POOLS.keys():
        raise ValueError('成份股文件必须覆盖三个指数')
    normalized = {}
    for pool, (_, size) in INDEX_POOLS.items():
        codes = members[pool]
        if (len(codes) != size or len(set(codes)) != size
                or any(not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code) for code in codes)):
            raise ValueError(f'{pool} 成份股不完整、重复或格式错误')
        normalized[pool] = frozenset(codes)
    if len(frozenset().union(*normalized.values())) != sum(map(len, normalized.values())):
        raise ValueError('三个指数的成份股名单有重叠')
    return normalized


def _memberships(dates):
    memberships = {}
    if HISTORY_PATH.exists():
        document = json.loads(HISTORY_PATH.read_text(encoding='utf-8'))
        last_end = ''
        for period in document['periods']:
            start, end = period['start'], period['end']
            if not last_end < start <= end:
                raise ValueError('成份股历史覆盖日期重叠或颠倒')
            members = validate_members(period['members'])
            memberships.update((date, members) for date in dates if start <= date <= end)
            last_end = end
    for date in dates:
        file = DAILY_DIRECTORY / f'{date}.json'
        if date in memberships or not file.exists():
            continue
        snapshot = json.loads(file.read_text(encoding='utf-8'))
        if snapshot['date'] != date:
            raise ValueError('成份股快照日期与文件名不同')
        memberships[date] = validate_members(snapshot['members'])
    return memberships


def _market_rows(conn, date, next_date):
    # Look up next-session returns only for stocks that might qualify.
    return conn.execute('''
        SELECT s.code, s.name, s.accuracy, s.indicator, n.indicator_history
        FROM market_snapshot AS s
        LEFT JOIN market_snapshot AS n ON n.trade_date = ? AND n.code = s.code
          AND (
            (s.accuracy > 0.60 AND s.indicator > 1.0)
            OR typeof(s.accuracy) IN ('text', 'blob')
            OR typeof(s.indicator) IN ('text', 'blob')
          )
        WHERE s.trade_date = ? ORDER BY s.code
        ''', (db_service._stored_date(next_date) if next_date else None, db_service._stored_date(date)))


def _selection(conn, date, next_date, members):
    owner = {code: pool for pool, codes in members.items() for code in codes}
    picks = {pool: [] for pool in INDEX_POOLS}
    covered_codes = {pool: set() for pool in INDEX_POOLS}
    for code, name, accuracy, indicator, history in _market_rows(conn, date, next_date):
        pool = owner.get(code)
        if pool is None:
            continue
        try:
            accuracy = float(accuracy)
            indicator = float(indicator)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(accuracy) and math.isfinite(indicator)):
            continue
        covered_codes[pool].add(code)
        if accuracy > 0.60 and indicator > 1.0:
            raw_result = extract_ret(history)
            raw_pct = None if raw_result != raw_result else raw_result
            adj_pct, adjusted, reason = return_adjuster.adjust_return_pct(next_date, code, raw_pct)
            picks[pool].append({
                'code': code, 'name': name, 'accuracy': accuracy * 100,
                'indicator': indicator, 'return_pct': adj_pct,
                'raw_return_pct': raw_pct, 'return_adjusted': adjusted,
                'adjust_reason': reason,
            })
    coverage = {
        pool: return_adjuster.coverage_summary(members[pool], covered_codes[pool])
        for pool in INDEX_POOLS
    }
    return picks, coverage


def _stats(stocks, coverage):
    valid = [stock['return_pct'] for stock in stocks if stock['return_pct'] is not None]
    wins = sum(result >= 0 for result in valid)
    strict_wins = sum(result > 0 for result in valid)
    flat = sum(result == 0 for result in valid)
    adjusted_count = sum(1 for stock in stocks if stock.get('return_adjusted'))
    return {
        'count': len(stocks),
        'covered': coverage['covered'],
        'index_size': coverage['index_size'],
        'coverage_pct': coverage['coverage_pct'],
        'star_board_total': coverage['star_board_total'],
        'star_board_covered': coverage['star_board_covered'],
        'valid': len(valid),
        'wins': wins,
        'strict_wins': strict_wins,
        'flat': flat,
        'adjusted_count': adjusted_count,
        'win_rate': wins / len(valid) * 100 if valid else None,
        'strict_win_rate': strict_wins / len(valid) * 100 if valid else None,
    }


def screen_history(pool=None, detail_date=None, today=None):
    """Return ascending daily signals and the chosen day's selected stocks."""
    dates = db_service.get_market_dates()
    if not dates:
        return [], None
    today = today or data_service._shanghai_today()
    sessions = data_service._get_exchange_sessions(today)
    next_sessions = dict(zip(sessions, sessions[1:]))
    dates = [date for date in dates if date <= today]
    memberships = _memberships(dates)
    available = set(dates)
    rows, detail = [], None
    detail_date = detail_date or max(memberships, default=None)
    conn = db_service.get_db()
    try:
        conn.execute('BEGIN')
        stored_dates = {row[0] for row in conn.execute('SELECT DISTINCT trade_date FROM market_snapshot')}
        for date in dates:
            next_date = next_sessions.get(date)
            row = {'date': date, 'next_date': next_date, 'pools': None}
            if date in memberships and db_service._stored_date(date) in stored_dates:
                picks, covered = _selection(conn, date, next_date if next_date in available else None, memberships[date])
                row['pools'] = {key: _stats(stocks, covered[key]) for key, stocks in picks.items()}
                if pool and date == detail_date:
                    detail = picks[pool]
            rows.append(row)
    finally:
        conn.close()
    return rows, detail
