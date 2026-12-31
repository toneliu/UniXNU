# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for OnePlus Pad 3 Pro (OPD2513 / iceland) Phase 2A installer."""
import hashlib
import importlib.util
import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zlib

REPO = Path(__file__).resolve().parents[2]
INST = REPO / 'tools/installer'
sys.path.insert(0, str(INST))
import layout  # noqa: E402
import apple_aea  # noqa: E402
import shngroot_assemble  # noqa: E402
import setup_server  # noqa: E402
import build_installer_img  # noqa: E402
import stage_local_firmware  # noqa: E402
import iceland_host  # noqa: E402
import tablet_tx  # noqa: E402
import esp_bundle  # noqa: E402

SYNTHETIC_SGDISK = """Disk /dev/sda: 124444672 sectors, 474.7 GiB
Sector size (logical/physical): 4096/4096 bytes
Disk identifier (GUID): 11111111-2222-3333-4444-555555555555
Partition table holds up to 128 entries
Main partition table begins at sector 2 and ends at sector 5
First usable sector is 6, last usable sector is 124444666
Partitions will be aligned on 2048-sector boundaries
Total free space is 0 sectors (0 bytes)

Number  Start (sector)    End (sector)  Size       Code  Name
   1               6               7   8.0 KiB     FFFF  ssd
  11           49736          115271   256.0 MiB   FFFF  rawdump
  14          369388         3617585   12.4 GiB    FFFF  super
  15         3617586       124444666   460.9 GiB   FFFF  userdata
"""


class TestIcelandLayout(unittest.TestCase):
    def test_parse_and_all_four_layouts(self):
        table = layout.parse(SYNTHETIC_SGDISK)
        self.assertEqual(table.sectors, 124444672)
        self.assertEqual(table.last_usable, 124444666)
        self.assertEqual(table.part('rawdump').first, 49736)
        self.assertEqual(table.part('rawdump').last, 115271)

        for name in ('macos', 'android-macos', 'linux-macos', 'android-linux-macos'):
            parts = layout.plan(table, name)
            self.assertEqual(parts[-1].name, 'unixnu')
            self.assertGreaterEqual(parts[-1].size_bytes, 140 * layout.GIB)
            for p in parts:
                self.assertEqual(p.first % layout.ALIGN, 0, f'{p.name} not 8 MiB aligned')
            for a, b in zip(parts, parts[1:]):
                self.assertLess(a.last, b.first)

    def test_commands_fail_closed_unverified_prefix(self):
        table = layout.parse(SYNTHETIC_SGDISK)
        parts = layout.plan(table, 'android-linux-macos')
        with self.assertRaises(ValueError) as ctx:
            layout.commands(table, parts)
        self.assertIn('not yet hardware-verified', str(ctx.exception))
        # Explicit override allowed for tests only
        cmds = layout.commands(table, parts, allow_unverified_prefix=True)
        self.assertTrue(any('--delete=15' in c for c in cmds))
        self.assertTrue(any('unixnu' in ' '.join(c) for c in cmds))


class TestAppleAea(unittest.TestCase):
    def test_official_url_policy(self):
        self.assertTrue(apple_aea.official('https://updates.cdn-apple.com/test.ipsw'))
        self.assertTrue(apple_aea.official('https://apple.com/foo'))
        for bad in (
            'http://updates.cdn-apple.com/test.ipsw',
            'https://evil.example.com/apple.com',
            'https://user:pass@updates.cdn-apple.com/x',
            'https://updates.cdn-apple.com:8443/x',
        ):
            with self.assertRaises(apple_aea.Invalid):
                apple_aea.official(bad)

    def test_hkdf_vector_deterministic(self):
        k1 = apple_aea._hkdf(b'ikm', b'salt', b'info', 32)
        k2 = apple_aea._hkdf(b'ikm', b'salt', b'info', 32)
        self.assertEqual(len(k1), 32)
        self.assertEqual(k1, k2)


