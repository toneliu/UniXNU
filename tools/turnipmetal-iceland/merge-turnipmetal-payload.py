#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Merge CI-built TurnipMetal Adreno 840 (0x44050a31) NGPUADD2 addon into an existing
OnePlus Pad 3 Pro (OPD2513 / iceland) Phase 3 ESP bundle and/or ANDROID! v4 boot.img.

Preserves all non-GPU entries in kernel.macho.gpuaddon (daemons, helpers, NativeAdrenoMetal.publish),
replaces only NativeAdrenoMetal.bundle / TurnipMetal.bundle / libvulkan_freedreno.dylib, extracts
all 4 arm64e Mach-O CDHashes from the TurnipMetal entries, and appends a v2 engineering module to
kernel.macho.trustcache (matching scripts/trust-append-module.py byte-for-byte).

Also includes a deterministic pure-Python FAT32 builder (used automatically when mtools is absent)
with strict VFAT LFN + unique ~N short-name collision handling, always verified via fsck.fat -n.
All outputs are marked hardware_tested=false.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import uuid

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

# Load sibling pack-gpu-addon.py helpers without turning the folder into a package.
_SPEC = importlib.util.spec_from_file_location('pack_gpu_addon', HERE / 'pack-gpu-addon.py')
_PACK = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(_PACK)

REPLACED_PREFIXES = (
    'GPUBundles/NativeAdrenoMetal.bundle/',
    'GPUBundles/TurnipMetal.bundle/',
)
REPLACED_EXACT = frozenset(('GPUBundles/libvulkan_freedreno.dylib',))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def extract_macho_cdhashes(raw: bytes) -> list[str]:
    """Return lowercase 40-hex-char CDHashes for all 64-bit Mach-O slices in raw."""
    if len(raw) >= 8 and raw[:4] == b'\xca\xfe\xba\xbe':
        nfat = struct.unpack_from('>I', raw, 4)[0]
        slices = []
        for i in range(nfat):
            _, _, off, sz, _ = struct.unpack_from('>5I', raw, 8 + 20 * i)
            if off + sz <= len(raw):
                slices.append(raw[off:off + sz])
    elif len(raw) >= 32 and raw[:4] == b'\xcf\xfa\xed\xfe':
        slices = [raw]
    else:
        return []

    out: list[str] = []
    for sl in slices:
        if len(sl) < 32 or sl[:4] != b'\xcf\xfa\xed\xfe':
            continue
        ncmds = struct.unpack_from('<I', sl, 16)[0]
        at = 32
        for _ in range(ncmds):
            if at + 8 > len(sl):
                break
            cmd, sz = struct.unpack_from('<II', sl, at)
            if sz < 8 or at + sz > len(sl):
                break
            if cmd == 0x1d:  # LC_CODE_SIGNATURE
                if at + 16 <= len(sl):
                    off, dsz = struct.unpack_from('<II', sl, at + 8)
                    sb = sl[off:off + dsz]
                    if len(sb) >= 12 and struct.unpack_from('>I', sb, 0)[0] == 0xfade0cc0:
                        count = struct.unpack_from('>I', sb, 8)[0]
                        for j in range(count):
                            if 12 + 8 * (j + 1) > len(sb):
                                break
                            bo = struct.unpack_from('>II', sb, 12 + 8 * j)[1]
                            if bo + 40 <= len(sb):
                                magic, blen = struct.unpack_from('>II', sb, bo)
                                if magic == 0xfade0c02 and bo + blen <= len(sb):
                                    cd = sb[bo:bo + blen]
                                    hash_type = cd[37]
                                    digest = hashlib.sha1(cd).digest() if hash_type == 1 else hashlib.sha256(cd).digest()
                                    out.append(digest[:20].hex())
            at += sz
    return out


