#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Self-contained ARM64 initramfs + Android boot v2 packer for OnePlus Pad 3 Pro (OPD2513).

Produces:
  - iceland-installer.img (Android boot header v2, <= 96 MiB, hardware_tested=false)
  - esp/{Image,initramfs.img,iceland.dtb,cmdline}
  - build.json (SHA-256 digests, sizes, hardware_tested=false)
  - initramfs.list
"""
import argparse
import gzip
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import urllib.request

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'tools/installer'))
import layout as iceland_layout  # noqa: E402

PAGE = 4096
MAX_BOOT_BYTES = 0x6000000  # 96 MiB (boot_a / boot_b exact capacity on OPD2513)

STDLIB_DROP = (
    'test', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'lib2to3',
    'pydoc_data', 'unittest', 'config-3.12-aarch64-linux-gnu', 'venv', 'distutils',
)

PROGRAMS = {
    'sbin/sgdisk': 'sgdisk',
    'usr/sbin/mke2fs': 'mke2fs',
    'usr/sbin/e2fsck': 'e2fsck',
    'usr/sbin/resize2fs': 'resize2fs',
    'usr/sbin/tune2fs': 'tune2fs',
    'usr/sbin/dumpe2fs': 'dumpe2fs',
    'usr/sbin/mkfs.fat': 'mkfs.fat',
    'usr/sbin/fsck.fat': 'fsck.fat',
    'usr/sbin/fatlabel': 'fatlabel',
    'usr/sbin/losetup': 'losetup',
    'usr/sbin/blkdiscard': 'blkdiscard',
    'usr/sbin/blkid': 'blkid',
    'usr/sbin/wipefs': 'wipefs',
    'usr/bin/lsblk': 'lsblk',
    'usr/bin/mountpoint': 'mountpoint',
    'usr/bin/zstd': 'zstd',
    'usr/bin/cpio': 'cpio',
    'usr/sbin/wpa_supplicant': 'wpa_supplicant',
    'usr/bin/tar': 'tar',
    'usr/bin/unshare': 'unshare',
}

LINKS = {
    'mkfs.ext4': 'mke2fs',
    'fsck.ext4': 'e2fsck',
    'mkfs.vfat': 'mkfs.fat',
    'unzstd': 'zstd',
    'python3': '../usr/bin/python3.12',
    'python3.12': '../usr/bin/python3.12',
}

APPLETS = (
    'sh mount umount mkdir ln cat sed head tail tr awk sleep sync stty watchdog blockdev dd base64 gzip gunzip '
    'sha256sum stat cp mv rm printf reboot poweroff insmod rmmod lsmod readlink ls ip udhcpc date chown du '
    'env grep cut wc kill ps pidof dmesg chmod touch mktemp unxz timeout hexdump find sort uniq df free seq'
).split()

PROBES = {
    'busybox': (['--help'], 'BusyBox v'),
    'sgdisk': (['--version'], 'GPT fdisk'),
    'mke2fs': (['-V'], 'mke2fs 1.'),
    'e2fsck': (['-V'], 'e2fsck 1.'),
    'mkfs.fat': (['--help'], 'Usage:'),
    'wpa_supplicant': (['-v'], 'wpa_supplicant v2'),
    'tar': (['--version'], 'GNU tar'),
    'iceland-installer-ui': (['--help'], 'usage: iceland-installer-ui'),
}

PYTHON_CHECK = """
import ctypes, sys
sys.path.insert(0, '/opt/iceland/src/tools/installer')
import setup_server, layout, apple_aea, shngroot_assemble, tablet_tx, iceland_host, esp_bundle
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
AESGCM(bytes(32)).encrypt(bytes(12), b'', b'')
lib = shngroot_assemble._load_lzfse_lib()
assert lib is not None, 'liblzfse.so.1 missing'
print('python-smoke-ok')
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def stage_file(pin: dict, inputs_dir: Path) -> Path:
    dest = inputs_dir / pin['filename']
    if dest.is_file() and sha256_file(dest) == pin['sha256']:
        return dest
    inputs_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.part')
    print(f'fetching {pin["filename"]}...', flush=True)
    req = urllib.request.Request(pin['url'], headers={'User-Agent': 'onepluspad-3pro-installer-build'})
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, 'wb') as out:
        shutil.copyfileobj(resp, out)
    got = sha256_file(tmp)
    if got != pin['sha256']:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f'SHA-256 mismatch for {pin["filename"]}: expected {pin["sha256"]}, got {got}')
    tmp.replace(dest)
    return dest


