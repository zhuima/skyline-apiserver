"""Loopback-only browser fixture. Generates temporary keys, runs no guest commands."""
import asyncio
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import sys

import asyncssh
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from skyline_apiserver import site_webssh as site

ID = "11111111-2222-4333-8444-555555555555"
PORT = "33333333-2222-4333-8444-555555555555"
BASE = "/api/openstack/skyline/api/v1"
ORIGIN = "http://127.0.0.1:19847"
profile = SimpleNamespace(
    uuid="unit-test-session", exp=int(time.time()) + 3600, region="Test",
    keystone_token_exp="2099-12-01T00:00:00Z", user=SimpleNamespace(id="test-owner"),
    project=SimpleNamespace(id="test-tenant"), roles=[SimpleNamespace(name="admin")])
BINDING = dict(id=ID, user_id="test-owner", project_id="test-tenant", region="Test",
               port_id=PORT, address="192.0.2.42", username="ubuntu", image_id="test-os",
               key_name="ephemeral-test", created="2026-01-30T00:00:00Z")
VM = dict(id=ID, name="skyline-test", tenant_id="test-tenant", user_id="test-owner",
          status="ACTIVE", key_name="ephemeral-test", image={"id":"test-os"},
          created=BINDING["created"])
NIC = dict(id=PORT, device_id=ID, project_id="test-tenant", device_owner="compute:nova",
           status="ACTIVE", fixed_ips=[{"ip_address": BINDING["address"]}])


async def guest(proc):
    proc.stdout.write("Welcome to Skyline test\r\n$ ")
    try:
        while True:
            try:
                line = await proc.stdin.readline()
            except asyncssh.TerminalSizeChanged:
                continue
            if not line:
                break
            if line.strip() == "size":
                proc.stdout.write("SIZE %dx%d\r\n" % proc.term_size[:2])
            elif line.strip() == "whoami":
                proc.stdout.write("ubuntu\r\n")
            elif line.strip() == "exit":
                break
            else:
                proc.stdout.write("Unknown test command\r\n")
            proc.stdout.write("$ ")
    except (OSError, asyncssh.Error):
        pass
    finally:
        proc.exit(0)


async def serve_test():
    import json
    host = asyncssh.generate_private_key('ssh-ed25519')
    key = asyncssh.generate_private_key('ssh-ed25519')
    class FakeGuest(asyncssh.SSHServer):
        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, pubkey):
            return username == "ubuntu" and pubkey == key.convert_to_public()

    ssh = await asyncssh.create_server(FakeGuest, '127.0.0.1', 0,
                                       server_host_keys=[host], process_factory=guest)
    async def proxy(reader, writer):
        r, w = await asyncio.open_connection("127.0.0.1", ssh.get_port())
        async def send(a, b):
            try:
                while data := await a.read(32768):
                    b.write(data)
                    await b.drain()
            except OSError:
                pass
            finally:
                b.close()
        await asyncio.gather(send(reader, w), send(r, writer))

    with tempfile.TemporaryDirectory(prefix="sky-pty-") as directory:
        folder = Path(directory)
        os.environ["CREDENTIALS_DIRECTORY"] = directory
        os.environ["SKYLINE_WEBSSH_ORIGIN"] = ORIGIN
        site.SOCKETS = site.RUNTIME = folder
        key_file = folder / ("webssh-key-" + ID)
        key_file.write_bytes(key.export_private_key())
        key_file.chmod(0o600)
        (folder / ("webssh-host-" + ID)).write_bytes(ID.encode() + b' ' + host.export_public_key())
        (folder / ("webssh-" + ID + ".json")).write_text(json.dumps(BINDING))
        bridge = await asyncio.start_unix_server(proxy, str(folder / (ID + ".sock")))
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        @app.get(BASE + "/profile")
        def get_profile(request: Request):
            if request.headers.get("host") != ORIGIN.split("//")[1]:
                raise HTTPException(403)
            response = JSONResponse({"keystone_token":"local-only"})
            response.set_cookie("local-session", "loopback", httponly=True, samesite="strict")
            return response

        def auth(conn):
            if conn.cookies.get("local-session") != "loopback":
                raise HTTPException(401)
            return profile

        def http_auth(request):
            if request.headers.get("x-auth-token") != "local-only":
                raise HTTPException(401)
            return auth(request)

        site._http_profile = http_auth
        site._ws_profile = auth
        site._revoked = lambda _: False
        site._cloud = lambda p, sid, port_id: (VM, NIC)
        app.include_router(site.router, prefix=BASE)
        assets = ROOT.parent / "skyline-console/site/console/webssh"
        app.mount("/webssh", StaticFiles(directory=str(assets)), name="webssh")
        config = uvicorn.Config(app, host="127.0.0.1", port=19847, ws="wsproto",
                                access_log=False, log_level="warning")
        async with bridge, ssh:
            print("Isolated Web SSH fixture ready", flush=True)
            await uvicorn.Server(config).serve()

if __name__ == "__main__":
    asyncio.run(serve_test())
