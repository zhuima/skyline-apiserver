"""Offline checks for multi-worker admission and the fixed destination policy."""
import json
import os
from pathlib import Path
import socket
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from test_endpoint import BINDING, ID, NIC, VM, profile, site, ORIGIN
from fastapi import HTTPException
from starlette.requests import Request
from skyline_apiserver.site_ssh_transport import TerminalError, command, dimensions, slot

SERVER = UUID(ID)


class WebSSHTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        d = Path(temp.name)
        for ctx in (patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(d),
                                           "SKYLINE_WEBSSH_ORIGIN": ORIGIN}),
                    patch.object(site, "SOCKETS", d), patch.object(site, "RUNTIME", d),
                    patch.object(site, "_cloud", return_value=(VM, NIC))):
            ctx.start()
            self.addCleanup(ctx.stop)
        (d / ("webssh-" + ID + ".json")).write_text(json.dumps(BINDING))
        for pre in ("webssh-key-", "webssh-host-"):
            (d / (pre + ID)).touch()
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(d / (ID + ".sock")))

    def test_only_exact_guest(self):
        t, _ = site._authorize(profile, SERVER)
        cmd = command(t)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("EscapeChar=none", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[-1], BINDING["address"])
        for attr, value in (("user", SimpleNamespace(id="other")), ("project", SimpleNamespace(id="other")),
                            ("region", "other"), ("roles", []), ("exp", 1)):
            with self.subTest(attr=attr), self.assertRaises(HTTPException):
                site._authorize(SimpleNamespace(**{**vars(profile), attr: value}), SERVER)

    def test_cloud_changes(self):
        for vm, port in [
            (dict(VM, status="SHUTOFF"), NIC), (dict(VM, tenant_id="other"), NIC),
            (dict(VM, key_name="other"), NIC), (dict(VM, user_id="other"), NIC),
            (dict(VM, image={"id": "rebuilt"}), NIC), (dict(VM, created="-"), NIC),
            (VM, dict(NIC, fixed_ips=[])), (VM, dict(NIC, status="DOWN")),
            (VM, dict(NIC, device_id="other")), (VM, dict(NIC, device_owner="network:router")),
            (VM, dict(NIC, project_id="other")), (VM, dict(NIC, id="other")),
        ]:
            with patch.object(site, "_cloud", return_value=(vm, port)), self.assertRaises(HTTPException):
                site._authorize(profile, SERVER)

    def test_ticket(self):
        token = site._issue(profile, SERVER)
        other = SimpleNamespace(**{**vars(profile), "uuid":"second"})
        self.assertFalse(site._consume(other, SERVER, token))
        self.assertFalse(site._consume(profile, UUID(int=1), token))
        self.assertTrue(site._consume(profile, SERVER, token))
        self.assertFalse(site._consume(profile, SERVER, token))
        old = site._issue(profile, SERVER)
        stamp = time.time() - site.TTL - 1
        os.utime(site._ticket_path(profile, SERVER, old), (stamp, stamp))
        self.assertFalse(site._consume(profile, SERVER, old))

    def test_slots(self):
        with slot(site.RUNTIME, SERVER), slot(site.RUNTIME, SERVER):
            with self.assertRaises(TerminalError), slot(site.RUNTIME, SERVER):
                self.fail()
        with slot(site.RUNTIME, SERVER):
            pass

    def test_origins(self):
        def conn(origin, host, query=b""):
            return Request({"type":"http","scheme":"http","path":"/","headers":[
                (b"host", host.encode()), (b"origin", origin.encode())],"query_string":query})
        host = ORIGIN.split("//")[1]
        self.assertTrue(site._origin(conn(ORIGIN, host)))
        self.assertFalse(site._origin(conn("https://other.invalid", host)))
        self.assertFalse(site._origin(conn(ORIGIN, "other.invalid")))
        self.assertFalse(site._origin(conn(ORIGIN, host, b"ticket=do-not-log")))
        with patch.dict(os.environ, {"SKYLINE_WEBSSH_ORIGIN": ""}):
            self.assertFalse(site._origin(conn(ORIGIN, host)))

    def test_terminal_dimensions(self):
        for cols in (1, -3, 10000000, 50.5, True, "100"):
            with self.assertRaises(TerminalError):
                dimensions(dict(cols=cols, rows=40))


if __name__ == "__main__":
    unittest.main()
