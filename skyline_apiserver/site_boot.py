"""Skyline boot snapshots in Ironic node metadata. No separate cache database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from hmac import compare_digest
import fcntl
import logging
import os
from pathlib import Path
import threading
import time
from uuid import UUID

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

router = APIRouter()
LOG = logging.getLogger("skyline.boot")
RELAY = "http://127.0.0.1:16385/v1/nodes"
KEY = "boot_device_snapshot"
STATE = ("driver", "management_interface", "power_state", "provision_state")
FIELDS = ",".join(
    (
        "uuid",
        "name",
        "extra",
        *STATE,
        "target_power_state",
        "target_provision_state",
        "maintenance",
        "reservation",
    )
)
TARGETS = {
    "10000000-0000-4000-8000-000000000002": "examplelab-91002",
    "10000000-0000-4000-8000-000000000003": "examplelab-91003",
    "10000000-0000-4000-8000-000000000004": "examplelab-91004",
}
LOCKS = Path("/var/lib/skyline")
REFRESH_AFTER = 120
MAX_AGE = 300
V = "1.81"
profile_guard = threading.Lock()
check_after = 0.0


def relay(token, suffix, *, snapshot=None):
    """No client-controlled path, method, or JSON Patch. Recheck scope at the relay."""
    method = "GET"
    options = {}
    headers = {"X-Auth-Token": token, "X-OpenStack-Ironic-API-Version": V}
    if snapshot is not None:
        if suffix not in {"/" + uid for uid in TARGETS}:
            raise HTTPException(403, "Invalid node for snapshot")
        method = "PATCH"
        headers["Content-Type"] = "application/json-patch+json"
        options["json"] = [{"op": "add", "path": "/extra/" + KEY, "value": snapshot}]
    try:
        with requests.Session() as s:
            s.trust_env = False
            with s.request(
                method,
                RELAY + suffix,
                headers=headers,
                allow_redirects=False,
                timeout=(2, 22),
                **options
            ) as response:
                if response.status_code not in ((200, 202, 204) if method == "PATCH" else (200,)):
                    status = response.status_code
                    raise HTTPException(
                        status
                        if status in (400, 401, 403, 404, 406, 409, 429, 503, 504)
                        else 502,
                        "Ironic operation failed",
                    )
                if method == "PATCH":
                    return
                result = response.json()
                if not isinstance(result, dict):
                    raise HTTPException(502, "Invalid Ironic response")
                return result
    except requests.Timeout:
        raise HTTPException(504, "Ironic timed out") from None
    except (requests.RequestException, ValueError):
        raise HTTPException(502, "Ironic unavailable") from None


def get_node(token, uid):
    node = relay(token, "/" + uid + "?fields=" + FIELDS)
    if node.get("uuid") != uid:
        raise HTTPException(502, "Unexpected node response")
    return node


def eligible(node):
    uid = node.get("uuid")
    return (
        uid in TARGETS
        and node.get("name") == TARGETS[uid]
        and node.get("management_interface") == "redfish"
        and node.get("provision_state") in ("manageable", "available", "active")
        and not node.get("maintenance")
        and not node.get("target_power_state")
        and not node.get("target_provision_state")
        and isinstance(node.get("extra"), dict)
    )


def boot_fields(data):
    if not isinstance(data, dict) or not {"boot_device", "persistent"} <= data.keys():
        raise ValueError("Missing boot fields")
    value, flag = data["boot_device"], data["persistent"]
    if (
        value is not None
        and (
            not isinstance(value, str)
            or not value.isascii()
            or len(value) > 48
            or not value.replace("_", "").isalnum()
        )
    ) or (flag is not None and type(flag) is not bool):
        raise ValueError("Invalid boot data")
    return {"boot_device": value, "persistent": flag}


def live(token, uid):
    try:
        data = boot_fields(relay(token, "/" + uid + "/management/boot_device"))
    except ValueError:
        raise HTTPException(502, "Invalid boot response") from None
    return data, datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def context(node):
    return {k: node.get(k) for k in STATE}


def read(node, age=MAX_AGE):
    if not eligible(node):
        return None
    record = node["extra"].get(KEY)
    if not isinstance(record, dict) or record.get("state") != context(node):
        return None
    try:
        stamp = record["collected_at"]
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None or not 0 <= time.time() - dt.timestamp() < age:
            return None
        return boot_fields(record), stamp
    except (KeyError, OverflowError, TypeError, ValueError):
        return None


@contextmanager
def lock(uid, wait):
    # Empty, process-scoped advisory locks. All actual data lives in Ironic.
    assert uid in TARGETS
    fd = os.open(
        LOCKS / (".boot-" + uid + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.10)
        yield True
    finally:
        os.close(fd)


def refresh_node(token, uid, *, force=False, background=False):
    with lock(uid, 0 if background else 16) as held:
        if not held:
            if background:
                return None
            raise HTTPException(503, "Boot refresh in progress")
        node = get_node(token, uid)
        if not eligible(node):
            return None if background else (*live(token, uid), "BYPASS")
        latest = read(node, REFRESH_AFTER if background else MAX_AGE)
        if latest and not force:
            return (*latest, "HIT_WAIT")
        if node.get("reservation") and background:
            return None
        data, at = live(token, uid)
        # Re-read after the slow hardware call to avoid writing during a state change.
        after = get_node(token, uid)
        if (
            not eligible(after)
            or after.get("reservation")
            or context(node) != context(after)
            or after["extra"].get(KEY) != node["extra"].get(KEY)
        ):
            return data, at, "LIVE_UNCACHED"
        record = {**data, "collected_at": at, "state": context(after)}
        try:
            relay(token, "/" + uid, snapshot=record)
            saved = get_node(token, uid)
            if (saved.get("extra") or {}).get(KEY) != record:
                raise HTTPException(502, "Snapshot readback failed")
        except HTTPException as error:
            if error.status_code in (401, 403, 404):
                raise
            LOG.warning("Boot metadata not saved for %s status=%s", uid, error.status_code)
            return data, at, "LIVE_UNCACHED"
        return data, at, "REFRESH" if force else "MISS"


def warm_one(token, uid):
    try:
        refresh_node(token, uid, background=True)
    except (HTTPException, OSError) as exc:
        LOG.warning("Boot refresh %s status=%s", uid, getattr(exc, "status_code", "lock"))


def warm(token):
    # Process-local throttle only. Each worker rechecks the shared Ironic snapshot.
    global check_after
    with profile_guard:
        if time.monotonic() < check_after:
            return
        check_after = time.monotonic() + 45
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda uid: warm_one(token, uid), TARGETS))


def on_profile(request, response):
    if (
        not getattr(request.state, "skyline_session", False)
        or request.url.path != "/api/v1/profile"
        or response.status_code != 200
        or response.background
    ):
        return
    p = getattr(request.state, "profile", None)
    if (
        p
        and p.region == "RegionOne"
        and p.project.name == "admin"
        and any(r.name == "admin" for r in p.roles)
    ):
        response.background = BackgroundTask(warm, p.keystone_token)


@router.get("/baremetal/boot-snapshots/{node_id}", include_in_schema=False)
def snapshot(node_id: UUID, request: Request, refresh: bool = False):
    uid = str(node_id)
    p = getattr(request.state, "profile", None)
    tokens = request.headers.getlist("x-auth-token")
    if (
        not getattr(request.state, "skyline_session", False)
        or not p
        or len(tokens) != 1
        or not compare_digest(tokens[0].encode(), p.keystone_token.encode())
    ):
        raise HTTPException(401, "Matching Skyline session and Keystone token required")
    if p.region != "RegionOne":
        raise HTTPException(403, "Region mismatch")
    token = p.keystone_token
    node = get_node(token, uid)
    force = refresh or request.cookies.get("sky_boot_changed") == "1"
    hit = None if force else read(node)
    if hit:
        data, at = hit
        mode = "HIT"
    elif not eligible(node):
        data, at = live(token, uid)
        mode = "BYPASS"
    else:
        try:
            data, at, mode = refresh_node(token, uid, force=force)
        except OSError:
            data, at = live(token, uid)
            mode = "LIVE_UNCACHED"
    result = JSONResponse(
        data,
        headers={
            "Cache-Control": "private, no-store",
            "X-Skyline-Boot-Cache": mode,
            "X-Skyline-Boot-Checked-At": at,
            "X-OpenStack-Ironic-API-Version": V,
        },
    )
    if request.cookies.get("sky_boot_changed") == "1":
        result.delete_cookie(
            "sky_boot_changed",
            path="/api/openstack/regionone/ironic/v1/nodes/" + uid + "/management/boot_device",
            httponly=True,
            samesite="strict",
        )
    return result