def extract_deb(deb_path: Path, out_root: Path) -> None:
    out_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(['dpkg-deb', '-x', str(deb_path), str(out_root)], check=True)


def write_v2_boot(kernel_gz: bytes, ramdisk: bytes, dtb: bytes, cmdline: bytes) -> bytes:
    """Build a standard Android boot image v2 (4096-byte pages)."""
    if len(cmdline) >= 512:
        raise ValueError(f'cmdline too long ({len(cmdline)} >= 512)')
    pad = lambda b: b + bytes((-len(b)) % PAGE)
    hdr = bytearray(PAGE)
    hdr[0:8] = b'ANDROID!'
    struct.pack_into('<IIIIIIII', hdr, 8,
                     len(kernel_gz), 0x00008000,
                     len(ramdisk), 0x01000000,
                     0, 0x00f00000,
                     0x00000100, PAGE)
    # header_version = 2 at offset 40, os_version = 0 at offset 44
    struct.pack_into('<II', hdr, 40, 2, 0)
    hdr[64:64 + len(cmdline)] = cmdline
    # recovery_dtbo_size/offset/header_size at 1632..1648; dtb_size/addr at 1648..1660
    struct.pack_into('<IQI', hdr, 1632, 0, 0, 1660)
    struct.pack_into('<IQ', hdr, 1648, len(dtb), 0x01f00000)
    return bytes(hdr) + pad(kernel_gz) + pad(ramdisk) + pad(dtb)


def write_newc(root: Path, target: Path) -> None:
    with target.open('wb') as archive:
        def record(name: str, mode: int, data: bytes, ino: int) -> None:
            nb = name.encode('utf-8') + b'\0'
            fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0]
            header = b'070701' + b''.join(f'{n:08x}'.encode('ascii') for n in fields)
            archive.write(header + nb + bytes(-(len(header) + len(nb)) % 4))
            archive.write(data + bytes(-len(data) % 4))
        for ino, path in enumerate(sorted(root.rglob('*')), 1):
            st = path.lstat()
            if path.is_symlink():
                data = os.readlink(path).encode('utf-8')
            elif path.is_file():
                data = path.read_bytes()
            else:
                data = b''
            record(str(path.relative_to(root)), st.st_mode, data, ino)
        record('TRAILER!!!', 0, b'', 0)


def check_runnable(root: Path) -> None:
    libs = root / 'lib/aarch64-linux-gnu'
    readelf = shutil.which('llvm-readelf') or shutil.which('aarch64-linux-gnu-readelf') or 'readelf'
    for path in sorted(root.rglob('*')):
        if not path.is_file() or path.is_symlink() or path.suffix == '.ko':
            continue
        with path.open('rb') as f:
            if f.read(4) != b'\x7fELF':
                continue
        report = subprocess.run([readelf, '-ldW', str(path)], check=True, capture_output=True, text=True).stdout
        for interp in re.findall(r'program interpreter: (\S+)\]', report):
            loader = root / interp.lstrip('/')
            if not loader.exists() or not loader.resolve().stat().st_mode & 0o111:
                raise ValueError(f'{path}: loader {interp} missing or not executable')
        for needed in re.findall(r'\(NEEDED\)\s+Shared library: \[([^]]+)\]', report):
            if not (libs / needed).exists():
                raise ValueError(f'{path.relative_to(root)}: library {needed} missing')


def run_smoke(root: Path, qemu: str) -> None:
    env = {'PATH': '/bin:/usr/bin', 'LC_ALL': 'C', 'HOME': '/tmp'}

    def run_cmd(prog: str, *args: str):
        r = subprocess.run([qemu, '-L', str(root), str(root / prog), *args],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=180)
        return r.returncode, r.stdout + r.stderr

    # Python import + cryptography + liblzfse smoke
    code, out = run_cmd('usr/bin/python3.12', '-c', PYTHON_CHECK)
    if code or 'python-smoke-ok' not in out:
        raise ValueError(f'python smoke failed (rc={code}): {out[-1200:]}')

    # Binary probes
    for name, (args, expect) in PROBES.items():
        if name == 'busybox':
            rel = 'bin/busybox'
        elif name == 'iceland-installer-ui':
            rel = 'opt/iceland/ui/iceland-installer-ui'
        else:
            rel = next(k for k, v in PROGRAMS.items() if v == name)
        code, out = run_cmd(rel, *args)
        if expect not in out:
            raise ValueError(f'probe {name} failed (rc={code}): {out[-600:]}')

    # Shell syntax check on init/scripts
    for sh in ('init', 'bin/installer-server', 'bin/installer-device', 'bin/installer-mark', 'bin/iceland-fw-stage', 'etc/udhcpc.script'):
        code, out = run_cmd('bin/busybox', 'sh', '-n', f'/{sh}')
        if code:
            raise ValueError(f'sh -n /{sh} failed: {out}')
    print('qemu-aarch64-static smoke checks passed', flush=True)


