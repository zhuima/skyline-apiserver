"""Skyline to the site's three MegaRAC consoles. One threaded worker, RAM-only sessions."""
import html
import json
import logging
import os
import re
import secrets
import ssl
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, unquote

import urllib3

LOG = logging.getLogger("gunicorn.error")
BASE = Path(__file__).parent
NODES = {
    '10000000-0000-4000-8000-000000000002': ('91002', '198.51.100.12'),
    '10000000-0000-4000-8000-000000000003': ('91003', '198.51.100.13'),
    '10000000-0000-4000-8000-000000000004': ('91004', '198.51.100.14'),
}
HOSTS = {'bmc-'+n+'.localhost:15880': uid for uid, (n, _) in NODES.items()}
SKY = {'127.0.0.1:15880', 'localhost:15880'}
LIFE = 900
TICKETS, SESSIONS = {}, {}
LOCK = threading.Lock()
PROFILE = urllib3.HTTPConnectionPool('127.0.0.1', port=19998, timeout=7, retries=False)
RELAY = urllib3.HTTPConnectionPool('127.0.0.1', port=16385, timeout=8, retries=False)
CLIENTS, ACCOUNTS = {}, {}
for uid, (machine, address) in NODES.items():
    account = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY']) / machine).read_text())
    fingerprint = account['fingerprint_sha256'].replace(':', '')
    if not re.fullmatch('[a-fA-F0-9]{64}', fingerprint) or not account['username'] or not account['password']:
        raise RuntimeError('invalid console configuration')
    ACCOUNTS[uid] = account
    CLIENTS[uid] = urllib3.HTTPSConnectionPool(
        address, port=443, timeout=urllib3.Timeout(connect=5, read=25), retries=False,
        assert_fingerprint=fingerprint, cert_reqs=ssl.CERT_NONE, maxsize=6, block=True)


class Denied(Exception):
    pass


def check(ok, code=403, message='请从 Skyline 节点详情页重新打开带外控制台。'):
    if not ok:
        raise Denied(code, message)


def validate(uid, token):
    check(token and isinstance(token, str), 401)
    r = RELAY.request('GET', '/v1/nodes/'+uid, headers={
        'X-Auth-Token': token, 'X-OpenStack-Ironic-API-Version': '1.58'
    }, redirect=False)
    check(r.status == 200, 403 if r.status in (401, 403) else 503,
          '管理员授权已失效或节点暂不可用，请返回 Skyline 核实。')
    node = json.loads(r.data)
    number, ip = NODES[uid]
    bmc = urlsplit(node['driver_info'].get('redfish_address', ''))
    check(node['uuid'] == uid and node['name'] == 'examplelab-'+number and
          node['driver'] == 'redfish' and bmc.scheme == 'https' and
          bmc.netloc in (ip, ip+':443'), 409, '当前节点与已批准的带外地址不一致。')


def page(message, body=''):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Skyline · 带外管理</title>'
            '<style>body{margin:13vh auto;max-width:560px;background:#f4f6fb;font:15px/1.6 sans-serif;'
            'color:#213351}main{background:white;padding:28px 36px;border-radius:8px;'
            'border:1px solid #dfe6f3}strong{color:#165dff}</style>'
            '<main><strong>Skyline　/　带外管理</strong><p>'+html.escape(message)+'</p></main>'+body+'</html>').encode()


def launch(env, uid):
    check(uid in NODES, 404)
    check(env['REQUEST_METHOD'] == 'GET' and env.get('HTTP_SEC_FETCH_SITE') == 'same-origin'
          and env.get('HTTP_SEC_FETCH_DEST') == 'document' and env.get('HTTP_SEC_FETCH_USER') == '?1')
    r = PROFILE.request('GET', '/api/v1/profile', headers={'Cookie': env.get('HTTP_COOKIE', '')}, redirect=False)
    check(r.status == 200, 401, 'Skyline 会话已过期，请重新登录后再试。')
    profile = json.loads(r.data)
    check(profile.get('endpoints', {}).get('ironic') == '/api/openstack/regionone/ironic')
    token = profile.get('keystone_token')
    validate(uid, token)
    ticket = secrets.token_urlsafe(32)
    num, ip = NODES[uid]
    origin = 'http://'+env['HTTP_HOST']
    with LOCK:
        check(len(TICKETS) < 128, 429)
        TICKETS[ticket] = (time.monotonic()+30, uid, origin, token)
    action = 'http://bmc-'+num+'.localhost:15880/_sky/start'
    markup = ('<form action="'+action+'" method="post" autocomplete="off">'
              '<input type="hidden" name="ticket" value="'+ticket+'"></form>'
              '<script>document.forms[0].submit()</script>')
    return 200, page('正在连接 examplelab-'+num+' 的带外控制台 · '+ip, markup), [
        ('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
         "frame-ancestors 'none'; base-uri 'none'; form-action "+action)]