def merge_gpu_addon(base_blob: bytes, turnip_blob: bytes, *, expect_cdhashes: int | None = 4) -> tuple[bytes, dict]:
    """Replace GPU bundle entries in base_blob with turnip_blob, keeping all other entries verbatim."""
    base_entries = _PACK.unpack_entries(base_blob)
    turnip_entries = _PACK.unpack_entries(turnip_blob)

    kept: list[tuple[str, int, bytes]] = []
    dropped: list[str] = []
    for name, mode, data in base_entries:
        if name in REPLACED_EXACT or name.startswith(REPLACED_PREFIXES):
            dropped.append(name)
        else:
            kept.append((name, mode, data))

    turnip_names = {name for name, _, _ in turnip_entries}
    for name, _, _ in kept:
        if name in turnip_names:
            raise ValueError(f'Path collision between kept base entry and TurnipMetal addon: {name}')

    cdhash_map: dict[str, list[str]] = {}
    all_cdhashes: list[str] = []
    for name, _, data in turnip_entries:
        found = extract_macho_cdhashes(data)
        if found:
            cdhash_map[name] = found
            all_cdhashes.extend(found)
    unique_cdhashes = sorted(set(all_cdhashes))
    if expect_cdhashes is not None and len(unique_cdhashes) != expect_cdhashes:
        raise ValueError(
            f'Expected {expect_cdhashes} Mach-O CDHashes in TurnipMetal addon, got {len(unique_cdhashes)}: {cdhash_map}'
        )

    merged_entries = kept + turnip_entries
    merged_blob = _PACK.pack_entries(merged_entries)
    # Roundtrip sanity check
    decoded = _PACK.unpack_entries(merged_blob)
    if len(decoded) != len(merged_entries):
        raise ValueError('Merged NGPUADD2 roundtrip count mismatch')

    info = {
        'base_entry_count': len(base_entries),
        'dropped_entries': dropped,
        'preserved_entry_count': len(kept),
        'added_turnip_entry_count': len(turnip_entries),
        'merged_entry_count': len(merged_entries),
        'merged_bytes': len(merged_blob),
        'merged_sha256': sha256_bytes(merged_blob),
        'turnip_cdhashes': unique_cdhashes,
        'turnip_cdhash_sources': cdhash_map,
    }
    return merged_blob, info


def append_trustcache(base_trust: bytes, cdhashes: list[str]) -> tuple[bytes, dict]:
    """Append a v2 engineering trust module matching scripts/trust-append-module.py byte-for-byte."""
    if len(base_trust) < 4:
        raise ValueError('Truncated trust bundle')
    count = struct.unpack_from('<I', base_trust, 0)[0]
    if 4 + 4 * count > len(base_trust):
        raise ValueError('Invalid trust bundle header')
    starts = list(struct.unpack_from(f'<{count}I', base_trust, 4)) + [len(base_trust)]
    modules = [base_trust[starts[i]:starts[i + 1]] for i in range(count)]

    hashes = sorted({bytes.fromhex(h) for h in cdhashes})
    if not hashes or not all(len(h) == 20 for h in hashes):
        raise ValueError('CDHashes must be non-empty 20-byte digests')
    ident = uuid.uuid5(uuid.NAMESPACE_URL, 'org.unixnu.owner:' + ''.join(h.hex() for h in hashes)).bytes
    new_mod = struct.pack('<I16sI', 2, ident, len(hashes)) + b''.join(h + bytes([2, 0, 0, 0]) for h in hashes)
    modules.append(new_mod)

    cursor = 4 + 4 * len(modules)
    offsets = []
    for m in modules:
        offsets.append(cursor)
        cursor += len(m)
    out = struct.pack(f'<{len(modules) + 1}I', len(modules), *offsets) + b''.join(modules)
    return out, {
        'base_modules': count,
        'new_modules': len(modules),
        'appended_uuid': str(uuid.UUID(bytes=ident)),
        'appended_hashes': [h.hex() for h in hashes],
        'base_sha256': sha256_bytes(base_trust),
        'new_sha256': sha256_bytes(out),
        'new_bytes': len(out),
    }


# ---------------------------------------------------------------------------
# Pure-Python deterministic FAT32 builder (VFAT LFN + unique ~N short names)
# ---------------------------------------------------------------------------
_SHORT_ALLOWED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~")
_DOS_DATE_1980 = 0x0021  # 1980-01-01
_DOS_TIME_0000 = 0x0000
_EOC = 0x0FFFFFFF


def _lfn_checksum(short11: bytes) -> int:
    chk = 0
    for b in short11:
        chk = (((chk & 1) << 7) + (chk >> 1) + b) & 0xFF
    return chk


def _sanitize_short_chars(text: str) -> str:
    out = []
    for ch in text.upper():
        out.append(ch if ch in _SHORT_ALLOWED else '_')
    return ''.join(out)


