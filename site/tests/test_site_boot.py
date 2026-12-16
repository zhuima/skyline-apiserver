from unittest import TestCase
from unittest.mock import patch, MagicMock
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
import site_boot as boot
from fastapi import HTTPException
from starlette.requests import Request

uid = next(iter(boot.TARGETS))
device = {"boot_device": None, "persistent": None}


def request():
    req = Request(
        {
            "type": "http",
            "headers": [(b"x-auth-token", b"mock-keystone-sentinel")],
            "path": "/api/v1/baremetal/boot-snapshots/" + uid,
        }
    )
    req.state.skyline_session = True
    req.state.profile = SimpleNamespace(
        keystone_token="mock-keystone-sentinel", region="RegionOne"
    )
    return req


class CacheTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        loc = patch.object(boot, "LOCKS", Path(temp.name))
        loc.start()
        self.addCleanup(loc.stop)
        self.node = dict(
            uuid=uid,
            name=boot.TARGETS[uid],
            driver="redfish",
            management_interface="redfish",
            power_state="power on",
            provision_state="manageable",
            extra={"hardware_inventory": {"serial_number": "original"}},
        )
        self.calls = []

    def mock(self, token, path, *, snapshot=None):
        if snapshot is not None:
            self.calls.append("write")
            self.assertEqual(path, "/" + uid)
            self.node["extra"][boot.KEY] = snapshot
            return
        if path.endswith("/boot_device"):
            self.calls.append("live")
            return device
        self.calls.append("node")
        return self.node

    def test_roundtrip_null_and_auth(self):
        with patch.object(boot, "relay", side_effect=self.mock):
            for expected, force in [("MISS", False), ("HIT", False), ("REFRESH", True)]:
                self.assertEqual(
                    boot.snapshot(uid, request(), force).headers["X-Skyline-Boot-Cache"], expected
                )
            self.assertEqual(self.calls.count("write"), 2)
            self.assertEqual(self.calls.count("live"), 2)
            self.assertEqual(
                self.node["extra"]["hardware_inventory"], {"serial_number": "original"}
            )
            self.assertNotIn("mock-keystone-sentinel", str(self.node))
            self.assertEqual(boot.read(self.node)[0], device)
        with patch.object(boot, "relay", side_effect=HTTPException(403)):
            with self.assertRaises(HTTPException) as e:
                boot.snapshot(uid, request())
            self.assertEqual(e.exception.status_code, 403)

    def test_raw_token_does_not_replace_skyline_session(self):
        req = request()
        req.state.skyline_session = False
        with patch.object(boot, "relay") as upstream:
            with self.assertRaises(HTTPException) as exc:
                boot.snapshot(uid, req)
            self.assertEqual(exc.exception.status_code, 401)
            upstream.assert_not_called()

    def test_patch_only_leaf(self):
        session = MagicMock()
        sess = session.return_value.__enter__.return_value
        sess.request.return_value.__enter__.return_value.status_code = 200
        with patch.object(boot.requests, "Session", session):
            boot.relay("mock-keystone-sentinel", "/" + uid, snapshot=device)
            self.assertEqual(sess.request.call_args.args[0], "PATCH")
            self.assertEqual(
                sess.request.call_args.kwargs["json"],
                [dict(op="add", path="/extra/boot_device_snapshot", value=device)],
            )
            with self.assertRaises(HTTPException):
                boot.relay("mock-keystone-sentinel", "/other", snapshot=device)

    def test_lock(self):
        with boot.lock(uid, 0) as one, boot.lock(uid, 0) as two:
            self.assertTrue(one)
            self.assertFalse(two)

    def test_skip_reserved_maintenance_pending(self):
        for flag in [
            "reservation",
            "maintenance",
            "target_provision_state",
            "target_power_state",
        ]:
            with patch.object(
                boot, "get_node", return_value={**self.node, flag: True}
            ), patch.object(boot, "relay") as r:
                boot.warm_one("mock-keystone-sentinel", uid)
                r.assert_not_called()

    def test_state_change_during_refresh(self):
        with patch.object(
            boot,
            "get_node",
            side_effect=[self.node, {**self.node, "provision_state": "deploying"}],
        ), patch.object(boot, "relay", side_effect=self.mock):
            self.assertEqual(boot.refresh_node("mock-keystone-sentinel", uid)[2], "LIVE_UNCACHED")
            self.assertNotIn("write", self.calls)

    def test_expiry(self):
        with patch.object(boot, "relay", side_effect=self.mock):
            boot.warm_one("mock-keystone-sentinel", uid)
            boot.warm_one("mock-keystone-sentinel", uid)
            self.assertEqual(self.calls.count("write"), 1)
            self.assertIsNone(boot.read({**self.node, "power_state": "power off"}))
            with patch.object(
                boot.time, "time", return_value=boot.time.time() + boot.MAX_AGE + 2
            ):
                self.assertIsNone(boot.read(self.node))

    def test_never_store_failures(self):
        with patch.object(boot, "get_node", return_value=self.node), patch.object(
            boot, "relay", return_value={"error": "private"}
        ) as r:
            with self.assertRaises(HTTPException):
                boot.refresh_node("mock-keystone-sentinel", uid)
            self.assertEqual(r.call_count, 1)