class Session:
    def __init__(self, uid, token):
        self.uid, self.token = uid, token
        self.expires = time.monotonic()+LIFE
        self.checked = time.monotonic()
        self.pending = True
        self.cookies = {}
        self.csrf = ''
        self.lock = threading.Lock()

    def headers(self):
        return {'Cookie': '; '.join(k+'='+v for k, v in self.cookies.copy().items())}

    def logout(self):
        if not self.csrf:
            return
        try:
            headers = dict(self.headers(), **{'X-CSRFTOKEN': self.csrf})
            CLIENTS[self.uid].request('DELETE', '/api/session', headers=headers, redirect=False,
                                      timeout=4, pool_timeout=3)
        except Exception:
            LOG.warning('Vendor logout unavailable node=%s', NODES[self.uid][0])


def cleanup():
    while True:
        time.sleep(10)
        now = time.monotonic()
        with LOCK:
            for k, value in list(TICKETS.items()):
                if value[0] <= now:
                    del TICKETS[k]
            expired = [SESSIONS.pop(k) for k, s in list(SESSIONS.items()) if s.expires <= now]
        for s in expired:
            s.logout()


def read_body(env, limit):
    n = int(env.get('CONTENT_LENGTH') or '0')
    check(0 <= n <= limit, 413)
    data = env['wsgi.input'].read(n)
    check(len(data) == n, 400)
    return data


def begin(env, uid, old):
    check(env['REQUEST_METHOD'] == 'POST' and env.get('HTTP_SEC_FETCH_DEST') == 'document')
    check(env.get('CONTENT_TYPE') == 'application/x-www-form-urlencoded')
    key = parse_qs(read_body(env, 256).decode()).get('ticket', [''])[0]
    with LOCK:
        entry = TICKETS.get(key)
        check(entry and entry[0] > time.monotonic() and entry[1] == uid and
              entry[2] == env.get('HTTP_ORIGIN'), 403, '本次跳转已失效，请从节点详情重新打开。')
        check(len(SESSIONS) < 64, 429)
        del TICKETS[key]
        sid = secrets.token_urlsafe(32)
        previous = SESSIONS.get(old)
        if previous and previous.uid == uid:
            previous.expires = 0
        SESSIONS[sid] = Session(uid, entry[3])
    return 200, page('身份已确认，正在打开设备管理页面…',
                     '<script>sessionStorage.clear();localStorage.clear();location.replace("/")</script>'), [
        ('Set-Cookie', 'sky_bmc='+sid+'; HttpOnly; SameSite=Strict; Path=/; Max-Age='+str(LIFE))]


