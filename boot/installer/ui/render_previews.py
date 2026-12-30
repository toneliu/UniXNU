#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Render representative OnePlus Pad 3 Pro (OPD2513) installer screens to PNG previews."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import zlib

SCREENS = [
    ('01-welcome-zh', {
        'screen': 'welcome',
        'device': {'model': 'OPD2513', 'ram_gb': 16, 'disk_gb': 512, 'battery': 88, 'charging': True, 'systems': ['android']},
        'version': '2.0-phase2a',
        'macos': '27.3 (26C5035r)',
        'installed': None,
        'modes': ['install'],
        'change': None,
        'update_check': None,
    }),
    ('02-layouts-zh', {
        'screen': 'layouts',
        'disk_gb': 512,
        'options': [
            {'id': 'macos', 'parts': [['macos', 474, 140]]},
            {'id': 'android-macos', 'parts': [['android', 16, 16], ['macos', 458, 140]]},
            {'id': 'linux-macos', 'parts': [['linux', 120, 61], ['macos', 354, 140]]},
            {'id': 'android-linux-macos', 'parts': [['android', 16, 16], ['linux', 120, 61], ['macos', 338, 140]]},
        ],
        'selected': 'android-linux-macos',
        'region': 'zh_CN',
        'regions': ['zh_CN', 'zh_TW', 'en_US', 'en_GB', 'ja_JP', 'ko_KR'],
    }),
    ('03-wifi-zh', {
        'screen': 'wifi',
        'can_back': True,
        'networks': [
            {'ssid': 'Home-WiFi-7', 'signal': 4, 'secure': True},
            {'ssid': 'Office-5G', 'signal': 3, 'secure': True},
            {'ssid': 'Guest-Open', 'signal': 2, 'secure': False},
        ],
        'connecting': None,
        'error': None,
        'download_mib': 13312,
    }),
    ('04-confirm-zh', {
        'screen': 'confirm',
        'mode': 'install',
        'erase': ['android_data'],
        'keep': ['android_system'],
        'sizes': [['macos', 338], ['linux', 120], ['android', 16]],
        'minutes': 20,
        'reserved': ['linux'],
        'change': None,
        'target_version': None,
    }),
    ('05-progress-zh', {
        'screen': 'progress',
        'battery': 82,
        'charging': True,
        'mode': 'install',
        'percent': 48,
        'eta_s': 660,
        'steps': [
            {'id': 'check', 'state': 'done'},
            {'id': 'partition', 'state': 'done'},
            {'id': 'download', 'state': 'active', 'done_bytes': 6442450944, 'total_bytes': 13958643712, 'rate_bps': 52000000},
            {'id': 'assemble', 'state': 'pending'},
            {'id': 'boot', 'state': 'pending'},
        ],
    }),
]


def ppm_to_png_half(ppm_path: Path, png_path: Path) -> None:
    raw = ppm_path.read_bytes()
    hdr_end = raw.index(b'\n255\n')
    header = raw[:hdr_end].decode('ascii').splitlines()
    assert header[0] == 'P6'
    w, h = map(int, header[1].split())
    pixels = raw[hdr_end + 5:]
    # 2x downsample for crisp, compact preview PNGs (1696x1200)
    nw, nh = w // 2, h // 2
    stride = w * 3
    rows = bytearray()
    for y in range(nh):
        rows.append(0)  # filter type None
        r0 = (y * 2) * stride
        r1 = r0 + stride
        for x in range(nw):
            i0 = r0 + x * 6
            i1 = r1 + x * 6
            for c in range(3):
                rows.append((pixels[i0 + c] + pixels[i0 + 3 + c] + pixels[i1 + c] + pixels[i1 + 3 + c]) >> 2)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    ihdr = struct.pack('>IIBBBBB', nw, nh, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), 6)
    png_path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', idat) + chunk(b'IEND', b''))


def main():
    ui_bin, font_path, out_dir = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    ppms = []
    for name, msg in SCREENS:
        ppm = out_dir / f'{name}.ppm'
        ppms.append((ppm, out_dir / f'{name}.png'))
        lines.append(json.dumps(msg, ensure_ascii=False))
        lines.append(json.dumps({'wait': 50}))
        lines.append(json.dumps({'shot': str(ppm)}))
    res = subprocess.run([str(ui_bin), '--headless', '--font', str(font_path)],
                         input='\n'.join(lines) + '\n', text=True, capture_output=True, check=True)
    if res.stderr.strip():
        print(res.stderr, file=sys.stderr)
    for ppm, png in ppms:
        ppm_to_png_half(ppm, png)
        ppm.unlink()
        print(f'wrote {png} ({png.stat().st_size} bytes)')


if __name__ == '__main__':
    main()