def _needs_lfn(name: str) -> bool:
    if len(name) > 12:
        return True
    if name.count('.') > 1:
        return True
    stem, dot, ext = name.partition('.')
    if not stem or len(stem) > 8 or len(ext) > 3:
        return True
    if any(ch not in _SHORT_ALLOWED for ch in stem + ext):
        return True
    # Preserve exact case for lowercase/mixed names (e.g. kernel.macho, unixnu.toml)
    if name != name.upper():
        return True
    return False


def _make_short_name(name: str, used: set[bytes]) -> bytes:
    stripped = name.lstrip('.')
    if '.' in stripped:
        stem_raw, ext_raw = stripped.rsplit('.', 1)
    else:
        stem_raw, ext_raw = stripped, ''
    stem = _sanitize_short_chars(stem_raw) or 'FILE'
    ext = _sanitize_short_chars(ext_raw)[:3]

    if not _needs_lfn(name):
        cand = stem.ljust(8, ' ').encode('ascii') + ext.ljust(3, ' ').encode('ascii')
        if cand not in used:
            used.add(cand)
            return cand

    # Even exact uppercase 8.3 names colliding with an earlier entry fall back to ~N.
    cand = stem[:8].ljust(8, ' ').encode('ascii') + ext.ljust(3, ' ').encode('ascii')
    if not _needs_lfn(name) and cand not in used:
        used.add(cand)
        return cand

    for idx in range(1, 1000000):
        suffix = f'~{idx}'
        base = stem[:8 - len(suffix)] + suffix
        cand = base.ljust(8, ' ').encode('ascii') + ext.ljust(3, ' ').encode('ascii')
        if cand not in used:
            used.add(cand)
            return cand
    raise RuntimeError(f'Unable to allocate unique 8.3 short name for {name!r}')


def _lfn_entries(name: str, short11: bytes) -> bytes:
    chk = _lfn_checksum(short11)
    utf16 = name.encode('utf-16-le') + b'\x00\x00'
    rem = len(utf16) % 26
    if rem:
        utf16 += b'\xff' * (26 - rem)
    chunks = [utf16[i:i + 26] for i in range(0, len(utf16), 26)]
    out = bytearray()
    total = len(chunks)
    for idx in range(total, 0, -1):
        seq = idx | (0x40 if idx == total else 0)
        part = chunks[idx - 1]
        out += struct.pack(
            '<B10sBBB12sH4s',
            seq,
            part[0:10],
            0x0F,
            0x00,
            chk,
            part[10:22],
            0x0000,
            part[22:26],
        )
    return bytes(out)


def _dir_entry(short11: bytes, attr: int, cluster: int, size: int) -> bytes:
    return struct.pack(
        '<11sBBBHHHHHHHI',
        short11,
        attr,
        0x00,
        0x00,
        _DOS_TIME_0000,
        _DOS_DATE_1980,
        _DOS_DATE_1980,
        (cluster >> 16) & 0xFFFF,
        _DOS_TIME_0000,
        _DOS_DATE_1980,
        cluster & 0xFFFF,
        size,
    )


