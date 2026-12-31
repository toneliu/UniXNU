#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pack, verify, and atomically deploy OPD2513 (iceland) ESP boot bundles.

A bundle contains:
  - EFI/UniXNU/UniXNU.efi (graphical multi-OS boot menu binary)
  - EFI/UniXNU/unixnu.toml (generated via boot/menu/config.py)
  - EFI/UniXNU/Payloads/{kernel.macho,kernel.macho.adt,kernel.macho.trustcache,kernel.macho.gpuaddon,...}
  - esp-manifest.json (SHA-256 + byte size inventory, hardware_tested=false)

Deployment atomically rotates any existing EFI/UniXNU/UniXNU.efi to
EFI/UniXNU/UniXNU.prev.efi (matching IcelandLaunchDxe fallback order) before
replacing UniXNU.efi and payloads.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import sys
import tomllib

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'boot/menu'))
import config as menu_config  # noqa: E402

REQUIRED_PAYLOADS = (
    'kernel.macho',
    'kernel.macho.adt',
    'kernel.macho.trustcache',
    'kernel.macho.gpuaddon',
)
OPTIONAL_PAYLOADS = (
    'scratch-data.img',
    'kernel.macho.vroot',
)
MANIFEST_NAME = 'esp-manifest.json'
UNI_EFI_REL = PurePosixPath('EFI/UniXNU/UniXNU.efi')
UNI_PREV_REL = PurePosixPath('EFI/UniXNU/UniXNU.prev.efi')
UNIXNU_TOML_REL = PurePosixPath('EFI/UniXNU/unixnu.toml')
DEPLOYED_REL = PurePosixPath('EFI/UniXNU/esp-deployed.json')
PERF_GUARD_ARGS = 'platform-sleep=1 iceland-gpuhang-mode=2 iceland-gpurecover=2'


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _validate_rel(rel_str: str) -> PurePosixPath:
    rel = PurePosixPath(rel_str)
    if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel_str.startswith('\\'):
        raise ValueError(f'Unsafe relative path in ESP manifest: {rel_str!r}')
    if any('\\' in part for part in rel.parts):
        raise ValueError(f'Backslash path rejected in ESP manifest: {rel_str!r}')
    return rel


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + '.tmp')
    shutil.copy2(src, tmp)
    tmp.replace(dst)


def pack_esp_bundle(
    uni_efi: Path,
    payload_dir: Path,
    out_dir: Path,
    *,
    systems: tuple[str, ...] = ('macos', 'android'),
    model: str = 'OPD2513',
    boot_theme: str = 'picker',
    boot_lang: str = 'zh',
    uefi_fd_sha256: str | None = None,
    device_ref: str | None = None,
    perf_guard_entry: bool = False,
) -> dict:
    uni_efi = Path(uni_efi)
    payload_dir = Path(payload_dir)
    out_dir = Path(out_dir)
    if not uni_efi.is_file():
        raise FileNotFoundError(f'Missing UniXNU.efi: {uni_efi}')
    if not payload_dir.is_dir():
        raise FileNotFoundError(f'Missing payload directory: {payload_dir}')

    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / 'EFI/UniXNU/Payloads').mkdir(parents=True, exist_ok=True)

    shutil.copy2(uni_efi, out_dir / UNI_EFI_REL)

    for name in REQUIRED_PAYLOADS:
        src = payload_dir / name
        if not src.is_file():
            raise FileNotFoundError(f'Missing required payload file: {src}')
        shutil.copy2(src, out_dir / 'EFI/UniXNU/Payloads' / name)

    for name in OPTIONAL_PAYLOADS:
        src = payload_dir / name
        if src.is_file():
            shutil.copy2(src, out_dir / 'EFI/UniXNU/Payloads' / name)

    toml_text = menu_config.generate_unixnu_toml(systems)
    if perf_guard_entry and 'macos' in systems:
        extra = (
            '\n[[entry]]\n'
            'id = "macos-perf-guard"\n'
            'title = "macOS (Performance + GPU Guard)"\n'
            'type = "xnu"\n'
            'path = "/EFI/DARWIN/BOOT.BIN"\n'
            f'args = "{PERF_GUARD_ARGS}"\n'
        )
        toml_text = toml_text.rstrip() + '\n' + extra
        tomllib.loads(toml_text)
    (out_dir / UNIXNU_TOML_REL).write_text(toml_text, encoding='utf-8')

    files = []
    for p in sorted((out_dir / 'EFI').rglob('*')):
        if p.is_file():
            rel = p.relative_to(out_dir).as_posix()
            files.append({
                'rel': rel,
                'bytes': p.stat().st_size,
                'sha256': _sha256_file(p),
            })

    manifest = {
        'model': model,
        'systems': list(systems),
        'boot_theme': boot_theme,
        'boot_lang': boot_lang,
        'uefi_fd_sha256': uefi_fd_sha256,
        'device_ref': device_ref,
        'proprietary_firmware_embedded': False,
        'hardware_tested': False,
        'files': files,
    }
    if perf_guard_entry and 'macos' in systems:
        manifest['perf_guard_entry'] = True
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return manifest


