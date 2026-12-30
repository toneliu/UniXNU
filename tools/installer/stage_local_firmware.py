#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Organize locally-extracted OPD2513 proprietary touch & WCN7860 Wi-Fi 7 firmware
for either:
  - --target-esp DIR   -> DIR/EFI/UniXNU/Firmware/... (runtime loading from macos_esp)
  - --target-fw DIR    -> DIR/novatek/... + DIR/ath12k/WCN7860/hw2.0/... (private --firmware-dir bake)

Never commits or uploads any proprietary firmware files.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

# (target_relative_path, accepted_source_names, required_for_module)
MAPPINGS = [
    ('novatek/FW_NT36536_HUAXING.img', ('FW_NT36536_HUAXING.img',), 'touch'),
    ('ath12k/WCN7860/hw2.0/amss.bin', ('amss.bin', 'amss20.bin'), 'wifi'),
    ('ath12k/WCN7860/hw2.0/m3.bin', ('m3.bin',), 'wifi'),
    ('ath12k/WCN7860/hw2.0/aux_ucode.bin', ('aux_ucode.bin',), 'wifi-opt'),
    ('ath12k/WCN7860/hw2.0/board.bin', ('board.bin', 'bdwlan.elf'), 'wifi'),
    ('ath12k/WCN7860/hw2.0/regdb.bin', ('regdb.bin',), 'wifi-opt'),
    ('ath12k/WCN7860/hw2.0/qdss.cfg', ('qdss.cfg', 'qdss_trace_config.cfg'), 'wifi-opt'),
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def find_source(source_dirs: list[Path], names: tuple[str, ...]) -> Path | None:
    for d in source_dirs:
        if not d.is_dir():
            continue
        for name in names:
            direct = d / name
            if direct.is_file():
                return direct
        for p in sorted(d.rglob('*')):
            if p.is_file() and p.name in names:
                return p
    return None


def stage(source_dirs: list[Path], *, target_fw: Path | None = None, target_esp: Path | None = None) -> dict:
    if (target_fw is None) == (target_esp is None):
        raise ValueError('Specify exactly one of target_fw or target_esp')
    base = Path(target_fw) if target_fw is not None else (Path(target_esp) / 'EFI/UniXNU/Firmware')
    report = {'destination': str(base), 'present': [], 'missing_required': [], 'missing_optional': []}
    for rel, names, group in MAPPINGS:
        src = find_source(source_dirs, names)
        if src is None:
            key = 'missing_optional' if group.endswith('-opt') else 'missing_required'
            report[key].append({'target': rel, 'accepted': list(names), 'group': group})
            continue
        if target_esp is not None:
            dst = base / (src.name if rel.startswith('novatek/') else f'wcn7860/{Path(rel).name}')
        else:
            dst = base / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        report['present'].append({
            'source': str(src),
            'target': str(dst.relative_to(base)),
            'bytes': dst.stat().st_size,
            'sha256': sha256_file(dst),
            'group': group,
        })
    report['touch_ready'] = not any(m['group'] == 'touch' for m in report['missing_required'])
    report['wifi_ready'] = not any(m['group'] == 'wifi' for m in report['missing_required'])
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--source', type=Path, action='append', required=True,
                   help='Local directory holding extracted OPD2513 blobs (may be repeated)')
    dst = p.add_mutually_exclusive_group(required=True)
    dst.add_argument('--target-fw', type=Path, help='Output root for build_installer_img.py --firmware-dir')
    dst.add_argument('--target-esp', type=Path, help='Output macos_esp root (writes EFI/UniXNU/Firmware/)')
    args = p.parse_args()
    res = stage(args.source, target_fw=args.target_fw, target_esp=args.target_esp)
    print(json.dumps(res, indent=2))


if __name__ == '__main__':
    main()
