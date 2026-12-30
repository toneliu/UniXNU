#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pure-Python SHNGROOT assembler for OnePlus Pad 3 Pro (OPD2513 / macos-27.3-26C5035r).

Reuses:
  - scripts/unixnu/ipsw.py (HTTP Range partial IPSW fetch — ~13 GiB instead of full 25 GiB)
  - tools/installer/apple_aea.py (HPKE + AES-256-GCM + liblzfse.so.1 AEA1 decryptor)
  - scripts/unixnu/udif.py (UDIF koly/mish decoder, patched in-process to use liblzfse.so.1)

No macOS hdiutil, no external `aea` binary, no out-of-tree `apfs.ko` required.
Manifest format matches scripts/unixnu/userdata.py byte-for-byte:
  offset 0..4095:
    0..7    b"SHNGROOT"
    8..11   u32 version (1 for windows-only, 2 if objects present)
    12..15  u32 count
    16..23  u64 image_bytes
    24..    count * 128-byte entries (<32sQQII32s40s)
    4064..  SHA-256(header[0:4064])
  offset 0x100000 (1 MiB aligned): window "OS", "SystemOS", "App", ...
"""
import argparse
import ctypes
import ctypes.util
import hashlib
import os
from pathlib import Path
import struct
import sys
import tomllib
from typing import Callable, Iterable

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from unixnu import ipsw as unixnu_ipsw  # noqa: E402
from unixnu import udif as unixnu_udif  # noqa: E402
import apple_aea  # noqa: E402

MIB = 1 << 20
HEADER_BYTES = 4096
MAGIC = b'SHNGROOT'
ENTRY_FMT = '<32sQQII32s40s'
ENTRY_SIZE = 128
DEFAULT_PROFILE = REPO / 'profiles/os/macos-27.3-26C5035r/profile.toml'


def _load_lzfse_lib():
    for candidate in (ctypes.util.find_library('lzfse'), 'liblzfse.so.1', 'liblzfse.so', '/lib/aarch64-linux-gnu/liblzfse.so.1'):
        if not candidate:
            continue
        try:
            lib = ctypes.CDLL(candidate)
            lib.lzfse_decode_buffer.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
            lib.lzfse_decode_buffer.restype = ctypes.c_size_t
            return lib
        except OSError:
            continue
    return None


def decode_lzfse(data: bytes, expected_size: int) -> bytes:
    """Decode an LZFSE chunk using liblzfse.so.1 (no external CLI binary required)."""
    lib = _load_lzfse_lib()
    if lib is None:
        raise RuntimeError('liblzfse.so.1 not found; install liblzfse1')
    out_cap = max(expected_size + 64, 1024)
    out = ctypes.create_string_buffer(out_cap)
    n = lib.lzfse_decode_buffer(out, out_cap, data, len(data), None)
    if n != expected_size:
        raise ValueError(f'lzfse decode size mismatch: got {n}, expected {expected_size}')
    return out.raw[:n]


def build_shngroot_header(
    entries: list[tuple[str, int, int, bytes]],
    image_bytes: int,
    objects: list[tuple[str, int, int, bytes]] | None = None,
) -> bytes:
    objects = objects or []
    if len(entries) > 4 or len(objects) > 4 or (len(entries) + len(objects)) > 8:
        raise ValueError('SHNGROOT manifest holds at most 4 windows and 4 data objects')
    header = bytearray(HEADER_BYTES)
    header[0:8] = MAGIC
    version = 2 if objects else 1
    struct.pack_into('<IIQ', header, 8, version, len(entries) + len(objects), image_bytes)
    rows = [(e, 512, 1) for e in entries] + [(o, 4096, 3) for o in objects]
    for idx, ((name, offset, size, digest), block_size, flags) in enumerate(rows):
        name_b = name.encode('ascii')
        if len(name_b) > 31:
            raise ValueError(f'SHNGROOT entry name too long: {name!r}')
        if len(digest) != 32:
            raise ValueError(f'SHNGROOT entry digest must be 32 bytes for {name!r}')
        struct.pack_into(ENTRY_FMT, header, 24 + ENTRY_SIZE * idx, name_b, offset, size, block_size, flags, digest, bytes(40))
    header[4064:4096] = hashlib.sha256(bytes(header[:4064])).digest()
    return bytes(header)


def verify_shngroot_header(data: bytes) -> dict:
    """Validate a 4096-byte SHNGROOT header and return its parsed metadata."""
    if len(data) < HEADER_BYTES:
        raise ValueError(f'SHNGROOT header too short: {len(data)} bytes')
    hdr = data[:HEADER_BYTES]
    if hdr[0:8] != MAGIC:
        raise ValueError(f'Invalid SHNGROOT magic: {hdr[0:8]!r}')
    expected_sha = hashlib.sha256(hdr[:4064]).digest()
    if hdr[4064:4096] != expected_sha:
        raise ValueError('SHNGROOT header SHA-256 mismatch')
    version, count, image_bytes = struct.unpack_from('<IIQ', hdr, 8)
    if version not in (1, 2) or count > 8:
        raise ValueError(f'Unsupported SHNGROOT version={version} count={count}')
    items = []
    for idx in range(count):
        raw_name, offset, size, block_size, flags, digest, _ = struct.unpack_from(ENTRY_FMT, hdr, 24 + ENTRY_SIZE * idx)
        items.append({
            'name': raw_name.split(b'\0', 1)[0].decode('ascii'),
            'offset': offset,
            'size': size,
            'block_size': block_size,
            'flags': flags,
            'sha256': digest.hex(),
        })
    return {'version': version, 'count': count, 'image_bytes': image_bytes, 'entries': items}


def write_shngroot_from_streams(
    target_path: Path,
    windows: list[tuple[str, int, Callable[[], Iterable[bytes]], str | None]],
    capacity_bytes: int | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> dict:
    """Write 1 MiB-aligned windows + SHNGROOT header last (atomic completion marker).

    Each item in `windows` is `(name, raw_size_bytes, block_iter_factory, expected_sha256_hex_or_None)`.
    Header is cleared first and written only after every window passes size & SHA-256 checks.
    """
    cursor = MIB
    layout = []
    total_bytes = sum(size for _, size, _, _ in windows)
    for name, size, _, _ in windows:
        if size <= 0:
            raise ValueError(f'window {name!r} has invalid size {size}')
        layout.append((name, cursor, size))
        cursor += (size + MIB - 1) // MIB * MIB
    image_bytes = cursor
    if capacity_bytes is not None and image_bytes > capacity_bytes:
        raise ValueError(f'SHNGROOT image ({image_bytes} B) exceeds target capacity ({capacity_bytes} B)')

    target_path = Path(target_path)
    is_regular = not target_path.exists() or target_path.is_file()
    mode = 'r+b' if target_path.exists() else 'w+b'
    done_total = 0
    entries = []
    with open(target_path, mode) as dst:
        # Clear header block first so an interrupted run never leaves a valid SHNGROOT header.
        dst.seek(0)
        dst.write(bytes(HEADER_BYTES))
        dst.flush()
        if is_regular:
            dst.truncate(image_bytes)
        for (name, offset, expected_size), (_, _, iter_fn, expected_sha) in zip(layout, windows):
            digest = hashlib.sha256()
            dst.seek(offset)
            written = 0
            for chunk in iter_fn():
                dst.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                done_total += len(chunk)
                if progress_cb is not None:
                    progress_cb('assemble', done_total, total_bytes)
            if written != expected_size:
                raise ValueError(f'window {name!r}: wrote {written} bytes, expected {expected_size}')
            got_hex = digest.hexdigest()
            if expected_sha and got_hex != expected_sha.lower():
                raise ValueError(f'window {name!r}: SHA-256 mismatch (got {got_hex}, expected {expected_sha})')
            entries.append((name, offset, expected_size, digest.digest()))
        header = build_shngroot_header(entries, image_bytes)
        dst.seek(0)
        dst.write(header)
        dst.flush()
        os.fsync(dst.fileno())
    return verify_shngroot_header(header)


def iter_udif_blocks_with_liblzfse(dmg_path: Path):
    """Yield raw disk blocks of a UDIF or raw DMG using liblzfse.so.1 for LZFSE chunks."""
    import bz2
    import zlib
    img = unixnu_udif.Image(dmg_path)
    if img.chunks is None:
        yield from img.blocks()
        return
    with open(dmg_path, 'rb') as fh:
        for start, length, kind, offset, stored in img.chunks:
            if kind in (unixnu_udif.ZERO_FILL, unixnu_udif.IGNORE):
                yield bytes(length)
            else:
                fh.seek(offset)
                raw = fh.read(stored)
                if kind == unixnu_udif.RAW:
                    data = raw
                elif kind == unixnu_udif.ZLIB:
                    data = zlib.decompress(raw)
                elif kind == unixnu_udif.BZIP2:
                    data = bz2.decompress(raw)
                elif kind == unixnu_udif.LZFSE:
                    data = decode_lzfse(raw, length)
                else:
                    raise ValueError(f'unsupported UDIF chunk type {kind:#x} at {start}')
                if len(data) != length:
                    raise ValueError(f'UDIF chunk at {start}: got {len(data)} bytes, expected {length}')
                yield data


def _decrypt_aea_to_plain(aea_path: Path, plain_path: Path, progress_cb=None) -> Path:
    """Decrypt an Apple Encrypted Archive (.aea) using pure-Python apple_aea.py."""
    apple_aea.decrypt(str(aea_path), str(plain_path), progress=progress_cb)
    return plain_path


class _MinimalCtx:
    """Lightweight context compatible with scripts/unixnu/ipsw.py Ipsw class."""

    def __init__(self, board_cfg: dict, out_root: Path, ipsw_spec: str):
        self.board = board_cfg
        self.out_root = out_root
        self._spec = ipsw_spec

    def option_text(self, name: str, env: str | None = None):
        if name == 'ipsw':
            return self._spec
        return os.environ.get(env) if env else None


def load_profile(profile_path: Path = DEFAULT_PROFILE) -> dict:
    return tomllib.loads(Path(profile_path).read_text(encoding='utf-8'))


def assemble_from_ipsw(
    target_path: Path,
    work_dir: Path,
    *,
    profile_path: Path = DEFAULT_PROFILE,
    ipsw_spec: str | None = None,
    capacity_bytes: int | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    dry_run: bool = False,
) -> dict:
    """Fetch OS/SystemOS/App from Apple CDN (or local IPSW), decrypt AEA, and assemble SHNGROOT."""
    prof = load_profile(profile_path)
    spec = ipsw_spec or prof['ipsw']['url']
    ctx = _MinimalCtx(prof, Path(work_dir), spec)
    source = unixnu_ipsw.Ipsw(ctx, spec=spec)
    win_specs = prof['userdata']['windows']
    root_pins = prof.get('root', {})
    selected = []
    for w in win_specs:
        try:
            name, size, comp_size = source.info(w['component'])
        except Exception:
            if w.get('optional'):
                continue
            raise
        selected.append((w, name, size, comp_size))
    if dry_run:
        return {
            'dry_run': True,
            'profile': prof['os']['name'],
            'ipsw': spec,
            'windows': [{'name': w['name'], 'component': w['component'], 'member': m, 'bytes': sz, 'compressed': cs}
                        for w, m, sz, cs in selected],
            'download_bytes': sum(cs for _, _, _, cs in selected),
        }
    total_dl = sum(cs for _, _, _, cs in selected)
    dl_done = 0
    windows = []
    for w, member, _, comp_size in selected:
        if progress_cb:
            progress_cb('download', dl_done, total_dl)
        archive = source.extract(w['component'])
        dl_done += comp_size
        if progress_cb:
            progress_cb('download', dl_done, total_dl)
        dmg_path = archive
        if archive.suffix == '.aea':
            plain = archive.with_suffix('')
            if not plain.is_file():
                _decrypt_aea_to_plain(archive, plain)
            dmg_path = plain
        raw_size = unixnu_udif.Image(dmg_path).size
        pin = root_pins.get(w['name'].lower() + '_image_sha256')
        windows.append((w['name'], raw_size, (lambda p=dmg_path: iter_udif_blocks_with_liblzfse(p)), pin))
    return write_shngroot_from_streams(target_path, windows, capacity_bytes=capacity_bytes, progress_cb=progress_cb)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    v = sub.add_parser('verify', help='Verify a SHNGROOT header in an image or block device')
    v.add_argument('path', type=Path)
    a = sub.add_parser('assemble', help='Download/decrypt IPSW members and assemble SHNGROOT')
    a.add_argument('--target', type=Path, required=True)
    a.add_argument('--work', type=Path, required=True)
    a.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    a.add_argument('--ipsw', help='Optional local IPSW path or HTTPS URL override')
    a.add_argument('--dry-run', action='store_true')
    args = p.parse_args()
    import json
    if args.cmd == 'verify':
        with open(args.path, 'rb') as fh:
            info = verify_shngroot_header(fh.read(HEADER_BYTES))
        print(json.dumps(info, indent=2))
    else:
        res = assemble_from_ipsw(args.target, args.work, profile_path=args.profile, ipsw_spec=args.ipsw, dry_run=args.dry_run)
        print(json.dumps(res, indent=2))


if __name__ == '__main__':
    main()
