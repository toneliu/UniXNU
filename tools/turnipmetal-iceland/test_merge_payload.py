#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for tools/turnipmetal-iceland/merge-turnipmetal-payload.py."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SPEC_PACK = importlib.util.spec_from_file_location('pack_gpu_addon', HERE / 'pack-gpu-addon.py')
PACK = importlib.util.module_from_spec(SPEC_PACK)
assert SPEC_PACK and SPEC_PACK.loader
SPEC_PACK.loader.exec_module(PACK)

SPEC = importlib.util.spec_from_file_location('merge_turnipmetal_payload', HERE / 'merge-turnipmetal-payload.py')
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


def _synth_signed_macho(payload: bytes, hash_type: int = 2) -> tuple[bytes, str]:
    """Construct a minimal thin 64-bit Mach-O with LC_CODE_SIGNATURE and a CodeDirectory."""
    cd_body = bytearray(44)
    struct.pack_into('>II', cd_body, 0, 0xFADE0C02, len(cd_body) + len(payload))
    cd_body[37] = hash_type
    cd = bytes(cd_body) + payload
    expected = (hashlib.sha1(cd).digest() if hash_type == 1 else hashlib.sha256(cd).digest())[:20].hex()
    # SuperBlob header (12 B) + 1 BlobIndex (8 B) + cd
    sb = struct.pack('>III', 0xFADE0CC0, 20 + len(cd), 1) + struct.pack('>II', 0, 20) + cd
    # Mach-O 64-bit header (32 B) + LC_CODE_SIGNATURE (16 B) + sb
    hdr = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 2, 1, 16, 0, 0)
    lc = struct.pack('<4I', 0x1D, 16, 48, len(sb))
    return hdr + lc + sb, expected


