#!/usr/bin/python3
"""Read-only, offline collector. Emit allowlisted facts only, never raw logs."""
import datetime as dt
import collections
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time

OUT = Path('/run/ironic-events/events.json')
ACCESS = Path('/var/log/skyline/console-access.log')
HTTPBOOT = Path('/var/log/nginx/access.log')
UID = r'\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b'
UNIT = {'ironic.service': 'Ironic', 'ironic-redfish-sync.service': '自动纳管',
        'dnsmasq.service':'DHCP / TFTP', 'openstack-web-relay.service':'管理中继',
        'skyline-apiserver.service':'Skyline API', 'skyline-console.service':'Skyline',
        'openstack-web-keystone.service':'Keystone', 'nginx.service':'镜像服务'}
STATES = {'enroll':'已登记', 'verifying':'验证管理接口', 'manageable':'可管理',
    'inspecting':'开始巡检', 'inspect wait':'等待 IPA 回连', 'inspect failed':'巡检失败',
    'cleaning':'正在清理', 'clean wait':'等待清理完成', 'clean failed':'清理失败',
    'available':'可部署', 'deploying':'正在部署', 'wait call-back':'等待部署代理回连',
    'deploy failed':'部署失败', 'active':'部署完成', 'deleting':'卸载中', 'error':'节点异常',
    'rescuing':'进入救援', 'rescue':'救援模式', 'rescue failed':'救援失败',
    'adopting':'接管中', 'adopt failed':'接管失败', 'unrescuing':'退出救援',
    'unrescue failed':'退出救援失败', 'servicing':'维护中', 'service wait':'等待维护操作',
    'service failed':'维护操作失败', 'deploy wait':'等待部署完成'}
PATHS = {'nodes':'节点', 'nodes/detail':'节点列表', 'ports':'端口', 'ports/detail':'端口列表',
         'portgroups':'端口组', 'driver':'驱动', 'drivers':'驱动', 'maintenance':'维护模式',
         'states/power':'电源操作', 'states/provision':'配置状态', 'management/boot_device':'启动设备',
         'inventory':'巡检结果', 'validate':'接口验证', 'states':'节点状态', 'history':'节点历史',
         'ports/detail':'端口列表', 'portgroups/detail':'端口组列表',
         'lookup':'IPA 登记', 'heartbeat':'IPA 心跳', 'continue':'继续部署', 'agent':'IPA 回连'}
SYNCS = {'skip':'跳过忙碌、受保护或不兼容节点','unchanged':'资产核对完成，无变化',
         'create+manage':'已登记并纳管','manage':'纳管完成','update':'已更新硬件信息','create':'已登记'}
HINTS = {401:'认证缺失或会话已过期。',403:'检查项目和管理员权限。',404:'资源不存在。',
         409:'状态冲突，请检查目标状态和当前任务。',499:'浏览器提前中断请求。',
         502:'网关未收到有效响应，对照同一时刻的中继和 Ironic 服务记录。',
         504:'上游超时，检查 Ironic 和 BMC 连通性。',202:'请求已受理，请继续核对后续状态。'}
DEPLOY_STEP_NAMES = {'deploy':'网络引导','write_image':'写入镜像', 'deploy.write_image':'写入镜像',
    'prepare_instance_boot':'准备从系统盘启动', 'erase_devices':'清理磁盘',
    'tear_down_agent':'停止代理', 'switch_to_tenant_network':'切换网络',
    'boot_instance':'启动实例', 'deploy.deploy':'开始部署'}
DEPLOY_QUERY = {
    'ironic.drivers.modules.agent_base': {
        'Refreshing agent deploy step cache for node ': '正在查询部署步骤',
        'Refreshed agent deploy step cache for node ': '部署步骤查询完成',
    },
    'ironic.conductor.steps': {'List of the deploy steps for node ': '已整理可用部署步骤'},
}
AGENT_COMMANDS = {
    'standby.get_partition_uuids':('prepare_instance_boot','读取系统盘分区标识'),
    'image.install_bootloader':('prepare_instance_boot','安装引导程序'),
    'log.collect_system_logs':('tear_down_agent','采集临时系统日志'),
    'standby.power_off':('tear_down_agent','向装机代理发送关机请求'),
    'deploy.execute_deploy_step':('', '向装机代理下发部署步骤'),
}