def copy_sources(root: Path) -> None:
    dst = root / 'opt/iceland/src'
    for rel_dir, exclude_prefix in (
        ('scripts/unixnu', 'test_'),
        ('tools/installer', 'test_'),
        ('tools/boot-switch', None),
        ('boot/menu', 'test_'),
        ('boards/iceland', None),
        ('profiles/os/macos-27.3-26C5035r', None),
    ):
        src_dir = REPO / rel_dir
        if not src_dir.is_dir():
            continue
        for p in sorted(src_dir.rglob('*')):
            if not p.is_file() or '__pycache__' in p.parts:
                continue
            if exclude_prefix and p.name.startswith(exclude_prefix):
                continue
            if p.name in ('build_installer_img.py', 'sim_web.py'):
                continue
            target = dst / p.relative_to(REPO)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
    (dst / 'tools/installer/iceland-setup').chmod(0o755)


def copy_python(sysroot: Path, root: Path) -> None:
    usr = root / 'usr'
    (usr / 'bin').mkdir(parents=True, exist_ok=True)
    shutil.copy2(sysroot / 'usr/bin/python3.12', usr / 'bin/python3.12')
    shutil.copytree(sysroot / 'usr/lib/python3.12', usr / 'lib/python3.12', symlinks=True,
                    ignore=shutil.ignore_patterns('__pycache__', *STDLIB_DROP))
    shutil.copytree(sysroot / 'usr/lib/python3/dist-packages', usr / 'lib/python3/dist-packages', symlinks=True,
                    ignore=shutil.ignore_patterns('__pycache__'))
    bundle = root / 'etc/ssl/certs/ca-certificates.crt'
    bundle.parent.mkdir(parents=True, exist_ok=True)
    certs = sorted((sysroot / 'usr/share/ca-certificates/mozilla').glob('*.crt'))
    bundle.write_bytes(b''.join(c.read_bytes().rstrip(b'\n') + b'\n' for c in certs))
    (root / 'usr/lib/ssl').mkdir(parents=True, exist_ok=True)
    (root / 'usr/lib/ssl/cert.pem').symlink_to('/etc/ssl/certs/ca-certificates.crt')
    (root / 'usr/lib/ssl/certs').symlink_to('/etc/ssl/certs')


