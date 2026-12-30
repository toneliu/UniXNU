#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Interactive local web simulator for OnePlus Pad 3 Pro (OPD2513) LVGL 9.6.1 installer UI.

Drives the real compiled `iceland-installer-ui --headless` binary wired to
`tools/installer/setup_server.py` (100% in-memory, zero disk writes).
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import setup_server  # noqa: E402

SCREEN_W = 3392
SCREEN_H = 2400
PPM_MIN_BYTES = SCREEN_W * SCREEN_H * 3 + 15

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>OnePlus Pad 3 Pro (OPD2513) 安装器模拟器</title>
<style>
  :root {
    --bg: #0b0d12;
    --panel: #141821;
    --border: #252b38;
    --fg: #eef1f6;
    --muted: #8b95a7;
    --accent: #3b82f6;
    --ok: #22c55e;
    --warn: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", sans-serif;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 14px 16px 24px;
    gap: 12px;
  }
  .topbar {
    width: min(1240px, 98vw);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 10px 14px;
  }
  .title {
    font-size: 14px;
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .badge {
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 999px;
    background: #1f2937;
    border: 1px solid #374151;
    color: #93c5fd;
    font-weight: 500;
  }
  .badge.safe { color: #86efac; border-color: #166534; background: #052e16; }
  .badge.demo { color: #fcd34d; border-color: #92400e; background: #451a03; }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  button {
    background: #1e2433;
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 11px;
    font-size: 12px;
    cursor: pointer;
    transition: background .15s, border-color .15s;
  }
  button:hover { background: #283044; border-color: #4b5563; }
  button.active { background: #1d4ed8; border-color: #3b82f6; }
  .tablet {
    width: min(1240px, 98vw);
    background: #050608;
    border: 12px solid #1c1f26;
    border-radius: 26px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
    overflow: hidden;
    position: relative;
    user-select: none;
    -webkit-user-select: none;
  }
  .tablet img {
    display: block;
    width: 100%;
    height: auto;
    aspect-ratio: 3392 / 2400;
    cursor: pointer;
    touch-action: none;
  }
  .hint {
    width: min(1240px, 98vw);
    font-size: 12px;
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
  }
  details {
    width: min(1240px, 98vw);
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 8px 12px;
    font-size: 12px;
  }
  summary { cursor: pointer; color: var(--muted); font-weight: 600; }
  pre#log {
    margin: 8px 0 0;
    max-height: 220px;
    overflow: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px;
    line-height: 1.45;
    color: #cbd5e1;
    white-space: pre-wrap;
    word-break: break-all;
  }
</style>
</head>
<body>
  <div class="topbar">
    <div class="title">
      <span>OnePlus Pad 3 Pro (OPD2513) 安装器模拟器</span>
      <span class="badge">LVGL 9.6.1 真实渲染</span>
      <span id="modeBadge" class="badge safe">安全锁定（零写盘）</span>
    </div>
    <div class="controls">
      <button onclick="sendAction({type:'reset'})">重置欢迎页</button>
      <button id="btnInstalled" onclick="sendAction({type:'toggle_installed'})">视图：全新安装</button>
      <button id="btnDemo" onclick="sendAction({type:'toggle_demo'})">安装模式：真实安全锁定</button>
    </div>
  </div>

  <div class="tablet">
    <img id="screen" src="/api/frame?t=0" alt="OPD2513 LVGL Installer" draggable="false" />
  </div>

  <div class="hint">
    <span>操作提示：单击触控 · 按住拖动分区滑块 · 在「按住 2 秒开始」上按住鼠标 2 秒触发</span>
    <span id="status">坐标: —</span>
  </div>

  <details open>
    <summary>实时协议日志（UI ⇄ Backend JSON）</summary>
    <pre id="log">等待交互...</pre>
  </details>

<script>
const img = document.getElementById('screen');
const logEl = document.getElementById('log');
const statusEl = document.getElementById('status');
const modeBadge = document.getElementById('modeBadge');
const btnInstalled = document.getElementById('btnInstalled');
const btnDemo = document.getElementById('btnDemo');

let isDown = false;
let downPt = null;
let downTime = 0;
let moved = false;
let holdTimer = null;
let busy = false;
let demoRunning = false;

function mapCoords(e) {
  const r = img.getBoundingClientRect();
  const x = Math.max(0, Math.min(3391, Math.round((e.clientX - r.left) * 3392 / r.width)));
  const y = Math.max(0, Math.min(2399, Math.round((e.clientY - r.top) * 2400 / r.height)));
  return [x, y];
}

function updateUI(data) {
  if (!data) return;
  if (data.frame_seq !== undefined) {
    img.src = '/api/frame?seq=' + data.frame_seq;
  }
  if (data.installed_mode !== undefined) {
    btnInstalled.textContent = data.installed_mode ? '视图：已装多系统' : '视图：全新安装';
    btnInstalled.classList.toggle('active', data.installed_mode);
  }
  if (data.demo_mode !== undefined) {
    btnDemo.textContent = data.demo_mode ? '安装模式：演示完整进度' : '安装模式：真实安全锁定';
    btnDemo.classList.toggle('active', data.demo_mode);
    modeBadge.textContent = data.demo_mode ? '演示模式（纯内存动画）' : '安全锁定（零写盘）';
    modeBadge.className = 'badge ' + (data.demo_mode ? 'demo' : 'safe');
  }
  if (Array.isArray(data.log)) {
    logEl.textContent = data.log.join('\n') || '暂无日志';
    logEl.scrollTop = logEl.scrollHeight;
  }
  if (data.demo_active && !demoRunning) {
    demoRunning = true;
    setTimeout(pollDemo, 350);
  } else if (!data.demo_active) {
    demoRunning = false;
  }
}

async function pollDemo() {
  if (!demoRunning) return;
  try {
    const r = await fetch('/api/event', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({type: 'demo_tick'}),
    });
    const d = await r.json();
    updateUI(d);
  } catch (e) {
    demoRunning = false;
  }
  if (demoRunning) setTimeout(pollDemo, 350);
}

async function sendAction(payload) {
  busy = true;
  try {
    const r = await fetch('/api/event', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    updateUI(d);
  } finally {
    busy = false;
  }
}

img.addEventListener('pointerdown', (e) => {
  if (e.button !== 0 || isDown) return;
  e.preventDefault();
  img.setPointerCapture(e.pointerId);
  isDown = true;
  moved = false;
  downTime = Date.now();
  downPt = mapCoords(e);
  statusEl.textContent = `按下: (${downPt[0]}, ${downPt[1]})`;
  sendAction({type: 'press', x: downPt[0], y: downPt[1]});
  holdTimer = setInterval(() => {
    if (isDown && !busy) {
      sendAction({type: 'tick', ms: 260});
    }
  }, 280);
});

img.addEventListener('pointermove', (e) => {
  const [x, y] = mapCoords(e);
  statusEl.textContent = `${isDown ? '拖动' : '坐标'}: (${x}, ${y})`;
  if (!isDown) return;
  if (Math.hypot(x - downPt[0], y - downPt[1]) > 14) {
    moved = true;
  }
  if (moved && !busy) {
    sendAction({type: 'move', x, y});
  }
});

function finishPointer(e) {
  if (!isDown) return;
  isDown = false;
  if (holdTimer) { clearInterval(holdTimer); holdTimer = null; }
  const [x, y] = mapCoords(e);
  statusEl.textContent = `释放: (${x}, ${y}) · ${Date.now() - downTime}ms`;
  sendAction({type: 'release', x, y});
}

img.addEventListener('pointerup', finishPointer);
img.addEventListener('pointercancel', finishPointer);

fetch('/api/state').then(r => r.json()).then(updateUI);
</script>
</body>
</html>
"""


class SimSession(setup_server.InstallerSession):
    """In-memory simulation session backed by setup_server.InstallerSession."""

    def __init__(self, emit_fn):
        super().__init__(emit_fn, dry_run=True)
        self.installed_mode = False
        self.demo_mode = False
        self.default_system = 'macos'
        self.demo_step = 0
        self.demo_active = False
        self.networks = [
            {'ssid': 'Home-WiFi-7', 'signal': 4, 'secure': True},
            {'ssid': 'Office-5G', 'signal': 3, 'secure': True},
            {'ssid': 'Guest-Open', 'signal': 2, 'secure': False},
        ]

    def welcome_msg(self) -> dict:
        if not self.installed_mode:
            msg = super().welcome_msg()
            msg['device']['battery'] = 86
            msg['device']['charging'] = True
            return msg
        return {
            'screen': 'welcome',
            'device': {
                'model': 'OPD2513',
                'ram_gb': 16,
                'disk_gb': 512,
                'battery': 78,
                'charging': False,
                'systems': ['android', 'linux', 'macos'],
            },
            'version': self.version,
            'macos': self.macos_label,
            'installed': {
                'version': '2.0-phase2a',
                'layout': 'android-linux-macos',
                'finished': True,
                'boot': {
                    'systems': ['macos', 'linux', 'android'],
                    'default': self.default_system,
                    'saved': True,
                },
            },
            'modes': ['update', 'reinstall-macos', 'install', 'restore-android'],
            'change': None,
            'update_check': None,
        }

    def _scan_and_show_wifi(self) -> None:
        self.emit(self.wifi_msg())

    def handle_action(self, msg: dict) -> None:
        action = msg.get('action')
        if action == 'default_system':
            self.default_system = msg.get('value', 'macos')
            self.emit(self.welcome_msg())
            return
        if action == 'check_update':
            self.emit(dict(self.welcome_msg(), update_check={'state': 'up_to_date', 'version': self.version, 'detail': None}))
            return
        if action == 'lang':
            return
        if action == 'change_network':
            self.emit(self.wifi_msg())
            return
        if action == 'confirm' and self.demo_mode:
            self.demo_step = 0
            self.demo_active = True
            self.demo_tick()
            return
        super().handle_action(msg)

    def demo_tick(self) -> None:
        if not self.demo_active:
            return
        self.demo_step += 1
        s = self.demo_step
        total_dl = 13958643712
        if s <= 1:
            self.emit({
                'screen': 'progress', 'battery': 86, 'charging': True, 'mode': self.mode,
                'percent': 5, 'eta_s': 780,
                'steps': [
                    {'id': 'check', 'state': 'active'},
                    {'id': 'partition', 'state': 'pending'},
                    {'id': 'download', 'state': 'pending'},
                    {'id': 'assemble', 'state': 'pending'},
                    {'id': 'boot', 'state': 'pending'},
                ],
            })
        elif s <= 2:
            self.emit({
                'screen': 'progress', 'battery': 86, 'charging': True, 'mode': self.mode,
                'percent': 12, 'eta_s': 720,
                'steps': [
                    {'id': 'check', 'state': 'done'},
                    {'id': 'partition', 'state': 'active'},
                    {'id': 'download', 'state': 'pending'},
                    {'id': 'assemble', 'state': 'pending'},
                    {'id': 'boot', 'state': 'pending'},
                ],
            })
        elif s <= 10:
            frac = (s - 2) / 8.0
            self.emit({
                'screen': 'progress', 'battery': 85, 'charging': True, 'mode': self.mode,
                'percent': int(15 + frac * 55), 'eta_s': int((1 - frac) * 480 + 120),
                'steps': [
                    {'id': 'check', 'state': 'done'},
                    {'id': 'partition', 'state': 'done'},
                    {'id': 'download', 'state': 'active',
                     'done_bytes': int(total_dl * frac), 'total_bytes': total_dl, 'rate_bps': 52000000},
                    {'id': 'assemble', 'state': 'pending'},
                    {'id': 'boot', 'state': 'pending'},
                ],
            })
        elif s <= 12:
            self.emit({
                'screen': 'progress', 'battery': 84, 'charging': True, 'mode': self.mode,
                'percent': 80 + (s - 10) * 6, 'eta_s': 60,
                'steps': [
                    {'id': 'check', 'state': 'done'},
                    {'id': 'partition', 'state': 'done'},
                    {'id': 'download', 'state': 'done'},
                    {'id': 'assemble', 'state': 'active'},
                    {'id': 'boot', 'state': 'pending'},
                ],
            })
        elif s <= 13:
            self.emit({
                'screen': 'progress', 'battery': 84, 'charging': True, 'mode': self.mode,
                'percent': 96, 'eta_s': 10,
                'steps': [
                    {'id': 'check', 'state': 'done'},
                    {'id': 'partition', 'state': 'done'},
                    {'id': 'download', 'state': 'done'},
                    {'id': 'assemble', 'state': 'done'},
                    {'id': 'boot', 'state': 'active'},
                ],
            })
        else:
            self.demo_active = False
            self.emit({
                'screen': 'done', 'mode': self.mode, 'reboot_in': 0,
                'reserved': ['linux'] if 'linux' in self.selected_layout else [],
                'note': None,
            })


class SimulatorEngine:
    def __init__(self, ui_bin: Path, font_path: Path, work_dir: Path):
        self.ui_bin = ui_bin
        self.font_path = font_path
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.log: list[str] = []
        self.frame_seq = 0
        self.frame_bytes = b''
        self.proc = subprocess.Popen(
            [str(ui_bin), '--headless', '--font', str(font_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.session = SimSession(self._emit_to_ui)
        self._emit_to_ui(self.session.welcome_msg())
        self._write_raw({'wait': 60})
        self._capture_frame()

    def _append_log(self, line: str) -> None:
        self.log.append(line)
        if len(self.log) > 60:
            self.log = self.log[-60:]

    def _write_raw(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()

    def _emit_to_ui(self, msg: dict) -> None:
        self._append_log(f'← UI: {json.dumps(msg, ensure_ascii=False)}')
        self._write_raw(msg)

    def _drain_actions(self, wait_ms: int = 80) -> None:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        for _ in range(4):
            self._write_raw({'wait': wait_ms})
            got_any = False
            deadline = time.monotonic() + 0.08
            while time.monotonic() < deadline:
                rlist, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
                if not rlist:
                    break
                line = self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                got_any = True
                try:
                    act = json.loads(line)
                except ValueError:
                    continue
                if isinstance(act, dict):
                    self._append_log(f'→ ACT: {json.dumps(act, ensure_ascii=False)}')
                    self.session.handle_action(act)
            if not got_any:
                break

    def _capture_frame(self) -> None:
        self.frame_seq += 1
        ppm = self.work_dir / f'frame-{self.frame_seq}.ppm'
        self._write_raw({'shot': str(ppm)})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if ppm.is_file() and ppm.stat().st_size >= PPM_MIN_BYTES:
                break
            time.sleep(0.015)
        if not ppm.is_file() or ppm.stat().st_size < PPM_MIN_BYTES:
            raise RuntimeError(f'Timed out waiting for LVGL PPM shot at {ppm}')
        try:
            with Image.open(ppm) as im:
                small = im.resize((SCREEN_W // 2, SCREEN_H // 2), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                small.save(buf, format='JPEG', quality=86)
                self.frame_bytes = buf.getvalue()
        finally:
            ppm.unlink(missing_ok=True)

    def handle_event(self, ev: dict) -> dict:
        with self.lock:
            t = ev.get('type')
            if t == 'tap':
                self._write_raw({'tap': [int(ev['x']), int(ev['y'])]})
                self._drain_actions(60)
            elif t == 'press':
                self._write_raw({'press': [int(ev['x']), int(ev['y'])]})
                self._drain_actions(40)
            elif t == 'move':
                self._write_raw({'move': [int(ev['x']), int(ev['y'])]})
                self._drain_actions(30)
            elif t == 'release':
                self._write_raw({'release': 1})
                self._drain_actions(60)
            elif t == 'tick':
                self._drain_actions(min(500, max(50, int(ev.get('ms', 250)))))
            elif t == 'reset':
                self.session.demo_active = False
                self._emit_to_ui(self.session.welcome_msg())
                self._drain_actions(60)
            elif t == 'toggle_installed':
                self.session.demo_active = False
                self.session.installed_mode = not self.session.installed_mode
                self._emit_to_ui(self.session.welcome_msg())
                self._drain_actions(60)
            elif t == 'toggle_demo':
                self.session.demo_active = False
                self.session.demo_mode = not self.session.demo_mode
                self._append_log(f'★ demo_mode = {self.session.demo_mode}')
            elif t == 'demo_tick':
                self.session.demo_tick()
                self._drain_actions(40)
            self._capture_frame()
            return self.state()

    def state(self) -> dict:
        return {
            'ok': True,
            'frame_seq': self.frame_seq,
            'installed_mode': self.session.installed_mode,
            'demo_mode': self.session.demo_mode,
            'demo_active': self.session.demo_active,
            'log': list(self.log[-24:]),
        }


def make_handler(engine: SimulatorEngine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj: dict, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path == '/':
                body = INDEX_HTML.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == '/api/frame':
                with engine.lock:
                    data = engine.frame_bytes
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == '/api/state':
                with engine.lock:
                    st = engine.state()
                self._send_json(st)
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path.split('?', 1)[0] != '/api/event':
                self.send_error(404)
                return
            length = int(self.headers.get('Content-Length', '0'))
            ev = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
            st = engine.handle_event(ev)
            self._send_json(st)

    return Handler


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--ui-bin', type=Path, required=True)
    p.add_argument('--font', type=Path, required=True)
    p.add_argument('--port', type=int, default=8765)
    p.add_argument('--work', type=Path, default=Path('/tmp/iceland-ui-sim/frames'))
    args = p.parse_args()
    engine = SimulatorEngine(args.ui_bin.resolve(), args.font.resolve(), args.work.resolve())
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(engine))
    print(f'OPD2513 installer simulator running at http://127.0.0.1:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.proc.terminate()


if __name__ == '__main__':
    main()
