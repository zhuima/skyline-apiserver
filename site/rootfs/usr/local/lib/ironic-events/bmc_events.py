#!/opt/stack/bifrost/bin/python
"""Publish read-only Redfish event history and the latest hardware diagnosis."""

import json
import os
import re
import runpy
import ssl
import stat
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# The service runs Python in isolated mode (-I). Only load root-installed siblings.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import diagnosis
import health_sample

TARGETS = {
    '198.51.100.12': 'examplelab-91002',
    '198.51.100.13': 'examplelab-91003',
    '198.51.100.14': 'examplelab-91004',
}
TARGET_FILE = Path('/etc/ironic-redfish-sync/targets.json')
HELPER = '/usr/local/sbin/ironic-redfish-sync'
OUTPUT = Path('/run/ironic-bmc-events/bmc.json')
GROUP = 'os-web-baremetal'
ENTRY_PATH = '/redfish/v1/Managers/1/LogServices/IDL/Entries?$top=16&$orderby=Created%20desc'
PAGE_SIZE = 16
MAX_BODY = 256 * 1024
MAX_SNAPSHOT = 128 * 1024
LEVELS = {'ok': 'info', 'warning': 'warn', 'critical': 'error'}
MESSAGES = {
    'redundancy_lost': 'PSU_Redundant · 电源冗余丢失',
    'system_critical': 'Sys_Health · 系统进入严重状态',
    'psu_mismatch': 'PSU_Mismatch · 电源配置异常',
    'psu_redundant': 'PSU_Redundant · 电源冗余状态变化',
    'pwr_drop': 'PWR_Drop · 电源供电异常',
    'sys_health': 'Sys_Health · 系统健康状态变化',
    'intrusion': 'Intrusion · 机箱入侵传感器事件',
    'bios_boot_up': 'BIOS_Boot_Up · BIOS 启动事件',
    **{f'psu{slot}_status': f'PSU{slot}_Status · 电源模块状态变化'
       for slot in range(5)},
}
DETAILS = {'assert': '事件条件触发', 'deassert': '事件条件解除'}
VALID_TIME = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$')


def event_time(value):
    if not isinstance(value, str) or not VALID_TIME.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def authorized_targets(config):
    if not isinstance(config, list):
        return set()
    entries = [item for item in config if isinstance(item, dict)]
    return {
        ip for ip, node in TARGETS.items()
        if sum(item.get('bmc') == ip for item in entries) == 1
        and sum(item.get('name') == node for item in entries) == 1
        and sum(isinstance(item, str) and item == ip for item in config) == 0
        and any(item.get('bmc') == ip and item.get('name') == node for item in entries)
    }


def normalize(raw, node):
    if not isinstance(raw, dict):
        return None
    message = raw.get('Message')
    date = event_time(raw.get('Created'))
    severity = raw.get('Severity')
    if not isinstance(message, str) or len(message) > 1024 or not date or not isinstance(severity, str):
        return None
    words = message.strip().split(maxsplit=1)
    template = MESSAGES.get(words[0].lower()) if words else None
    if words and words[0].lower() == 'psu_redundant' and 'redundancy lost' in message.lower():
        template = MESSAGES['redundancy_lost']
    if words and words[0].lower() == 'sys_health' and 'transition to critical' in message.lower():
        template = MESSAGES['system_critical']
    level = LEVELS.get(severity.lower())
    if not template or not level:
        return None
    state = message.rsplit('-', 1)[-1].strip().lower() if '-' in message else ''
    event = {'time': date.isoformat(), 'level': 'info' if state == 'deassert' else level,
             'source': 'BMC', 'node': node, 'message': template}
    if state in DETAILS:
        event['detail'] = DETAILS[state]
    return event


