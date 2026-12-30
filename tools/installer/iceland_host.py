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
import tempfile
import termios
import time
import tty
import zlib

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / 'boot/menu'))
import config as menu_config  # noqa: E402
import esp_bundle  # noqa: E402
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


def cmd_stage_esp(args) -> int:
    record = esp_bundle.deploy_esp_bundle(args.bundle, args.target_esp)
    if args.systems:
        systems = tuple(s.strip() for s in args.systems.split(',') if s.strip())
        toml_path = args.target_esp / 'EFI/UniXNU/unixnu.toml'
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = toml_path.with_name(toml_path.name + '.tmp')
        tmp.write_text(menu_config.generate_unixnu_toml(systems), encoding='utf-8')
        tmp.replace(toml_path)
        record['systems'] = list(systems)
    print(json.dumps(record, indent=2))
    return 0


SYNTHETIC_DRY_RUN_SGDISK = """Disk /dev/sda: 124444672 sectors, 474.7 GiB
Sector size (logical/physical): 4096/4096 bytes
Disk identifier (GUID): 11111111-2222-3333-4444-555555555555
Partition table holds up to 128 entries
Main partition table begins at sector 2 and ends at sector 5
First usable sector is 6, last usable sector is 124444666
Partitions will be aligned on 2048-sector boundaries
Total free space is 0 sectors (0 bytes)

Number  Start (sector)    End (sector)  Size       Code  Name
   1               6               7   8.0 KiB     FFFF  ssd
  11           49736          115271   256.0 MiB   FFFF  rawdump
  14          369388         3617585   12.4 GiB    FFFF  super
  15         3617586       124444666   460.9 GiB   FFFF  userdata
"""


def cmd_dry_run_install(args) -> int:
    import tablet_tx

    def _run_in(root: Path) -> dict:
        esp = root / 'esp'
        work = root / 'work'
        env_src = root / 'env'
        env_src.mkdir(parents=True, exist_ok=True)
        for fn in ('Image', 'initramfs.img', 'iceland.dtb', 'cmdline'):
            (env_src / fn).write_bytes(b'DRYRUN')

        if args.esp_bundle:
            seed_efi = esp / 'EFI/UniXNU/UniXNU.efi'
            seed_efi.parent.mkdir(parents=True, exist_ok=True)
            seed_efi.write_bytes(b'PREVIOUS-UNIXNU-EFI-PLACEHOLDER')

        ran_cmds: list[list[str]] = []
        steps: list[tuple[str, str]] = []

        def fake_run(cmd: list[str]) -> tuple[int, str]:
            ran_cmds.append(cmd)
            if cmd[0] == 'sgdisk' and cmd[1].startswith('--backup='):
                Path(cmd[1].split('=', 1)[1]).write_bytes(b'SYNTHETIC-GPT-BACKUP')
            return 0, 'ok'

        def fake_asm(target: Path, scratch: Path, progress_cb=None) -> dict:
            return {'count': 3, 'image_bytes': 123456, 'synthetic': True}

        tx = tablet_tx.TabletTransaction(
            args.layout,
            esp_mount=esp,
            work_dir=work,
            run_cmd=fake_run,
            assembler=fake_asm,
            step_cb=lambda s, st: steps.append((s, st)),
            allow_unverified_prefix=True,
            env_source_dir=env_src,
            esp_bundle_dir=args.esp_bundle,
        )
        check_info = tx.check(SYNTHETIC_DRY_RUN_SGDISK)
        part_info = tx.partition()
        asm_info = tx.download_and_assemble(root / 'unixnu.img', root / 'scratch')
        boot_info = tx.stage_boot(backup_dir=Path(part_info['backup_dir']))

        prev_rotated = (esp / 'EFI/UniXNU/UniXNU.prev.efi').is_file()
        return {
            'mode': 'offline_dry_run',
            'hardware_io': False,
            'hardware_tested': False,
            'layout': args.layout,
            'partitions': check_info['partitions'],
            'commands_run': len(ran_cmds),
            'assembled': asm_info,
            'esp_bundle': str(args.esp_bundle) if args.esp_bundle else None,
            'prev_efi_rotated': prev_rotated,
            'steps': [f'{s}:{st}' for s, st in steps],
            'unixnu_toml': str(boot_info['unixnu_toml']),
            'state_finished': boot_info['state']['finished'],
        }

    if args.out:
        out = args.out.resolve()
        out.mkdir(parents=True, exist_ok=True)
        summary = _run_in(out)
    else:
        with tempfile.TemporaryDirectory(prefix='iceland-dry-run-') as tmp:
            summary = _run_in(Path(tmp))
    print(json.dumps(summary, indent=2))
    return 0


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

    pe = sub.add_parser('stage-esp', help='Verify and atomically deploy an ESP bundle into a target ESP directory')
    pe.add_argument('--bundle', type=Path, required=True)
    pe.add_argument('--target-esp', type=Path, required=True)
    pe.add_argument('--systems', help='Comma-separated OS list for EFI/UniXNU/unixnu.toml override')
    pe.set_defaults(func=cmd_stage_esp)

    pr = sub.add_parser('dry-run-install', help='Run full 5-step TabletTransaction offline with mocked disk IO')
    pr.add_argument('--layout', choices=tuple(iceland_layout.LAYOUT_SYSTEMS), default='android-macos')
    pr.add_argument('--esp-bundle', type=Path)
    pr.add_argument('--out', type=Path)
    pr.set_defaults(func=cmd_dry_run_install)

    args = p.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
