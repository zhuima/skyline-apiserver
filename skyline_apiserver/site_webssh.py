# Licensed under the Apache License, Version 2.0
"""Optional Web SSH for explicitly bound Nova guests; disabled by default."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from contextlib import suppress
from datetime import datetime
from ipaddress import IPv4Address
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from skyline_apiserver.site_ssh_transport import (
    Target, TerminalError, command, dimensions, serve_terminal, slot,
)

router = APIRouter(prefix="/compute/web-ssh")
LOG = logging.getLogger("uvicorn.error")
RUNTIME = Path("/run/skyline-webssh")
SOCKETS = Path("/run/skyline-ssh-targets")
TTL = 30
NOT_CONFIGURED = "未配置此云主机的 Web SSH 授权。"


def _origin(conn):
    allowed = os.getenv("SKYLINE_WEBSSH_ORIGIN", "")
    return bool(
        re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::\d+)?|http://127\.0\.0\.1:\d+", allowed)
        and conn.headers.getlist("origin") == [allowed]
        and conn.headers.getlist("host") == [allowed.split("://")[1]]
        and conn.headers.get("sec-fetch-site") in (None, "same-origin")
        and not conn.url.query
    )


def _http_profile(request):
    from skyline_apiserver.site_guest import _profile

    return _profile(request)


def _ws_profile(ws):
    # FastAPI HTTP middleware never runs on WebSocket upgrades.
    from inspect import signature
    from skyline_apiserver.api import deps
    from skyline_apiserver.config import CONF
    from skyline_apiserver.core.security import generate_profile_by_token, parse_access_token

    cookie = ws.cookies.get(CONF.default.session_name)
    if not cookie:
        raise HTTPException(401)
    token = parse_access_token(cookie)
    if _revoked(token.uuid):
        raise HTTPException(401)
    # Skyline 8.0.0 does not accept original_ip. Keep proxy attribution on newer builds.
    if "original_ip" in signature(generate_profile_by_token).parameters:
        return generate_profile_by_token(token, original_ip=deps.get_original_ip(ws))
    return generate_profile_by_token(token)


def _revoked(session):
    from skyline_apiserver.db.api import check_token

    return check_token(session)


def _cloud(p, server_id, port_id):
    from skyline_apiserver.client import utils

    session = utils.generate_session(p)
    vm = utils.nova_client(session, p.region, "").servers.get(server_id).to_dict()
    port = utils.neutron_client(session, p.region).show_port(port_id)["port"]
    return vm, port


def _expiry(p):
    until = datetime.fromisoformat(p.keystone_token_exp.replace("Z", "+00:00"))
    return min(p.exp, until.timestamp())


def _authorize(p, server):
    sid = str(server)
    directory = os.getenv("CREDENTIALS_DIRECTORY")
    if _expiry(p) <= time.time():
        raise HTTPException(401, "登录已失效，请重新登录。")
    if not directory or not any(r.name == "admin" for r in p.roles):
        raise HTTPException(403, NOT_CONFIGURED)
    root = Path(directory)
    try:
        cfg = json.loads((root / ("webssh-" + sid + ".json")).read_text())
        if (cfg["id"] != sid or cfg["user_id"] != p.user.id
                or cfg["project_id"] != p.project.id or cfg["region"] != p.region):
            raise ValueError()
        address = str(IPv4Address(cfg["address"]))
        port_id = str(UUID(cfg["port_id"]))
        target = Target(server, cfg["username"], address, root / ("webssh-key-" + sid),
                        root / ("webssh-host-" + sid), SOCKETS / (sid + ".sock"))
        command(target)
        if not (target.identity.is_file() and target.known_hosts.is_file()
                and target.proxy.is_socket() and cfg["key_name"] and cfg["image_id"]):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, TerminalError):
        raise HTTPException(403, NOT_CONFIGURED) from None
    try:
        vm, port = _cloud(p, sid, port_id)
    except Exception:
        raise HTTPException(403, "无法核验云主机和网络端口权限。") from None
    if (vm.get("id") != sid or vm.get("user_id") != p.user.id
            or vm.get("tenant_id") != p.project.id or vm.get("key_name") != cfg["key_name"]
            or not vm.get("created") or vm["created"] != cfg.get("created")
            or (vm.get("image") or {}).get("id") != cfg["image_id"]
            or port.get("id") != port_id or port.get("device_id") != sid
            or (port.get("project_id") or port.get("tenant_id")) != p.project.id
            or not str(port.get("device_owner")).startswith("compute:")
            or not any(x.get("ip_address") == address for x in port.get("fixed_ips", []))):
        raise HTTPException(403, "云主机、密钥对或网卡绑定已变化，请重新核对授权。")
    if vm.get("status") != "ACTIVE" or port.get("status") != "ACTIVE":
        raise HTTPException(409, "云主机或网络端口未运行。")
    return target, vm.get("name") or sid


def _ticket_path(p, server, token):
    # No bearer value or login details are persisted. The digest includes the
    # stable, signed session ID, so a normal Skyline cookie renewal is safe.
    data = json.dumps([p.uuid, p.user.id, p.project.id, p.region, str(server), token])
    return RUNTIME / ("ticket-" + hashlib.sha256(data.encode()).hexdigest())


def _issue(p, server):
    now = time.time()
    count = 0
    for f in RUNTIME.glob("ticket-*"):
        with suppress(FileNotFoundError):
            if now - f.stat().st_mtime >= TTL:
                f.unlink()
            else:
                count += 1
    if count >= 128:
        raise HTTPException(429, "终端请求较多，请稍后重试。")
    token = secrets.token_urlsafe(32)
    _ticket_path(p, server, token).touch(mode=0o600, exist_ok=False)
    return token


def _consume(p, server, token):
    if not isinstance(token, str) or not re.fullmatch(r"[\w-]{43}", token, re.ASCII):
        return False
    f = _ticket_path(p, server, token)
    try:
        stamp = f.stat().st_mtime
        f.unlink()  # atomic winner across Gunicorn workers
    except FileNotFoundError:
        return False
    return 0 <= time.time() - stamp < TTL


@router.post("/{server}/sessions", include_in_schema=False)
def issue(server: UUID, request: Request):
    if (not _origin(request)
            or request.headers.getlist("x-skyline-action") != ["open-web-ssh"]
            or request.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in request.headers):
        raise HTTPException(403, "请从 Skyline 云主机页面发起连接。")
    p = _http_profile(request)
    target, name = _authorize(p, server)
    ticket = _issue(p, server)
    LOG.info("WebSSH issued user=%s project=%s server=%s", p.user.id, p.project.id, server)
    return JSONResponse({"ticket": ticket, "expires_in": TTL, "name": name,
                         "username": target.username, "address": target.address},
                        headers={"Cache-Control": "private, no-store", "Pragma": "no-cache"})


@router.websocket("/{server}/ws")
async def terminal(server: UUID, ws: WebSocket):
    if not _origin(ws) or not ws.headers.get("cookie"):
        await ws.close(code=1008)
        return
    await ws.accept()
    started = time.monotonic()
    p = None
    message, code = None, 1000
    try:
        raw = await asyncio.wait_for(ws.receive_text(), 6)
        if len(raw) > 256:
            raise HTTPException(403)
        frame = json.loads(raw)
        if (not isinstance(frame, dict) or set(frame) != {"type", "ticket", "cols", "rows"}
                or frame["type"] != "auth"):
            raise HTTPException(403)
        dimensions(frame)
        p = await asyncio.wait_for(asyncio.to_thread(_ws_profile, ws), 8)
        if not _consume(p, server, frame.pop("ticket")):
            raise TerminalError("本次连接凭据已失效，请重连。")
        del raw
        target, _ = await asyncio.wait_for(asyncio.to_thread(_authorize, p, server), 8)
        expiry = _expiry(p)
        recheck = time.monotonic() + 60

        def ready():
            LOG.info("WebSSH ready user=%s project=%s server=%s", p.user.id, p.project.id, server)

        async def guard():
            nonlocal recheck
            if (time.time() >= expiry or time.monotonic() - started > 3600
                    or await asyncio.wait_for(asyncio.to_thread(_revoked, p.uuid), 5)):
                raise TerminalError("会话已到期，请重新登录后连接。")
            if time.monotonic() >= recheck:
                fresh = await asyncio.wait_for(asyncio.to_thread(_ws_profile, ws), 8)
                latest, _ = await asyncio.wait_for(asyncio.to_thread(_authorize, fresh, server), 8)
                if latest != target or fresh.uuid != p.uuid:
                    raise TerminalError("授权已变更，请重连。")
                recheck = time.monotonic() + 60

        with slot(RUNTIME, server):
            await serve_terminal(ws, target, frame, guard, ready)
    except WebSocketDisconnect:
        return
    except TerminalError as err:
        message, code = str(err), 1008
    except (HTTPException, ValueError, KeyError, TypeError):
        message, code = "会话验证失败，请重新登录并核对权限。", 1008
    except asyncio.TimeoutError:
        message, code = "连接超时，请核对安全组、网络及 SSH 服务。", 1011
    except Exception as err:
        LOG.warning("WebSSH failed server=%s kind=%s", server, type(err).__name__)
        message, code = "终端不可用，请检查登录状态或联系管理员。", 1011
    finally:
        LOG.info("WebSSH closed user=%s server=%s seconds=%d code=%d",
                 p.user.id if p else "-", server, time.monotonic() - started, code)
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            if message:
                await ws.send_json({"type": "error", "message": message})
            await ws.close(code=code)
