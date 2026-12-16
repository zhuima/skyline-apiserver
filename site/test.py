"""Offline tests for the standalone bare metal services. Requires Linux."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

base = Path(__file__).resolve().parent
fs = base / "rootfs"
lib = fs / "usr/local/lib"
front = fs / "opt/skyline"
paths = [
    base / "tests",
    front / "bmc",
    fs / "opt/openstack-web-preview",
    lib / "ironic-events",
    lib / "skyline-delivery",
    lib / "skyline-power",
    lib / "skyline-inventory",
    base / "offline",
    fs / "root/ironic-redfish-sync",
]
env = dict(
    os.environ,
    PYTHONPATH=os.pathsep.join(map(str, paths)),
    PYTHONDONTWRITEBYTECODE="1",
    TZ="Asia/Shanghai",
)
failures = []


def run(name, cmd, cwd=base):
    print(">>>", name, flush=True)
    if subprocess.run(cmd, env=env, cwd=cwd).returncode:
        failures.append(name)


py = [sys.executable, "-B", "-m", "unittest"]
with tempfile.TemporaryDirectory() as isolated:
    # Keep skyline_apiserver/types from shadowing the Python standard library.
    shutil.copyfile(
        base.parent / "skyline_apiserver/site_boot.py", Path(isolated) / "site_boot.py"
    )
    env["PYTHONPATH"] += os.pathsep + isolated
    run("Python site tests", py + ["discover", "-s", "tests", "-p", "test_*.py"])
run("Redfish sync", py + ["test_redfish_sync"])
if failures:
    sys.exit("Failed: " + ", ".join(failures))
print("All offline checks passed.")