class TestShngrootAssemble(unittest.TestCase):
    def test_write_and_verify_matches_unixnu_format(self):
        os_data = b'O' * (2 * 1024 * 1024 + 512)
        sys_data = b'S' * (1024 * 1024)
        os_sha = hashlib.sha256(os_data).hexdigest()
        sys_sha = hashlib.sha256(sys_data).hexdigest()
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'unixnu.img'
            info = shngroot_assemble.write_shngroot_from_streams(
                out,
                [
                    ('OS', len(os_data), lambda: [os_data[:1024 * 1024], os_data[1024 * 1024:]], os_sha),
                    ('SystemOS', len(sys_data), lambda: [sys_data], sys_sha),
                ],
                capacity_bytes=8 * 1024 * 1024,
                progress_cb=lambda s, d, t: events.append((s, d, t)),
            )
            self.assertEqual(info['version'], 1)
            self.assertEqual(info['count'], 2)
            self.assertEqual(info['entries'][0]['name'], 'OS')
            self.assertEqual(info['entries'][0]['offset'], 0x100000)
            self.assertEqual(info['entries'][0]['sha256'], os_sha)
            self.assertEqual(info['entries'][1]['name'], 'SystemOS')
            self.assertEqual(info['entries'][1]['offset'], 0x400000)
            self.assertEqual(info['entries'][1]['sha256'], sys_sha)
            self.assertTrue(events)

            raw_hdr = out.read_bytes()[:4096]
            self.assertEqual(raw_hdr[:8], b'SHNGROOT')
            corrupted = bytearray(raw_hdr)
            corrupted[100] ^= 1
            with self.assertRaises(ValueError):
                shngroot_assemble.verify_shngroot_header(bytes(corrupted))

    def test_sha_mismatch_leaves_zero_header(self):
        data = b'X' * 4096
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'unixnu.img'
            with self.assertRaises(ValueError):
                shngroot_assemble.write_shngroot_from_streams(
                    out,
                    [('OS', len(data), lambda: [data], '0' * 64)],
                )
            self.assertEqual(out.read_bytes()[:8], b'\x00' * 8)


class TestSetupServer(unittest.TestCase):
    def test_full_flow_fails_closed_before_write(self):
        emitted = []
        sess = setup_server.InstallerSession(emitted.append, dry_run=True)
        w = sess.welcome_msg()
        self.assertEqual(w['device']['model'], 'OPD2513')
        self.assertEqual(w['device']['ram_gb'], 16)
        self.assertEqual(w['device']['disk_gb'], 512)
        sess.handle_action({'action': 'mode', 'value': 'install'})
        self.assertEqual(emitted[-1]['screen'], 'layouts')
        sess.handle_action({'action': 'layout', 'id': 'android-linux-macos', 'region': 'zh_CN'})
        self.assertEqual(emitted[-1]['screen'], 'account')
        sess.handle_action({'action': 'default_account'})
        self.assertEqual(emitted[-1]['screen'], 'wifi')
        sess.handle_action({'action': 'wifi_connect', 'ssid': 'Test', 'psk': '', 'proxy': ''})
        self.assertEqual(emitted[-1]['screen'], 'confirm')
        sess.handle_action({'action': 'confirm'})
        self.assertEqual(emitted[-1]['screen'], 'error')
        self.assertEqual(emitted[-1]['step'], 'partition')
        self.assertIn('protected_prefix_verified=false', emitted[-1]['detail'])


