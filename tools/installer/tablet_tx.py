# SPDX-License-Identifier: BSD-2-Clause-Patent
"""End-to-end on-tablet transaction engine for OnePlus Pad 3 Pro (OPD2513 / iceland).

Implements the 5-step install (`check -> partition -> download -> assemble -> boot`),
`restore_android`, and `set_default_system` over injectable IO hooks so the entire
lifecycle is unit-testable offline with zero device IO.

Fail-closed rule:
  Unless `protected_prefix_verified = true` in `boards/iceland/board.toml` (or an
  explicit test override is passed), `check()` and `partition()` refuse any
  destructive disk mutation.
"""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Callable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / 'boot/menu'))
import config as menu_config  # noqa: E402
import esp_bundle  # noqa: E402
import layout as iceland_layout  # noqa: E402
import shngroot_assemble  # noqa: E402

STATE_REL = 'EFI/iceland-installer/state.json'
BACKUP_REL = 'EFI/iceland-installer/backup'
CURRENT_REL = 'EFI/iceland-installer/current'
LOG_REL = 'EFI/iceland-installer/install.log'
UNIXNU_TOML_REL = 'EFI/UniXNU/unixnu.toml'


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _default_run(cmd: list[str]) -> tuple[int, str]:
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode, res.stdout + res.stderr


def set_default_system(esp_mount: Path, system_id: str) -> str:
    """Update `[boot].default` atomically inside `EFI/UniXNU/unixnu.toml`."""
    toml_path = Path(esp_mount) / UNIXNU_TOML_REL
    updated = menu_config.set_default_system(toml_path.read_text(encoding='utf-8'), system_id)
    tmp = toml_path.with_suffix('.toml.tmp')
    tmp.write_text(updated, encoding='utf-8')
    tmp.replace(toml_path)
    return updated


