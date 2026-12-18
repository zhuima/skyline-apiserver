# Licensed under the Apache License, Version 2.0
"""Bounded PTY bridge. The caller supplies an authorized, pinned guest target."""
from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import pty
import signal
import struct
import termios
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from starlette.websockets import WebSocketDisconnect


class TerminalError(Exception):
    """Only use static, end-user safe messages here."""


@dataclass(frozen=True)
class Target:
    server: UUID
    username: str
    address: str
    identity: Path
    known_hosts: Path
    proxy: Path


def dimensions(frame):
    cols, rows = frame.get("cols"), frame.get("rows")
    if (type(cols) is not int or type(rows) is not int or
            not 2 <= cols <= 1000 or not 1 <= rows <= 500):
        raise TerminalError("终端尺寸无效。")
    return cols, rows


def resize(fd, frame):
    cols, rows = dimensions(frame)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def command(t):
    # The proxy path is derived exclusively from the validated UUID, never
    # a request parameter. Identity and host-key files are systemd credentials.
    import re
    from ipaddress import IPv4Address

    if (not re.fullmatch(r"/[0-9a-zA-Z/_.-]+", str(t.proxy))
            or t.proxy.name != str(t.server) + ".sock"
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", t.username)
            or t.username == "root" or str(IPv4Address(t.address)) != t.address):
        raise TerminalError("终端目标配置无效。")
    options = [
        "ProxyCommand=/usr/bin/nc -U " + str(t.proxy),
        "HostKeyAlias=" + str(t.server),
        "UserKnownHostsFile=" + str(t.known_hosts),
        "GlobalKnownHostsFile=/dev/null", "StrictHostKeyChecking=yes",
        "UpdateHostKeys=no", "VerifyHostKeyDNS=no", "BatchMode=yes",
        "IdentitiesOnly=yes", "IdentityAgent=none", "ForwardAgent=no",
        "PreferredAuthentications=publickey", "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no", "ClearAllForwardings=yes",
        "PermitLocalCommand=no", "EscapeChar=none", "ConnectionAttempts=1",
        "ConnectTimeout=8", "ServerAliveInterval=20", "ServerAliveCountMax=2",
        "LogLevel=ERROR",
    ]
    args = ["/usr/bin/ssh", "-F", "/dev/null", "-tt", "-i", str(t.identity)]
    for opt in options:
        args.extend(("-o", opt))
    return args + ["-l", t.username, "--", t.address]


@contextmanager
def slot(directory, server):
    """Two tabs per guest across workers; a crashed worker releases its locks."""
    for number in range(2):
        lock = directory / f"active-{server}-{number}"
        with lock.open("a") as fp:
            try:
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield
            return
    raise TerminalError("该云主机已有两个终端，请先断开一个会话。")


async def _wait_fd(fd, reading):
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    register = loop.add_reader if reading else loop.add_writer
    remove = loop.remove_reader if reading else loop.remove_writer

    def ready():
        if not future.done():
            future.set_result(True)

    register(fd, ready)
    try:
        await future
    finally:
        remove(fd)


async def _read(fd):
    while True:
        try:
            return os.read(fd, 32768)
        except BlockingIOError:
            await _wait_fd(fd, True)
        except OSError as err:
            if err.errno == errno.EIO:
                return b""
            raise


async def _write(fd, payload):
    view = memoryview(payload)
    while view:
        try:
            view = view[os.write(fd, view):]
        except BlockingIOError:
            await _wait_fd(fd, False)


async def _stop(proc):
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


async def _relay(ws, proc, master, guard):
    activity = time.monotonic()

    async def from_browser():
        nonlocal activity
        while True:
            frame = await ws.receive()
            if frame["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            data = frame.get("bytes")
            if data is not None and 0 < len(data) <= 65536:
                activity = time.monotonic()
                await _write(master, data)
                continue
            raw = frame.get("text") or ""
            if len(raw) > 160:
                raise TerminalError("终端消息过长。")
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = None
            if (not isinstance(msg, dict) or msg.get("type") != "resize"
                    or set(msg) != {"type", "cols", "rows"}):
                raise TerminalError("终端请求无效，请重连。")
            resize(master, msg)
            proc.send_signal(signal.SIGWINCH)

    async def to_browser():
        while True:
            chunk = await _read(master)
            if not chunk:
                return
            await asyncio.wait_for(ws.send_bytes(chunk), 15)

    async def check_session():
        while True:
            await asyncio.sleep(10)
            if time.monotonic() - activity >= 900:
                raise TerminalError("终端空闲超过 15 分钟，请重新连接。")
            await guard()

    tasks = [asyncio.create_task(fn()) for fn in (from_browser, to_browser, check_session)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve_terminal(ws, target, first, guard, on_ready):
    master, slave = pty.openpty()
    proc = None
    try:
        os.set_blocking(master, False)
        resize(master, first)
        proc = await asyncio.create_subprocess_exec(
            *command(target), stdin=slave, stdout=slave, stderr=asyncio.subprocess.PIPE,
            env={"TERM": "xterm-256color", "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
                 "HOME": "/nonexistent", "SHELL": "/bin/sh"},
            start_new_session=True, close_fds=True,
        )
        os.close(slave)
        slave = None
        # SSH diagnostic output goes to a separate pipe. A TCP connection alone
        # is not evidence that authentication and opening a shell succeeded.
        chunk = await asyncio.wait_for(_read(master), 14)
        if not chunk:
            diagnostic = await asyncio.wait_for(proc.stderr.read(8192), 3)
            if b"Host key verification" in diagnostic or b"IDENTIFICATION HAS CHANGED" in diagnostic:
                raise TerminalError("主机指纹校验失败，请通过可信渠道重新核对。")
            if b"Permission denied" in diagnostic:
                raise TerminalError("SSH 密钥认证失败，请核对云主机账号和授权密钥。")
            raise TerminalError("无法建立 SSH 会话，请核对安全组、网络和 SSH 服务。")
        await guard()
        on_ready()
        await ws.send_json({"type": "ready"})
        await ws.send_bytes(chunk)
        await _relay(ws, proc, master, guard)
        status = await asyncio.wait_for(proc.wait(), 3)
        if status == 255:
            raise TerminalError("SSH 连接中断，请核对云主机状态或重连。")
        await ws.send_json({"type": "exit", "status": status})
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)
        if proc is not None:
            await _stop(proc)
