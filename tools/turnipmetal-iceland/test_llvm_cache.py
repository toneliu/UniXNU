#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for LLVM 21 prebuilt cache helpers in build-macos-native.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

MOD_PATH = Path(__file__).resolve().parent / 'build-macos-native.py'
SPEC = importlib.util.spec_from_file_location('build_macos_native', MOD_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


def _make_fake_llvm_outputs(root: Path) -> tuple[Path, Path, Path, list[Path]]:
    tblgen = root / 'host/bin/llvm-tblgen'
    tblgen.parent.mkdir(parents=True)
    tblgen.write_bytes(b'fake-tblgen')
    src_inc = root / 'src/llvm/include'
    (src_inc / 'llvm/IR').mkdir(parents=True)
    (src_inc / 'llvm/IR/Module.h').write_text('// module\n')
    build_inc = root / 'build/include'
    (build_inc / 'llvm/Config').mkdir(parents=True)
    (build_inc / 'llvm/Config/llvm-config.h').write_text('// config\n')
    libs = []
    lib_dir = root / 'build/lib'
    lib_dir.mkdir(parents=True)
    for name in MOD.LLVM_LIBRARIES:
        p = lib_dir / f'libLLVM{name}.a'
        p.write_bytes(f'archive-{name}'.encode())
        libs.append(p)
    return tblgen, src_inc, build_inc, libs


class TestLlvmCache(unittest.TestCase):
    def test_stamp_determinism_and_sdk_invalidation(self):
        s1 = MOD.llvm_cache_stamp('26.5')
        s2 = MOD.llvm_cache_stamp('26.5')
        s3 = MOD.llvm_cache_stamp('26.6')
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 64)
        self.assertNotEqual(s1, s3)

    def test_stage_and_cache_hit_fast_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tblgen, src_inc, build_inc, libs = _make_fake_llvm_outputs(root)
            cache_dir = root / 'llvm21-prebuilt'
            stamp = MOD.llvm_cache_stamp('26.5')

            # Miss when cache dir does not exist yet.
            self.assertIsNone(MOD.try_load_llvm_cache(cache_dir, stamp))

            MOD.stage_llvm_cache(cache_dir, stamp, tblgen, src_inc, build_inc, libs)
            loaded = MOD.try_load_llvm_cache(cache_dir, stamp)
            self.assertIsNotNone(loaded)
            c_tblgen, c_src_inc, c_build_inc, c_libs = loaded
            self.assertTrue(c_tblgen.is_file())
            self.assertTrue((c_src_inc / 'llvm/IR/Module.h').is_file())
            self.assertTrue((c_build_inc / 'llvm/Config/llvm-config.h').is_file())
            self.assertEqual(len(c_libs), len(MOD.LLVM_LIBRARIES))

            # Cache invalidates cleanly when SDK version changes.
            self.assertIsNone(MOD.try_load_llvm_cache(cache_dir, MOD.llvm_cache_stamp('26.6')))

            # build_llvm_libs must skip download/cmake/ninja entirely on a cache hit.
            with mock.patch.object(MOD, 'download', side_effect=AssertionError('download called on cache hit')), \
                 mock.patch.object(MOD, 'run', side_effect=AssertionError('run called on cache hit')):
                got_src, got_build, got_libs = MOD.build_llvm_libs(
                    root / 'work', root / 'dl', '/sdk', '26.5',
                    'clang', 'clang++', 'ar', 'ranlib', None, None, '4',
                    llvm_cache=cache_dir,
                )
            self.assertEqual(got_src, c_src_inc)
            self.assertEqual(got_build, c_build_inc)
            self.assertEqual(got_libs, c_libs)

    def test_missing_library_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tblgen, src_inc, build_inc, libs = _make_fake_llvm_outputs(root)
            cache_dir = root / 'llvm21-prebuilt'
            stamp = MOD.llvm_cache_stamp('26.5')
            MOD.stage_llvm_cache(cache_dir, stamp, tblgen, src_inc, build_inc, libs)
            (cache_dir / f'lib/libLLVM{MOD.LLVM_LIBRARIES[0]}.a').unlink()
            self.assertIsNone(MOD.try_load_llvm_cache(cache_dir, stamp))


if __name__ == '__main__':
    unittest.main()
