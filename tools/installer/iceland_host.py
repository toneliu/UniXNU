#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host USB CDC-ACM CLI for OnePlus Pad 3 Pro (OPD2513 / iceland) RAM installer.

All hardware subcommands (`inspect`, `backup`, `dmesg`, `cmd`) operate strictly READ-ONLY.
`generate-protected` parses a captured `sgdisk --print` + `--info` dump and emits
ready-to-paste `[[installer.protected]]` TOML blocks for `boards/iceland/board.toml`.
"""
import argparse
import base64
import binascii
import glob
import gzip
import hashlib
import json
from pathlib import Path
import re
import select
import shlex
import sys
import termios
import time
import tty
import zlib

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import layout as iceland_layout  # noqa: E402

CHUNK = 4 << 20
TRIES = 5
KNOWN_RAWDUMP = (49736, 115271)
BACKUP_PARTS = ('boot_a', 'boot_b', 'init_boot_a', 'vendor_boot_a', 'abl_a', 'abl_b')


def detect_port(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    candidates = sorted(glob.glob('/dev/ttyACM*')) + sorted(glob.glob('/dev/cu.usbmodem*'))
    if not candidates:
        raise RuntimeError('No installer USB serial port found (/dev/ttyACM* or /dev/cu.usbmodem*). Pass --port.')
    if len(candidates) > 1:
        raise RuntimeError(f'Multiple USB serial ports found: {candidates}. Pass --port explicitly.')
    return candidates[0]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class FramedSerial:
    """Framed command client matching `boot/installer/server` (`I<n> <cmd>` -> BEGIN/END)."""

    def __init__(self, port: str | None = None, *, stream=None):
        self.seq = 0
        self._own_fd = None
        self._stream = stream
        if stream is None:
            dev = detect_port(port)
            fd = os_open_tty(dev)
            self._own_fd = fd
            self.port = dev
        else:
            self.port = '<stream>'

    def close(self) -> None:
        if self._own_fd is not None:
            import os
            os.close(self._own_fd)
            self._own_fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _write_line(self, line: str) -> None:
        raw = (line + '\n').encode('utf-8')
        if self._stream is not None:
            self._stream.write(raw)
            self._stream.flush()
            return
        import os
        view = memoryview(raw)
        while view:
            n = os.write(self._own_fd, view)
            view = view[n:]

    def _read_until_end(self, token: str, timeout: float) -> tuple[int, str]:
        begin_mark = f'BEGIN {token}'
        end_prefix = f'END {token} '
        deadline = time.monotonic() + timeout
        buf = bytearray()
        in_body = False
        body: list[str] = []

        def read_chunk() -> bytes:
            if self._stream is not None:
                return self._stream.readline()
            import os
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f'Timed out waiting for {token} response')
            r, _, _ = select.select([self._own_fd], [], [], rem)
            if not r:
                raise TimeoutError(f'Timed out waiting for {token} response')
            return os.read(self._own_fd, 65536)

        while True:
            if self._stream is not None:
                raw_line = read_chunk()
                if not raw_line:
                    raise EOFError(f'Stream closed before {end_prefix}')
                lines = [raw_line.decode('utf-8', errors='replace').rstrip('\r\n')]
            else:
                chunk = read_chunk()
                if not chunk:
                    raise EOFError(f'Serial closed before {end_prefix}')
                buf.extend(chunk)
                if b'\n' not in buf:
                    continue
                parts = buf.split(b'\n')
                buf = parts[-1]
                lines = [p.decode('utf-8', errors='replace').rstrip('\r') for p in parts[:-1]]
            for line in lines:
                if not in_body:
                    if line == begin_mark:
                        in_body = True
                    continue
                if line.startswith(end_prefix):
                    rc = int(line[len(end_prefix):].strip())
                    return rc, '\n'.join(body) + ('\n' if body else '')
                body.append(line)

    def run(self, command: str, timeout: float = 60.0) -> tuple[int, str]:
        self.seq += 1
        token = f'I{self.seq}'
        self._write_line(f'{token} {command}')
        return self._read_until_end(token, timeout)

    def pull_file(self, remote_path: str, local_path: Path, size_bytes: int, chunk_bytes: int = CHUNK) -> str:
        """Read-only chunked transfer using `dd | gzip -1 | base64` with CRC + size retry."""
        local_path.parent.mkdir(parents=True, exist_ok=True)
        qpath = shlex.quote(remote_path)
        digest = hashlib.sha256()
        done = 0
        with open(local_path, 'wb') as out:
            while done < size_bytes:
                want = min(chunk_bytes, size_bytes - done)
                cmd = f'dd if={qpath} bs=1 skip={done} count={want} status=none | gzip -1 | base64'
                data = None
                last_err = None
                for _ in range(TRIES):
                    rc, text = self.run(cmd, timeout=180.0)
                    if rc != 0:
                        last_err = f'remote exit {rc}'
                        continue
                    try:
                        decoded = gzip.decompress(base64.b64decode(text.encode('ascii')))
                        if len(decoded) == want:
                            data = decoded
                            break
                        last_err = f'got {len(decoded)} B, expected {want} B'
                    except (binascii.Error, EOFError, OSError, zlib.error, ValueError) as exc:
                        last_err = str(exc)
                if data is None:
                    raise RuntimeError(f'pull {remote_path}@{done} failed after {TRIES} tries: {last_err}')
                out.write(data)
                digest.update(data)
                done += want
        return digest.hexdigest()


def os_open_tty(dev: str) -> int:
    import os
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY)
    attrs = termios.tcgetattr(fd)
    tty.setraw(fd, when=termios.TCSANOW)
    attrs = termios.tcgetattr(fd)
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


def generate_protected_toml(sgdisk_text: str) -> tuple[str, list[str]]:
    """Parse sgdisk text and emit `[[installer.protected]]` TOML blocks for all partitions
    before the dynamic tail (`userdata`, `unixnu`, `macos_esp`, `macos_nvram`, `linux_*`)."""
    table = iceland_layout.parse(sgdisk_text)
    managed = iceland_layout.managed_names()
    protected = [p for p in table.parts if p.name not in managed]
    warnings: list[str] = []
    rawdump = next((p for p in protected if p.name == 'rawdump'), None)
    if rawdump is None:
        warnings.append('rawdump partition not found in captured GPT')
    elif (rawdump.first, rawdump.last) != KNOWN_RAWDUMP:
        warnings.append(
            f'rawdump LBA mismatch: captured {rawdump.first}..{rawdump.last}, '
            f'expected reference {KNOWN_RAWDUMP[0]}..{KNOWN_RAWDUMP[1]}'
        )
    lines = [
        '# Generated from read-only OPD2513 sgdisk capture (verify carefully before setting protected_prefix_verified = true)',
        f'# disk_sectors = {table.sectors}, last_usable_lba = {table.last_usable}',
        '',
    ]
    for p in protected:
        lines.extend([
            '[[installer.protected]]',
            f'number = {p.number}',
            f'first = {p.first}',
            f'last = {p.last}',
            f'name = "{p.name}"',
            f'type = "{p.kind}"',
            '',
        ])
    return '\n'.join(lines), warnings


def cmd_inspect(args) -> int:
    with FramedSerial(args.port) as ser:
        rc, info = ser.run('installer-device inspect', timeout=60)
        if rc != 0:
            raise SystemExit(f'installer-device inspect failed (rc={rc}):\n{info}')
        if args.save_sgdisk:
            args.save_sgdisk.parent.mkdir(parents=True, exist_ok=True)
            args.save_sgdisk.write_text(info, encoding='utf-8')
            print(f'saved raw inspect/sgdisk output -> {args.save_sgdisk}')
        _, fw = ser.run('cat /run/iceland/fw-status.json 2>/dev/null || echo "{}"')
        _, lsblk = ser.run('lsblk -o NAME,SIZE,PARTLABEL 2>/dev/null || true')
        print(info)
        print('=== FIRMWARE STATUS ===')
        print(fw.strip())
        print('=== BLOCK LAYOUT ===')
        print(lsblk.strip())
    return 0


def cmd_backup(args) -> int:
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    records = []
    with FramedSerial(args.port) as ser:
        rc, _ = ser.run('sgdisk --backup=/run/iceland-gpt.bak "$DISK" 2>/dev/null || sgdisk --backup=/run/iceland-gpt.bak /dev/disk/internal')
        if rc == 0:
            rc_sz, sz_txt = ser.run('stat -c %s /run/iceland-gpt.bak')
            if rc_sz == 0 and sz_txt.strip().isdigit():
                size = int(sz_txt.strip())
                dst = out / 'gpt-primary-backup.bak'
                sha = ser.pull_file('/run/iceland-gpt.bak', dst, size)
                records.append({'name': 'gpt', 'file': dst.name, 'bytes': size, 'sha256': sha})
                print(f'backed up GPT -> {dst} ({size} B, sha256={sha})')
        rc, bi = ser.run('installer-device boot-info', timeout=60)
        if rc != 0:
            raise SystemExit(f'installer-device boot-info failed (rc={rc}):\n{bi}')
        lines = [l.strip() for l in bi.splitlines() if l.strip()]
        idx = 0
        while idx + 1 < len(lines):
            parts = lines[idx].split()
            sum_parts = lines[idx + 1].split()
            idx += 2
            if len(parts) != 2 or not parts[1].isdigit() or not sum_parts:
                continue
            name, size = parts[0], int(parts[1])
            want_sha = sum_parts[0]
            dst = out / f'{name}.img'
            got_sha = ser.pull_file(f'/dev/disk/by-partlabel/{name}', dst, size)
            if got_sha != want_sha:
                raise SystemExit(f'SHA-256 mismatch for {name}: got {got_sha}, tablet reported {want_sha}')
            records.append({'name': name, 'file': dst.name, 'bytes': size, 'sha256': got_sha})
            print(f'backed up {name} -> {dst} ({size} B, sha256={got_sha})')
    (out / 'SHA256SUMS').write_text(''.join(f'{r["sha256"]}  {r["file"]}\n' for r in records), encoding='utf-8')
    (out / 'backup-manifest.json').write_text(json.dumps({'model': 'OPD2513', 'files': records}, indent=2) + '\n', encoding='utf-8')
    print(f'backup complete: {len(records)} files verified in {out}')
    return 0


def cmd_generate_protected(args) -> int:
    text = args.sgdisk.read_text(encoding='utf-8')
    toml_text, warnings = generate_protected_toml(text)
    for w in warnings:
        print(f'WARNING: {w}', file=sys.stderr)
    if args.out_toml:
        args.out_toml.parent.mkdir(parents=True, exist_ok=True)
        args.out_toml.write_text(toml_text, encoding='utf-8')
        print(f'wrote {args.out_toml}')
    else:
        print(toml_text)
    return 0


def cmd_simple(args) -> int:
    with FramedSerial(args.port) as ser:
        rc, out = ser.run(args.remote_cmd, timeout=args.timeout)
        sys.stdout.write(out)
        return rc


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    pi = sub.add_parser('inspect', help='Read-only device, GPT, and firmware status inspection')
    pi.add_argument('--port')
    pi.add_argument('--save-sgdisk', type=Path)
    pi.set_defaults(func=cmd_inspect)

    pb = sub.add_parser('backup', help='Read-only backup of GPT and boot partitions with SHA-256 verification')
    pb.add_argument('--port')
    pb.add_argument('--out', type=Path, required=True)
    pb.set_defaults(func=cmd_backup)

    pd = sub.add_parser('dmesg', help='Read-only kernel log dump')
    pd.add_argument('--port')
    pd.add_argument('--timeout', type=float, default=60.0)
    pd.set_defaults(func=cmd_simple, remote_cmd='dmesg')

    pc = sub.add_parser('cmd', help='Run a diagnostic command over USB serial')
    pc.add_argument('--port')
    pc.add_argument('--timeout', type=float, default=60.0)
    pc.add_argument('remote_cmd')
    pc.set_defaults(func=cmd_simple)

    pg = sub.add_parser('generate-protected', help='Emit [[installer.protected]] TOML from a captured sgdisk file')
    pg.add_argument('--sgdisk', type=Path, required=True)
    pg.add_argument('--out-toml', type=Path)
    pg.set_defaults(func=cmd_generate_protected)

    args = p.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