class TestBootV2RoundTrip(unittest.TestCase):
    def test_write_v2_and_self_image_parse(self):
        spec = importlib.util.spec_from_file_location('iceland_self_image', REPO / 'boot/installer/iceland-self-image')
        # iceland-self-image has no .py suffix, load via SourceFileLoader
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader('iceland_self_image', str(REPO / 'boot/installer/iceland-self-image'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        kernel_gz = b'K' * 5000
        ramdisk = b'R' * 6000
        dtb = b'D' * 7000
        cmdline = b'rdinit=/init iceland.installer=1'
        img = build_installer_img.write_v2_boot(kernel_gz, ramdisk, dtb, cmdline)
        self.assertEqual(img[:8], b'ANDROID!')
        self.assertEqual(struct.unpack_from('<I', img, 40)[0], 2)
        gk, gr, gd, gc = mod.segments(img)
        self.assertEqual((gk, gr, gd, gc), (kernel_gz, ramdisk, dtb, cmdline))


class TestFirmwareStager(unittest.TestCase):
    def test_stage_local_firmware_mapping_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / 'extracted'
            (src / 'vendor/firmware').mkdir(parents=True)
            (src / 'modem/image').mkdir(parents=True)
            (src / 'vendor/firmware/FW_NT36536_HUAXING.img').write_bytes(b'TOUCH')
            (src / 'modem/image/amss20.bin').write_bytes(b'AMSS')
            (src / 'modem/image/m3.bin').write_bytes(b'M3')
            (src / 'modem/image/bdwlan.elf').write_bytes(b'BDW')

            fw_out = t / 'fw'
            rep = stage_local_firmware.stage([src], target_fw=fw_out)
            self.assertTrue(rep['touch_ready'])
            self.assertTrue(rep['wifi_ready'])
            self.assertEqual((fw_out / 'novatek/FW_NT36536_HUAXING.img').read_bytes(), b'TOUCH')
            self.assertEqual((fw_out / 'ath12k/WCN7860/hw2.0/amss.bin').read_bytes(), b'AMSS')
            self.assertEqual((fw_out / 'ath12k/WCN7860/hw2.0/board.bin').read_bytes(), b'BDW')
            self.assertEqual(len(rep['missing_required']), 0)

            esp_out = t / 'esp'
            rep_esp = stage_local_firmware.stage([src], target_esp=esp_out)
            self.assertTrue((esp_out / 'EFI/UniXNU/Firmware/FW_NT36536_HUAXING.img').is_file())
            self.assertTrue((esp_out / 'EFI/UniXNU/Firmware/wcn7860/amss.bin').is_file())
            self.assertTrue(rep_esp['wifi_ready'])

    def test_stage_partial_reports_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / 'empty'
            src.mkdir()
            rep = stage_local_firmware.stage([src], target_fw=t / 'fw')
            self.assertFalse(rep['touch_ready'])
            self.assertFalse(rep['wifi_ready'])
            self.assertGreaterEqual(len(rep['missing_required']), 4)


class TestIcelandHostAndTx(unittest.TestCase):
    def test_framed_serial_and_generate_protected(self):
        class FakeStream:
            def __init__(self, lines):
                self.lines = list(lines)
                self.written = []
            def write(self, data):
                self.written.append(data.decode('utf-8'))
            def flush(self):
                pass
            def readline(self):
                if not self.lines:
                    return b''
                return self.lines.pop(0)

        st = FakeStream([b'noise\n', b'BEGIN I1\n', b'hello\n', b'world\n', b'END I1 0\n'])
        ser = iceland_host.FramedSerial(stream=st)
        rc, out = ser.run('echo hi')
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'hello\nworld\n')
        self.assertEqual(st.written, ['I1 echo hi\n'])

        toml_text, warnings = iceland_host.generate_protected_toml(SYNTHETIC_SGDISK)
        self.assertEqual(warnings, [])
        self.assertIn('name = "rawdump"', toml_text)
        self.assertNotIn('name = "userdata"', toml_text)

    def test_tablet_tx_fail_closed_and_synthetic_full_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            esp = t / 'esp'
            work = t / 'work'
            env_src = t / 'env'
            env_src.mkdir()
            for fn in ('Image', 'initramfs.img', 'iceland.dtb', 'cmdline'):
                (env_src / fn).write_bytes(b'X')

            # Default must fail closed
            tx_locked = tablet_tx.TabletTransaction('android-linux-macos', esp_mount=esp, work_dir=work)
            with self.assertRaises(ValueError) as ctx:
                tx_locked.check(SYNTHETIC_SGDISK)
            self.assertIn('not yet hardware-verified', str(ctx.exception))

            ran = []
            steps = []
            def fake_run(cmd):
                ran.append(cmd)
                if cmd[0] == 'sgdisk' and cmd[1].startswith('--backup='):
                    Path(cmd[1].split('=', 1)[1]).write_bytes(b'GPTBAK')
                return 0, 'ok'

            def fake_asm(target, scratch, progress_cb=None):
                return {'count': 3, 'image_bytes': 123456}

            tx = tablet_tx.TabletTransaction(
                'android-linux-macos',
                esp_mount=esp,
                work_dir=work,
                run_cmd=fake_run,
                assembler=fake_asm,
                step_cb=lambda s, st: steps.append((s, st)),
                allow_unverified_prefix=True,
                env_source_dir=env_src,
            )
            tx.check(SYNTHETIC_SGDISK)
            pinfo = tx.partition()
            tx.download_and_assemble(t / 'unixnu.img', t / 'scratch')
            binfo = tx.stage_boot(backup_dir=Path(pinfo['backup_dir']))

            self.assertTrue((esp / 'EFI/UniXNU/unixnu.toml').is_file())
            self.assertTrue((esp / 'EFI/iceland-installer/current/Image').is_file())
            self.assertTrue((esp / 'EFI/iceland-installer/backup/backup.json').is_file())
            self.assertTrue((esp / 'EFI/iceland-installer/install.log').is_file())
            self.assertTrue(binfo['state']['finished'])
            self.assertIn(('boot', 'done'), steps)
            self.assertTrue(any(c[0] == 'mkfs.fat' for c in ran))

            tablet_tx.set_default_system(esp, 'linux')
            toml_txt = (esp / 'EFI/UniXNU/unixnu.toml').read_text(encoding='utf-8')
            self.assertIn('default = "linux"', toml_txt)

            res = tx.restore_android()
            self.assertEqual(res['verified_files'], 1)

    def test_boot_switch_cli(self):
        from importlib.machinery import SourceFileLoader
        import importlib.util
        loader = SourceFileLoader('iceland_boot_switch', str(REPO / 'tools/boot-switch/iceland-boot-switch'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        bs = importlib.util.module_from_spec(spec)
        loader.exec_module(bs)

        with tempfile.TemporaryDirectory() as tmp:
            esp = Path(tmp)
            cfg_dir = esp / 'EFI/UniXNU'
            cfg_dir.mkdir(parents=True)
            sys.path.insert(0, str(REPO / 'boot/menu'))
            import config as menu_config
            (cfg_dir / 'unixnu.toml').write_text(menu_config.generate_unixnu_toml(('macos', 'linux', 'android')), encoding='utf-8')
            self.assertEqual(bs.main(['--esp', str(esp), 'status']), 0)
            self.assertEqual(bs.main(['--esp', str(esp), 'default', 'android']), 0)
            self.assertIn('default = "android"', (cfg_dir / 'unixnu.toml').read_text(encoding='utf-8'))
            # SDAM one-shot must fail closed (exit 2)
            self.assertEqual(bs.main(['next', 'macos']), 2)

    def test_esp_bundle_pack_verify_deploy_and_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pdir = t / 'payloads'
            pdir.mkdir()
            for name in esp_bundle.REQUIRED_PAYLOADS:
                (pdir / name).write_bytes(f'DATA-{name}'.encode())
            (pdir / 'scratch-data.img').write_bytes(b'SCRATCH')

            efi_v1 = t / 'UniXNU-v1.efi'
            efi_v1.write_bytes(b'EFI-BINARY-V1')
            b1 = t / 'bundle-v1'
            manifest = esp_bundle.pack_esp_bundle(
                efi_v1, pdir, b1, systems=('macos', 'android'),
                uefi_fd_sha256='aa' * 32, device_ref='feat/v2026.12.30-wsl-payload',
            )
            self.assertFalse(manifest['proprietary_firmware_embedded'])
            self.assertFalse(manifest['hardware_tested'])
            esp_bundle.verify_esp_bundle(b1)

            esp = t / 'esp'
            rec1 = esp_bundle.deploy_esp_bundle(b1, esp)
            self.assertFalse(rec1['rotated_prev'])
            self.assertEqual((esp / 'EFI/UniXNU/UniXNU.efi').read_bytes(), b'EFI-BINARY-V1')
            self.assertFalse((esp / 'EFI/UniXNU/UniXNU.prev.efi').exists())

            # Second deploy with new UniXNU.efi rotates old one to UniXNU.prev.efi
            efi_v2 = t / 'UniXNU-v2.efi'
            efi_v2.write_bytes(b'EFI-BINARY-V2')
            b2 = t / 'bundle-v2'
            esp_bundle.pack_esp_bundle(efi_v2, pdir, b2, systems=('macos', 'android'))
            rec2 = esp_bundle.deploy_esp_bundle(b2, esp)
            self.assertTrue(rec2['rotated_prev'])
            self.assertEqual((esp / 'EFI/UniXNU/UniXNU.efi').read_bytes(), b'EFI-BINARY-V2')
            self.assertEqual((esp / 'EFI/UniXNU/UniXNU.prev.efi').read_bytes(), b'EFI-BINARY-V1')

            # Tamper must fail verification
            (b2 / 'EFI/UniXNU/Payloads/kernel.macho').write_bytes(b'TAMPERED')
            with self.assertRaises(ValueError):
                esp_bundle.verify_esp_bundle(b2)

            # Missing required payload must fail verification
            (b1 / 'EFI/UniXNU/Payloads/kernel.macho.gpuaddon').unlink()
            with self.assertRaises(FileNotFoundError):
                esp_bundle.verify_esp_bundle(b1)

            # Opt-in --perf-guard-entry appends valid secondary TOML entry and keeps default manifest unchanged.
            import tomllib as _tomllib
            self.assertNotIn('perf_guard_entry', manifest)
            b3 = t / 'bundle-guard'
            m3 = esp_bundle.pack_esp_bundle(efi_v2, pdir, b3, systems=('macos', 'android'), perf_guard_entry=True)
            self.assertTrue(m3['perf_guard_entry'])
            parsed = _tomllib.loads((b3 / 'EFI/UniXNU/unixnu.toml').read_text(encoding='utf-8'))
            ids = [e['id'] for e in parsed['entry']]
            self.assertIn('macos', ids)
            self.assertIn('macos-perf-guard', ids)
            guard = next(e for e in parsed['entry'] if e['id'] == 'macos-perf-guard')
            self.assertIn('iceland-gpuhang-mode=2', guard['args'])
            self.assertIn('iceland-gpurecover=2', guard['args'])
            self.assertIn('platform-sleep=1', guard['args'])
            esp_bundle.verify_esp_bundle(b3)

    def test_tablet_tx_and_host_dry_run_with_esp_bundle(self):
        import io as _io
        import json as _json
        import contextlib
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pdir = t / 'payloads'
            pdir.mkdir()
            for name in esp_bundle.REQUIRED_PAYLOADS:
                (pdir / name).write_bytes(f'PL-{name}'.encode())
            efi = t / 'UniXNU.efi'
            efi.write_bytes(b'EFI-PHASE3')
            bdir = t / 'bundle'
            esp_bundle.pack_esp_bundle(efi, pdir, bdir, systems=('macos', 'android'))

            # Test TabletTransaction.stage_boot with esp_bundle_dir
            esp = t / 'esp'
            seed = esp / 'EFI/UniXNU/UniXNU.efi'
            seed.parent.mkdir(parents=True)
            seed.write_bytes(b'EFI-OLD')
            tx = tablet_tx.TabletTransaction(
                'android-macos', esp_mount=esp, work_dir=t / 'work',
                allow_unverified_prefix=True, esp_bundle_dir=bdir,
            )
            info = tx.stage_boot()
            self.assertTrue(info['state']['esp_deployed']['rotated_prev'])
            self.assertEqual((esp / 'EFI/UniXNU/UniXNU.efi').read_bytes(), b'EFI-PHASE3')
            self.assertEqual((esp / 'EFI/UniXNU/UniXNU.prev.efi').read_bytes(), b'EFI-OLD')

            # Test iceland_host.py dry-run-install CLI
            ns = type('Args', (), {'layout': 'android-macos', 'esp_bundle': bdir, 'out': t / 'dry'})()
            buf = _io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = iceland_host.cmd_dry_run_install(ns)
            self.assertEqual(rc, 0)
            summary = _json.loads(buf.getvalue())
            self.assertFalse(summary['hardware_io'])
            self.assertTrue(summary['prev_efi_rotated'])
            self.assertTrue(summary['state_finished'])


if __name__ == '__main__':
    unittest.main()