class TestMergeTurnipMetalPayload(unittest.TestCase):
    def test_extract_cdhashes_sha256_and_sha1(self):
        m256, h256 = _synth_signed_macho(b'hello-sha256', hash_type=2)
        m1, h1 = _synth_signed_macho(b'hello-sha1', hash_type=1)
        self.assertEqual(MOD.extract_macho_cdhashes(m256), [h256])
        self.assertEqual(MOD.extract_macho_cdhashes(m1), [h1])
        self.assertEqual(MOD.extract_macho_cdhashes(b'not-a-macho'), [])

    def test_merge_addon_preserves_daemons_and_replaces_bundle(self):
        old_bin, _ = _synth_signed_macho(b'old-native-metal')
        base_entries = [
            ('GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal', 0o755, old_bin),
            ('GPUBundles/NativeAdrenoMetal.bundle/Contents/Info.plist', 0o644, b'old-plist'),
            ('GPUBundles/NativeAdrenoMetal.publish', 0o644, b'1\n'),
            ('bin/unixnu-power-bridge', 0o755, b'bridge'),
            ('Library/LaunchDaemons/org.unixnu.power-bridge.plist', 0o644, b'plist'),
        ]
        t_bins = [_synth_signed_macho(f'tm-{i}'.encode()) for i in range(4)]
        turnip_entries = [
            ('GPUBundles/TurnipMetal.bundle/Contents/MacOS/TurnipMetal', 0o755, t_bins[0][0]),
            ('GPUBundles/TurnipMetal.bundle/Contents/Resources/libAdrenoCompiler.dylib', 0o755, t_bins[1][0]),
            ('GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal', 0o755, t_bins[2][0]),
            ('GPUBundles/libvulkan_freedreno.dylib', 0o755, t_bins[3][0]),
            ('GPUBundles/TurnipMetal.bundle/Contents/Resources/compiler.identity', 0o644, b'x' * 32),
        ]
        merged_blob, info = MOD.merge_gpu_addon(PACK.pack_entries(base_entries), PACK.pack_entries(turnip_entries))
        decoded = {n: d for n, _, d in PACK.unpack_entries(merged_blob)}
        self.assertEqual(info['preserved_entry_count'], 3)
        self.assertEqual(info['added_turnip_entry_count'], 5)
        self.assertEqual(decoded['GPUBundles/NativeAdrenoMetal.publish'], b'1\n')
        self.assertEqual(decoded['bin/unixnu-power-bridge'], b'bridge')
        self.assertEqual(decoded['GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal'], t_bins[2][0])
        self.assertEqual(info['turnip_cdhashes'], sorted(h for _, h in t_bins))

    def test_append_trustcache_matches_layout(self):
        # Build a 1-module trust bundle
        mod0 = struct.pack('<I16sI', 2, b'\x11' * 16, 1) + b'\xaa' * 20 + bytes([2, 0, 0, 0])
        base_tc = struct.pack('<II', 1, 8) + mod0
        h1 = 'bb' * 20
        h2 = '01' * 20
        out, info = MOD.append_trustcache(base_tc, [h1, h2, h1])
        count = struct.unpack_from('<I', out, 0)[0]
        self.assertEqual(count, 2)
        off0, off1 = struct.unpack_from('<II', out, 4)
        self.assertEqual(out[off0:off1], mod0)
        self.assertEqual(info['appended_hashes'], [h2, h1])
        self.assertEqual(struct.unpack_from('<I', out, off1)[0], 2)
        self.assertEqual(struct.unpack_from('<I', out, off1 + 20)[0], 2)

    @unittest.skipUnless(shutil.which('fsck.fat') and shutil.which('7z'), 'fsck.fat and 7z required')
    def test_fat32_python_colliding_long_filenames_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage = root / 'stage'
            p = stage / 'EFI/UniXNU/Payloads'
            p.mkdir(parents=True)
            files = {
                'EFI/UniXNU/unixnu.toml': b'version = 1\n[boot]\ntimeout = 1\n',
                'EFI/UniXNU/Payloads/kernel.macho': b'MACH' * 2048,
                'EFI/UniXNU/Payloads/kernel.macho.adt': b'ADT!' * 100,
                'EFI/UniXNU/Payloads/kernel.macho.gpuaddon': b'NGPUADD2' * 300,
                'EFI/UniXNU/Payloads/kernel.macho.trustcache': b'TC__' * 250,
                'EFI/UniXNU/Payloads/kernel.macho.crypto-hmac.json': b'{"ok":true}\n',
                'EFI/UniXNU/Payloads/scratch-data.img': b'DATA' * 1500,
            }
            for rel, content in files.items():
                (stage / rel).write_bytes(content)

            fat_out = root / 'test.fat'
            MOD.build_fat32_python(stage, fat_out, size_mib=200, label='ICELANDESP')
            chk = subprocess.run(['fsck.fat', '-n', str(fat_out)], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertEqual(chk.returncode, 0, chk.stdout)

            extracted = root / 'out'
            MOD._extract_fat_with_7z(fat_out, extracted)
            self.assertEqual(MOD._dir_sha256_map(extracted), MOD._dir_sha256_map(stage))

    def test_repack_esp_perf_guard_entry_passthrough(self):
        import json as _json
        import tarfile as _tarfile
        import tomllib as _tomllib
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_bundle = root / 'esp-bundle'
            pdir = src_bundle / 'EFI/UniXNU/Payloads'
            pdir.mkdir(parents=True)
            (src_bundle / 'EFI/UniXNU/UniXNU.efi').write_bytes(b'EFI-TEST')
            old_bin, _ = _synth_signed_macho(b'old-gpu')
            base_addon = PACK.pack_entries([
                ('GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal', 0o755, old_bin),
                ('bin/unixnu-power-bridge', 0o755, b'keep'),
            ])
            (pdir / 'kernel.macho').write_bytes(b'KERNEL')
            (pdir / 'kernel.macho.adt').write_bytes(b'ADT')
            (pdir / 'kernel.macho.gpuaddon').write_bytes(base_addon)
            mod0 = struct.pack('<I16sI', 2, b'\x11' * 16, 1) + b'\xaa' * 20 + bytes([2, 0, 0, 0])
            (pdir / 'kernel.macho.trustcache').write_bytes(struct.pack('<II', 1, 8) + mod0)
            (src_bundle / 'esp-manifest.json').write_text(_json.dumps({
                'systems': ['macos', 'android'], 'boot_theme': 'picker', 'boot_lang': 'zh',
            }))
            base_tar = root / 'base.tar.gz'
            with _tarfile.open(base_tar, 'w:gz') as tf:
                tf.add(src_bundle, arcname='esp-bundle')

            t_bins = [_synth_signed_macho(f't-{i}'.encode()) for i in range(4)]
            tm_addon = root / 'tm.gpuaddon'
            tm_addon.write_bytes(PACK.pack_entries([
                ('GPUBundles/TurnipMetal.bundle/Contents/MacOS/TurnipMetal', 0o755, t_bins[0][0]),
                ('GPUBundles/TurnipMetal.bundle/Contents/Resources/libAdrenoCompiler.dylib', 0o755, t_bins[1][0]),
                ('GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal', 0o755, t_bins[2][0]),
                ('GPUBundles/libvulkan_freedreno.dylib', 0o755, t_bins[3][0]),
            ]))

            out_dir = root / 'out'
            rep = MOD.repack_esp(base_tar, tm_addon, out_dir, perf_guard_entry=True)
            out_tar = out_dir / rep['output_tar']
            with _tarfile.open(out_tar, 'r:gz') as tf:
                toml_raw = tf.extractfile('esp-bundle/EFI/UniXNU/unixnu.toml').read().decode('utf-8')
            parsed = _tomllib.loads(toml_raw)
            ids = [e['id'] for e in parsed['entry']]
            self.assertIn('macos', ids)
            self.assertIn('macos-perf-guard', ids)


if __name__ == '__main__':
    unittest.main()
