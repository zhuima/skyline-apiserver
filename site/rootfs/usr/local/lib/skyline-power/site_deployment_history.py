"""Persist the collector's sanitized deployment events, never raw logs or node secrets."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from uuid import UUID

if __name__ == '__main__' and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from site_power_history import database, FEED, HistoryUnavailable, ID, millis, READERS

BEGIN = re.compile(r'(?:available|active|deploy failed|error) → deploying')
END = re.compile(r'(?:deploying|wait call-back|deploy wait) → (active|deploy failed|error)')
FIELDS = ('node','time','source','message','detail','level','request_id','step','outcome')
SOURCES = {'Ironic','Ironic API','镜像服务','IPA','IPA 归档','SSH','cloud-init'}
SENSITIVE = re.compile(r'[\x00-\x1f]|password|passwd|secret|token|cookie|authorization|://|'
                       r'private[ _-]?key|user_data|configdrive|ssh-(?:rsa|ed25519) ', re.I)
MAX_ROWS = 8192


def parse_query(query):
    match = re.fullmatch('deployment=('+ID+')',query)
    if not match:
        raise ValueError()
    return match[1]


def anchor(row):
    if row['source'] == 'Ironic':
        if BEGIN.fullmatch(row['detail']):
            return 1
        if END.fullmatch(row['detail']):
            return 2
    return 0


def fact(row):
    if not isinstance(row,dict) or not row.get('node') or row.get('source') not in SOURCES:
        return
    record = {k:row[k] for k in FIELDS if k in row}
    if not all(isinstance(v,str) and len(v)<=320 and not SENSITIVE.search(v)
               for v in record.values()):
        return
    if (not re.fullmatch(ID,record['node'])
            or not re.fullmatch('(?:req-'+ID+')?',record.get('request_id',''))
            or record.get('level') not in ('info','warn','error')
            or not re.fullmatch(r'(?:[a-z][a-z0-9._]{0,63})?',record.get('step',''))
            or record.get('outcome','') not in ('','start','waiting','end')
            or not record.get('message') or 'detail' not in record
            or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00',record.get('time',''))):
        return
    src,msg = record['source'],record['message']
    if src=='Ironic API' and not msg.startswith('PUT 配置状态'):
        return
    if src=='镜像服务' and not msg.startswith('GET '):
        return
    if src=='Ironic' and re.search(r'硬件健康|巡检|Redfish · 运行告警|Ironic · 运行告警',msg):
        return
    if src in ('cloud-init','SSH') and not record['detail'].startswith(('历史人工核验 · ','管控端自动核验 · ')):
        return
    millis(record['time'])
    return record


def serialize(row):
    return json.dumps(row,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()


def save(rows,seen):
    # Preserve the collector's order for events sharing a millisecond.
    pending = {}
    running=set()
    for item in sorted(rows,key=lambda x:x.get('time','')):
        row = fact(item)
        if not row:
            continue
        uid=row['node']
        boundary=anchor(row)
        if boundary==1:
            running.add(uid)
        elif boundary==2:
            running.discard(uid)
        elif item.get('power_phase') and uid not in running:
            # Ad-hoc reboots already have their own history.
            continue
        raw = serialize(row)
        key = hashlib.sha256(raw).hexdigest()
        pending[key] = (row,raw)
    values = []
    for key,(row,raw) in pending.items():
        if key in seen:
            continue
        uid = UUID(row['node']).hex
        at = millis(row['time'])
        values.append(f"(X'{uid}',{at},{anchor(row)},X'{key}',X'{raw.hex()}')")
    for offset in range(0,len(values),128):
        database('INSERT IGNORE INTO deployment_events(node,at_ms,anchor,event_id,fact) VALUES '+
                 ','.join(values[offset:offset+128])+';',writer=True)
    return set(pending)


def feed():
    fd=os.open(FEED,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError()
        doc=json.loads(f.read(4*1024*1024))
    if not isinstance(doc['events'],list) or len(doc['events'])>900:
        raise ValueError()
    millis(doc['generated_at'])
    return doc


def archived(uid):
    key = UUID(uid).hex
    # Bound reads by the newest request and its terminal transition. Later
    # power actions are separate. Allow the subsequent first-boot receipts.
    lines=database(f"""
      WITH latest AS (SELECT MAX(at_ms) AS started FROM deployment_events
                       WHERE node=X'{key}' AND anchor=1),
           window_end AS (SELECT MIN(at_ms) AS ended FROM deployment_events, latest
                       WHERE node=X'{key}' AND anchor=2 AND at_ms>=started)
      SELECT HEX(fact) FROM deployment_events, latest, window_end
        WHERE node=X'{key}' AND at_ms>=started
          AND (ended IS NULL OR at_ms<=ended+1800000)
        ORDER BY at_ms ASC,seq ASC LIMIT {MAX_ROWS+1};""")
    if len(lines)>MAX_ROWS:
        raise HistoryUnavailable()
    for line in lines:
        row=fact(json.loads(bytes.fromhex(line)))
        if not row or row['node']!=uid:
            raise HistoryUnavailable()
        yield row


def merge(uid,doc,past):
    # The live window may be missing the start, or it may have already seen
    # the next start before the archive writer. Never stitch two attempts.
    live = {}
    for x in doc['events']:
        if x.get('node')==uid:
            row=fact(x)
            if row:
                live[serialize(row)]=row
    combined={serialize(r):r for r in past if r['node']==uid}
    combined.update(live)
    rows=sorted(combined.values(),key=lambda x:x['time'])
    start=next((i for i in range(len(rows)-1,-1,-1) if anchor(rows[i])==1),None)
    if start is None:
        # Without a known start the UI may use recent evidence for a running
        # operation only. No archived history may be attributed to this case.
        return list(live.values()),False
    result=[]
    terminal=None
    for row in rows[start:]:
        if row['source'] in ('cloud-init','SSH'):
            if not terminal or terminal['detail']!='deploying → active':
                continue
            if millis(row['time'])-millis(terminal['time'])>1800000:
                continue
        elif terminal:
            if row['source']=='Ironic' and ' → ' in row['detail']:
                break
            continue
        elif anchor(row)==2:
            terminal=row
        result.append(row)
    result.sort(key=lambda r:r['time'],reverse=True)
    return result,any(serialize(row) not in live for row in result)


def read_deployment(uid):
    if not re.fullmatch(ID,uid) or not READERS.acquire(timeout=0.25):
        raise HistoryUnavailable()
    try:
        try:
            doc=feed()
        except (OSError,ValueError,TypeError,KeyError):
            doc={'generated_at':None,'events':[]}
        try:
            past=list(archived(uid))
        except (HistoryUnavailable,ValueError,KeyError,TypeError):
            if not doc['events']:
                raise HistoryUnavailable() from None
            past=[]
            doc['archive_unavailable']=True
        data,is_archive=merge(uid,doc,past)
        if doc['generated_at'] is None and not data:
            raise HistoryUnavailable()
        result=dict(events=data,generated_at=doc['generated_at'] or data[0]['time'],
                    deployment_archived=is_archive,archive_unavailable=doc.get('archive_unavailable',False))
        return json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()
    except (ValueError,KeyError,TypeError,OverflowError,RecursionError):
        raise HistoryUnavailable() from None
    finally:
        READERS.release()


def run():
    seen,previous,delayed=set(),None,False
    while True:
        try:
            changed=FEED.stat().st_mtime_ns
            if changed!=previous:
                seen=save(feed()['events'],seen)
                previous=changed
            if delayed:
                print('Deployment archive recovered',flush=True)
                delayed=False
        except (HistoryUnavailable,OSError,ValueError,KeyError,TypeError,OverflowError,RecursionError) as e:
            if not delayed:
                print('Deployment archival delayed:',type(e).__name__,flush=True)
                delayed=True
        time.sleep(2 if delayed else 1)


if __name__=='__main__':
    if sys.argv[1:]==['--seed']:
        print('Validated events:',len(save(json.load(sys.stdin)['events'],set())))
    elif not sys.argv[1:]:
        run()
    else:
        sys.exit(2)