def fetch_resource(ip, helpers, resource):
    import urllib3

    if ip not in TARGETS:
        raise ValueError('Unapproved BMC')
    credentials = helpers['credentials'](ip)
    pin = credentials.get('fingerprint_sha256')
    if not isinstance(pin, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', pin.replace(':', '')):
        raise ValueError('Missing approved TLS fingerprint')
    path = helpers['safe_path'](resource, ip)
    if path != resource or path not in (ENTRY_PATH, *(p for _, p in health_sample.RESOURCES)):
        raise ValueError('Unexpected Redfish resource')
    headers = urllib3.make_headers(basic_auth=credentials['username'] + ':' + credentials['password'])
    headers.update({'Accept': 'application/json', 'Accept-Encoding': 'identity'})
    pool = urllib3.HTTPSConnectionPool(
        ip, port=443, timeout=urllib3.Timeout(connect=3, read=12), retries=False,
        assert_fingerprint=pin, cert_reqs=ssl.CERT_NONE)
    try:
        response = pool.request('GET', path, headers=headers, redirect=False,
                                retries=False, preload_content=False)
        try:
            if response.status != 200:
                raise ValueError('Redfish event request did not succeed')
            reported = response.headers.get('Date')
            raw = response.read(MAX_BODY + 1, decode_content=False)
            if len(raw) > MAX_BODY:
                raise ValueError('Redfish event response exceeded limit')
        finally:
            response.close()
    finally:
        pool.close()
    return json.loads(raw), reported


def fetch_events(ip, helpers):
    document, reported = fetch_resource(ip, helpers, ENTRY_PATH)
    members = document.get('Members') if isinstance(document, dict) else None
    if not isinstance(members, list):
        raise ValueError('Redfish event response has no Members array')
    rows = [event for item in members[:PAGE_SIZE] if (event := normalize(item, TARGETS[ip]))]
    if isinstance(reported, str):
        try:
            gap = (datetime.now(timezone.utc) - parsedate_to_datetime(reported)).total_seconds()
            if abs(gap) > 120:
                for row in rows:
                    row['clock_minutes'] = round(gap / 60)
        except (TypeError, ValueError, OverflowError):
            pass
    return rows


def ordered(events):
    unique = {tuple(event.items()): event for event in events}
    return sorted(unique.values(), key=lambda event: event_time(event['time']), reverse=True)


def previous_events(document, node):
    items = document.get('events', []) if isinstance(document, dict) else []
    events = []
    for event in items if isinstance(items, list) else []:
        if not isinstance(event, dict) or event.get('node') != node or event.get('source') != 'BMC':
            continue
        date = event_time(event.get('time'))
        if not date or event.get('level') not in ('info', 'warn', 'error') or event.get('message') not in MESSAGES.values():
            continue
        clean = {'time': date.isoformat(), 'level': event['level'], 'source': 'BMC',
                 'node': node, 'message': event['message']}
        if event.get('detail') in DETAILS.values():
            clean['detail'] = event['detail']
        events.append(clean)
    return ordered(events)[:PAGE_SIZE]


def collect(helpers, previous, fetch=fetch_events, diagnose=None):
    try:
        approved = authorized_targets(json.loads(helpers['secure_file'](TARGET_FILE)))
    except (OSError, ValueError, KeyError):
        approved = set()
    except helpers.get('Error', ValueError):
        approved = set()
    events = []
    failed = {}
    idl = {}
    old = previous.get('last_idl', {}) if isinstance(previous, dict) else {}
    if not isinstance(old, dict):
        old = {}
    def fetch_history(ip):
        try:
            return fetch(ip, helpers), diagnosis.now(), None
        except Exception as exc:
            reason = '读取超时' if 'timeout' in type(exc).__name__.lower() else '读取失败'
            return [], diagnosis.now(), reason

    with ThreadPoolExecutor(max_workers=len(TARGETS)) as executor:
        pending = {ip: executor.submit(fetch_history, ip) for ip in TARGETS if ip in approved}
        for ip, node in TARGETS.items():
            if ip not in approved:
                failed[node] = '未获采集授权'
                continue
            rows, stamp, reason = pending[ip].result()
            if reason:
                failed[node] = reason + '（' + diagnosis.local(stamp) + '）'
                events.extend(previous_events(previous, node))
                if event_time(old.get(node)):
                    idl[node] = old[node]
            else:
                idl[node] = stamp
                events.extend(rows)
        events = ordered(events)
        if diagnose:
            tasks = {ip: executor.submit(diagnose, node, ip, helpers, fetch_resource,
                                         failed.get(node), idl.get(node))
                     for ip, node in TARGETS.items() if ip in approved}
            for ip, task in tasks.items():
                try:
                    events.append(task.result())
                except Exception:
                    events.append(diagnosis.unavailable(TARGETS[ip]))
    snapshot = {'generated_at': diagnosis.now(), 'last_idl': idl, 'events': events}
    if failed:
        snapshot['health'] = '、'.join(failed) + ' 的 BMC 历史事件采集未完成，旧事件可能已过期'
    return snapshot


def read_snapshot(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return {}
            data = stream.read(MAX_SNAPSHOT + 1)
        return json.loads(data) if len(data) <= MAX_SNAPSHOT else {}
    except (OSError, ValueError):
        return {}


def write_snapshot(path, snapshot, gid):
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_gid != gid or directory.st_mode & 0o022:
        raise ValueError('Snapshot directory must be protected and owned by the configured user and group')
    fd, temporary = tempfile.mkstemp(prefix='.bmc-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(snapshot, stream, ensure_ascii=False, separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    import grp

    if os.geteuid() != 0:
        print('BMC event collector requires root', file=sys.stderr)
        return 1
    try:
        helpers = runpy.run_path(HELPER, run_name='bmc_event_helper')
    except Exception:
        helpers = {}
    try:
        snapshot = collect(helpers, read_snapshot(OUTPUT), diagnose=diagnosis.read)
        write_snapshot(OUTPUT, snapshot, grp.getgrnam(GROUP).gr_gid)
    except Exception:
        print('Could not write BMC event snapshot', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
