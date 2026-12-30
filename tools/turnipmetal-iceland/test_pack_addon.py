#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for tools/turnipmetal-iceland/pack-gpu-addon.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

MOD_PATH = Path(__file__).resolve().parent / 'pack-gpu-addon.py'
SPEC = importlib.util.spec_from_file_location('pack_gpu_addon', MOD_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


class TestPackAddon(unittest.TestCase):
    def test_roundtrip_and_alignment(self):
        entries = [
            ('GPUBundles/TurnipMetal.bundle/Contents/Info.plist', 0o644, b'<plist/>'),
            ('GPUBundles/TurnipMetal.bundle/Contents/MacOS/TurnipMetal', 0o755, b'\xcf\xfa\xed\xfe' * 64),
            ('GPUBundles/TurnipMetal.bundle/Contents/Resources/compiler.identity', 0o644, bytes(range(32))),
            ('GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal', 0o755, b'A' * 12345),
            ('GPUBundles/libvulkan_freedreno.dylib', 0o755, b'stub'),
        ]
        blob = MOD.pack_entries(entries)
        self.assertEqual(blob[:8], b'NGPUADD2')
        self.assertEqual(len(blob) % 8, 0)
        decoded = MOD.unpack_entries(blob)
        self.assertEqual(sorted(entries, key=lambda x: x[0]), decoded)

    def test_collect_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'GPUBundles'
            p = root / 'TurnipMetal.bundle/Contents/MacOS/TurnipMetal'
            p.parent.mkdir(parents=True)
            p.write_bytes(b'hello')
            p.chmod(0o755)
            q = root / 'libvulkan_freedreno.dylib'
            q.write_bytes(b'world')
            q.chmod(0o644)
            collected = MOD.collect_gpu_bundles(root)
            blob = MOD.pack_entries(collected)
            self.assertEqual(MOD.unpack_entries(blob), sorted(collected, key=lambda x: x[0]))

    def test_rejects_bad_paths_and_duplicates(self):
        with self.assertRaises(ValueError):
            MOD.pack_entries([('../escape', 0o644, b'x')])
        with self.assertRaises(ValueError):
            MOD.pack_entries([('/abs', 0o644, b'x')])
        with self.assertRaises(ValueError):
            MOD.pack_entries([('a/' * 90 + 'x', 0o644, b'x')])
        with self.assertRaises(ValueError):
            MOD.pack_entries([('GPUBundles/x', 0o644, b'1'), ('GPUBundles/x', 0o644, b'2')])
        with self.assertRaises(ValueError):
            MOD.pack_entries([])

    def test_detects_corrupt_header(self):
        blob = bytearray(MOD.pack_entries([('GPUBundles/a', 0o644, b'data')]))
        blob[0] = ord('X')
        with self.assertRaises(ValueError):
            MOD.unpack_entries(bytes(blob))


if __name__ == '__main__':
    unittest.main()