def build(
    kernel_path: Path,
    dtb_path: Path,
    ui_dir: Path,
    inputs_dir: Path,
    out_dir: Path,
    session_seconds: int,
    modules_dir: Path | None = None,
    firmware_dir: Path | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = tomllib.loads((REPO / 'pins/installer.lock.toml').read_text(encoding='utf-8'))
    for pin in lock['deb']:
        stage_file(pin, inputs_dir)

    with tempfile.TemporaryDirectory(prefix='iceland-initramfs-') as tmp:
        work = Path(tmp)
        sysroot = work / 'sysroot'
        root = work / 'root'
        for pin in lock['deb']:
            extract_deb(inputs_dir / pin['filename'], sysroot)

        for d in ('bin', 'lib/aarch64-linux-gnu', 'lib/modules', 'lib/firmware', 'proc', 'sys', 'dev', 'run', 'tmp', 'etc',
                  'usr/share/doc', 'opt/iceland/src', 'opt/iceland/ui'):
            (root / d).mkdir(parents=True, exist_ok=True)
        (root / 'usr/lib').mkdir(parents=True, exist_ok=True)
        (root / 'usr/lib/aarch64-linux-gnu').symlink_to('../../lib/aarch64-linux-gnu')
        (root / 'usr/lib/firmware').symlink_to('/lib/firmware')

        bundled_modules = []
        if modules_dir is not None and modules_dir.is_dir():
            for ko in sorted(modules_dir.glob('*.ko')):
                shutil.copy2(ko, root / 'lib/modules' / ko.name)
                bundled_modules.append({'name': ko.name, 'bytes': ko.stat().st_size, 'sha256': sha256_file(ko)})

        fw_embedded = False
        if firmware_dir is not None and firmware_dir.is_dir():
            shutil.copytree(firmware_dir, root / 'lib/firmware', dirs_exist_ok=True)
            fw_embedded = any(p.is_file() for p in (root / 'lib/firmware').rglob('*'))

        shutil.copy2(sysroot / 'usr/bin/busybox', root / 'bin/busybox')
        for name in APPLETS:
            (root / 'bin' / name).symlink_to('busybox')
        for src_rel, name in PROGRAMS.items():
            (root / src_rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sysroot / src_rel, root / src_rel)
            if Path(src_rel).parent != Path('bin'):
                (root / 'bin' / name).symlink_to(os.path.relpath(root / src_rel, root / 'bin'))
        for name, target in LINKS.items():
            (root / 'bin' / name).symlink_to(target)

        copy_python(sysroot, root)
        (root / 'usr/bin/env').symlink_to('../../bin/busybox')

        for directory in ('lib/aarch64-linux-gnu', 'usr/lib/aarch64-linux-gnu'):
            dpath = sysroot / directory
            if not dpath.is_dir():
                continue
            for lib in sorted(dpath.glob('*.so*')):
                target = root / 'lib/aarch64-linux-gnu' / lib.name
                if target.exists() or target.is_symlink():
                    continue
                if lib.is_symlink():
                    target.symlink_to(os.readlink(lib))
                elif lib.is_file():
                    shutil.copyfile(lib, target)
                    target.chmod(0o755 if lib.name.startswith('ld-linux') else 0o644)
        ossl = sysroot / 'usr/lib/aarch64-linux-gnu/ossl-modules'
        if ossl.is_dir():
            shutil.copytree(ossl, root / 'lib/aarch64-linux-gnu/ossl-modules')
        (root / 'lib/ld-linux-aarch64.so.1').symlink_to('aarch64-linux-gnu/ld-linux-aarch64.so.1')

        copy_sources(root)

        # Copy static ARM64 LVGL UI + CJK font + licenses
        for fname in ('iceland-installer-ui', 'NotoSansCJKsc-Regular.otf'):
            shutil.copy2(ui_dir / fname, root / 'opt/iceland/ui' / fname)
        (root / 'opt/iceland/ui/iceland-installer-ui').chmod(0o755)
        if (ui_dir / 'licenses').is_dir():
            shutil.copytree(ui_dir / 'licenses', root / 'usr/share/doc/iceland-installer-ui')
        (root / 'bin/iceland-installer-ui').symlink_to('../opt/iceland/ui/iceland-installer-ui')

        # Installer runtime scripts
        inst = REPO / 'boot/installer'
        for src_name, dst_rel in (
            ('init', 'init'),
            ('server', 'bin/installer-server'),
            ('device', 'bin/installer-device'),
            ('iceland-net', 'bin/iceland-net'),
            ('iceland-fw-stage', 'bin/iceland-fw-stage'),
            ('iceland-self-image', 'bin/iceland-self-image'),
            ('installer-mark', 'bin/installer-mark'),
            ('udhcpc.script', 'etc/udhcpc.script'),
        ):
            shutil.copy2(inst / src_name, root / dst_rel)
            (root / dst_rel).chmod(0o755)

        # Static ARM64 reboot-bootloader helper
        subprocess.run([
            'clang', '--target=aarch64-linux-gnu', '-nostdlib', '-static', '-fuse-ld=lld',
            '-Wl,-s', '-Wl,--build-id=none', str(inst / 'reboot-bootloader.S'),
            '-o', str(root / 'bin/reboot-bootloader'),
        ], check=True)

        for fname, text in (
            ('hosts', '127.0.0.1 localhost\n'),
            ('nsswitch.conf', 'hosts: files dns\n'),
            ('passwd', 'root:x:0:0:root:/root:/bin/sh\n'),
            ('group', 'root:x:0:\n'),
        ):
            (root / 'etc' / fname).write_text(text)
        (root / 'etc/resolv.conf').symlink_to('/run/resolv.conf')

        board = tomllib.loads((REPO / 'boards/iceland/board.toml').read_text(encoding='utf-8'))
        icfg = board['installer']
        sdam_enabled = '1' if board['boot'].get('sdam_write_enabled', False) else '0'
        (root / 'etc/installer-board').write_text(
            f'DISK={icfg["disk"]}\n'
            f'USB_VENDOR={icfg["usb_vendor"]}\n'
            f'USB_PRODUCT={icfg["usb_product"]}\n'
            f'SDAM_WRITE_ENABLED={sdam_enabled}\n'
            f'SESSION_SECONDS={session_seconds}\n'
            + iceland_layout.names()
        )

        kernel = kernel_path.read_bytes()
        dtb = dtb_path.read_bytes()
        (root / 'etc/iceland-installer.json').write_text(json.dumps({
            'model': board['project']['model'],
            'version': '2.0-phase2a',
            'kernel_sha256': hashlib.sha256(kernel).hexdigest(),
            'dtb_sha256': hashlib.sha256(dtb).hexdigest(),
            'sdam_write_enabled': False,
            'protected_prefix_verified': bool(icfg.get('protected_prefix_verified', False)),
            'hardware_tested': False,
        }, indent=2) + '\n')

        check_runnable(root)
        qemu = shutil.which('qemu-aarch64-static')
        if qemu:
            run_smoke(root, qemu)
        else:
            print('warning: qemu-aarch64-static not found, skipping runtime smoke', file=sys.stderr)

        cpio_path = work / 'initramfs.cpio'
        write_newc(root, cpio_path)
        initramfs = lzma.compress(cpio_path.read_bytes(), format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC32, preset=6)
        (out_dir / 'initramfs.list').write_text('\n'.join(str(p.relative_to(root)) for p in sorted(root.rglob('*'))) + '\n')

    kernel_gz = gzip.compress(kernel, 9, mtime=0)
    initrd_sha = hashlib.sha256(initramfs).hexdigest()
    cmdline = (
        'rdinit=/init iceland.installer=1 console=tty0 panic=10 softlockup_panic=1 '
        f'cpuidle.off=1 deferred_probe_timeout=-1 iceland.initrd_sha256={initrd_sha}'
    ).encode('ascii')
    image = write_v2_boot(kernel_gz, initramfs, dtb, cmdline)
    if len(image) > MAX_BOOT_BYTES:
        raise SystemExit(f'iceland-installer.img ({len(image)} B) exceeds 96 MiB boot partition ({MAX_BOOT_BYTES} B)')

    img_path = out_dir / 'iceland-installer.img'
    img_path.write_bytes(image)
    esp = out_dir / 'esp'
    shutil.rmtree(esp, ignore_errors=True)
    esp.mkdir(parents=True)
    (esp / 'Image').write_bytes(kernel)
    (esp / 'initramfs.img').write_bytes(initramfs)
    (esp / 'iceland.dtb').write_bytes(dtb)
    (esp / 'cmdline').write_bytes(cmdline + b'\n')

    manifest = {
        'model': 'OPD2513',
        'codename': 'iceland',
        'header_version': 2,
        'kernel_bytes': len(kernel),
        'kernel_gz_bytes': len(kernel_gz),
        'kernel_sha256': hashlib.sha256(kernel).hexdigest(),
        'dtb_bytes': len(dtb),
        'dtb_sha256': hashlib.sha256(dtb).hexdigest(),
        'initramfs_bytes': len(initramfs),
        'initramfs_sha256': initrd_sha,
        'image_bytes': len(image),
        'image_sha256': hashlib.sha256(image).hexdigest(),
        'boot_bytes_limit': MAX_BOOT_BYTES,
        'boot_bytes_free': MAX_BOOT_BYTES - len(image),
        'cmdline': cmdline.decode('ascii'),
        'sdam_write_enabled': False,
        'protected_prefix_verified': False,
        'proprietary_firmware_embedded': fw_embedded,
        'modules': bundled_modules,
        'hardware_tested': False,
    }
    (out_dir / 'build.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps(manifest, indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path, required=True)
    p.add_argument('--dtb', type=Path, required=True)
    p.add_argument('--ui-dir', type=Path, required=True)
    p.add_argument('--inputs', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--session-seconds', type=int, default=900)
    p.add_argument('--modules-dir', type=Path, help='Optional directory of stripped *.ko modules')
    p.add_argument('--firmware-dir', type=Path, help='PRIVATE LOCAL ONLY: optional firmware root to embed')
    args = p.parse_args()
    build(args.kernel.resolve(), args.dtb.resolve(), args.ui_dir.resolve(),
          args.inputs.resolve(), args.output.resolve(), args.session_seconds,
          modules_dir=args.modules_dir.resolve() if args.modules_dir else None,
          firmware_dir=args.firmware_dir.resolve() if args.firmware_dir else None)


if __name__ == '__main__':
    main()
