#!/usr/bin/env python3
"""Read an IPA deploy archive in place and emit only allowlisted step facts."""

import datetime as dt
import gzip
import json
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
import zlib


DEPLOY_DIR = Path('/var/log/ironic/deploy')
ARCHIVE_NAME = re.compile(
    r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}'
    r'_[A-Za-z0-9_.-]{1,128}_(\d{4}-\d\d-\d\d-\d\d-\d\d-\d\d)\.tar\.gz'
)
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_TAR = 128 * 1024 * 1024
MAX_JOURNAL = 16 * 1024 * 1024
MAX_LINE = 16 * 1024
UTC = dt.timezone.utc
JOURNAL_RECORD = re.compile(
    r'^[A-Z][a-z]{2}\s+\d{1,2}\s+\d\d:\d\d:\d\d(?:\.\d+)?\s+[^:\n]+:\s+'
    r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[.,]\d{1,6})\s+\d+\s+'
    r'(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(ironic_python_agent(?:\.[a-z_]+)+)\s+\[[^\]]*\]\s+(.*)'
)
DEVICE = r'/dev/(?:sd[a-z]{1,3}|vd[a-z]{1,3}|nvme\d{1,3}n\d{1,3})(?![a-zA-Z0-9_/])'
DEVICE_MENTION = re.compile(DEVICE)


class BoundedStream:
    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def read(self, size):
        data = self.stream.read(min(size, self.remaining + 1))
        if len(data) > self.remaining:
            raise ValueError('tar exceeds configured limit')
        self.remaining -= len(data)
        return data


def step_fact(module, level, message):
    if level not in ('INFO', 'DEBUG'):
        return None
    body = message.lower()
    if module == 'ironic_python_agent.extensions.standby':
        written = re.match(r'image\b.{0,80}\bwritten\s+to\s+device\s+(' + DEVICE + r')', body)
        if written:
            return 'write_image', f'镜像已写入目标磁盘 {written[1]}。'
        if re.match(r'image\b.{0,80}\bdownloaded\b', body):
            return 'write_image', '系统镜像下载完成。'
        if re.match(r'(?:attempting to |starting to )?download(?:ing)?\b.{0,40}\bimage\b', body):
            return 'write_image', '开始下载系统镜像。'
        if re.match(r'verifying image\b.{0,300}\b(?:sha256|sha512|sha1|md5)\s+checksum\b', body):
            return 'write_image', '正在校验系统镜像摘要。'
        if re.search(r'\b(?:checksum|hash)\b.{0,40}\b(?:matches|verified|validated|correct)\b', body):
            return 'write_image', '系统镜像摘要校验通过。'
    if module == 'ironic_python_agent.partition_utils' and level == 'INFO':
        if re.match(r'config[ _-]?drive\b.{0,70}\bsuccessfully\b.{0,20}\bcopied\b.{0,45}\bpartition\b', body):
            return 'write_image', '配置盘数据已写入分区。'
    if module == 'ironic_python_agent.device_hints':
        device = DEVICE_MENTION.search(body)
        if device and body.startswith('root device found') and re.search(r'\bmatches\b.{0,70}\bhints\b', body):
            return 'write_image', f'根设备提示已匹配目标磁盘 {device[0]}。'
    if module == 'ironic_python_agent.disk_utils':
        device = DEVICE_MENTION.search(body)
        if device and re.search(r'\bfind\w*\s+(?:the\s+)?efi partition\b|\b(?:looking|searching)\s+for\s+(?:the\s+)?efi partition\b', body):
            return 'prepare_instance_boot', f'检查目标磁盘 {device[0]} 的 EFI 分区。'
    if module == 'ironic_python_agent.extensions.base':
        if re.search(r'\bcompleted\b.{0,80}\binstall_bootloader\b|\binstall_bootloader\b.{0,80}\bcompleted\b', body):
            if not re.search(r"\b(?:failed|error|failure)\b", body[:150]):
                return 'prepare_instance_boot', 'IPA 安装引导命令已完成。'
    return None


def journal_facts(journal, archive_time):
    events = []
    unique = set()
    for raw in journal:
        if len(raw) > MAX_LINE:
            continue
        record = JOURNAL_RECORD.match(raw.decode('utf-8', errors='replace'))
        if not record:
            continue
        stamp, level, module, message = record.groups()
        moment = dt.datetime.fromisoformat(stamp.replace(',', '.')).replace(tzinfo=UTC)
        if not archive_time - dt.timedelta(days=1) <= moment <= archive_time + dt.timedelta(minutes=5):
            continue
        fact = step_fact(module, level, message)
        if not fact or fact in unique:
            continue
        unique.add(fact)
        events.append({'time': moment.isoformat(timespec='milliseconds'), 'step': fact[0], 'message': fact[1]})
    return sorted(events, key=lambda event: event['time'])


def read_archive(argument):
    path = Path(argument)
    match = ARCHIVE_NAME.fullmatch(path.name)
    if not match or path.parent not in (Path('.'), DEPLOY_DIR):
        raise ValueError('an archive in the Ironic deploy directory is required')
    archive_time = dt.datetime.strptime(match[1], '%Y-%m-%d-%H-%M-%S').replace(tzinfo=UTC)
    directory = os.open(DEPLOY_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as archive:
            info = os.fstat(archive.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or not 0 < info.st_size <= MAX_ARCHIVE:
                raise ValueError('unexpected archive type, mode or size')
            with gzip.GzipFile(fileobj=archive) as compressed:
                with tarfile.open(fileobj=BoundedStream(compressed, MAX_TAR), mode='r|') as tar:
                    for member in tar:
                        if member.name not in ('journal', './journal'):
                            continue
                        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or not 0 < member.size <= MAX_JOURNAL:
                            raise ValueError('unexpected journal member')
                        with tar.extractfile(member) as journal:
                            return journal_facts(journal, archive_time)
    finally:
        os.close(directory)
    return []


def main(argv):
    if len(argv) != 2:
        print('[]')
        return 2
    try:
        events = read_archive(argv[1])
    except (OSError, EOFError, ValueError, tarfile.TarError, zlib.error):
        print('[]')
        return 1
    print(json.dumps(events, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