def vendor(env, uid, sid):
    method = env['REQUEST_METHOD']
    uri = env['RAW_URI']
    path = env['PATH_INFO']
    check(uri.startswith('/') and not uri.startswith('//') and '\\' not in unquote(uri)
          and not any(p in ('.','..') for p in path.split('/')), 400)
    with LOCK:
        s = SESSIONS.get(sid)
    check(s and s.uid == uid and time.monotonic() < s.expires, 401,
          '带外会话已结束，请返回 Skyline 节点详情，点击「打开带外控制台」。')
    origin = 'http://'+env['HTTP_HOST']
    check(env.get('HTTP_SEC_FETCH_SITE') in ('same-origin', 'none'))
    check(method in ('GET','HEAD','POST','PUT','PATCH','DELETE'), 405)
    write = method not in ('GET','HEAD')
    check(not write or env.get('HTTP_ORIGIN') == origin)
    login = path == '/api/session' and method == 'POST'
    logout = path == '/api/session' and method == 'DELETE'
    if write or time.monotonic() - s.checked > 20:
        with s.lock:
            if write or time.monotonic() - s.checked > 20:
                validate(uid, s.token)
                s.checked = time.monotonic()
    headers = s.headers()
    for source, dest in [('CONTENT_TYPE','Content-Type'), ('HTTP_ACCEPT','Accept'),
                         ('HTTP_ACCEPT_LANGUAGE','Accept-Language'), ('HTTP_X_REQUESTED_WITH','X-Requested-With'),
                         ('HTTP_X_CSRFTOKEN','X-CSRFTOKEN')]:
        if env.get(source):
            headers[dest] = env[source]
    headers['Accept-Encoding'] = 'gzip, deflate'
    ip = NODES[uid][1]
    headers['Referer'] = 'https://'+ip+'/'
    if write:
        headers['Origin'] = 'https://'+ip
    body = read_body(env, 2048 if login else 8*1024*1024) if write else None
    if login:
        fields = parse_qs(body.decode())
        # Preserve the vendor's challenge and normal login flow. Only substitute once,
        # at the fixed pinned HTTPS endpoint, never on a redirect or another path.
        check(uri == '/api/session' and fields.get('encrypt_flag') == ['0'] and
              fields.get('password') == ['SkylineLogin'] and len(fields.get('login_tag', [])) == 1)
        with s.lock:
            check(s.pending)
            s.pending = False
        account = ACCOUNTS[uid]
        body = urlencode({'username':account['username'], 'password':account['password'],
                          'login_tag':fields['login_tag'][0], 'encrypt_flag':'0'}).encode()
        headers['Content-Type'] = 'application/x-www-form-urlencoded; charset=UTF-8'
    elif write and not logout:
        check(s.csrf and headers.get('X-CSRFTOKEN') == s.csrf)
    r = CLIENTS[uid].request(method, uri, headers=headers, body=body, redirect=False, pool_timeout=6)
    check(not (300 <= r.status < 400), 502, '带外设备请求了未配置的重定向。')
    for cookie in r.headers.getlist('Set-Cookie'):
        jar = SimpleCookie(cookie)
        with s.lock:
            s.cookies.update({k:v.coded_value for k,v in jar.items()})
    payload = r.data
    if login:
        result = json.loads(payload)
        success = r.status == 200 and result.get('ok') == 0 and bool(result.get('CSRFToken'))
        LOG.info('Console sign-in node=%s success=%s', NODES[uid][0], success)
        if success:
            s.csrf = result['CSRFToken']
        else:
            s.expires = 0
    if logout:
        s.csrf = ''
        s.expires = 0
    media = r.headers.get('Content-Type','application/octet-stream')
    if path == '/' and method == 'GET' and s.pending:
        check(r.status == 200 and b'<head>' in payload, 502, '此固件的登录界面与已适配版本不符。')
        script = (BASE/'signin.js').read_text().replace('USERNAME_JSON',
            json.dumps(ACCOUNTS[uid]['username']).replace('<',r'\u003c'))
        payload = payload.replace(b'<head>', b'<head><script>'+script.encode()+b'</script>', 1)
    extra = [('Content-Type', media)]
    if logout:
        extra.append(('Set-Cookie', 'sky_bmc=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict'))
    return r.status, payload, extra


def application(env, start_response):
    try:
        host = env.get('HTTP_HOST')
        if host in SKY:
            check(env['PATH_INFO'].startswith('/_skyline/bmc/'), 404)
            status, data, extra = launch(env, env['PATH_INFO'].split('/')[-1])
        else:
            check(host in HOSTS)
            sid = SimpleCookie(env.get('HTTP_COOKIE','')).get('sky_bmc')
            fn = begin if env['PATH_INFO'] == '/_sky/start' else vendor
            status, data, extra = fn(env, HOSTS[host], sid.value if sid else '')
    except Denied as exc:
        status, message = exc.args
        data, extra = page(message), []
    except Exception as exc:
        LOG.warning('Console unavailable (%s)', type(exc).__name__)
        status, data, extra = 502, page('带外连接暂不可用，请确认设备在线且证书有效。'), []
    headers = [('Cache-Control','no-store'), ('X-Frame-Options','DENY'), ('Referrer-Policy','strict-origin'),
               ('X-Content-Type-Options','nosniff'), ('Cross-Origin-Resource-Policy','same-origin')]
    if not any(k == 'Content-Type' for k,v in extra):
        headers.append(('Content-Type', 'text/html; charset=utf-8'))
    start_response(str(status)+' '+HTTPStatus(status).phrase, headers+extra)
    return [data]


threading.Thread(target=cleanup, daemon=True).start()
