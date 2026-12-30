# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2513 (OnePlus Pad 3 Pro, iceland, 16GB+512GB) GPT layout planner. No device IO.

Fail-closed safety rule:
  commands() refuses to emit destructive sgdisk commands unless
  [installer] protected_prefix_verified = true in boards/iceland/board.toml
  (or an explicit verified prefix is supplied by a caller/test).
"""
from dataclasses import dataclass
from pathlib import Path
import re
import runpy
import tomllib

REPO = Path(__file__).resolve().parents[2]
BOARD_TOML = REPO / 'boards/iceland/board.toml'
BOARD = tomllib.loads(BOARD_TOML.read_text(encoding='utf-8'))
CFG = BOARD['installer']

SECTOR = CFG['sector_bytes']
MIB = 1024 ** 2
GIB = 1024 ** 3
ALIGN = CFG['alignment_bytes'] // SECTOR

APFS = '7C3457EF-0000-11AA-AA11-00306543ECAC'
EFI = 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B'
LINUX = '0FC63DAF-8483-4772-8E79-3D69D8477DE4'
ANDROID = '1B81E7E6-F50D-419B-A739-2AEEF8DA3335'
NVRAM = '7E0056A9-C6BC-4A77-BDBA-D5535F1C827B'

ESP_NAME = CFG.get('esp_partition_name', 'macos_esp')
NVRAM_NAME = CFG.get('nvram_partition_name', 'macos_nvram')
LINUX_ROOTFS_NAME = CFG.get('linux_rootfs_name', 'linux_rootfs')
LINUX_DATA_NAME = 'linux_data'
MACOS_NAME = CFG.get('macos_partition_name', 'unixnu')
USERDATA_NAME = 'userdata'

TRIPLET = ('boot_a', 'init_boot_a', 'vendor_boot_a')
BOOTLOADER = ('abl_a', 'abl_b')

_MENU_CFG = runpy.run_path(str(REPO / 'boot/menu/config.py'))
LAYOUT_SYSTEMS = _MENU_CFG['LAYOUTS']
LAYOUTS = tuple(LAYOUT_SYSTEMS)

LEAST_GIB = {
    'android': int(CFG['android_gib']),
    'linux': int(CFG['linux_root_gib']) + 1,
    'macos': int(CFG['macos_gib']),
}

TYPES = {
    USERDATA_NAME: ANDROID,
    LINUX_ROOTFS_NAME: LINUX,
    LINUX_DATA_NAME: LINUX,
    ESP_NAME: EFI,
    NVRAM_NAME: NVRAM,
    MACOS_NAME: APFS,
}


def names() -> str:
    """Shell variables for /etc/installer-board."""
    return ''.join(f"{key}='{value}'\n" for key, value in dict(
        BOOT=' '.join(TRIPLET),
        BOOTLOADER=' '.join(BOOTLOADER),
        NEEDED=' '.join(('super', 'persist', *TRIPLET)),
        ESP=ESP_NAME,
        NVRAM=NVRAM_NAME,
        NVRAM_TYPE=NVRAM,
        LINUX_ROOTFS=LINUX_ROOTFS_NAME,
        MACOS_PART=MACOS_NAME,
    ).items())


def need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def align_up(lba: int) -> int:
    return (lba + ALIGN - 1) // ALIGN * ALIGN


@dataclass(frozen=True)
class Partition:
    number: int
    first: int
    last: int
    name: str
    kind: str
    guid: str = ''
    flags: str = '0000000000000000'

    @property
    def size_bytes(self) -> int:
        return (self.last - self.first + 1) * SECTOR


@dataclass
class Table:
    sectors: int
    last_usable: int
    guid: str
    parts: list[Partition]

    def part(self, name: str) -> Partition:
        found = [p for p in self.parts if p.name == name]
        need(len(found) == 1, f'Expected exactly one {name} partition')
        return found[0]


def parse(text: str) -> Table:
    """Parse `sgdisk --print` output (optionally followed by `--info` blocks)."""
    def field(pattern: str, source: str = text) -> str:
        match = re.search(pattern, source, re.M)
        need(match is not None, f'Missing sgdisk field: {pattern}')
        return match[1]

    sectors = int(field(r'Disk \S+: (\d+) sectors'))
    sector_size = int(field(r'Sector size \(logical/physical\): (\d+)/'))
    last_usable = int(field(r'last usable sector is (\d+)'))
    need(sector_size == SECTOR, f'Expected {SECTOR}-byte logical sectors, got {sector_size}')
    guid = field(r'Disk identifier \(GUID\): ([A-Fa-f0-9-]+)').upper()
    rows = re.findall(r'^\s*(\d+)\s+(\d+)\s+(\d+)\s+.*?\s+[0-9A-Fa-f]{4}\s+(\S+)\s*$', text, re.M)
    need(bool(rows), 'No GPT partitions found in sgdisk output')
    infos: dict[str, tuple[str, str, str]] = {}
    for match in re.finditer(r'Partition GUID code: ([\s\S]*?)(?=Partition GUID code:|\Z)', text):
        block = 'Partition GUID code: ' + match[1]
        name_m = re.search(r"Partition name: '([^']+)'", block)
        if not name_m:
            continue
        code = field(r'Partition GUID code: ([A-Fa-f0-9-]+)', block).upper()
        uniq = field(r'Partition unique GUID: ([A-Fa-f0-9-]+)', block).upper()
        flags = field(r'Attribute flags: ([A-Fa-f0-9]+)', block)
        infos[name_m[1]] = (code, uniq, flags)
    parts = []
    for num, first, last, name in rows:
        code, uniq, flags = infos.get(name, ('', '', '0000000000000000'))
        parts.append(Partition(int(num), int(first), int(last), name, code, uniq, flags))
    return Table(sectors=sectors, last_usable=last_usable, guid=guid, parts=parts)


def managed_names() -> set[str]:
    return {USERDATA_NAME, ESP_NAME, NVRAM_NAME, LINUX_ROOTFS_NAME, LINUX_DATA_NAME, MACOS_NAME}


def dynamic_region(table: Table) -> tuple[int, int, int]:
    """Return (first_lba, last_lba, first_part_number) of the dynamic tail region."""
    managed = managed_names()
    kept = [p for p in table.parts if p.name not in managed]
    need(bool(kept), 'GPT has no protected prefix partitions before dynamic tail')
    first_lba = align_up(max(p.last for p in kept) + 1)
    first_num = max(p.number for p in kept) + 1
    last_lba = table.last_usable
    need(last_lba > first_lba, 'No usable space after protected partitions')
    return first_lba, last_lba, first_num


def shares(table: Table, layout: str, android_gib: int | None = None, linux_gib: int | None = None) -> dict[str, int]:
    """Return partition sizes in GiB for android (optional), linux (optional) and macos."""
    need(layout in LAYOUT_SYSTEMS, f'Unknown layout {layout!r}')
    systems = LAYOUT_SYSTEMS[layout]
    first_lba, last_lba, _ = dynamic_region(table)
    esp_sectors = int(CFG['macos_esp_gib']) * GIB // SECTOR
    nvram_sectors = align_up(int(CFG['macos_nvram_mib']) * MIB // SECTOR)
    usable_bytes = (last_lba - first_lba + 1 - esp_sectors - nvram_sectors) * SECTOR
    total_gib = usable_bytes // GIB

    out: dict[str, int] = {}
    need_min = sum(LEAST_GIB[s] for s in systems)
    need(total_gib >= need_min, f'Layout {layout} needs at least {need_min} GiB, only {total_gib} GiB available')

    if 'android' in systems:
        a = LEAST_GIB['android'] if android_gib is None else int(android_gib)
        need(a >= LEAST_GIB['android'], f'Android must be >= {LEAST_GIB["android"]} GiB')
        out['android'] = a
    if 'linux' in systems:
        rem_after_a = total_gib - out.get('android', 0)
        default_l = min(max(LEAST_GIB['linux'], 120), rem_after_a - LEAST_GIB['macos'])
        l = default_l if linux_gib is None else int(linux_gib)
        need(l >= LEAST_GIB['linux'], f'Linux must be >= {LEAST_GIB["linux"]} GiB')
        out['linux'] = l
    macos = total_gib - out.get('android', 0) - out.get('linux', 0)
    need(macos >= LEAST_GIB['macos'], f'macOS ({MACOS_NAME}) must be >= {LEAST_GIB["macos"]} GiB, got {macos} GiB')
    out['macos'] = macos
    return out


def plan(table: Table, layout: str, android_gib: int | None = None, linux_gib: int | None = None) -> list[Partition]:
    """Plan the dynamic GPT partitions (optional userdata, optional linux_*, macos_esp, macos_nvram, unixnu)."""
    alloc = shares(table, layout, android_gib=android_gib, linux_gib=linux_gib)
    systems = LAYOUT_SYSTEMS[layout]
    cursor, last_lba, part_num = dynamic_region(table)
    planned: list[Partition] = []

    def add(name: str, sectors: int, is_last: bool = False) -> None:
        nonlocal cursor, part_num
        start = align_up(cursor)
        end = last_lba if is_last else (start + sectors - 1)
        need(end <= last_lba and end >= start, f'Partition {name} exceeds usable disk ({end} > {last_lba})')
        planned.append(Partition(part_num, start, end, name, TYPES[name]))
        cursor = end + 1
        part_num += 1

    if 'android' in systems:
        add(USERDATA_NAME, alloc['android'] * GIB // SECTOR)
    if 'linux' in systems:
        root_secs = int(CFG['linux_root_gib']) * GIB // SECTOR
        total_linux_secs = alloc['linux'] * GIB // SECTOR
        add(LINUX_ROOTFS_NAME, root_secs)
        add(LINUX_DATA_NAME, total_linux_secs - root_secs)
    add(ESP_NAME, int(CFG['macos_esp_gib']) * GIB // SECTOR)
    add(NVRAM_NAME, align_up(int(CFG['macos_nvram_mib']) * MIB // SECTOR))
    # unixnu fills the remainder of LUN 0 to last_usable_lba (aligned start).
    add(MACOS_NAME, 0, is_last=True)
    need(planned[-1].size_bytes >= LEAST_GIB['macos'] * GIB,
         f'{MACOS_NAME} must be >= {LEAST_GIB["macos"]} GiB')
    return planned


def commands(
    table: Table,
    planned: list[Partition],
    *,
    device: str = CFG['disk'],
    allow_unverified_prefix: bool = False,
) -> list[list[str]]:
    """Build sgdisk command list. FAILS CLOSED until OPD2513 protected prefix is verified."""
    verified = bool(CFG.get('protected_prefix_verified', False))
    if not verified and not allow_unverified_prefix:
        raise ValueError(
            'OPD2513 protected GPT prefix is not yet hardware-verified '
            '(boards/iceland/board.toml protected_prefix_verified=false); '
            'refusing to generate destructive GPT write commands. '
            'Capture read-only `sgdisk --print` and `sgdisk --info=N` from the tablet first.'
        )
    managed = managed_names()
    cmds: list[list[str]] = []
    for p in table.parts:
        if p.name in managed:
            cmds.append(['sgdisk', f'--delete={p.number}', device])
    for p in planned:
        cmds.append([
            'sgdisk',
            f'--new={p.number}:{p.first}:{p.last}',
            f'--typecode={p.number}:{p.kind}',
            f'--change-name={p.number}:{p.name}',
            device,
        ])
    return cmds


def mkfs_esp(device: str) -> list[str]:
    return ['mkfs.fat', '-F', '32', '-s', '1', '-S', str(SECTOR), '-n', 'MACOS_ESP', device]
