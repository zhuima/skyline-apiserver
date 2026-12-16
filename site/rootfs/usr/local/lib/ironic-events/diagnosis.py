"""Produce a current, safe hardware summary independently of Redfish history."""
from datetime import datetime, timezone, timedelta

import health_sample
import ipmi_health

CST = timezone(timedelta(hours=8))


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def local(when):
    if not when:
        return '无成功记录'
    return datetime.fromisoformat(when.replace('Z', '+00:00')).astimezone(CST).strftime('%m-%d %H:%M:%S')


def report(node, title, level, rows):
    # Tab-separated fields are also used by the text export and search.
    return {'node': node, 'source': '硬件诊断', 'time': now(), 'message': title,
            'level': level, 'detail': '\n'.join(k + '\t' + v for k, v in rows)}


def unavailable(node):
    return report(node, '传感器采集未完成', 'warn',
                  [('采集状态', '本次诊断不可用。请核对带外连接并检查采集服务，历史事件不能代替当前读数。')])


def number(n, unit):
    return f'{n:g} {unit}' if n is not None else '—'


def compose(node, rf, sdr, rf_time, ipmi_time, failures, idl_failed, last_idl):
    power = rf['psus']
    disabled = [str(p['slot']) for p in power if p['state'] == 'Disabled']
    enabled = [str(p['slot']) for p in power if p['state'] == 'Enabled']
    ipmi = sdr.get('redundancy', 'unknown')
    condition = sdr.get('system', 'unknown')
    mismatch = sdr.get('mismatch', 'unknown')
    critical = 'Critical' in (rf['system'], rf['rollup']) or condition == 'critical'
    bad = [str(p['slot']) for p in power if p['health'] in ('Critical', 'Warning')]
    parts = [('CPU', rf['cpu']), ('内存', rf['memory'])]
    other = [k for k, v in parts if v in ('Critical', 'Warning')]
    for label, key in [('风扇', 'fans'), ('温度', 'temperatures')]:
        if rf[key]['bad']:
            other.append(label)
    alert = ipmi in ('lost', 'degraded')
    conflict = alert and rf['redundancy'] == 'OK'
    if ipmi == 'lost':
        title = '电源冗余丢失'
    elif ipmi == 'degraded':
        title = '电源冗余降级'
    elif mismatch == 'asserted':
        title = '电源配置异常'
    elif bad:
        title = '电源模块告警'
    elif rf['redundancy'] in ('Critical', 'Warning'):
        title = '电源冗余组告警'
    elif other:
        title = '、'.join(other) + '告警'
    elif critical:
        title = '整机严重，具体部件待定位'
    elif rf['system'] == 'Warning' or rf['rollup'] == 'Warning':
        title = '整机告警，具体部件待定位'
    elif failures or ipmi == 'unknown' or rf['system'] != 'OK':
        title = '传感器信息不完整'
    else:
        title = '本次未发现明确告警'
    level = 'error' if critical or ipmi == 'lost' else ('info' if title.startswith('本次') else 'warn')
    rows = []
    failed = list(failures)
    if idl_failed:
        failed.append('历史事件' + idl_failed + '，上次成功 ' + local(last_idl))
    if failed:
        rows.append(('采集提示', '。'.join(failed)))
    if alert:
        rows.append(('影响', '备用供电未达到固件预期。若再失去一路供电，可能停机。仅凭此告警无法判定电源模块是否损坏。'))
    rows.append(('整机状态', 'Redfish Health = ' + rf['system'] + '   ·   IPMI Sys_Health = ' +
                 {'critical': 'Critical', 'ok': 'OK'}.get(condition, '未知')))
    signal = {'lost': 'Redundancy Lost（冗余丢失）', 'degraded': 'Redundancy Degraded（冗余降级）',
              'restored': '冗余正常'}.get(ipmi, '未知')
    mismatch_text = {'asserted': '已触发', 'not_asserted': '未触发'}.get(mismatch, '未知')
    rows.append(('IPMI', f'PSU_Redundant = {signal}   ·   PSU_Mismatch {mismatch_text}'))
    group = '冗余组 ' + rf['redundancy'] + '   ·   模式 ' + rf['redundancy_mode']
    if rf.get('min_needed'):
        group += '   ·   固件报告 MinNumNeeded = ' + str(rf['min_needed'])
    if rf.get('max_supported'):
        group += '   ·   最大 ' + str(rf['max_supported'])
    rows.append(('Redfish', group))
    if conflict:
        rows.append(('读数不一致', 'Redfish 冗余组显示 OK，IPMI 仍在告警。请核对实际供电和冗余策略。'))
    if power:
        summary = [f'{len(enabled)} / {len(power)} 启用']
        if enabled:
            summary.append('已启用 ' + '、'.join(enabled) + ' 号')
        if disabled:
            summary.append('已禁用 ' + '、'.join(disabled) + ' 号')
        if bad:
            summary.append('告警 ' + '、'.join(bad) + ' 号')
        rows.append(('电源位', '   ·   '.join(summary) + '（按 Redfish 编号）'))
        for p in power[:8]:
            if p['state'] != 'Disabled' or p['health'] in ('Critical','Warning'):
                rows.append(('电源 ' + str(p['slot']), '   ·   '.join([
                    p['state'], p['health'], '输入 ' + number(p['volts'], 'V'),
                    '输出 ' + number(p['watts'], 'W'), '额定 ' + number(p['capacity'], 'W')])))
    for label, key in [('风扇', 'fans'), ('温度探头', 'temperatures')]:
        c = rf[key]
        parts.append((label, (f"{c['ok']}/{c['total']} 正常" +
                      (f"，{c['bad']} 告警" if c['bad'] else '')) if c['total'] else '无读数'))
    rows.append(('其他部件', '   ·   '.join(k + ' ' + v for k, v in parts) + '（不计未启用项）'))
    if alert or bad or mismatch == 'asserted' or rf['redundancy'] in ('Critical', 'Warning'):
        rows.append(('建议核查', '核对实装电源数量、型号与额定功率、双路供电和 BMC 冗余模式。确认前请勿拔掉正在供电的模块。'))
    elif level != 'info':
        rows.append(('建议核查', '核对 BMC 硬件健康页和系统事件记录，核实告警发生时间及影响部件。'))
    rows.append(('采集时间', '北京时间   ·   Redfish ' + local(rf_time) +
                 '   ·   IPMI ' + local(ipmi_time) + '   ·   历史事件' +
                 ('上次成功 ' if idl_failed else ' ') + local(last_idl)))
    return report(node, title, level, rows)


def read(node, ip, helpers, fetch_resource, idl_failed, last_idl):
    failures = []
    def get(path):
        try:
            return fetch_resource(ip, helpers, path)[0]
        except Exception as exc:
            part = {p: key for key, p in health_sample.RESOURCES}[path]
            reason = '超时' if 'timeout' in type(exc).__name__.lower() else '读取失败'
            failures.append('Redfish ' + part + ' ' + reason)
            raise
    rf = health_sample.sample(get)
    rf_time = now()
    for part in rf['failed']:
        if not any('Redfish ' + part + ' ' in msg for msg in failures):
            failures.append('Redfish ' + part + ' 数据无效')
    try:
        sdr = ipmi_health.fetch(ip, helpers['credentials'](ip))
        if sdr['redundancy'] == 'unknown':
            failures.append('IPMI 未提供可判定的冗余读数')
    except Exception as exc:
        sdr = {}
        failures.append('IPMI 读取超时' if isinstance(exc, ipmi_health.IPMIHealthError)
                        and 'timed out' in str(exc) else 'IPMI 读取失败')
    return compose(node, rf, sdr, rf_time, now(), failures, idl_failed, last_idl)