# Verified against each node's Redfish address and System ID. This offline
# collector has no access to credentials. Recheck if hardware is re-enrolled.
POWER_NODES = {
    '198.51.100.12': '10000000-0000-4000-8000-000000000002',
    '198.51.100.13': '10000000-0000-4000-8000-000000000003',
    '198.51.100.14': '10000000-0000-4000-8000-000000000004',
}
POWER_ACTIONS = {
    'power on':'开机', 'power off':'强制断电', 'soft power off':'正常关机',
    'rebooting':'强制重启', 'soft rebooting':'正常重启',
}
ACTION_RE = '(' + '|'.join(POWER_ACTIONS) + ')'
# A hard reboot can also consist of ForceOff followed by On. Do not
# attribute either individual instruction to an Ironic action by itself.
RESET_TYPES = {
    'On':('上电',''), 'ForceOn':('强制上电',''), 'ForceOff':('强制断电',''),
    'GracefulShutdown':('正常关机','soft power off'),
    'GracefulRestart':('正常重启','soft rebooting'),
    'ForceRestart':('强制重启','rebooting'), 'PowerCycle':('断电重启','rebooting'),
}
RESET_PATH = (r'https://(' + '|'.join(map(re.escape,POWER_NODES)) +
              r')(?::443)?/redfish/v1/Systems/1/Actions/ComputerSystem\.Reset')
RESET_POST = r'HTTP (?:request:|response for) POST ' + RESET_PATH
RESET_BODY = re.compile(r"""; headers: [^;\n]*; body: \{\s*['"]ResetType['"]:\s*['"]([a-zA-Z]+)['"]\s*\}; blocking: """)
RPC_POWER = r'RPC change_node_power_state called for node '


def event(ts, source, message, node='', level='info', detail='', req=''):
    return {'time':dt.datetime.fromtimestamp(ts,dt.timezone.utc).isoformat(timespec='milliseconds'),
            'source':source, 'message':message, 'node':node, 'level':level, 'detail':detail, 'request_id':req}


def power_event(ts, source, node, req, phase, action, message, detail='', level='info'):
    return dict(event(ts,source,message,node,level,detail,req),
                power_phase=phase,power_action=action)


def parse_reset(ts, line, req):
    """Extract only the allowlisted POST destination, reset type or status."""
    send=re.match(r'HTTP request: POST '+RESET_PATH,line)
    if send:
        body=RESET_BODY.match(line,send.end())
        if not body or body[1] not in RESET_TYPES:
            return
        label,action=RESET_TYPES[body[1]]
        return power_event(ts,'Redfish',POWER_NODES[send[1]],req,'sent',action,
                           '向 BMC 发送'+label+'指令','ResetType = '+body[1])
    reply=re.fullmatch(r'HTTP response for POST '+RESET_PATH+
                       r': status code: ([245][0-9]{2})(?: _op \S+/sushy/connector\.py:[0-9]+)?',line)
    if reply:
        code=reply[2]
        ok=code.startswith('2')
        return power_event(ts,'Redfish',POWER_NODES[reply[1]],req,'ack' if ok else 'warning','',
                           'BMC 响应 · HTTP '+code,
                           'BMC 已应答，等待 Ironic 确认电源状态。' if ok else '请核对后续重试和最终结果。',
                           'info' if ok else 'warn')


