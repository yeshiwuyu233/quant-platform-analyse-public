"""Cache the official CSI constituent files under their own publication dates."""

import json
import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

try:
    from .constituent_screen import DAILY_DIRECTORY, INDEX_POOLS, validate_members
except ImportError:
    from constituent_screen import DAILY_DIRECTORY, INDEX_POOLS, validate_members


LOG = logging.getLogger(__name__)
SOURCE = 'https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/'
EXCHANGES = {'Shanghai Stock Exchange': 'SH', 'Shenzhen Stock Exchange': 'SZ', 'Beijing Stock Exchange': 'BJ'}


def _fetch_pool(pool, expected_date):
    import xlrd

    hour = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d%H')
    for version in (hour, expected_date):
        request = Request(f'{SOURCE}{pool}cons.xls?v={version}', headers={
            'User-Agent': 'Mozilla/5.0',
            'Accept': 'application/vnd.ms-excel,*/*',
        })
        try:
            with urlopen(request, timeout=18) as response:
                content = response.read(512_001)
            break
        except OSError as exc:
            if version == expected_date:
                raise OSError(f'{pool} 成份股下载失败：{exc}') from exc
    if len(content) > 512_000:
        raise ValueError(f'{pool} 成份股文件超过预期大小')
    sheet = xlrd.open_workbook(file_contents=content).sheet_by_index(0)
    rows = [sheet.row_values(row) for row in range(1, sheet.nrows)]
    dates = {row[0] for row in rows}
    if len(dates) != 1 or {row[1] for row in rows} != {pool}:
        raise ValueError(f'{pool} 成份股文件日期或指数代码不一致')
    date = dates.pop()
    if not re.fullmatch(r'20\d{6}', date):
        raise ValueError(f'{pool} 成份股文件日期无效')
    return date, [f'{row[4]}.{EXCHANGES[row[8]]}' for row in rows]


def refresh(expected_date):
    """Publish one complete snapshot and leave existing dates intact on errors."""
    cached = DAILY_DIRECTORY / f'{expected_date}.json'
    try:
        snapshot = json.loads(cached.read_text(encoding='utf-8'))
        if snapshot['date'] == expected_date:
            validate_members(snapshot['members'])
            LOG.info('%s 的三个指数成份股名单已在缓存中', expected_date)
            return True
    except (OSError, KeyError, TypeError, ValueError):
        pass
    try:
        with ThreadPoolExecutor(max_workers=len(INDEX_POOLS)) as executor:
            futures = {code: executor.submit(_fetch_pool, code, expected_date) for code in INDEX_POOLS}
            files = {code: future.result() for code, future in futures.items()}
        dates = {date for date, _ in files.values()}
        if len(dates) != 1 or max(dates) > expected_date:
            raise ValueError('三个指数成份股快照日期不一致或晚于请求日期')
        date = dates.pop()
        members = {key: sorted(codes) for key, (_, codes) in files.items()}
        validate_members(members)
        DAILY_DIRECTORY.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.constituents-', dir=DAILY_DIRECTORY) as tmp:
            path = DAILY_DIRECTORY / f'{date}.json'
            temp = Path(tmp) / path.name
            temp.write_text(json.dumps({'date': date, 'source': SOURCE, 'members': members},
                                       separators=(',', ':')), encoding='utf-8')
            temp.replace(path)
        if date != expected_date:
            LOG.warning('成份股官网最新日期为 %s，等待 %s 数据', date, expected_date)
        else:
            LOG.info('已缓存 %s 的三个指数成份股名单', date)
        return date == expected_date
    except Exception as exc:
        LOG.warning('成份股快照更新失败：%s', exc)
        return False


if __name__ == '__main__':
    import argparse

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    today = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', default=today, help='预期股指成份股日期（YYYYMMDD，默认中国时间当天）')
    parser.add_argument('--archive-if-ready', action='store_true', help='同时重试当天已经生成复盘的信号与期货行情归档')
    args = parser.parse_args()
    if not re.fullmatch(r'20\d{6}', args.date):
        parser.error('--date 必须为 YYYYMMDD')
    ready = refresh(args.date)
    if args.archive_if_ready and ready:
        from report_paths import resolve_report, report_date_prefix
        if Path(resolve_report(f"{report_date_prefix(args.date)}量化复盘报告.json")).is_file():
            from run_pipeline import archive_session_inputs, _gather_email_data, send_notification
            from today_update import finish_archive_retry
            archive_session_inputs(args.date)
            if finish_archive_retry(args.date):
                LOG.info('%s 归档补跑成功，已更新流水线状态', args.date)
                try:
                    mail_data = _gather_email_data()
                    mail_data['archive_followup'] = True
                    send_notification(True, False, mail_data, 0, '')
                except Exception as exc:
                    LOG.warning('晚间信号锁定补充邮件发送失败：%s', exc)
    raise SystemExit(0 if ready else 1)