def verify_esp_bundle(bundle_dir: Path) -> dict:
    bundle_dir = Path(bundle_dir)
    manifest_path = bundle_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f'Missing ESP manifest: {manifest_path}')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    entries = manifest.get('files')
    if not isinstance(entries, list) or not entries:
        raise ValueError('ESP manifest contains no file entries')

    seen = set()
    for entry in entries:
        rel_str = entry['rel']
        rel = _validate_rel(rel_str)
        fpath = bundle_dir / rel
        if not fpath.is_file():
            raise FileNotFoundError(f'Missing bundle file: {rel_str}')
        size = fpath.stat().st_size
        if size != entry['bytes']:
            raise ValueError(f'Size mismatch for {rel_str}: got {size}, expected {entry["bytes"]}')
        got = _sha256_file(fpath)
        if got != entry['sha256']:
            raise ValueError(f'SHA-256 mismatch for {rel_str}: got {got}, expected {entry["sha256"]}')
        seen.add(rel.as_posix())

    required = {UNI_EFI_REL.as_posix()} | {f'EFI/UniXNU/Payloads/{n}' for n in REQUIRED_PAYLOADS}
    missing = sorted(required - seen)
    if missing:
        raise ValueError(f'ESP bundle missing required files: {missing}')
    return manifest


def deploy_esp_bundle(bundle_dir: Path, esp_mount: Path) -> dict:
    bundle_dir = Path(bundle_dir)
    esp_mount = Path(esp_mount)
    manifest = verify_esp_bundle(bundle_dir)

    src_efi = bundle_dir / UNI_EFI_REL
    dst_efi = esp_mount / UNI_EFI_REL
    dst_prev = esp_mount / UNI_PREV_REL

    rotated_prev = False
    if dst_efi.is_file():
        old_sha = _sha256_file(dst_efi)
        new_sha = _sha256_file(src_efi)
        if old_sha != new_sha:
            _atomic_copy(dst_efi, dst_prev)
            rotated_prev = True

    deployed = []
    for entry in manifest['files']:
        rel = _validate_rel(entry['rel'])
        _atomic_copy(bundle_dir / rel, esp_mount / rel)
        deployed.append(entry)

    record = {
        'model': manifest.get('model', 'OPD2513'),
        'uefi_fd_sha256': manifest.get('uefi_fd_sha256'),
        'device_ref': manifest.get('device_ref'),
        'rotated_prev': rotated_prev,
        'deployed_count': len(deployed),
        'files': deployed,
        'hardware_tested': False,
    }
    rec_path = esp_mount / DEPLOYED_REL
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = rec_path.with_name(rec_path.name + '.tmp')
    tmp.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    tmp.replace(rec_path)
    return record


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    pp = sub.add_parser('pack', help='Pack UniXNU.efi and payloads into an ESP bundle')
    pp.add_argument('--uni-efi', type=Path, required=True)
    pp.add_argument('--payload-dir', type=Path, required=True)
    pp.add_argument('--out', type=Path, required=True)
    pp.add_argument('--systems', default='macos,android')
    pp.add_argument('--boot-theme', default='picker')
    pp.add_argument('--boot-lang', default='zh')
    pp.add_argument('--uefi-fd-sha256')
    pp.add_argument('--device-ref')
    pp.add_argument('--perf-guard-entry', action='store_true',
                    help='Append secondary macOS (Performance + GPU Guard) menu entry')

    pv = sub.add_parser('verify', help='Verify an ESP bundle manifest and SHA-256 digests')
    pv.add_argument('bundle', type=Path)

    pd = sub.add_parser('deploy', help='Verify and atomically deploy an ESP bundle')
    pd.add_argument('bundle', type=Path)
    pd.add_argument('--target-esp', type=Path, required=True)

    args = p.parse_args(argv)
    if args.cmd == 'pack':
        systems = tuple(s.strip() for s in args.systems.split(',') if s.strip())
        manifest = pack_esp_bundle(
            args.uni_efi,
            args.payload_dir,
            args.out,
            systems=systems,
            boot_theme=args.boot_theme,
            boot_lang=args.boot_lang,
            uefi_fd_sha256=args.uefi_fd_sha256,
            device_ref=args.device_ref,
            perf_guard_entry=args.perf_guard_entry,
        )
        print(json.dumps(manifest, indent=2))
        return 0
    if args.cmd == 'verify':
        manifest = verify_esp_bundle(args.bundle)
        print(f'ESP bundle verified: {len(manifest["files"])} files, uefi_fd_sha256={manifest.get("uefi_fd_sha256")}')
        return 0
    if args.cmd == 'deploy':
        record = deploy_esp_bundle(args.bundle, args.target_esp)
        print(json.dumps(record, indent=2))
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