class TabletTransaction:
    """Coordinates check, backup+partition, SHNGROOT download+assembly, and ESP boot staging."""

    def __init__(
        self,
        selected_layout: str,
        *,
        esp_mount: Path,
        work_dir: Path,
        device: str = iceland_layout.CFG['disk'],
        android_gib: int | None = None,
        linux_gib: int | None = None,
        run_cmd: Callable[[list[str]], tuple[int, str]] = _default_run,
        assembler: Callable[..., dict] = shngroot_assemble.assemble_from_ipsw,
        progress_cb: Callable[[str, int, int], None] | None = None,
        step_cb: Callable[[str, str], None] | None = None,
        allow_unverified_prefix: bool = False,
        env_source_dir: Path | None = None,
        esp_bundle_dir: Path | None = None,
        log_lines: list[str] | None = None,
    ):
        self.selected_layout = selected_layout
        self.esp_mount = Path(esp_mount)
        self.work_dir = Path(work_dir)
        self.device = device
        self.android_gib = android_gib
        self.linux_gib = linux_gib
        self.run_cmd = run_cmd
        self.assembler = assembler
        self.progress_cb = progress_cb or (lambda *_: None)
        self.step_cb = step_cb or (lambda *_: None)
        self.allow_unverified_prefix = allow_unverified_prefix
        self.env_source_dir = Path(env_source_dir) if env_source_dir else None
        self.esp_bundle_dir = Path(esp_bundle_dir) if esp_bundle_dir else None
        self.logs = log_lines if log_lines is not None else []
        self.table = None
        self.planned = None

    def _log(self, msg: str) -> None:
        self.logs.append(msg)

    def _require_verified(self) -> None:
        if not bool(iceland_layout.CFG.get('protected_prefix_verified', False)) and not self.allow_unverified_prefix:
            raise ValueError(
                'OPD2513 protected GPT prefix is not yet hardware-verified '
                '(boards/iceland/board.toml protected_prefix_verified=false). '
                'No disk bytes were written. Capture read-only sgdisk --print/--info first.'
            )

    def check(self, sgdisk_text: str | None = None) -> dict:
        self.step_cb('check', 'active')
        self._require_verified()
        if sgdisk_text is None:
            rc, out = self.run_cmd(['sgdisk', '--print', self.device])
            if rc != 0:
                raise RuntimeError(f'sgdisk --print {self.device} failed: {out}')
            sgdisk_text = out
        self.table = iceland_layout.parse(sgdisk_text)
        self.planned = iceland_layout.plan(
            self.table,
            self.selected_layout,
            android_gib=self.android_gib,
            linux_gib=self.linux_gib,
        )
        self._log(f'check ok: layout={self.selected_layout}, parts={[p.name for p in self.planned]}')
        self.step_cb('check', 'done')
        return {'layout': self.selected_layout, 'partitions': [p.name for p in self.planned]}

    def partition(self, *, backup_dir: Path | None = None) -> dict:
        self.step_cb('partition', 'active')
        self._require_verified()
        assert self.table is not None and self.planned is not None, 'call check() before partition()'
        bdir = Path(backup_dir) if backup_dir else (self.work_dir / 'backup')
        bdir.mkdir(parents=True, exist_ok=True)
        gpt_bak = bdir / 'gpt.bak'
        rc, out = self.run_cmd(['sgdisk', f'--backup={gpt_bak}', self.device])
        if rc != 0:
            raise RuntimeError(f'GPT backup failed before partitioning: {out}')

        cmds = iceland_layout.commands(
            self.table,
            self.planned,
            device=self.device,
            allow_unverified_prefix=self.allow_unverified_prefix,
        )
        for cmd in cmds:
            rc, out = self.run_cmd(cmd)
            if rc != 0:
                raise RuntimeError(f'partition command failed {cmd}: {out}')
            self._log(f'ran: {" ".join(cmd)}')

        esp_part = next(p for p in self.planned if p.name == iceland_layout.ESP_NAME)
        nvram_part = next(p for p in self.planned if p.name == iceland_layout.NVRAM_NAME)
        esp_dev = f'{self.device}{esp_part.number}'
        nvram_dev = f'{self.device}{nvram_part.number}'

        mkfs_cmd = iceland_layout.mkfs_esp(esp_dev)
        rc, out = self.run_cmd(mkfs_cmd)
        if rc != 0:
            raise RuntimeError(f'mkfs_esp failed: {out}')
        self._log(f'formatted ESP: {esp_dev}')

        rc, out = self.run_cmd(['dd', 'if=/dev/zero', f'of={nvram_dev}', 'bs=4096', 'count=2', 'conv=notrunc,fsync'])
        if rc != 0:
            raise RuntimeError(f'nvram guard init failed: {out}')
        self._log(f'initialized NVRAM guard: {nvram_dev}')

        self.step_cb('partition', 'done')
        return {'esp_dev': esp_dev, 'nvram_dev': nvram_dev, 'commands_run': len(cmds), 'backup_dir': str(bdir)}

    def download_and_assemble(self, unixnu_target: Path, scratch_dir: Path, **kwargs) -> dict:
        self.step_cb('download', 'active')
        info = self.assembler(
            Path(unixnu_target),
            Path(scratch_dir),
            progress_cb=self.progress_cb,
            **kwargs,
        )
        self.step_cb('download', 'done')
        self.step_cb('assemble', 'done')
        self._log(f'assembled SHNGROOT: count={info.get("count")}, image_bytes={info.get("image_bytes")}')
        return info

    def stage_boot(self, *, backup_dir: Path | None = None) -> dict:
        self.step_cb('boot', 'active')
        esp_deployed = None
        if self.esp_bundle_dir:
            esp_deployed = esp_bundle.deploy_esp_bundle(self.esp_bundle_dir, self.esp_mount)
            self._log(
                f'deployed ESP bundle: count={esp_deployed["deployed_count"]}, '
                f'rotated_prev={esp_deployed["rotated_prev"]}'
            )

        systems = iceland_layout.LAYOUT_SYSTEMS[self.selected_layout]
        toml_text = menu_config.generate_unixnu_toml(systems)
        toml_text = menu_config.set_installer(toml_text, CURRENT_REL)

        toml_path = self.esp_mount / UNIXNU_TOML_REL
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text(toml_text, encoding='utf-8')

        copied_env = []
        if self.env_source_dir and self.env_source_dir.is_dir():
            dst_env = self.esp_mount / CURRENT_REL
            dst_env.mkdir(parents=True, exist_ok=True)
            for fname in ('Image', 'initramfs.img', 'iceland.dtb', 'cmdline'):
                src = self.env_source_dir / fname
                if src.is_file():
                    shutil.copy2(src, dst_env / fname)
                    copied_env.append(fname)

        if backup_dir and Path(backup_dir).is_dir():
            dst_bak = self.esp_mount / BACKUP_REL
            dst_bak.mkdir(parents=True, exist_ok=True)
            manifest = []
            for p in sorted(Path(backup_dir).iterdir()):
                if p.is_file():
                    shutil.copy2(p, dst_bak / p.name)
                    manifest.append({'name': p.name, 'bytes': p.stat().st_size, 'sha256': _sha256_file(p)})
            (dst_bak / 'backup.json').write_text(json.dumps({'files': manifest}, indent=2) + '\n', encoding='utf-8')

        state_path = self.esp_mount / STATE_REL
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            'model': 'OPD2513',
            'layout': self.selected_layout,
            'systems': list(systems),
            'finished': True,
            'env_files': copied_env,
        }
        if esp_deployed is not None:
            state['esp_deployed'] = esp_deployed
        state_path.write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')

        log_path = self.esp_mount / LOG_REL
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('\n'.join(self.logs) + '\n', encoding='utf-8')
        self.step_cb('boot', 'done')
        return {'unixnu_toml': str(toml_path), 'state': state}

    def restore_android(self) -> dict:
        """Verify backup SHA-256 digests before attempting any GPT restore."""
        self._require_verified()
        bak_dir = self.esp_mount / BACKUP_REL
        manifest_path = bak_dir / 'backup.json'
        if not manifest_path.is_file():
            raise FileNotFoundError(f'Missing backup manifest: {manifest_path}')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        for entry in manifest.get('files', []):
            fpath = bak_dir / entry['name']
            if not fpath.is_file():
                raise FileNotFoundError(f'Missing backup file: {fpath}')
            got = _sha256_file(fpath)
            if got != entry['sha256']:
                raise ValueError(f'Backup SHA-256 mismatch for {entry["name"]}: got {got}, expected {entry["sha256"]}')
        gpt_bak = bak_dir / 'gpt.bak'
        if not gpt_bak.is_file():
            raise FileNotFoundError(f'Missing GPT backup: {gpt_bak}')
        rc, out = self.run_cmd(['sgdisk', f'--load-backup={gpt_bak}', self.device])
        if rc != 0:
            raise RuntimeError(f'GPT restore failed: {out}')
        return {'restored_from': str(gpt_bak), 'verified_files': len(manifest.get('files', []))}