def parse_power_log(ts, module, severity, line, req):
    if module=='ironic.conductor.manager' and severity=='DEBUG':
        start=re.match(RPC_POWER+'('+UID+r')\. The desired new state is '+ACTION_RE+r'\.(?: |$)',line)
        if start:
            return power_event(ts,'Ironic',start[1],req,'request',start[2],
                               '收到'+POWER_ACTIONS[start[2]]+'请求')
    if module=='ironic.conductor.utils':
        if severity=='INFO':
            done=re.fullmatch(r'Successfully set node ('+UID+r') power state to (power on|power off) by '+ACTION_RE+r'\.',line)
            if done:
                node,state,action=done.groups()
                if (state=='power off') != (action in ('power off','soft power off')):
                    return
                # Deployment tracking also consumes the 开机 / 关机 labels.
                label='关机' if state=='power off' else POWER_ACTIONS[action]
                return power_event(ts,'Ironic',node,req,'success',action,'电源操作成功 · '+label,
                                   'Ironic 确认电源状态为'+('开机' if state=='power on' else '关机')+'。')
        if severity=='ERROR':
            timeout=re.fullmatch(r'Timed out after ([0-9]{1,8}) secs waiting for (power on|power off) on node ('+UID+r')\.',line)
            if timeout:
                return power_event(ts,'Ironic',timeout[3],req,'failed','','等待电源状态超时',
                                   timeout[1]+' 秒内未确认'+('开机' if timeout[2]=='power on' else '关机')+'。','error')
    if module=='ironic.drivers.modules.redfish.power':
        if severity=='WARNING':
            retry=re.match(r'Node ('+UID+r'): BMC rejected power-on with 409 \(ActionParameterValueConflict\); retry ([0-9]+) of ([0-9]+) after the BMC settles\.',line)
            if retry:
                return power_event(ts,'Redfish',retry[1],req,'warning','','BMC 上电冲突 · HTTP 409',
                                   f'等待 BMC 就绪后重试上电（{retry[2]}/{retry[3]}）。','warn')
        if severity=='INFO':
            conflict=re.match(r'Node ('+UID+r') power operation \('+ACTION_RE+r'\) failed with HTTP (400|409), but node is already in the expected final state ',line)
            if conflict:
                return power_event(ts,'Redfish',conflict[1],req,'warning',conflict[2],
                                   'BMC 返回 HTTP '+conflict[3]+'，电源已处于目标状态',
                                   '请核对后续记录，当前状态无法单独证明重启。','warn')
        if severity=='ERROR':
            failure=re.match(r'Setting power state to '+ACTION_RE+r' failed for node ('+UID+r')\. Error:',line)
            if failure:
                return power_event(ts,'Redfish',failure[2],req,'failed',failure[1],
                                   POWER_ACTIONS[failure[1]]+'失败','Redfish 驱动报告电源操作失败。','error')
            failure=re.match(r'Reboot failed for node ('+UID+r') when setting power state to (?:power on|power off|rebooting)\. Error:',line)
            if failure:
                return power_event(ts,'Redfish',failure[1],req,'failed','rebooting',
                                   '强制重启失败','Redfish 驱动报告电源操作失败。','error')


def api(ts, source, method, path, status, elapsed, req=''):
    if not re.fullmatch('GET|HEAD|POST|DELETE|PUT|PATCH',method) or not 100<=status<=599:
        return
    path = path.partition('?')[0].strip('/')
    path = path.removeprefix('v1/')
    parts = path.split('/')
    node = ''
    resource=path
    if len(parts)>1 and parts[0] in ('nodes','ports','portgroups') and parts[1]!='detail':
        if parts[0]=='nodes' and re.fullmatch(UID, parts[1]):
            node=parts[1]
        resource='/'.join(parts[2:]) or parts[0]
    if resource=='heartbeat' or resource.startswith('heartbeat/'):
        # The authenticated IPA callback names the node in its route. Never
        # infer it from the request ID, query string or a different API path.
        if len(parts)!=2 or parts[0]!='heartbeat' or not re.fullmatch(UID,parts[1]):
            return
        node=parts[1]
        resource='heartbeat'
    if method in ('GET','HEAD') and status < 400:
        return
    if resource=='heartbeat' and method=='POST' and status<400:
        return event(ts,'IPA','收到部署代理心跳',node,req=req)
    if status==401 and method=='GET' and source=='Skyline':
        return event(ts,source,'登录状态检查 · HTTP 401',level='info',detail=HINTS[401])
    level = 'error' if status>=500 else ('warn' if status>=400 else 'info')
    desc=PATHS.get(resource,'接口请求')
    detail=HINTS.get(status,'')
    if elapsed is not None:
        detail = f'耗时 {elapsed:.0f} ms　'+detail
    if (source=='Ironic API' and method=='PUT' and node
            and parts==['nodes',node,'states','power'] and (status==202 or status>=400)):
        accepted=status==202
        message='电源请求已受理' if accepted else '电源请求未受理'
        return power_event(ts,source,node,req,'accepted' if accepted else 'rejected','',
                           f'{message} · HTTP {status}',detail.strip(),level)
    return event(ts,source,f'{method} {desc} · HTTP {status}',node,level,detail.strip(),req)


