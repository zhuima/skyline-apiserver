# Licensed under the Apache License, Version 2.0
"""Optional initial console login for explicitly provisioned lab guests.

No guest password is taken from Nova or reconstructed from user-data.
Only the credential explicitly passed by systemd may be accessed.
"""
from __future__ import annotations

import json
import os
from hmac import compare_digest
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from skyline_apiserver.client import utils
from skyline_apiserver.config import CONF
from skyline_apiserver.log import LOG

router = APIRouter()


def _profile(request):
    p = getattr(request.state, "profile", None)
    tokens = request.headers.getlist("x-auth-token")
    if (p is None or not request.cookies.get(CONF.default.session_name)
            or not getattr(request.state, "skyline_session", True)
            or len(tokens) != 1
            or not compare_digest(tokens[0].encode(), p.keystone_token.encode())):
        raise HTTPException(401, "Session or token mismatch")
    if request.headers.get("sec-fetch-site") not in (None, "same-origin"):
        raise HTTPException(403, "Same-origin requests only")
    return p


def _entry(p, sid):
    directory = os.getenv("CREDENTIALS_DIRECTORY")
    if not directory or not any(r.name == "admin" for r in p.roles):
        return None
    try:
        # Files are supplied by root at unit start. UUID validation precedes lookup.
        path = Path(directory) / ("nova-login-" + sid)
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(info, dict) or info.get("user_id") != p.user.id
            or info.get("project_id") != p.project.id
            or info.get("region") != p.region or info.get("id") != sid):
        return None
    # Re-check the caller's live visibility and the project, owner and image.
    try:
        session = utils.generate_session(p)
        compute = utils.nova_client(session, p.region, "")
        server = compute.servers.get(sid).to_dict()
    except Exception:
        raise HTTPException(403, "Instance access verification failed") from None
    if (server.get("id") != sid or server.get("tenant_id") != p.project.id
            or server.get("user_id") != p.user.id
            or not info.get("image_id")
            or (server.get("image") or {}).get("id") != info["image_id"]
            or server.get("created") != info.get("created")):
        return None
    # Keep secrets separate from metadata. Never put them into a GET response.
    if not (Path(directory) / ("nova-initial-" + sid)).is_file():
        return None
    return info


def _reply(data):
    return JSONResponse(data, headers={
        "Cache-Control": "private, no-store, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/guest-login/{server_id}", include_in_schema=False)
def login_type(server_id: UUID, request: Request):
    info = _entry(_profile(request), str(server_id))
    return _reply({"initial": bool(info), "username": info["username"] if info else None})


@router.post("/compute/guest-login/{server_id}/initial", include_in_schema=False)
def initial(server_id: UUID, request: Request):
    p = _profile(request)
    if (request.headers.get("sec-fetch-site") != "same-origin"
            or request.headers.get("x-skyline-action") != "show-initial"
            or len(request.headers.getlist("origin")) != 1
            or request.headers["origin"] != str(request.base_url).rstrip("/")):
        raise HTTPException(403, "Same-origin action required")
    info = _entry(p, str(server_id))
    if not info:
        raise HTTPException(404, "Initial login is unavailable")
    LOG.info("Initial guest login requested by user {} for server {}", p.user.id, server_id)
    path = Path(os.environ["CREDENTIALS_DIRECTORY"]) / ("nova-initial-" + str(server_id))
    return _reply({"initial_password": path.read_text(encoding="utf-8").rstrip("\r\n")})
