#!/usr/bin/env python3
"""Connect Skyline's scoped administrator to the local standalone Ironic API."""

import base64
from http import HTTPStatus
from http.client import HTTPException, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, unquote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


RELAY_URL = 'http://127.0.0.1:16385'
IDENTITY_URL = 'http://127.0.0.1:15000/v3/auth/tokens'
CONFIG_PATH = Path('/etc/openstack-web-preview/relay.json')
CONFIG = json.loads(CONFIG_PATH.read_text())
UPSTREAM_URL = CONFIG['endpoint'].rstrip('/')
ADMIN_PROJECT_ID = CONFIG['admin_project_id']
if not ADMIN_PROJECT_ID or urlsplit(UPSTREAM_URL).hostname not in ('203.0.113.2', '192.0.2.11', '127.0.0.1'):
    raise ValueError('Check the local Ironic endpoint and the admin project ID')
AUTHORIZATION = 'Basic ' + base64.b64encode(
    f"{CONFIG['username']}:{CONFIG['password']}".encode()
).decode()
VERSION_HEADERS = ('X-OpenStack-Ironic-API-Version', 'OpenStack-API-Version')
RESPONSE_HEADERS = (
    *VERSION_HEADERS,
    'X-OpenStack-Ironic-API-Minimum-Version',
    'X-OpenStack-Ironic-API-Maximum-Version',
    'X-OpenStack-Request-ID',
    'Content-Type',
    'Vary',
    'Allow',
    'Retry-After',
    'ETag',
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())
LIST_PATHS = frozenset(('/v1/nodes', '/v1/nodes/detail', '/v1/ports', '/v1/ports/detail'))
RETRY_DELAYS = (0.25, 0.5, 1, 1.5, 2)