def parse_console(line):
    m=re.fullmatch(r'(\S+) ([A-Z]+) /api/openstack/regionone/ironic/(\S+) (\d{3}) ([0-9.]+)',line.strip())
    if not m or m[3].startswith('site-events'):
        return
    return api(dt.datetime.fromisoformat(m[1]).timestamp(),'Skyline',m[2],m[3],int(m[4]),float(m[5])*1000)


def parse_http(line):
    m=re.search(r'\[([^\]]+)\] "(GET|HEAD) /([^ ?"\\]+)[^"]*" (\d{3}) ',line)
    if not m:
        return
    ts=dt.datetime.strptime(m[1],'%d/%b/%Y:%H:%M:%S %z').timestamp()
    path=m[3].lower()
    kind=next((v for key,v in [('boot.ipxe','iPXE 脚本'),('ipa.kernel','IPA 内核'),
        ('ipa.initramfs','IPA 内存盘'),('ipa.initrd','IPA 内存盘'),('.iso','启动 ISO'),
        ('images/','系统镜像'),('.efi','EFI 引导文件'),('configdrive','部署配置盘'),
        ('.ipxe','iPXE 配置'),('deploy_kernel','部署内核'),('deploy_ramdisk','部署内存盘')] if key in path),None)
    if kind:
        node=re.search(UID,path)
        return event(ts,'镜像服务',f'{m[2]} {kind} · HTTP {m[4]}',node[0] if node else '',
                     'error' if int(m[4])>=400 else 'info')


