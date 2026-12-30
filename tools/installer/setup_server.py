# SPDX-License-Identifier: BSD-2-Clause-Patent
"""State machine connecting iceland-installer-ui (JSON lines on stdio) with
iceland-net, layout.py (OPD2513 16GB+512GB fail-closed planner) and shngroot_assemble.py.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import tomllib

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import layout as iceland_layout  # noqa: E402
import shngroot_assemble  # noqa: E402
import tablet_tx  # noqa: E402

BOARD = tomllib.loads((REPO / 'boards/iceland/board.toml').read_text(encoding='utf-8'))
UI_BIN = '/bin/iceland-installer-ui'
NET_BIN = '/bin/iceland-net'
MARK_BIN = '/bin/installer-mark'
HOST_FLAG = Path('/run/installer-host')
PROXY_RE = re.compile(r'(?:http://)?([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):([0-9]{1,5})')
REGIONS = ('zh_CN', 'zh_TW', 'en_US', 'en_GB', 'ja_JP', 'ko_KR')
DEFAULT_DOWNLOAD_MIB = 13312


def read_battery():
    for d in sorted(Path('/sys/class/power_supply').glob('*')):
        cap = d / 'capacity'
        stat = d / 'status'
        if cap.is_file():
            try:
                pct = int(cap.read_text().strip())
                charging = stat.is_file() and stat.read_text().strip().lower() in ('charging', 'full')
                return pct, charging
            except (OSError, ValueError):
                continue
    return None, False


def mark_activity():
    if Path(MARK_BIN).is_file():
        subprocess.run([MARK_BIN], check=False)


class InstallerSession:
    """Pure protocol state machine (unit-testable without framebuffer/Wi-Fi)."""

    def __init__(self, emit_fn, *, dry_run: bool = False):
        self.emit = emit_fn
        self.dry_run = dry_run
        self.mode = 'install'
        self.selected_layout = 'android-linux-macos'
        self.region = 'zh_CN'
        self.sizes = None
        self.account = {'user': 'macos', 'password': '', 'default': True}
        self.networks = []
        self.proxy = ''
        self.disk_gb = 512
        self.ram_gb = 16
        self.version = '2.0-phase2a'
        self.macos_label = '27.3 (26C5035r)'
        self.busy = False

    def protected_verified(self) -> bool:
        return bool(BOARD['installer'].get('protected_prefix_verified', False))

    def welcome_msg(self) -> dict:
        battery, charging = read_battery()
        return {
            'screen': 'welcome',
            'device': {
                'model': BOARD['project']['model'],
                'ram_gb': self.ram_gb,
                'disk_gb': self.disk_gb,
                'battery': battery,
                'charging': charging,
                'systems': ['android'],
            },
            'version': self.version,
            'macos': self.macos_label,
            'installed': None,
            'modes': ['install'],
            'change': None,
            'update_check': None,
        }

    def layouts_msg(self) -> dict:
        min_m = iceland_layout.LEAST_GIB['macos']
        min_a = iceland_layout.LEAST_GIB['android']
        min_l = iceland_layout.LEAST_GIB['linux']
        opts = [
            {'id': 'macos', 'parts': [['macos', 474, min_m]]},
            {'id': 'android-macos', 'parts': [['android', min_a, min_a], ['macos', 474 - min_a, min_m]]},
            {'id': 'linux-macos', 'parts': [['linux', 120, min_l], ['macos', 354, min_m]]},
            {'id': 'android-linux-macos', 'parts': [['android', min_a, min_a], ['linux', 120, min_l], ['macos', 474 - min_a - 120, min_m]]},
        ]
        return {
            'screen': 'layouts',
            'disk_gb': self.disk_gb,
            'options': opts,
            'selected': self.selected_layout,
            'region': self.region,
            'regions': list(REGIONS),
        }

    def wifi_msg(self, *, connecting=None, error=None) -> dict:
        return {
            'screen': 'wifi',
            'can_back': not self.busy,
            'networks': self.networks,
            'connecting': connecting,
            'error': error,
            'download_mib': DEFAULT_DOWNLOAD_MIB,
        }

    def confirm_msg(self) -> dict:
        systems = iceland_layout.LAYOUT_SYSTEMS[self.selected_layout]
        erase = ['android_data'] if 'android' in systems else ['all']
        keep = ['android_system'] if 'android' in systems else []
        reserved = ['linux'] if 'linux' in systems else []
        sizes_list = [['macos', 338]]
        if 'linux' in systems:
            sizes_list.append(['linux', (self.sizes or {}).get('linux', 120)])
        if 'android' in systems:
            sizes_list.append(['android', (self.sizes or {}).get('android', iceland_layout.LEAST_GIB['android'])])
        return {
            'screen': 'confirm',
            'mode': self.mode,
            'erase': erase,
            'keep': keep,
            'sizes': sizes_list,
            'minutes': 20,
            'reserved': reserved,
            'change': None,
            'target_version': None,
        }

    def handle_action(self, msg: dict) -> None:
        mark_activity()
        action = msg.get('action')
        if HOST_FLAG.exists():
            self.emit({'screen': 'host_busy'})
            return
        if action == 'mode':
            self.mode = msg.get('value', 'install')
            self.emit(self.layouts_msg())
        elif action == 'layout':
            lid = msg.get('id', self.selected_layout)
            if lid in iceland_layout.LAYOUT_SYSTEMS:
                self.selected_layout = lid
            self.region = msg.get('region', self.region)
            if 'sizes' in msg and isinstance(msg['sizes'], dict):
                self.sizes = msg['sizes']
            self.emit({'screen': 'account', 'error': None})
        elif action == 'default_account':
            self.account = {'user': 'macos', 'password': '', 'default': True}
            self._scan_and_show_wifi()
        elif action == 'account':
            user = msg.get('user', '')
            pw = msg.get('password', '')
            cf = msg.get('confirm', '')
            if not re.fullmatch(r'[a-z][a-z0-9_]{0,30}', user):
                self.emit({'screen': 'account', 'error': 'user'})
            elif not pw or pw != cf:
                self.emit({'screen': 'account', 'error': 'password'})
            else:
                self.account = {'user': user, 'password': pw, 'default': False}
                self._scan_and_show_wifi()
        elif action == 'wifi_scan':
            self._scan_and_show_wifi()
        elif action == 'wifi_connect':
            self._connect_wifi(msg.get('ssid', ''), msg.get('psk', ''), msg.get('proxy', ''))
        elif action == 'confirm':
            self._run_install()
        elif action == 'default_system':
            target = msg.get('value', 'macos')
            if not self.dry_run and Path('/run/setup-esp/EFI/UniXNU/unixnu.toml').is_file():
                tablet_tx.set_default_system(Path('/run/setup-esp'), target)
            self.emit(self.welcome_msg())
        elif action == 'back':
            self.emit(self.welcome_msg())
        elif action == 'reboot':
            if not self.dry_run:
                subprocess.run(['reboot', '-f'], check=False)
        elif action == 'poweroff':
            if not self.dry_run:
                subprocess.run(['poweroff', '-f'], check=False)

    def _scan_and_show_wifi(self) -> None:
        nets = []
        if not self.dry_run and Path(NET_BIN).is_file():
            try:
                res = subprocess.run([NET_BIN, 'scan'], capture_output=True, text=True, timeout=25)
                for line in res.stdout.splitlines():
                    try:
                        nets.append(json.loads(line))
                    except ValueError:
                        continue
            except (OSError, subprocess.TimeoutExpired):
                pass
        self.networks = nets
        self.emit(self.wifi_msg())

    def _connect_wifi(self, ssid: str, psk: str, proxy: str) -> None:
        if proxy:
            m = PROXY_RE.fullmatch(proxy.strip())
            if not m:
                self.emit(self.wifi_msg(error='proxy'))
                return
            host, port = m[1], m[2]
            self.proxy = f'http://{host}:{port}'
            os.environ['http_proxy'] = self.proxy
            os.environ['https_proxy'] = self.proxy
        if self.dry_run:
            self.emit(self.confirm_msg())
            return
        self.emit(self.wifi_msg(connecting=ssid))
        cmd = [NET_BIN, 'connect', ssid] + ([psk] if psk else [])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            reason = (res.stdout or res.stderr).strip().split(':', 1)[0]
            err = reason if reason in ('auth', 'dhcp', 'dns', 'timeout') else 'timeout'
            self.emit(self.wifi_msg(error=err))
            return
        self.emit(self.confirm_msg())

    def _run_install(self) -> None:
        if not self.protected_verified():
            self.emit({
                'screen': 'error',
                'step': 'partition',
                'detail': (
                    'OPD2513 protected GPT prefix is not yet hardware-verified '
                    '(boards/iceland/board.toml protected_prefix_verified=false). '
                    'No disk bytes were written. Capture read-only sgdisk --print/--info first.'
                ),
                'log': None,
            })
            return
        steps_state = {s: 'pending' for s in ('check', 'partition', 'download', 'assemble', 'boot')}
        steps_state['check'] = 'active'

        def push_progress(percent: int, dl_done: int = 0, dl_total: int = 0) -> None:
            steps = []
            for sid, st in steps_state.items():
                item = {'id': sid, 'state': st}
                if sid == 'download' and st == 'active' and dl_total > 0:
                    item.update({'done_bytes': dl_done, 'total_bytes': dl_total, 'rate_bps': None})
                steps.append(item)
            self.emit({
                'screen': 'progress',
                'battery': read_battery()[0],
                'charging': read_battery()[1],
                'mode': self.mode,
                'percent': percent,
                'eta_s': None,
                'steps': steps,
            })

        def on_step(sid: str, st: str) -> None:
            steps_state[sid] = st
            done_cnt = sum(1 for v in steps_state.values() if v == 'done')
            push_progress(min(99, done_cnt * 20))

        def on_prog(sid: str, done: int, total: int) -> None:
            pct = int(40 + 40 * (done / total)) if (sid == 'download' and total) else int(80 + 15 * (done / total) if total else 80)
            push_progress(min(99, pct), done if sid == 'download' else 0, total if sid == 'download' else 0)

        push_progress(0)
        if self.dry_run:
            self.emit({'screen': 'done', 'mode': self.mode, 'reboot_in': 0, 'reserved': [], 'note': None})
            return

        def worker() -> None:
            try:
                self.busy = True
                tx = tablet_tx.TabletTransaction(
                    self.selected_layout,
                    esp_mount=Path('/run/setup-esp'),
                    work_dir=Path('/run/iceland/tx'),
                    progress_cb=on_prog,
                    step_cb=on_step,
                    env_source_dir=Path('/run/iceland/self-env'),
                )
                tx.check()
                part_info = tx.partition()
                unixnu_dev = f'{iceland_layout.CFG["disk"]}{next(p.number for p in tx.planned if p.name == iceland_layout.MACOS_NAME)}'
                tx.download_and_assemble(Path(unixnu_dev), Path('/run/iceland/scratch'))
                tx.stage_boot(backup_dir=Path(part_info['backup_dir']))
                self.emit({
                    'screen': 'done',
                    'mode': self.mode,
                    'reboot_in': 0,
                    'reserved': ['linux'] if 'linux' in self.selected_layout else [],
                    'note': None,
                })
            except Exception as exc:
                self.emit({'screen': 'error', 'step': 'partition', 'detail': str(exc), 'log': None})
            finally:
                self.busy = False

        threading.Thread(target=worker, daemon=True).start()


def run_ui_loop() -> None:
    proc = subprocess.Popen(
        [UI_BIN],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    lock = threading.Lock()

    def emit(msg: dict) -> None:
        with lock:
            if proc.stdin is not None:
                proc.stdin.write(json.dumps(msg, ensure_ascii=False) + '\n')
                proc.stdin.flush()

    session = InstallerSession(emit)
    emit(session.welcome_msg())
    assert proc.stdout is not None
    for line in proc.stdout:
        try:
            action = json.loads(line)
        except ValueError:
            continue
        if isinstance(action, dict):
            session.handle_action(action)


if __name__ == '__main__':
    run_ui_loop()
