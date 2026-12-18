"""Assemble the site tree in a NEW empty directory. Never install or contact a service."""
import argparse
import datetime
import ipaddress
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

BASE = Path(__file__).resolve().parent
SITE = BASE / "rootfs"
API = BASE.parent / "skyline_apiserver"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def variables(path):
    defaults = read(BASE / "config/site.example.json")
    values = read(path) if path else defaults
    # Legacy profiles pinned one chassis. Discovery now reads identity from Ironic.
    values.pop("node4_hardware_uuid", None)
    if set(defaults) != set(values):
        raise SystemExit("Supply all and only keys from config/site.example.json")
    for key, v in values.items():
        if not isinstance(v, str):
            raise ValueError(key)
        if key == "legacy_acceptance_time":
            if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", v):
                raise ValueError(key)
            datetime.datetime.fromisoformat(v)
        elif key.endswith("_number"):
            if not re.fullmatch("[1-9][0-9]{4}", v):
                raise ValueError(key)
        elif key.endswith(("_ip", "_bmc")):
            ipaddress.IPv4Address(v)
        elif key.endswith("_uuid"):
            if str(uuid.UUID(v)) != v:
                raise ValueError(key)
        elif key.endswith("_fingerprint"):
            if not re.fullmatch("[a-zA-Z0-9/+]{43}", v):
                raise ValueError(key)
        elif not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", v):
            raise ValueError(key)
    for suffix in ("_ironic_uuid", "_serial", "_bmc", "_ip", "_hostname", "_number"):
        items = [v for k, v in values.items() if k.endswith(suffix)]
        if len(set(items)) != len(items):
            raise ValueError("Duplicate " + suffix)
    mapping = {v: values[k] for k, v in defaults.items()}
    terms = re.compile("|".join(re.escape(s) for s in sorted(mapping, key=len, reverse=True)))
    return lambda v: terms.sub(lambda m: mapping[m[0]], v)


def build(out, profile, console):
    if out.exists() or out.is_symlink():
        raise SystemExit("Choose a new --out path. Existing paths are never replaced.")
    inputs = [SITE, API] + ([console / "site/console"] if console else [])
    if any(out.resolve().is_relative_to(src) for src in inputs):
        raise SystemExit("Output must be outside input directories.")
    if profile:
        for directory in [BASE.parent] + ([console] if console else []):
            if out.resolve().is_relative_to(directory) or profile.resolve().is_relative_to(
                directory
            ):
                raise SystemExit(
                    "Keep private profiles and their generated output outside both repositories."
                )
    render = variables(profile)
    out.mkdir(parents=True, mode=0o700)
    fs = out / "rootfs"
    target_api = out / "skyline_apiserver"
    sources = [(SITE, fs), (API, target_api)]
    if console:
        sources.append((console / "site/console", fs / "opt/skyline"))
    for src, dst in sources:
        if not src.is_dir():
            raise FileNotFoundError(src)
        for f in sorted(src.rglob("*")):
            if not f.is_file() or "__pycache__" in f.parts or f.suffix == ".pyc":
                continue
            if f.is_symlink():
                raise RuntimeError("Unexpected symlink " + str(f))
            if (
                src != API
                and f.name != "ironic-redfish-sync"
                and not (console and src == console / "site/console"
                         and f.relative_to(src).as_posix() in {
                             "novnc/vnc_lite.html", "webssh/index.html"
                         })
                and f.suffix
                not in {
                    ".css",
                    ".js",
                    ".py",
                    ".sh",
                    ".txt",
                    ".conf",
                    ".service",
                    ".path",
                    ".timer",
                }
            ):
                raise RuntimeError("Unexpected site file " + str(f))
            dest = dst / f.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = f.read_bytes()
            if src != API or f.name == "site_boot.py":
                data = render(data.decode("utf-8")).encode("utf-8")
            dest.write_bytes(data)
            if dest.suffix == ".sh":
                dest.chmod(0o700)
    (fs / "usr/local/sbin").mkdir(parents=True, exist_ok=True)
    # Provide the files expected by the optional sync installer.
    sync = fs / "root/ironic-redfish-sync"
    for ext in ("path", "service"):
        unit = "ironic-redfish-sync." + ext
        shutil.copyfile(fs / "etc/systemd/system" / unit, sync / unit)
    shutil.copyfile(sync / "redfish_sync.py", fs / "usr/local/sbin/ironic-redfish-sync")
    offline = out / "offline"
    offline.mkdir()
    for item in (BASE / "site/offline").glob("*.py"):
        (offline / item.name).write_bytes(
            render(item.read_text(encoding="utf-8")).encode("utf-8")
        )
    for rel in (
        "ironic-events/collector.py",
        "skyline-power/site_power_history.py",
        "skyline-power/site_deployment_history.py",
    ):
        shutil.copyfile(fs / "usr/local/lib" / rel, offline / Path(rel).name)
    for item in offline.glob("*.py"):
        compile(item.read_bytes(), str(item), "exec")
    (fs / "usr/local/sbin/ironic-redfish-sync").chmod(0o700)
    if console:
        subprocess.run(
            [
                sys.executable,
                "-IB",
                str(console / "site/build.py"),
                "--assets",
                str(fs / "opt/skyline"),
                "--out",
                str(fs / "opt/skyline/console"),
            ],
            check=True,
        )
    for f in out.rglob("*.py"):
        compile(f.read_bytes(), str(f), "exec")
    print("Assembled", out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=BASE / "build/example")
    parser.add_argument(
        "--profile", type=Path, help="External bindings only. Never include credentials."
    )
    parser.add_argument(
        "--console", type=Path, help="Optional trusted checkout of the matching Console fork"
    )
    args = parser.parse_args()
    build(args.out.absolute(), args.profile, args.console.resolve() if args.console else None)