def parse_journal(obj):
    unit=obj.get('UNIT') or obj.get('_SYSTEMD_UNIT')
    msg=obj.get('MESSAGE','')
    if unit not in UNIT or not isinstance(msg,str) or len(msg)>12000:
        return
    ts=int(obj['__REALTIME_TIMESTAMP'])/1e6
    source=UNIT[unit]
    if obj.get('UNIT'):
        action=msg.partition(' ')[0]
        if action in ('Started','Stopped','Failed','Stopping','Starting'):
            label={'Started':'服务已启动','Stopped':'服务已停止','Failed':'服务失败',
                   'Stopping':'正在停止服务','Starting':'正在启动服务'}[action]
            return event(ts,source,label,level='error' if action=='Failed' else 'info')
        return
    if unit=='ironic-redfish-sync.service':
        if not msg.startswith('{'):
            return
        data=json.loads(msg)
        key=data.get('action')
        uid=data.get('uuid','')
        node=uid if isinstance(uid,str) and re.fullmatch(UID,uid) else ''
        if 'error' in data:
            return event(ts,source,'采集或登记失败',node,'error','核对证书、设备身份和凭据。')
        if key in SYNCS:
            return event(ts,source,SYNCS[key],node,'warn' if key=='skip' else 'info')
        return
    if unit=='dnsmasq.service':
        for name in ('DHCPDISCOVER','DHCPOFFER','DHCPREQUEST','DHCPACK','DHCPNAK'):
            if name in msg:
                return event(ts,source,name,level='warn' if name=='DHCPNAK' else 'info')
        if 'tftp' in msg.lower() or 'sent ' in msg or 'not found' in msg:
            problem=any(x in msg.lower() for x in ('not found','failed','error','denied','timeout'))
            return event(ts,source,'TFTP 传输异常' if problem else 'TFTP 服务或文件传输记录',
                         level='error' if problem else 'info')
        return
    if unit=='openstack-web-relay.service':
        if 'ironic upstream failure ' in msg:
            return event(ts,source,'无法访问 Ironic，请求失败',level='error')
        if 'ironic list ' in msg and 'responded after' in msg:
            return event(ts,source,'重试后收到列表响应',level='warn')
        return
    if unit!='ironic.service':
        return
    m=re.match(r'^\S+ \S+ \d+ (DEBUG|INFO|WARNING|ERROR|CRITICAL) ([a-zA-Z0-9_.]+) \[([^\]]*)\] (.*)',msg)
    if not m:
        return
    severity, module, context, line=m.groups()
    ref=re.search('req-'+UID, context)
    req=ref[0] if ref else ''
    if module=='sushy.connector' and severity=='DEBUG':
        return parse_reset(ts,line,req)
    if module in ('ironic.conductor.manager','ironic.conductor.utils','ironic.drivers.modules.redfish.power'):
        power=parse_power_log(ts,module,severity,line,req)
        if power:
            return power
    if severity=='DEBUG':
        if module=='ironic.drivers.modules.agent_client':
            command=re.match(r'(Executing agent command|Command) ([a-z_]+\.[a-z_]+)( has finished)? for node ('+UID+r')',line)
            if command and command[2] in AGENT_COMMANDS:
                step,action=AGENT_COMMANDS[command[2]]
                label=action+(' · 已返回结果' if command[3] else '')
                return dict(event(ts,'IPA',label,command[4],detail=command[2],req=req),step=step)
        for prefix,label in DEPLOY_QUERY.get(module,{}).items():
            if line.startswith(prefix):
                explicit=re.match(UID,line[len(prefix):])
                if explicit:
                    return event(ts,source,label,explicit[0],req=req)
        return

    if module=='ironic.drivers.modules.agent' and severity=='WARNING' and line.startswith('Failed to soft power off node '):
        explicit=re.match(r'Failed to soft power off node ('+UID+r')(?: in at least \d+ seconds)?\. Forcing hard power off\b',line)
        if explicit:
            return event(ts,source,'软关机超时，转为强制关机',explicit[1],'warn',req=req)

    if module=='ironic.drivers.modules.agent_base' and severity=='WARNING' and 'skipping heartbeat' in line:
        explicit=re.match(r'Node ('+UID+r') is currently locked, skipping heartbeat processing\b',line)
        locked=re.search(r'NodeLocked: Node ('+UID+r') is locked\b',line)
        if explicit and (not locked or explicit[1]==locked[1]):
            return event(ts,'IPA','节点忙，已跳过本次部署代理心跳',explicit[1],'warn',
                         'Ironic 将在下一次心跳重试。',req)
        return

    if module=='ironic.conductor.deployments' and severity=='INFO' and line.startswith(('Executing {','Deploy step {')):
        # Step arguments, including image metadata, are intentionally discarded.
        key=re.match(r'''(?:Executing|Deploy step) \{\s*['"]step['"]\s*:\s*['"]([a-z0-9_.]+)['"]''',line)
        destination=re.search(r'\} on node ('+UID+r')(?: being executed asynchronously, waiting for driver\.)?\s*$',line)
        if key and destination:
            step=key[1]
            started=line.startswith('Executing')
            label=DEPLOY_STEP_NAMES.get(step,'自定义部署步骤')
            return dict(event(ts,source,('开始执行 · ' if started else '异步执行 · ')+label,
                        destination[1],req=req),step=step if step in DEPLOY_STEP_NAMES else 'custom',
                        outcome='start' if started else 'waiting')
        return
    if module=='ironic.conductor.deployments' and severity=='INFO' and 'finished deploy step' in line.lower():
        explicit=re.match(r'Node ('+UID+r') finished deploy step\b(.*)',line)
        if explicit:
            # Only a step name at the start of the displayed step object is
            # authoritative. Do not match values inside its argument payload.
            key=re.match(r'''\s*\{\s*['"]step['"]\s*:\s*['"]([a-z0-9_.]+)['"]''',explicit[2])
            label=DEPLOY_STEP_NAMES.get(key[1] if key else '', '执行装机步骤')
            return dict(event(ts,source,label,explicit[1],detail='部署步骤已完成。',req=req),
                        step=key[1] if key and key[1] in DEPLOY_STEP_NAMES else 'custom',outcome='end')
        return
    if module=='ironic.drivers.modules.agent_base' and severity=='INFO':
        success=re.match(r'Agent on node ('+UID+r') returned deploy command success, moving to next step',line)
        if success:
            return dict(event(ts,'IPA','代理返回成功，继续下一步',success[1],req=req),outcome='end')

    match=re.search(UID,line)
    node=match[0] if match else ''
    level={'INFO':'info','WARNING':'warn'}.get(severity,'error')
    def item(message,detail='',lv=level,tag=source):
        return event(ts,tag,message,node,lv,detail,req)
    if module=='ironic.api':
        call=re.search(r' - (GET|HEAD|POST|DELETE|PUT|PATCH) /(\S+) - (\d{3}) \(([0-9.]+)ms\)',line)
        if call:
            return api(ts,'Ironic API',call[1],call[2],int(call[3]),float(call[4]),req)
        return
    transition=re.search(r'moved to provision state "([^"]+)" from state "([^"]+)"',line)
    if transition:
        new,old=transition.groups()
        if new not in STATES or old not in STATES:
            return item('节点配置状态变更')
        return item(STATES[new],f'{old} → {new}', 'error' if 'failed' in new or new=='error' else level)
    if 'Timeout reached while inspecting' in line:
        return item('巡检超时，未收到 IPA 回连','检查装机网口、启动介质及 IPA 到 Ironic 的网络。','error')
    if 'health status indicates a problem' in line:
        return item('硬件健康告警'+(' · Critical' if 'health=Critical' in line else ''),'核对 BMC 同期事件与当前传感器。','warn')
    if 'Successfully inspected node' in line:
        return item('巡检完成')
    if 'Inspection data was stored' in line:
        return item('已保存巡检结果')
    if 'heartbeat' in line.lower() and 'agent' in line.lower():
        explicit=set(re.findall(r'\b(?:node|Node) ('+UID+r')',line))
        return event(ts,'IPA','部署代理心跳异常' if level!='info' else '部署代理心跳已到达',
                     next(iter(explicit)) if len(explicit)==1 else '',level,req=req)
    if 'deploy step' in line.lower() or 'clean step' in line.lower():
        step=next((v for k,v in DEPLOY_STEP_NAMES.items() if k!='deploy' and k in line),'执行装机步骤')
        return item(step+('异常' if level!='info' else ''))
    if level!='info' and module.startswith(('ironic.','sushy.')):
        component=next((v for k,v in [('redfish','Redfish'),('deploy','部署'),('inspect','巡检'),
                                     ('power','电源'),('clean','清理'),('agent','IPA')] if k in module.lower()),'Ironic')
        cause=next((v for k,v in [('timeout','请求超时'),('refused','连接被拒绝'),('401','认证失败'),
               ('not found','资源缺失'),('certificate','证书错误'),('ethernetinterfaces','网卡资源缺失'),
               ('no route','网络不可达')] if k in line.lower()), '操作失败' if level=='error' else '运行告警')
        return item(component+' · '+cause,'可在管控机用事件时间和请求 ID 核对原始日志。')