def build_fat32_python(stage_dir: Path, out_path: Path, *, size_mib: int = 200,
                       label: str = 'ICELANDESP', volume_id: int = 0x53484E47) -> None:
    bps = 512
    spc = 4  # 2048 B/cluster -> ~101,993 clusters on 200 MiB (>= 65,525 required for FAT32)
    rsvd = 32
    nfats = 2
    cluster_bytes = bps * spc
    total_sectors = (size_mib * 1024 * 1024) // bps

    fat_sectors = 1
    while True:
        data_sectors = total_sectors - rsvd - nfats * fat_sectors
        num_clusters = data_sectors // spc
        needed = ((num_clusters + 2) * 4 + bps - 1) // bps
        if needed == fat_sectors:
            break
        fat_sectors = needed
    if num_clusters < 65525:
        raise ValueError(f'FAT32 requires >= 65525 clusters, got {num_clusters} for {size_mib} MiB (spc={spc})')

    fat: list[int] = [0x0FFFFFF8, 0x0FFFFFFF]  # clusters 0, 1 reserved
    data_chunks: dict[int, bytes] = {}

    def alloc_chain(blob: bytes) -> int:
        if not blob:
            blob = b''
        nclus = max(1, (len(blob) + cluster_bytes - 1) // cluster_bytes)
        start = len(fat)
        for i in range(nclus):
            c = start + i
            fat.append(c + 1 if i + 1 < nclus else _EOC)
            chunk = blob[i * cluster_bytes:(i + 1) * cluster_bytes]
            if len(chunk) < cluster_bytes:
                chunk += b'\x00' * (cluster_bytes - len(chunk))
            data_chunks[c] = chunk
        return start

    def build_dir(cur_dir: Path, parent_cluster: int | None) -> int:
        cluster = len(fat)
        fat.append(_EOC)  # placeholder; updated below if directory spans >1 cluster
        buf = bytearray()
        if parent_cluster is None:
            lab11 = label[:11].upper().ljust(11, ' ').encode('ascii')
            buf += _dir_entry(lab11, 0x08, 0, 0)
        else:
            buf += _dir_entry(b'.          ', 0x10, cluster, 0)
            buf += _dir_entry(b'..         ', 0x10, 0 if parent_cluster == 2 else parent_cluster, 0)

        used_short: set[bytes] = set()
        if parent_cluster is not None:
            used_short.add(b'.          ')
            used_short.add(b'..         ')

        for item in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            short11 = _make_short_name(item.name, used_short)
            if _needs_lfn(item.name) or item.name != short11[:8].rstrip(b' ').decode('ascii') + (
                ('.' + short11[8:11].rstrip(b' ').decode('ascii')) if short11[8:11].strip() else ''
            ):
                buf += _lfn_entries(item.name, short11)
            if item.is_dir():
                sub_clus = build_dir(item, cluster)
                buf += _dir_entry(short11, 0x10, sub_clus, 0)
            else:
                raw = item.read_bytes()
                f_clus = alloc_chain(raw) if raw else 0
                buf += _dir_entry(short11, 0x20, f_clus, len(raw))

        # Write directory buffer across one or more clusters.
        nclus = max(1, (len(buf) + cluster_bytes - 1) // cluster_bytes)
        prev = cluster
        for i in range(nclus):
            if i == 0:
                c = cluster
            else:
                c = len(fat)
                fat.append(_EOC)
                fat[prev] = c
                prev = c
            chunk = bytes(buf[i * cluster_bytes:(i + 1) * cluster_bytes])
            if len(chunk) < cluster_bytes:
                chunk += b'\x00' * (cluster_bytes - len(chunk))
            data_chunks[c] = chunk
        return cluster

    root_clus = build_dir(stage_dir, None)
    if root_clus != 2:
        raise RuntimeError(f'Expected root cluster 2, got {root_clus}')
    used_clusters = len(fat) - 2
    if used_clusters > num_clusters:
        raise ValueError(f'Payload exceeds {size_mib} MiB FAT32 capacity ({used_clusters} > {num_clusters} clusters)')

    # Boot sector (sector 0 & backup sector 6)
    bpb = bytearray(bps)
    bpb[0:3] = b'\xeb\x58\x90'
    bpb[3:11] = b'UNIXNU  '
    struct.pack_into('<HBHBHHBHHHII', bpb, 11, bps, spc, rsvd, nfats, 0, 0, 0xF8, 0, 63, 255, 0, total_sectors)
    struct.pack_into('<IHHIHH', bpb, 36, fat_sectors, 0, 0, 2, 1, 6)
    bpb[64] = 0x80
    bpb[66] = 0x29
    struct.pack_into('<I', bpb, 67, volume_id)
    bpb[71:82] = label[:11].upper().ljust(11, ' ').encode('ascii')
    bpb[82:90] = b'FAT32   '
    bpb[510:512] = b'\x55\xaa'

    # FSInfo (sector 1 & backup sector 7)
    fsi = bytearray(bps)
    struct.pack_into('<I', fsi, 0, 0x41615252)
    struct.pack_into('<I', fsi, 484, 0x61417272)
    struct.pack_into('<I', fsi, 488, num_clusters - used_clusters)
    struct.pack_into('<I', fsi, 492, len(fat))
    struct.pack_into('<I', fsi, 508, 0xAA550000)

    fat_raw = bytearray(fat_sectors * bps)
    for i, val in enumerate(fat):
        struct.pack_into('<I', fat_raw, i * 4, val)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open('wb') as f:
        # Reserved region (32 sectors)
        f.write(bpb)            # sector 0
        f.write(fsi)            # sector 1
        f.write(b'\x00' * (4 * bps))  # sectors 2..5
        f.write(bpb)            # sector 6 (backup boot sector)
        f.write(fsi)            # sector 7 (backup FSInfo)
        f.write(b'\x00' * ((rsvd - 8) * bps))
        # Two identical FAT tables
        f.write(fat_raw)
        f.write(fat_raw)
        # Data area
        written = 0
        for c in range(2, len(fat)):
            f.write(data_chunks[c])
            written += 1
        rem_clusters = num_clusters - written
        if rem_clusters:
            # Write zero tail in 1 MiB chunks
            rem_bytes = rem_clusters * cluster_bytes
            zero = b'\x00' * (1 << 20)
            while rem_bytes > 0:
                n = min(rem_bytes, len(zero))
                f.write(zero[:n])
                rem_bytes -= n
        # Pad any trailing sectors left by integer cluster division
        expected_size = size_mib * 1024 * 1024
        cur_pos = f.tell()
        if cur_pos < expected_size:
            f.write(b'\x00' * (expected_size - cur_pos))


def build_fat32(stage_dir: Path, out_path: Path, *, size_mib: int = 200,
                label: str = 'ICELANDESP', backend: str = 'auto') -> str:
    has_mtools = shutil.which('mformat') and shutil.which('mcopy')
    if backend == 'mtools' or (backend == 'auto' and has_mtools):
        if not has_mtools:
            raise RuntimeError('mtools backend requested but mformat/mcopy not found')
        sectors = size_mib * 2048
        env = {'MTOOLS_SKIP_CHECK': '1', 'TZ': 'UTC', 'PATH': subprocess.os.environ.get('PATH', '')}
        out_path.unlink(missing_ok=True)
        subprocess.run(
            ['mformat', '-C', '-F', '-T', str(sectors), '-v', label, '-N', '53484e47', '-i', str(out_path), '::'],
            env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for entry in sorted(stage_dir.iterdir()):
            subprocess.run(
                ['mcopy', '-i', str(out_path), '-s', '-Q', '-m', str(entry), '::/'],
                env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        chosen = 'mtools'
    else:
        build_fat32_python(stage_dir, out_path, size_mib=size_mib, label=label)
        chosen = 'python'

    if shutil.which('fsck.fat'):
        res = subprocess.run(['fsck.fat', '-n', str(out_path)], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if res.returncode != 0:
            raise RuntimeError(f'fsck.fat -n failed ({res.returncode}):\n{res.stdout}')
    return chosen


def _extract_fat_with_7z(fat_img: Path, dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(['7z', 'x', '-y', f'-o{dst_dir}', str(fat_img)], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _dir_sha256_map(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


def repack_esp(
    base_esp_tar: Path,
    turnip_addon_path: Path,
    out_dir: Path,
    device_ref: str | None = None,
    perf_guard_entry: bool = False,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    turnip_blob = turnip_addon_path.read_bytes()

    with tempfile.TemporaryDirectory(prefix='iceland-tm-esp-') as td:
        tmp = Path(td)
        extract_dir = tmp / 'base'
        extract_dir.mkdir()
        with tarfile.open(base_esp_tar, 'r:gz') as tf:
            tf.extractall(extract_dir, filter='data')
        bundle_root = extract_dir / 'esp-bundle'
        if not bundle_root.is_dir():
            # Fallback if archive root is named differently
            bundle_root = next(p for p in extract_dir.iterdir() if p.is_dir())

        old_manifest = json.loads((bundle_root / 'esp-manifest.json').read_text())
        payloads_dir = bundle_root / 'EFI/UniXNU/Payloads'
        merged_addon, addon_info = merge_gpu_addon((payloads_dir / 'kernel.macho.gpuaddon').read_bytes(), turnip_blob)
        new_trust, trust_info = append_trustcache((payloads_dir / 'kernel.macho.trustcache').read_bytes(),
                                                  addon_info['turnip_cdhashes'])

        (payloads_dir / 'kernel.macho.gpuaddon').write_bytes(merged_addon)
        (payloads_dir / 'kernel.macho.trustcache').write_bytes(new_trust)

        repacked_dir = tmp / 'esp-bundle'
        systems = ','.join(old_manifest.get('systems') or ('macos', 'android'))
        pack_cmd = [
            sys.executable, str(REPO / 'tools/installer/esp_bundle.py'), 'pack',
            '--uni-efi', str(bundle_root / 'EFI/UniXNU/UniXNU.efi'),
            '--payload-dir', str(payloads_dir),
            '--out', str(repacked_dir),
            '--systems', systems,
            '--boot-theme', str(old_manifest.get('boot_theme', 'picker')),
            '--boot-lang', str(old_manifest.get('boot_lang', 'zh')),
        ]
        if old_manifest.get('uefi_fd_sha256'):
            pack_cmd += ['--uefi-fd-sha256', old_manifest['uefi_fd_sha256']]
        ref = device_ref or old_manifest.get('device_ref')
        if ref:
            pack_cmd += ['--device-ref', ref]
        if perf_guard_entry:
            pack_cmd += ['--perf-guard-entry']
        subprocess.run(pack_cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run([sys.executable, str(REPO / 'tools/installer/esp_bundle.py'), 'verify', str(repacked_dir)],
                       check=True)

        out_tar = out_dir / 'iceland-esp-bundle-turnipmetal.tar.gz'
        with tarfile.open(out_tar, 'w:gz') as tf:
            tf.add(repacked_dir, arcname='esp-bundle')
        shutil.copy2(repacked_dir / 'esp-manifest.json', out_dir / 'esp-manifest.json')

    report = {
        'subcommand': 'repack-esp',
        'base_esp_tar_sha256': sha256_file(base_esp_tar),
        'turnipmetal_addon_sha256': sha256_bytes(turnip_blob),
        'output_tar': out_tar.name,
        'output_tar_bytes': out_tar.stat().st_size,
        'output_tar_sha256': sha256_file(out_tar),
        'addon': addon_info,
        'trustcache': trust_info,
        'hardware_tested': False,
    }
    return report


def repack_bootimg(base_boot_img: Path, turnip_addon_path: Path, out_dir: Path, fat_backend: str = 'auto') -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = base_boot_img.read_bytes()
    magic, ksize, rsize, osv, hsize, _, _, _, _, ver = struct.unpack_from('<8s9I', data, 0)
    if magic != b'ANDROID!' or ver != 4:
        raise ValueError(f'Expected ANDROID! v4 boot.img, got magic={magic!r} ver={ver}')
    pg = 4096
    k_off = pg * max(1, (hsize + pg - 1) // pg)
    r_off = k_off + pg * ((ksize + pg - 1) // pg)
    r_pad = pg * ((rsize + pg - 1) // pg)
    r_end = r_off + r_pad
    tail = data[r_end:]
    if rsize % (1024 * 1024) != 0:
        raise ValueError(f'Expected MiB-aligned FAT32 ramdisk size, got {rsize}')
    size_mib = rsize // (1024 * 1024)

    turnip_blob = turnip_addon_path.read_bytes()
    with tempfile.TemporaryDirectory(prefix='iceland-tm-boot-') as td:
        tmp = Path(td)
        base_fat = tmp / 'base.fat'
        base_fat.write_bytes(data[r_off:r_off + rsize])
        stage = tmp / 'stage'
        _extract_fat_with_7z(base_fat, stage)

        payloads = stage / 'EFI/UniXNU/Payloads'
        orig_map = _dir_sha256_map(stage)
        merged_addon, addon_info = merge_gpu_addon((payloads / 'kernel.macho.gpuaddon').read_bytes(), turnip_blob)
        new_trust, trust_info = append_trustcache((payloads / 'kernel.macho.trustcache').read_bytes(),
                                                  addon_info['turnip_cdhashes'])
        (payloads / 'kernel.macho.gpuaddon').write_bytes(merged_addon)
        (payloads / 'kernel.macho.trustcache').write_bytes(new_trust)
        want_map = _dir_sha256_map(stage)

        # Ensure ONLY gpuaddon and trustcache changed.
        changed = sorted(k for k in set(orig_map) | set(want_map) if orig_map.get(k) != want_map.get(k))
        if changed != ['EFI/UniXNU/Payloads/kernel.macho.gpuaddon', 'EFI/UniXNU/Payloads/kernel.macho.trustcache']:
            raise RuntimeError(f'Unexpected file changes in ramdisk stage: {changed}')

        new_fat = tmp / 'new.fat'
        backend_used = build_fat32(stage, new_fat, size_mib=size_mib, label='ICELANDESP', backend=fat_backend)
        new_ramdisk = new_fat.read_bytes()
        if len(new_ramdisk) != rsize:
            raise RuntimeError(f'Rebuilt FAT32 size mismatch: got {len(new_ramdisk)}, want {rsize}')

        out_img = out_dir / 'boot-turnipmetal.img'
        out_bytes = data[:r_off] + new_ramdisk + tail
        if len(out_bytes) != len(data):
            raise RuntimeError('Output boot.img size changed unexpectedly')
        out_img.write_bytes(out_bytes)

        # Full roundtrip check by unpacking the final spliced boot-turnipmetal.img ramdisk via 7z.
        verify_fat = tmp / 'verify.fat'
        verify_fat.write_bytes(out_img.read_bytes()[r_off:r_off + rsize])
        verify_dir = tmp / 'verify_stage'
        _extract_fat_with_7z(verify_fat, verify_dir)
        got_map = _dir_sha256_map(verify_dir)
        if got_map != want_map:
            raise RuntimeError(f'Roundtrip FAT32 mismatch!\nwant={want_map}\ngot={got_map}')

    boot_meta = {
        'image': out_img.name,
        'image_bytes': out_img.stat().st_size,
        'image_sha256': sha256_file(out_img),
        'base_boot_img_sha256': sha256_file(base_boot_img),
        'header_version': ver,
        'kernel_bytes': ksize,
        'ramdisk_bytes': rsize,
        'ramdisk_sha256': sha256_bytes(new_ramdisk),
        'fat_backend': backend_used,
        'tail_sig_bytes': len(tail),
        'verified_files': got_map,
        'changed_files': changed,
        'hardware_tested': False,
    }
    (out_dir / 'boot-turnipmetal.json').write_text(json.dumps(boot_meta, indent=2) + '\n')

    return {
        'subcommand': 'repack-bootimg',
        'boot': boot_meta,
        'addon': addon_info,
        'trustcache': trust_info,
        'hardware_tested': False,
    }


def _update_sha256sums(out_dir: Path) -> None:
    targets = [
        'boot-turnipmetal.img',
        'boot-turnipmetal.json',
        'iceland-esp-bundle-turnipmetal.tar.gz',
        'esp-manifest.json',
        'turnipmetal-merge-report.json',
    ]
    lines = []
    for name in targets:
        p = out_dir / name
        if p.is_file():
            lines.append(f'{sha256_file(p)}  {name}')
    (out_dir / 'SHA256SUMS.txt').write_text('\n'.join(lines) + '\n')


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    pe = sub.add_parser('repack-esp', help='Merge TurnipMetal addon into an iceland ESP bundle tarball')
    pe.add_argument('--base-esp-tar', type=Path, required=True)
    pe.add_argument('--turnipmetal-addon', type=Path, required=True)
    pe.add_argument('--out-dir', type=Path, required=True)
    pe.add_argument('--device-ref', default=None)
    pe.add_argument('--perf-guard-entry', action='store_true',
                    help='Include secondary macOS (Performance + GPU Guard) menu entry')

    pb = sub.add_parser('repack-bootimg', help='Merge TurnipMetal addon into an ANDROID! v4 boot.img')
    pb.add_argument('--base-boot-img', type=Path, required=True)
    pb.add_argument('--turnipmetal-addon', type=Path, required=True)
    pb.add_argument('--out-dir', type=Path, required=True)
    pb.add_argument('--fat-backend', choices=('auto', 'mtools', 'python'), default='auto')

    args = p.parse_args(argv)
    if args.cmd == 'repack-esp':
        rep = repack_esp(args.base_esp_tar, args.turnipmetal_addon, args.out_dir, args.device_ref, args.perf_guard_entry)
    else:
        rep = repack_bootimg(args.base_boot_img, args.turnipmetal_addon, args.out_dir, args.fat_backend)

    rep_path = args.out_dir / 'turnipmetal-merge-report.json'
    merged = {}
    if rep_path.is_file():
        merged = json.loads(rep_path.read_text())
    merged[args.cmd] = rep
    merged['hardware_tested'] = False
    rep_path.write_text(json.dumps(merged, indent=2) + '\n')
    _update_sha256sums(args.out_dir)
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
