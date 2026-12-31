#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build TurnipMetal v1.1.0 + 0001-wuji.patch for OnePlus Pad 3 Pro (OPD2513 / iceland, Adreno 840 0x44050a31)
natively on Apple Silicon macOS 26 (arm64 host -> arm64e-apple-macos26.0 target).

Produces under --out:
  GPUBundles/TurnipMetal.bundle          (principal class TurnipMetalDevice + libAdrenoCompiler.dylib + compiler.identity)
  GPUBundles/NativeAdrenoMetal.bundle    (principal class NativeAdrenoMetalDevice, resolves sibling TurnipMetal.bundle)
  GPUBundles/libvulkan_freedreno.dylib   (placeholder stub overriding stale legacy Vulkan dylib)
  turnipmetal-a840.json                  (build metadata, Mach-O/symbol checks, hardware_tested=false)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent
LOCK = json.loads((HERE / 'sources.lock.json').read_text())

IOGPU_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64e-macos ]
install-name:    '/System/Library/PrivateFrameworks/IOGPU.framework/Versions/A/IOGPU'
exports:
  - targets:         [ arm64e-macos ]
    objc-classes:    [ IOGPUMetalDevice ]
...
"""

TABLES = ('tu_entrypoints.cc', 'vk_common_entrypoints.c', 'vk_cmd_enqueue_entrypoints.c', 'wsi_common_entrypoints.c')
MESA_OPTIONS = (
    'gallium-drivers= vulkan-drivers=freedreno platforms= glx=disabled egl=disabled gbm=disabled '
    'opengl=false gles1=disabled gles2=disabled llvm=disabled shared-glapi=disabled xmlconfig=disabled '
    'shader-cache=disabled tools= build-tests=false video-codecs= vulkan-layers= libunwind=disabled '
    'lmsensors=disabled valgrind=disabled expat=disabled zstd=disabled display-info=disabled '
    'xlib-lease=disabled default_library=static'
).split()
MESA_LIBRARY = 'src/freedreno/vulkan/libvulkan_freedreno.a'
GENERATION = '<A8XX>'
LLVM_LIBRARIES = (
    'BitReader', 'ScalarOpts', 'TransformUtils', 'Analysis', 'ProfileData',
    'Core', 'Remarks', 'BitstreamReader', 'BinaryFormat', 'TargetParser',
    'Support', 'Demangle'
)


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def output_of(*args, **kwargs) -> str:
    return run(*args, stdout=subprocess.PIPE, text=True, **kwargs).stdout.strip()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, expected_sha: str, dest: Path) -> Path:
    if dest.is_file() and sha256_file(dest) == expected_sha:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + '.partial')
    print(f'[fetch] {url}', flush=True)
    with urllib.request.urlopen(url, timeout=120) as resp, partial.open('wb') as out:
        shutil.copyfileobj(resp, out)
    got = sha256_file(partial)
    if got != expected_sha:
        partial.unlink(missing_ok=True)
        raise SystemExit(f'SHA-256 mismatch for {dest.name}: got {got}, want {expected_sha}')
    partial.rename(dest)
    return dest


def detect_llvm21_bin() -> Path | None:
    candidates = []
    if env := os.environ.get('LLVM21_BIN'):
        candidates.append(Path(env))
    candidates += [Path('/opt/homebrew/opt/llvm@21/bin'), Path('/usr/local/opt/llvm@21/bin')]
    try:
        prefix = output_of('brew', '--prefix', 'llvm@21')
        candidates.insert(0, Path(prefix) / 'bin')
    except Exception:
        pass
    for c in candidates:
        if (c / 'llvm-tblgen').is_file():
            return c
    return None


def fetch_turnipmetal(work: Path, cache: Path) -> Path:
    tm = LOCK['turnipmetal']
    wp = LOCK['wuji_patch']
    repo = work / 'TurnipMetal'
    patch_file = download(wp['raw_url'], wp['sha256'], cache / '0001-wuji.patch')
    stamp = work / '.turnipmetal.stamp'
    wanted = f"{tm['commit']}:{wp['sha256']}"
    if repo.is_dir() and stamp.is_file() and stamp.read_text() == wanted:
        return repo
    shutil.rmtree(repo, ignore_errors=True)
    repo.mkdir(parents=True)
    run('git', 'init', '-q', repo)
    run('git', '-C', repo, 'remote', 'add', 'origin', tm['repository'])
    run('git', '-C', repo, 'fetch', '-q', '--depth=1', 'origin', tm['commit'])
    run('git', '-C', repo, 'checkout', '-q', 'FETCH_HEAD')
    run('git', '-C', repo, 'apply', '--whitespace=nowarn', patch_file)
    # Verify exact Adreno 840 chipID from 0001-wuji.patch
    abi_text = (repo / 'shader_abi.h').read_text()
    if LOCK['target']['chip_id'] not in abi_text:
        raise SystemExit(f"shader_abi.h does not contain expected chip_id {LOCK['target']['chip_id']}")
    stamp.write_text(wanted)
    print(f"[turnipmetal] checked out {tm['commit'][:12]} + applied 0001-wuji.patch", flush=True)
    return repo


def fetch_mesa(repo: Path, store: Path, tree: Path):
    commit = LOCK['mesa']['commit']
    url = LOCK['mesa']['url']
    if not store.is_dir():
        run('git', 'init', '-q', store)
    if subprocess.run(['git', '-C', store, 'cat-file', '-e', f'{commit}^{{commit}}'],
                      stderr=subprocess.DEVNULL).returncode != 0:
        print(f'[mesa] fetching {commit[:12]} from {url}', flush=True)
        run('git', '-C', store, 'fetch', '-q', '--depth=1', url, commit)

    series = repo / 'mesa/series'
    patches = [series.parent / line.strip() for line in series.read_text().splitlines()
               if line.strip() and not line.strip().startswith('#')]
    stamp = tree.with_name(tree.name + '.series')
    wanted = commit + ''.join(p.read_text() for p in patches)
    if not stamp.is_file() or stamp.read_text() != wanted:
        shutil.rmtree(tree, ignore_errors=True)
        tree.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=tree.parent) as tmp:
            fresh = Path(tmp)
            p1 = subprocess.Popen(['git', '-C', store, 'archive', commit], stdout=subprocess.PIPE)
            run('tar', '-x', '-C', fresh, stdin=p1.stdout)
            p1.stdout.close()
            if p1.wait() != 0:
                raise SystemExit(f'git archive failed for Mesa {commit}')
            for patch in patches:
                run('patch', '--batch', '--forward', '--fuzz=0', '-s', '-p1', '-d', fresh, '-i', patch)
            for item in fresh.iterdir():
                shutil.move(str(item), str(tree / item.name))
        stamp.write_text(wanted)
    darwin_dir = tree / 'src/freedreno/vulkan/darwin'
    shutil.rmtree(darwin_dir, ignore_errors=True)
    (darwin_dir / 'backend').mkdir(parents=True)
    shutil.copy2(repo / 'shader_abi.h', darwin_dir / 'shader_abi.h')
    shutil.copy2(repo / 'nir_commands.h', darwin_dir / 'nir_commands.h')
    if (repo / 'gpu_abi.h').is_file():
        shutil.copy2(repo / 'gpu_abi.h', darwin_dir / 'backend/gpu_abi.h')
    for f in (repo / 'backend').iterdir():
        if f.is_file():
            shutil.copy2(f, darwin_dir / 'backend' / f.name)
    print(f'[mesa] prepared {commit[:12]} with {len(patches)} TurnipMetal/wuji patches', flush=True)


class Symbols:
    def __init__(self, names: set[str]):
        self.by_function: dict[str, set[str]] = {}
        for name in names:
            mangled = re.match(r'_Z(\d+)(.*)', name)
            fn = mangled[2][:int(mangled[1])] if mangled else name
            self.by_function.setdefault(fn, set()).add(name)

    def has(self, function: str, variant: str | None) -> bool:
        start = f'_Z{len(function)}{function}'
        instance = f'{start}IL4chip{variant[2]}E' if variant else None
        return any(
            name.startswith(instance) if instance else (name == function or not name.startswith(start + 'I'))
            for name in self.by_function.get(function, ())
        )


class MesonBuild:
    def __init__(self, tree: Path, directory: Path, options: list[str], nm: str, ar: str,
                 cross: Path | None = None, jobs: str = '4'):
        self.tree = tree
        self.directory = directory
        self.nm = nm
        self.ar = ar
        stamp = directory / '.options'
        wanted = '\n'.join([*MESA_OPTIONS, *options, cross.read_text() if cross else ''])
        if not stamp.is_file() or stamp.read_text() != wanted:
            shutil.rmtree(directory, ignore_errors=True)
            cmd = ['meson', 'setup', '--wrap-mode=nodownload', str(directory), str(tree)]
            if cross:
                cmd += ['--cross-file', str(cross)]
            cmd += ['-D' + o for o in [*MESA_OPTIONS, *options]]
            run(*cmd)
            stamp.write_text(wanted)
        run('ninja', '-C', directory, f'-j{jobs}', MESA_LIBRARY)
        self.commands: dict[str, dict] = {}
        for entry in json.loads((directory / 'compile_commands.json').read_text()):
            self.commands.setdefault(Path(entry['file']).name, entry)

    def symbols(self, *files: Path) -> set[str]:
        out: set[str] = set()
        # Batch to stay well under ARG_MAX
        chunk = 100
        for i in range(0, len(files), chunk):
            text = output_of(self.nm, '--defined-only', '--format=posix', *files[i:i + chunk],
                             cwd=self.directory, stderr=subprocess.DEVNULL)
            for line in text.splitlines():
                if line and not line.endswith(':'):
                    out.add(line.split()[0].removeprefix('_'))
        return out

    def compile_like(self, source: Path, like: str, output: Path, *extra: str) -> Path:
        cmd = shlex.split(self.commands[like]['command'])
        for opt, val in (('-o', str(output)), ('-MF', str(output.with_suffix('.d'))),
                         ('-MQ', str(output)), ('-c', str(source))):
            cmd[cmd.index(opt) + 1] = val
        run(*cmd, *extra, cwd=self.directory)
        return output

    def flags(self) -> list[str]:
        cmd = shlex.split(self.commands['tu_shader.cc']['command'])
        res = []
        for a in cmd:
            if a.startswith('-I'):
                res.append(f'-isystem{(self.directory / a[2:]).resolve()}')
            elif a.startswith('-D'):
                res.append(a)
        return res

    def archive(self, target: Path, vulkan: bool) -> Path:
        shutil.rmtree(target.parent, ignore_errors=True)
        generated = target.parent / 'generated'
        generated.mkdir(parents=True)
        query = output_of('ninja', '-C', self.directory, '-t', 'query', MESA_LIBRARY)
        objects = [Path(line.strip()) for line in query.splitlines() if line.strip().endswith('.o')]
        tables = [o for o in objects if o.name.removesuffix('.o').endswith(TABLES)]
        rest = [self.directory / o for o in objects if o not in tables]
        defined = Symbols(self.symbols(*rest))
        made = []
        for table in TABLES:
            text = (self.directory / self.commands[table]['file']).read_text()
            text = re.sub(
                r'\.(\w+) = (\w+)(<A\dXX>)?,',
                lambda m: m[0] if defined.has(m[2], m[3]) else f'.{m[1]} = NULL,',
                text,
            )
            (generated / table).write_text(text)
            made.append(self.compile_like(generated / table, table, generated / (table + '.o')))
        if vulkan:
            made.append(self.gen_vulkan(defined, generated / 'vulkan.cc'))
        run(self.ar, 'rcs', target, *rest, *made)
        return target

    def gen_vulkan(self, defined: Symbols, source: Path) -> Path:
        sys.path.insert(0, str(self.tree / 'src/vulkan/util'))
        from vk_entrypoints import get_entrypoints_from_xml
        lines = ['#include "tu_common.h"', '#include "vk_common_entrypoints.h"', 'extern "C" {']
        for entry in get_entrypoints_from_xml([str(self.tree / 'src/vulkan/registry/vk.xml')], False):
            if entry.alias or entry.guard or not (entry.is_device_entrypoint() or entry.is_physical_device_entrypoint()):
                continue
            names = [entry.name, *(alias.name for alias in entry.aliases)]
            for fn, variant in [(f'{prefix}_{name}', var) for prefix, var in (('tu', GENERATION), ('tu', ''), ('vk_common', ''))
                                for name in names]:
                if defined.has(fn, variant):
                    lines.append(
                        f'VKAPI_ATTR {entry.return_type} VKAPI_CALL vk{entry.name}({entry.decl_params()}) '
                        f'{{ return {fn}{variant}({entry.call_params()}); }}'
                    )
                    break
        source.write_text('\n'.join([*lines, '}', '']))
        return self.compile_like(source, 'tu_entrypoints.cc', source.with_suffix('.o'))


def write_darwin_cross(output: Path, sdk: str, clang: str, clangxx: str, ar: str, ccache: str | None) -> Path:
    cc_arr = [ccache, clang] if ccache else [clang]
    cxx_arr = [ccache, clangxx] if ccache else [clangxx]
    flags = ['-target', 'arm64e-apple-macos14.0', '-isysroot', sdk, '-fstack-protector-strong', '-DWUJI_4147=1']
    cross = output / 'darwin-arm64e.cross'
    cross.write_text(
        '[binaries]\n'
        f'c = {cc_arr!r}\n'
        f'cpp = {cxx_arr!r}\n'
        f'objc = {cc_arr!r}\n'
        f'ar = {ar!r}\n'
        "pkg-config = '/usr/bin/false'\n"
        "[host_machine]\nsystem = 'darwin'\ncpu_family = 'aarch64'\ncpu = 'arm64'\nendian = 'little'\n"
        '[properties]\nneeds_exe_wrapper = true\n'
        '[built-in options]\n'
        f'c_args = {flags!r}\n'
        f'cpp_args = {flags!r}\n'
        f'objc_args = {flags!r}\n'
        f'c_link_args = {flags!r}\n'
        f'cpp_link_args = {flags!r}\n'
        f'objc_link_args = {flags!r}\n'
    )
    return cross


def build_builtin_shaders(host: MesonBuild, host_lib: Path, output: Path) -> Path:
    src = host.tree / 'src/freedreno/vulkan/darwin/backend/builtin_shaders.cc'
    obj = output / 'builtin-shaders.o'
    exe = output / 'builtin-shaders'
    hdr = output / 'builtin_shaders.h'
    host.compile_like(src, 'tu_shader.cc', obj, '-std=c++20', '-DWUJI_4147=1')
    run('xcrun', 'clang++', obj, host_lib, '-lz', '-lm', '-lpthread', '-o', exe)
    text = output_of(exe)
    hdr.write_text(text)
    print(f'[mesa] generated {hdr} ({len(text)} B)', flush=True)
    return hdr


def llvm_cache_stamp(sdk_ver: str) -> str:
    """Compute a deterministic cache stamp for prebuilt arm64e LLVM static libraries + host tblgen."""
    llvm_info = LOCK['llvm']
    payload = {
        'version': llvm_info['version'],
        'sha256': sorted(llvm_info['sha256'].items()),
        'sdk_version': sdk_ver,
        'target': 'arm64e-apple-macos26.0',
        'libraries': list(LLVM_LIBRARIES),
        'schema': 1,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def try_load_llvm_cache(llvm_cache: Path | None, stamp: str) -> tuple[Path, Path, Path, list[Path]] | None:
    """Return (tblgen, src_inc, build_inc, libs) if llvm_cache matches stamp and is complete."""
    if not llvm_cache:
        return None
    ready = llvm_cache / '.ready'
    if not ready.is_file() or ready.read_text().strip() != stamp:
        return None
    tblgen = llvm_cache / 'bin/llvm-tblgen'
    src_inc = llvm_cache / 'src-include'
    build_inc = llvm_cache / 'build-include'
    libs = [llvm_cache / f'lib/libLLVM{n}.a' for n in LLVM_LIBRARIES]
    if not tblgen.is_file():
        return None
    if not (src_inc / 'llvm/IR/Module.h').is_file():
        return None
    if not (build_inc / 'llvm/Config/llvm-config.h').is_file():
        return None
    if not all(p.is_file() and p.stat().st_size > 0 for p in libs):
        return None
    return tblgen, src_inc, build_inc, libs


def stage_llvm_cache(llvm_cache: Path, stamp: str, tblgen: Path, src_inc: Path, build_inc: Path,
                     libs: list[Path]) -> None:
    """Populate a compact cache directory with only the headers, host tblgen, and 12 static libs."""
    staging = llvm_cache.with_name(llvm_cache.name + '.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    (staging / 'bin').mkdir(parents=True)
    (staging / 'lib').mkdir(parents=True)
    dst_tblgen = staging / 'bin/llvm-tblgen'
    shutil.copy2(tblgen, dst_tblgen)
    dst_tblgen.chmod(0o755)
    for lib in libs:
        shutil.copy2(lib, staging / 'lib' / lib.name)
    shutil.copytree(src_inc / 'llvm', staging / 'src-include/llvm')
    shutil.copytree(build_inc / 'llvm', staging / 'build-include/llvm')
    (staging / '.ready').write_text(stamp + '\n')
    shutil.rmtree(llvm_cache, ignore_errors=True)
    staging.rename(llvm_cache)
    total_mib = sum(p.stat().st_size for p in llvm_cache.rglob('*') if p.is_file()) / (1024 * 1024)
    print(f'[llvm-cache] staged {llvm_cache} ({total_mib:.1f} MiB, stamp={stamp[:12]})', flush=True)


def build_llvm_libs(work: Path, cache: Path, sdk: str, sdk_ver: str, clang: str, clangxx: str, ar: str, ranlib: str,
                    tblgen: Path | None, ccache: str | None, jobs: str,
                    llvm_cache: Path | None = None) -> tuple[Path, Path, list[Path]]:
    stamp_key = llvm_cache_stamp(sdk_ver)
    cached = try_load_llvm_cache(llvm_cache, stamp_key)
    if cached is not None:
        _, src_inc, build_inc, libs = cached
        print(f'[llvm-cache] HIT ({stamp_key[:12]}) -> skipping LLVM 21 source build', flush=True)
        return src_inc, build_inc, libs

    llvm_info = LOCK['llvm']
    src_root = work / 'llvm-src'
    for name, sha in llvm_info['sha256'].items():
        arc = download(llvm_info['url_template'].format(name=name), sha, cache / f'{name}-{llvm_info["version"]}.src.tar.xz')
        tree = src_root / name
        stamp = src_root / f'{name}.sha256'
        if not stamp.is_file() or stamp.read_text() != sha:
            shutil.rmtree(tree, ignore_errors=True)
            tree.mkdir(parents=True)
            run('tar', '-xJf', arc, '-C', tree, '--strip-components=1')
            stamp.write_text(sha)

    if not tblgen:
        native_build = work / 'llvm-native-build'
        native_opts = dict(
            CMAKE_BUILD_TYPE='Release',
            CMAKE_C_COMPILER=clang,
            CMAKE_CXX_COMPILER=clangxx,
            CMAKE_ASM_COMPILER=clang,
            LLVM_TARGETS_TO_BUILD='',
            LLVM_BUILD_TOOLS='OFF',
            LLVM_INCLUDE_TESTS='OFF',
            LLVM_INCLUDE_UTILS='OFF',
            LLVM_INCLUDE_EXAMPLES='OFF',
            LLVM_INCLUDE_BENCHMARKS='OFF',
            LLVM_INCLUDE_DOCS='OFF',
            LLVM_ENABLE_ZLIB='OFF',
            LLVM_ENABLE_ZSTD='OFF',
            LLVM_ENABLE_LIBXML2='OFF',
            LLVM_ENABLE_LIBEDIT='OFF',
            LLVM_ENABLE_LIBPFM='OFF',
            LLVM_ENABLE_ASSERTIONS='OFF',
            LLVM_ENABLE_CRASH_OVERRIDES='OFF',
            LLVM_ENABLE_BACKTRACES='OFF',
        )
        native_stamp = native_build / '.options'
        native_wanted = '\n'.join(f'{k}={v}' for k, v in sorted(native_opts.items()))
        if not native_stamp.is_file() or native_stamp.read_text() != native_wanted:
            shutil.rmtree(native_build, ignore_errors=True)
            native_build.mkdir(parents=True)
            run('cmake', '-G', 'Ninja', '-S', src_root / 'llvm', '-B', native_build,
                *(f'-D{k}={v}' for k, v in native_opts.items()))
            native_stamp.write_text(native_wanted)
        run('ninja', '-C', native_build, f'-j{jobs}', 'llvm-tblgen', 'llvm-min-tblgen')
        tblgen = native_build / 'bin/llvm-tblgen'
        print(f'[llvm] built host TableGen: {tblgen}', flush=True)

    target_flags = ['-target', 'arm64e-apple-macos26.0', '-isysroot', sdk, '-fstack-protector-strong']
    build = work / 'llvm-build'
    opts = dict(
        CMAKE_SYSTEM_NAME='Darwin',
        CMAKE_SYSTEM_PROCESSOR='arm64',
        CMAKE_OSX_SYSROOT=sdk,
        CMAKE_OSX_ARCHITECTURES='arm64e',
        CMAKE_BUILD_TYPE='MinSizeRel',
        CMAKE_C_COMPILER=clang,
        CMAKE_CXX_COMPILER=clangxx,
        CMAKE_ASM_COMPILER=clang,
        CMAKE_AR=ar,
        CMAKE_RANLIB=ranlib,
        CMAKE_C_FLAGS=shlex.join(target_flags),
        CMAKE_CXX_FLAGS=shlex.join(target_flags),
        HAVE_LIBRT='OFF',
        LLVM_HOST_TRIPLE='arm64e-apple-darwin25',
        LLVM_TARGETS_TO_BUILD='',
        LLVM_BUILD_TOOLS='OFF',
        LLVM_INCLUDE_TESTS='OFF',
        LLVM_INCLUDE_UTILS='OFF',
        LLVM_INCLUDE_EXAMPLES='OFF',
        LLVM_INCLUDE_BENCHMARKS='OFF',
        LLVM_INCLUDE_DOCS='OFF',
        LLVM_ENABLE_ZLIB='OFF',
        LLVM_ENABLE_ZSTD='OFF',
        LLVM_ENABLE_LIBXML2='OFF',
        LLVM_ENABLE_LIBEDIT='OFF',
        LLVM_ENABLE_LIBPFM='OFF',
        LLVM_ENABLE_ASSERTIONS='OFF',
        LLVM_ENABLE_CRASH_OVERRIDES='OFF',
        LLVM_ENABLE_BACKTRACES='OFF',
        LLVM_TABLEGEN=str(tblgen),
        LLVM_NATIVE_TOOL_DIR=str(tblgen.parent),
    )
    if ccache:
        opts['CMAKE_C_COMPILER_LAUNCHER'] = ccache
        opts['CMAKE_CXX_COMPILER_LAUNCHER'] = ccache

    stamp = build / '.options'
    wanted = '\n'.join(f'{k}={v}' for k, v in sorted(opts.items()))
    if not stamp.is_file() or stamp.read_text() != wanted:
        shutil.rmtree(build, ignore_errors=True)
        build.mkdir(parents=True)
        run('cmake', '-G', 'Ninja', '-S', src_root / 'llvm', '-B', build, *(f'-D{k}={v}' for k, v in opts.items()))
        stamp.write_text(wanted)
    run('ninja', '-C', build, f'-j{jobs}', *('LLVM' + n for n in LLVM_LIBRARIES))
    libs = [build / f'lib/libLLVM{n}.a' for n in LLVM_LIBRARIES]
    src_inc = src_root / 'llvm/include'
    build_inc = build / 'include'
    if llvm_cache is not None:
        stage_llvm_cache(llvm_cache, stamp_key, tblgen, src_inc, build_inc, libs)
    return src_inc, build_inc, libs


def build_compiler_dylib(repo: Path, work: Path, llvm_src_inc: Path, llvm_build_inc: Path, llvm_libs: list[Path],
                         turnip_lib: Path, turnip_flags: list[str], sdk: str, sdk_ver: str,
                         clangxx: str, ld: str, ccache: str | None, jobs: int) -> Path:
    objs_dir = work / 'compiler-objs'
    objs_dir.mkdir(parents=True, exist_ok=True)
    base_flags = [
        '-target', 'arm64e-apple-macos26.0', '-isysroot', sdk, '-fstack-protector-strong',
        '-std=c++20', '-O2', '-fno-rtti', '-fvisibility=hidden', '-Wall', '-Werror',
        *turnip_flags,
        f'-isystem{llvm_src_inc}',
        f'-isystem{llvm_build_inc}',
    ]
    sources = sorted((repo / 'compiler').glob('*.cpp'))
    cc = [ccache, clangxx] if ccache else [clangxx]

    def one(src: Path) -> Path:
        dst = objs_dir / (src.stem + '.o')
        run(*cc, *base_flags, '-c', src, '-o', dst)
        return dst

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        objs = list(pool.map(one, sources))

    product = work / 'libAdrenoCompiler.dylib'
    run(ld, '-dylib', '-arch', 'arm64e', '-platform_version', 'macos', '26.0', sdk_ver,
        '-syslibroot', sdk, '-dead_strip', '-S', '-x',
        '-install_name', '@rpath/libMetalCompiler.dylib',
        '-exported_symbol', '_MTLCompiler*',
        '-o', product, *objs, turnip_lib, *llvm_libs, '-lc++', '-lz', '-lSystem')
    print(f'[compiler] built {product} ({product.stat().st_size} B)', flush=True)
    return product


def build_metal_bundle(repo: Path, work: Path, vulkan_inc: Path, backend_lib: Path,
                       compiler_dylib: Path, sdk: str, sdk_ver: str, clangxx: str, ld: str,
                       ccache: str | None, jobs: int, bundle_name: str, exec_name: str,
                       bundle_id: str, principal_cls: str, extra_unit_defines: dict[str, list[str]],
                       embed_compiler: bool, out_bundles: Path) -> Path:
    objs_dir = work / f'objs-{exec_name}'
    objs_dir.mkdir(parents=True, exist_ok=True)
    units = sorted((repo / 'driver').rglob('*.mm'))
    cc = [ccache, clangxx] if ccache else [clangxx]
    base_flags = [
        '-target', 'arm64e-apple-macos26.0', '-isysroot', sdk, '-std=c++20', '-O2',
        '-fobjc-arc', '-fno-exceptions', '-fvisibility=hidden', '-fstack-protector-strong',
        '-Wall', '-Werror', '-DWUJI_4147=1', '-I', str(vulkan_inc),
    ]

    def one(unit: Path) -> Path:
        dst = objs_dir / (unit.stem + '.o')
        extra = [f'-D{d}' for d in extra_unit_defines.get(unit.name, ())]
        run(*cc, *base_flags, *extra, '-c', unit, '-o', dst)
        return dst

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        objs = list(pool.map(one, units))

    fw_dir = work / 'frameworks'
    iogpu = fw_dir / 'IOGPU.framework'
    iogpu.mkdir(parents=True, exist_ok=True)
    (iogpu / 'IOGPU.tbd').write_text(IOGPU_TBD)

    exe = objs_dir / exec_name
    principal_sym = f'_OBJC_CLASS_$_{principal_cls}'
    names = ['Foundation', 'CoreFoundation', 'Metal', 'IOSurface', 'IOKit', 'IOGPU']
    run(ld, '-arch', 'arm64e', '-platform_version', 'macos', '26.0', sdk_ver,
        '-syslibroot', sdk, '-bundle', '-dead_strip', '-S',
        '-exported_symbol', principal_sym, '-F', fw_dir,
        '-o', exe, *objs, backend_lib,
        *(arg for n in names for arg in ('-framework', n)),
        '-lobjc', '-lc++', '-lz', '-lSystem')

    bundle = out_bundles / bundle_name
    shutil.rmtree(bundle, ignore_errors=True)
    contents = bundle / 'Contents'
    macos_dir = contents / 'MacOS'
    res_dir = contents / 'Resources'
    macos_dir.mkdir(parents=True)
    res_dir.mkdir(parents=True)

    plist = plistlib.loads((repo / 'driver/Info.plist').read_bytes())
    plist['CFBundleExecutable'] = exec_name
    plist['CFBundleIdentifier'] = bundle_id
    plist['NSPrincipalClass'] = principal_cls
    (contents / 'Info.plist').write_bytes(plistlib.dumps(plist))

    shutil.copyfile(exe, macos_dir / exec_name)
    (macos_dir / exec_name).chmod(0o755)

    if embed_compiler:
        comp_dst = res_dir / 'libAdrenoCompiler.dylib'
        shutil.copyfile(compiler_dylib, comp_dst)
        comp_dst.chmod(0o755)
        identity = hashlib.sha256(compiler_dylib.read_bytes() + (repo / 'shader_abi.h').read_bytes()).digest()
        (res_dir / 'compiler.identity').write_bytes(identity)
        run('codesign', '--force', '--sign', '-', '--timestamp=none', comp_dst)

    run('codesign', '--force', '--sign', '-', '--timestamp=none', bundle)
    print(f'[bundle] signed {bundle}', flush=True)
    return bundle


def verify_macho(path: Path, expected_symbol: str | None = None) -> dict:
    archs = output_of('lipo', '-archs', path)
    if 'arm64e' not in archs.split():
        raise SystemExit(f'{path}: expected arm64e arch, got {archs!r}')
    otool = output_of('otool', '-L', path)
    deps = '\n'.join(otool.splitlines()[1:])  # skip header line containing input binary path
    for bad in ('/opt/homebrew', '/usr/local', '/Users/'):
        if bad in deps:
            raise SystemExit(f'{path}: forbidden host path {bad!r} in otool -L:\n{otool}')
    if expected_symbol:
        nm_out = output_of('nm', '-gU', path)
        if expected_symbol not in nm_out:
            raise SystemExit(f'{path}: missing exported symbol {expected_symbol}')
    return {'path': path.name, 'size': path.stat().st_size, 'archs': archs, 'sha256': sha256_file(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True, help='scratch/cache build directory')
    parser.add_argument('--cache', type=Path, required=True, help='download cache directory')
    parser.add_argument('--out', type=Path, required=True, help='output directory for GPUBundles/ and JSON')
    parser.add_argument('--llvm-cache', type=Path, default=None, help='optional compact prebuilt LLVM 21 cache directory')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 4)
    args = parser.parse_args()

    work = args.work.resolve()
    cache = args.cache.resolve()
    out = args.out.resolve()
    llvm_cache = args.llvm_cache.resolve() if args.llvm_cache else None
    work.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)

    sdk = output_of('xcrun', '--sdk', 'macosx', '--show-sdk-path')
    sdk_ver = output_of('xcrun', '--sdk', 'macosx', '--show-sdk-version')
    clang = output_of('xcrun', '--find', 'clang')
    clangxx = output_of('xcrun', '--find', 'clang++')
    ld = output_of('xcrun', '--find', 'ld')
    ar = output_of('xcrun', '--find', 'ar')
    ranlib = output_of('xcrun', '--find', 'ranlib')
    nm = output_of('xcrun', '--find', 'nm')
    ccache = shutil.which('ccache')
    llvm21_bin = detect_llvm21_bin()
    tblgen = (llvm21_bin / 'llvm-tblgen') if llvm21_bin else None

    print(f'[env] SDK={sdk} ({sdk_ver}) jobs={args.jobs} ccache={ccache} tblgen={tblgen}', flush=True)

    repo = fetch_turnipmetal(work, cache)
    mesa_store = cache / 'mesa.git'
    mesa_tree = work / 'mesa'
    fetch_mesa(repo, mesa_store, mesa_tree)

    jobs_s = str(args.jobs)
    backend_out = work / 'backend'
    backend_out.mkdir(parents=True, exist_ok=True)

    host_build = MesonBuild(
        mesa_tree, backend_out / 'build-host-compiler',
        ['freedreno-kmds=wsl', 'buildtype=debugoptimized', 'c_args=-DWUJI_4147=1', 'cpp_args=-DWUJI_4147=1'],
        nm=nm, ar=ar, jobs=jobs_s,
    )
    host_lib = host_build.archive(backend_out / 'host-compiler/libturnip.a', vulkan=False)
    builtin_hdr = build_builtin_shaders(host_build, host_lib, backend_out)

    cross = write_darwin_cross(backend_out, sdk, clang, clangxx, ar, ccache)
    compiler_build = MesonBuild(
        mesa_tree, backend_out / 'build-compiler',
        ['freedreno-kmds=wsl', 'buildtype=release', 'b_ndebug=true'],
        nm=nm, ar=ar, cross=cross, jobs=jobs_s,
    )
    turnip_lib = compiler_build.archive(backend_out / 'compiler/libturnip.a', vulkan=False)
    turnip_flags = compiler_build.flags()

    driver_build = MesonBuild(
        mesa_tree, backend_out / 'build-driver',
        ['freedreno-kmds=darwin', f'turnip-builtin-shaders={builtin_hdr}', 'buildtype=release', 'b_ndebug=true'],
        nm=nm, ar=ar, cross=cross, jobs=jobs_s,
    )
    adreno_lib = driver_build.archive(backend_out / 'driver/libadreno.a', vulkan=True)

    llvm_src_inc, llvm_build_inc, llvm_libs = build_llvm_libs(
        work, cache, sdk, sdk_ver, clang, clangxx, ar, ranlib, tblgen, ccache, jobs_s, llvm_cache=llvm_cache,
    )
    compiler_dylib = build_compiler_dylib(
        repo, work, llvm_src_inc, llvm_build_inc, llvm_libs, turnip_lib, turnip_flags,
        sdk, sdk_ver, clangxx, ld, ccache, args.jobs,
    )

    out_bundles = out / 'GPUBundles'
    shutil.rmtree(out_bundles, ignore_errors=True)
    out_bundles.mkdir(parents=True)

    vulkan_inc = mesa_tree / 'include'
    turnip_bundle = build_metal_bundle(
        repo, work, vulkan_inc, adreno_lib, compiler_dylib, sdk, sdk_ver, clangxx, ld, ccache, args.jobs,
        bundle_name='TurnipMetal.bundle', exec_name='TurnipMetal',
        bundle_id='org.iceland.TurnipMetal', principal_cls='TurnipMetalDevice',
        extra_unit_defines={}, embed_compiler=True, out_bundles=out_bundles,
    )
    native_bundle = build_metal_bundle(
        repo, work, vulkan_inc, adreno_lib, compiler_dylib, sdk, sdk_ver, clangxx, ld, ccache, args.jobs,
        bundle_name='NativeAdrenoMetal.bundle', exec_name='NativeAdrenoMetal',
        bundle_id='org.iceland.NativeAdrenoMetal', principal_cls='NativeAdrenoMetalDevice',
        extra_unit_defines={
            'Plugin.mm': ['WUJI_268_DEFAULT=1', 'TurnipMetalDevice=NativeAdrenoMetalDevice'],
            'Compiler.mm': ['WUJI_268_DEFAULT=1'],
        },
        embed_compiler=False, out_bundles=out_bundles,
    )

    stub_dylib = out_bundles / 'libvulkan_freedreno.dylib'
    run(clang, '-target', 'arm64e-apple-macos26.0', '-isysroot', sdk, '-dynamiclib',
        '-install_name', '@rpath/libvulkan_freedreno.dylib',
        '-o', stub_dylib, HERE / 'libvulkan_freedreno_stub.c')
    run('codesign', '--force', '--sign', '-', '--timestamp=none', stub_dylib)

    checks = [
        verify_macho(turnip_bundle / 'Contents/MacOS/TurnipMetal', '_OBJC_CLASS_$_TurnipMetalDevice'),
        verify_macho(turnip_bundle / 'Contents/Resources/libAdrenoCompiler.dylib', '_MTLCompiler'),
        verify_macho(native_bundle / 'Contents/MacOS/NativeAdrenoMetal', '_OBJC_CLASS_$_NativeAdrenoMetalDevice'),
        verify_macho(stub_dylib, '_iceland_legacy_vulkan_placeholder'),
    ]

    meta = {
        'target': LOCK['target'],
        'turnipmetal': LOCK['turnipmetal'],
        'wuji_patch': {k: LOCK['wuji_patch'][k] for k in ('repository', 'commit', 'path', 'sha256')},
        'mesa_commit': LOCK['mesa']['commit'],
        'llvm_version': LOCK['llvm']['version'],
        'sdk_version': sdk_ver,
        'compiler_identity_sha256': (turnip_bundle / 'Contents/Resources/compiler.identity').read_bytes().hex(),
        'binaries': checks,
        'hardware_tested': False,
    }
    meta_path = out / 'turnipmetal-a840.json'
    meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    print(json.dumps(meta, indent=2), flush=True)


if __name__ == '__main__':
    main()