def follow():
    power_debug=(r'DEBUG (?:ironic\.conductor\.manager \[[^\]]*\] '+RPC_POWER+
                 r'|sushy\.connector \[[^\]]*\] '+RESET_POST+r'(?:; headers: |: status code: ))')
    deploy_debug=(r'DEBUG (?:ironic\.drivers\.modules\.agent_base \[[^\]]*\] '
                  r'(?:Refreshing|Refreshed) agent deploy step cache for node |'
                  r'ironic\.conductor\.steps \[[^\]]*\] List of the deploy steps for node |'
                  r'ironic\.drivers\.modules\.agent_client \[[^\]]*\] (?:Executing agent command |Command image.install_bootloader has finished ))')
    args=['/usr/bin/journalctl','--no-pager','--follow','--no-tail','--since','24 hours ago',
          '--output=json','--output-fields=MESSAGE,UNIT,_SYSTEMD_UNIT',
          '--grep',r'^(?:\d{4}-\d\d-\d\d \S+ \d+ (?:INFO ironic\.|WARNING |ERROR |CRITICAL |'
                   +deploy_debug+'|'+power_debug+r')|[^\d])']
    for unit in UNIT:
        args+=['-u',unit]
    return subprocess.Popen(args,stdout=subprocess.PIPE,bufsize=0)