def fetch_upstream(request, path, log):
    """Bridge a brief Ironic restart only for idempotent list polls."""
    retryable = request.get_method() in ('GET', 'HEAD') and path.rstrip('/') in LIST_PATHS
    deadline = time.monotonic() + 6
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            try:
                response = OPENER.open(request, timeout=50)
            except HTTPError as error:
                response = error  # Keep the original API status, headers and body.
            with response:
                body = response.read()
            if attempt:
                log('ironic list %s responded after %d retries', path, attempt)
            return response, body
        except (OSError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            transient = isinstance(reason, (ConnectionRefusedError, ConnectionResetError,
                                            ConnectionAbortedError, IncompleteRead))
            if (not retryable or not transient or attempt == len(RETRY_DELAYS)
                    or time.monotonic() + RETRY_DELAYS[attempt] > deadline):
                log('ironic upstream failure %s retries=%d', type(reason).__name__, attempt)
                raise
            time.sleep(RETRY_DELAYS[attempt])


class IronicHandler(BaseHTTPRequestHandler):
    timeout = 65

    def log_request(self, code='-', size='-'):
        # Log no token, query string, body or credentials.
        self.log_message('%s %s [%s] user=%s', self.command, self.path.split('?')[0],
                         code, getattr(self, 'principal', '-'))

    def error(self, status, message):
        body = json.dumps({'error_message': message}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def check_admin(self):
        token = self.headers.get('X-Auth-Token')
        if not token or len(self.headers.get_all('X-Auth-Token')) != 1:
            self.error(401, 'Keystone token required')
            return False
        request = Request(IDENTITY_URL, headers={
            'X-Auth-Token': token,
            'X-Subject-Token': token,
        })
        with OPENER.open(request, timeout=5) as response:
            scope = json.load(response)['token']
        self.principal = scope['user']['id']
        project = scope.get('project', {}).get('id') == ADMIN_PROJECT_ID
        system = scope.get('system', {}).get('all') is True
        if (project or system) and any(r['name'] == 'admin' for r in scope.get('roles', [])):
            return True
        self.error(403, 'An admin role scoped to the management project or system is required')
        return False

    def forward(self):
        uri = urlsplit(self.path)
        parsed = unquote(uri.path)
        timeline = uri.path == '/site-events' and self.command in ('GET','HEAD')
        history = uri.path.startswith('/site-power-history/') and self.command in ('GET','HEAD')
        if (uri.scheme or uri.netloc or uri.fragment or '\\' in parsed or
                any(part in ('.', '..') for part in parsed.split('/')) or
                not (timeline or history or uri.path in ('/', '/v1') or uri.path.startswith('/v1/'))):
            self.error(HTTPStatus.NOT_FOUND, 'Ironic API path not found')
            return

        read = self.command in ('GET', 'HEAD')
        if not read or uri.path not in ('/', '/v1', '/v1/'):
            try:
                if not self.check_admin():
                    return
            except HTTPError as error:
                if error.code in (401, 404):
                    self.error(401, 'Invalid or expired Keystone token')
                elif error.code == 403:
                    self.error(403, 'Token validation denied')
                else:
                    self.error(HTTPStatus.BAD_GATEWAY, 'Identity service returned an error')
                return
            except (OSError, HTTPException, ValueError, KeyError):
                self.error(HTTPStatus.BAD_GATEWAY, 'Identity service is unavailable')
                return
        length = self.headers.get('Content-Length', '0')
        if ('Transfer-Encoding' in self.headers or not length.isdecimal() or len(length) > 10
                or len(self.headers.get_all('Content-Length', [])) > 1):
            return self.error(400, 'Invalid request framing')
        size = int(length)
        if size > 64 * 1024 * 1024:
            return self.error(413, 'Request exceeds 64 MiB')
        if read and size:
            return self.error(400, 'Unexpected request body')
        if history:
            try:
                from site_power_history import HistoryUnavailable, parse_args, read_history
                args = parse_args(uri.path, uri.query)
            except ValueError:
                return self.error(400, 'Invalid power history parameters')
            except ImportError:
                return self.error(503, 'Power history is not available')
            try:
                body = read_history(*args)
            except HistoryUnavailable:
                return self.error(503, 'Power history is not available')
        elif timeline and uri.query:
            try:
                from site_deployment_history import read_deployment, parse_query, HistoryUnavailable
                uid = parse_query(uri.query)
            except ValueError:
                return self.error(400, 'Invalid deployment history parameters')
            except ImportError:
                return self.error(503, 'Deployment history is not available')
            try:
                body = read_deployment(uid)
            except HistoryUnavailable:
                return self.error(503, 'Deployment history is not available')
        elif timeline:
            try:
                from site_events import assemble
                body = assemble(OPENER, UPSTREAM_URL, AUTHORIZATION)
            except (OSError, ValueError, ImportError, KeyError, TypeError):
                return self.error(503, 'Event snapshot is not available')
        if timeline or history:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if self.command == 'GET':
                self.wfile.write(body)
            return
        payload = self.rfile.read(size) if size else None
        if payload and len(payload) != size:
            return self.error(400, 'Incomplete request')
        headers = {name: self.headers[name] for name in VERSION_HEADERS if name in self.headers}
        if payload is not None:
            headers['Content-Type'] = self.headers.get('Content-Type', 'application/json')
        headers['Authorization'] = AUTHORIZATION
        request = Request(f'{UPSTREAM_URL}{self.path}', headers=headers, method=self.command, data=payload)
        try:
            response, body = fetch_upstream(request, uri.path, self.log_message)
            if 'application/json' in response.headers.get('Content-Type', ''):
                body = body.replace((UPSTREAM_URL+'/v1').encode(), (RELAY_URL+'/v1').encode())
        except (OSError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, TimeoutError):
                self.error(HTTPStatus.GATEWAY_TIMEOUT, 'Ironic upstream request timed out')
            else:
                self.error(HTTPStatus.BAD_GATEWAY, 'The Ironic API is unavailable')
            return

        self.send_response(response.code)
        for name in RESPONSE_HEADERS:
            if name in response.headers:
                self.send_header(name, response.headers[name])
        if 'Location' in response.headers:
            self.send_header('Location', response.headers['Location'].replace(UPSTREAM_URL, RELAY_URL))
        self.send_header('Cache-Control', 'no-store')
        if response.code not in (204, 304):
            length = response.headers.get('Content-Length', '0') if self.command == 'HEAD' else str(len(body))
            self.send_header('Content-Length', length)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = forward


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 16385), IronicHandler).serve_forever()
