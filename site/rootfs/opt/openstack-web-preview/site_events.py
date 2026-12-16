"""Assemble a read-only, scoped timeline for a verified Skyline administrator."""
from pathlib import Path
import datetime as dt
import json
import re
from threading import Lock
from urllib.request import Request
from http.client import HTTPException
from time import monotonic

OPS = Path('/run/ironic-events/events.json')
BMC = Path('/run/ironic-bmc-events/bmc.json')
_CACHE = (0, [], False)
_LOCK = Lock()


def brief(row):
    uid=row['uuid']
    if not re.fullmatch(r'[0-9a-f-]{36}',uid):
        raise ValueError()
    hw=(row.get('extra') or {}).get('hardware_inventory') or {}
    return {'uuid':uid, 'name':row.get('name') or uid, 'state':row['provision_state'],
            'power':row.get('power_state'), 'health':row.get('health') or '',
            'inspect':row.get('inspect_interface'), 'has_error':bool(row.get('last_error')),
            'has_image':bool((row.get('instance_info') or {}).get('image_source')),
            'summary_at':hw.get('redfish_summary_at')}


def read_nodes(opener, base, authorization):
    global _CACHE
    with _LOCK:
        last, snapshot, ready=_CACHE
        if monotonic()-last<4 and last:
            return snapshot,ready
        try:
            path=('/v1/nodes?limit=100&fields=uuid,name,provision_state,power_state,health,'
                  'inspect_interface,instance_info,last_error,extra')
            req=Request(base+path,headers={'Authorization':authorization,
                                           'X-OpenStack-Ironic-API-Version':'1.111'})
            with opener.open(req,timeout=2.5) as r:
                body=json.loads(r.read(4*1024*1024))
            snapshot=[brief(row) for row in body['nodes']]
            _CACHE=(monotonic(),snapshot,True)
            return snapshot,True
        except (OSError,HTTPException,KeyError,TypeError,AttributeError,ValueError):
            _CACHE=(monotonic(),snapshot,False)
            return snapshot,False


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace('Z','+00:00'))


def assemble(opener, base, authorization):
    document=json.loads(OPS.read_bytes())
    rows,ready=read_nodes(opener,base,authorization)
    document['nodes']=rows if ready else []
    lookup={r['uuid']:r for r in rows}
    notes=[]
    if not ready:
        notes.append('Ironic 状态暂时不可用，仅展示历史事件')
    if document.get('health'):
        notes.append(document['health'])
    for item in document['events']:
        row=lookup.get(item.get('node'))
        if not row:
            continue
        item['node']=row['name']
        if item['message']=='巡检完成' and row.get('summary_at'):
            try:
                if abs((parse_time(item['time'])-parse_time(row['summary_at'])).total_seconds())<5:
                    item['message']='带外巡检完成'
                    item['detail']='Redfish 硬件摘要已保存。磁盘和网卡仍使用已有明细。'
            except (TypeError,ValueError,AttributeError):
                pass
    try:
        hardware=json.loads(BMC.read_bytes())
        stamp=parse_time(hardware['generated_at'])
        if (dt.datetime.now(dt.timezone.utc)-stamp).total_seconds()>420:
            notes.append('BMC 事件采集已延迟')
        if hardware.get('health'):
            notes.append(hardware['health'])
        offsets=set()
        for row in hardware['events']:
            if row.get('detail') in ('事件条件解除','事件条件触发'):
                row['message']+=(' · 已解除' if row['detail']=='事件条件解除' else ' · 触发')
            minutes=row.get('clock_minutes')
            if isinstance(minutes,int) and abs(minutes)>=2:
                skew=('慢' if minutes>0 else '快')+'约 '+(f'{abs(minutes)//60} 小时' if minutes%60==0 else f'{abs(minutes)} 分钟')
                offsets.add(row['node']+' 的 BMC 时钟'+skew)
                row['detail']='设备原始时间 '+row['time']+'，当前设备时钟'+skew+'。历史时间未校正。'
            document['events'].append(row)
        if offsets:
            notes.append('、'.join(sorted(offsets))+'，保留原始时间')
    except (OSError,TypeError,KeyError,ValueError):
        notes.append('BMC 事件暂不可用')
    document['health']=' · '.join(notes+['管控日志近 24 小时，BMC 每 5 分钟更新'])
    return json.dumps(document,ensure_ascii=False,separators=(',',':')).encode('utf-8')