class Tail:
    def __init__(self,path,parser):
        self.path,self.parser=path,parser
        self.inode=self.offset=0
        self.remainder=b''
        self.failed=False
        self.retry_after=None

    def read(self,accept):
        try:
            with self.path.open('rb') as f:
                st=os.fstat(f.fileno())
                if st.st_ino!=self.inode or st.st_size<self.offset:
                    self.inode=st.st_ino
                    self.offset=max(0,st.st_size-2_000_000)
                    self.remainder=b''
                f.seek(self.offset)
                buf=self.remainder+f.read(2_000_000)
                self.offset=f.tell()
            self.failed=False
        except OSError:
            self.failed=True
            return
        lines=buf.split(b'\n')
        self.remainder=lines.pop()[-4096:]
        for raw in lines:
            try:
                line=raw.decode('utf-8','replace')
                if self.path==ACCESS and '/ironic/v1/nodes/detail ' in line:
                    status=int(line.split()[3])
                    if status>=500:
                        self.retry_after=True
                    elif self.retry_after and status==200:
                        accept(event(dt.datetime.fromisoformat(line.split()[0]).timestamp(),
                                     'Skyline','节点列表恢复 · HTTP 200'))
                        self.retry_after=False
                accept(self.parser(line))
            except (TypeError,KeyError,IndexError,ValueError,OverflowError,OSError):
                continue


LEGACY_REPORTS=Path('/var/lib/skyline/boot-reports')
CONTROLLER_REPORTS=Path('/var/lib/skyline-delivery')
# Only the old, verified deployment may read a pre-migration manual snapshot.
HISTORICAL=('10000000-0000-4000-8000-000000000002','2020-06-10T04:55:53.573+00:00')


def boot_records(data, directory=LEGACY_REPORTS, managed=CONTROLLER_REPORTS):
    """Keep provenance distinct. No client-supplied log text or SSH credentials."""
    seen=set()
    for row in data:  # newest first
        uid=row.get('node','')
        if (row.get('source')!='Ironic' or ' → ' not in row.get('detail','')
                or not re.fullmatch(UID,uid) or uid in seen):
            continue
        seen.add(uid)
        if row.get('detail')!='deploying → active':
            continue
        try:
            legacy=(uid,row['time'])==HISTORICAL
            path=(directory if legacy else managed)/(uid+'.json')
            if path.is_symlink() or path.stat().st_size>2048:
                continue
            report=json.loads(path.read_bytes())
            completed=int(dt.datetime.fromisoformat(row['time']).timestamp())
            if report['uuid']!=uid or report['deployed']!=completed:
                continue
            if not legacy and (report.get('deployment_time')!=row['time']
                    or report.get('source')!='controller' or report.get('serial_match') is not True):
                continue
            origin='历史人工核验' if legacy else '管控端自动核验'
            steps={'init-local':'开始首次初始化','init':'开始网络初始化','modules:config':'执行系统配置',
                   'modules:final':'执行初始化脚本','finished':'初始化完成，无报错'}
            items=[(report['times'][code],label) for code,label in steps.items() if code in report['times']]
            if len(items)!=len(steps):
                continue
            verified=report['verified']
            stamps=[completed]+[t for t,_ in items]+[verified]
            if any(type(t)!=int for t in stamps) or sorted(stamps)!=stamps or verified>time.time()+30:
                continue
            for stamp,label in items:
                yield event(stamp,'cloud-init',label,uid,detail=origin+' · 首次启动日志快照，已通过 SSH 核对。')
            yield event(verified,'SSH','公钥登录成功，已核对设备序列号',uid,
                        detail=origin+' · 核验完成时刻，不代表首次可登录时间或实时状态。')
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            continue


