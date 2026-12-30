#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pack GPUBundles/ (TurnipMetal.bundle, NativeAdrenoMetal.bundle, libvulkan_freedreno.dylib) into
UniXNU's NGPUADD2 GPU addon format (matching scripts/make-gpu-addon.py and wuji/install/4-pack.py).

Layout (little endian):
  Header:  b"NGPUADD2", u32 count, u32 0, u64 total_bytes (24 + len(body))
  Entry:   u32 path_len_with_nul (<= 160), u32 mode, u64 raw_size, u64 zlib_size,
           padded(path + b"\\0", 8), padded(zlib.compress(data, 9), 8)
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import struct
import zlib

MAGIC = b'NGPUADD2'
MAX_ADDON_BYTES = 64 * 1024 * 1024
MAX_PATH_BYTES = 160


def pad8(data: bytes) -> bytes:
    rem = (-len(data)) % 8
    return data + (b'\0' * rem)


def pack_entries(entries: list[tuple[str, int, bytes]]) -> bytes:
    if not entries:
        raise ValueError('Refusing to pack empty NGPUADD2 addon')
    body = bytearray()
    seen: set[str] = set()
    for name, mode, data in sorted(entries, key=lambda item: item[0]):
        if name in seen:
            raise ValueError(f'Duplicate addon path: {name}')
        seen.add(name)
        if name.startswith('/') or '..' in name.split('/') or '\\' in name:
            raise ValueError(f'Invalid addon path: {name}')
        enc = name.encode('utf-8') + b'\0'
        if len(enc) > MAX_PATH_BYTES:
            raise ValueError(f'Addon path exceeds {MAX_PATH_BYTES} bytes: {name}')
        comp = zlib.compress(data, 9)
        body += struct.pack('<IIQQ', len(enc), mode, len(data), len(comp))
        body += pad8(enc)
        body += pad8(comp)
    blob = MAGIC + struct.pack('<IIQ', len(entries), 0, 24 + len(body)) + bytes(body)
    if len(blob) > MAX_ADDON_BYTES:
        raise ValueError(f'Addon size {len(blob)} exceeds 64 MiB limit')
    return blob


def unpack_entries(blob: bytes) -> list[tuple[str, int, bytes]]:
    if len(blob) < 24 or blob[:8] != MAGIC:
        raise ValueError('Invalid NGPUADD2 magic or truncated header')
    count, reserved, total = struct.unpack_from('<IIQ', blob, 8)
    if reserved != 0 or total != len(blob):
        raise ValueError(f'Invalid NGPUADD2 header: reserved={reserved} total={total} len={len(blob)}')
    off = 24
    out: list[tuple[str, int, bytes]] = []
    for _ in range(count):
        if off + 24 > len(blob):
            raise ValueError('Truncated NGPUADD2 entry header')
        plen, mode, raw_sz, comp_sz = struct.unpack_from('<IIQQ', blob, off)
        off += 24
        if plen == 0 or plen > MAX_PATH_BYTES:
            raise ValueError(f'Invalid path length {plen}')
        p_padded = (plen + 7) & ~7
        c_padded = (comp_sz + 7) & ~7
        if off + p_padded + c_padded > len(blob):
            raise ValueError('Truncated NGPUADD2 entry body')
        name = blob[off:off + plen - 1].decode('utf-8')
        if blob[off + plen - 1] != 0:
            raise ValueError('NGPUADD2 path missing NUL terminator')
        off += p_padded
        data = zlib.decompress(blob[off:off + comp_sz])
        if len(data) != raw_sz:
            raise ValueError(f'Raw size mismatch for {name}: got {len(data)}, want {raw_sz}')
        off += c_padded
        out.append((name, mode, data))
    if off != len(blob):
        raise ValueError(f'Trailing bytes in NGPUADD2: off={off} len={len(blob)}')
    return out


def collect_gpu_bundles(gpu_bundles_dir: Path, prefix: str = 'GPUBundles/') -> list[tuple[str, int, bytes]]:
    entries: list[tuple[str, int, bytes]] = []
    for p in sorted(gpu_bundles_dir.rglob('*')):
        if not p.is_file():
            continue
        rel = prefix + p.relative_to(gpu_bundles_dir).as_posix()
        mode = 0o755 if (p.stat().st_mode & 0o111) else 0o644
        entries.append((rel, mode, p.read_bytes()))
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gpu-bundles', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, default=None)
    parser.add_argument('--prefix', default='GPUBundles/')
    args = parser.parse_args()

    entries = collect_gpu_bundles(args.gpu_bundles, args.prefix)
    blob = pack_entries(entries)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(blob)

    # Roundtrip self-check
    decoded = unpack_entries(blob)
    assert len(decoded) == len(entries)

    manifest = {
        'format': 'NGPUADD2',
        'addon_bytes': len(blob),
        'addon_sha256': hashlib.sha256(blob).hexdigest(),
        'entry_count': len(entries),
        'hardware_tested': False,
        'entries': [
            {
                'path': name,
                'mode': oct(mode),
                'raw_bytes': len(data),
                'sha256': hashlib.sha256(data).hexdigest(),
            }
            for name, mode, data in sorted(entries, key=lambda x: x[0])
        ],
    }
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + '\n')
    print(f"OK packed {len(entries)} entries -> {args.out} ({len(blob)} B, sha256={manifest['addon_sha256']})")


if __name__ == '__main__':
    main()