DISK = r'/dev/(?:sd[a-z]{1,3}|vd[a-z]{1,3}|nvme\d{1,3}n\d{1,3})'
ARCHIVE_FACTS = {
    'write_image': re.compile(r'(?:根设备提示已匹配目标磁盘 '+DISK+r'|镜像已写入目标磁盘 '+DISK+
        r'|系统镜像下载完成|开始下载系统镜像|正在校验系统镜像摘要|系统镜像摘要校验通过|配置盘数据已写入分区)。'),
    'prepare_instance_boot': re.compile(r'(?:检查目标磁盘 '+DISK+r' 的 EFI 分区|IPA 安装引导命令已完成)。'),
}


def archive_records(data, path=Path('/run/skyline-ipa-archive/events.json')):
    """Only trust fixed facts inside this node's conductor step window."""
    try:
        import stat
        fd=os.open(path,os.O_NOFOLLOW|os.O_NONBLOCK|os.O_RDONLY)
        with os.fdopen(fd,'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return
            items=json.loads(stream.read(131072))
        if not isinstance(items,list) or len(items)>160:
            return
    except (OSError,ValueError,RecursionError):
        return
    starts={}
    windows={}
    for row in reversed(data):
        if row.get('source')!='Ironic':
            continue
        uid=row.get('node')
        at=dt.datetime.fromisoformat(row['time']).timestamp()
        if re.fullmatch(r'(?:available|active|deploy failed|error) → deploying',row.get('detail','')):
            starts[uid]={}
        if row.get('outcome')=='start':
            key=row.get('step')
            if key=='tear_down_agent':
                windows.setdefault(uid,[]).append((starts.get(uid,{}).copy(),at))
            elif key in ARCHIVE_FACTS:
                starts.setdefault(uid,{})[key]=at
    for item in items:
        try:
            uid,key=item['node'],item['step']
            archived=item['archived']
            stamp=dt.datetime.fromisoformat(item['time'])
            at=stamp.timestamp()
            label=item['message']
            if not stamp.tzinfo or type(archived)!=int or not ARCHIVE_FACTS[key].fullmatch(label):
                continue
            # Archive names use controller time. IPA may have slight clock skew.
            if any(key in steps and teardown-1<=archived<=teardown+120
                   and steps[key]-2<=at<=teardown+2 and
                   (key!='write_image' or at<=steps.get('prepare_instance_boot',teardown)+2)
                   for steps,teardown in windows.get(uid,())):
                yield dict(event(at,'IPA 归档',label,uid),step=key)
        except (ValueError,KeyError,AttributeError,TypeError,OverflowError,OSError):
            continue


def main():
    events=collections.deque(maxlen=2400)
    def accept(record):
        if record:
            events.append(record)
    inputs=[Tail(ACCESS,parse_console),Tail(HTTPBOOT,parse_http)]
    proc=follow()
    buf=b''
    last=0
    while proc.poll() is None:
        if select.select([proc.stdout],[],[],1)[0]:
            buf+=os.read(proc.stdout.fileno(),262144)
            records=buf.split(b'\n')
            buf=records.pop()[-65536:]
            for line in records:
                try:
                    accept(parse_journal(json.loads(line)))
                except (KeyError,IndexError,TypeError,ValueError,OverflowError,OSError):
                    continue
        now=time.time()
        if now-last<2:
            continue
        for reader in inputs:
            reader.read(accept)
        stamp=lambda t:dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat(timespec='milliseconds')
        cutoff=stamp(now-86400)
        data=sorted((e for e in events if e['time']>=cutoff),key=lambda e:e['time'],reverse=True)
        data.extend(list(boot_records(data)))
        data.extend(list(archive_records(data)))
        data.sort(key=lambda e:e['time'],reverse=True)
        status='部分访问日志暂时不可用' if any(r.failed for r in inputs) else ''
        snapshot=dict(generated_at=stamp(now),events=data[:900],health=status)
        tmp=OUT.with_suffix('.next')
        tmp.write_text(json.dumps(snapshot,ensure_ascii=False),encoding='utf-8')
        os.chmod(tmp,0o640)
        os.replace(tmp,OUT)
        last=now
    raise SystemExit('Journal stream stopped')


if __name__=='__main__':
    main()
