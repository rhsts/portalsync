"""PortalSync: software Skylanders Portal of Power exported over USB/IP to usbip-win2.
Copyright (C) 2026 rhsts. SPDX-License-Identifier: GPL-2.0-or-later (see LICENSE).

  python portalsync.py capture         # real portal plugged in: save its descriptors + back up figures
  python portalsync.py [a.sky ...]     # serve the virtual portal on 127.0.0.1:3240, attach it, open the UI

Dumps are named after the character and the figure's ID, e.g. dumps/Zook (86bc1263) - current.sky:
  current               the copy the game plays on; game saves land here
  loaded copy           what you play when you load a backup by hand (the backup is never written)
and its backups: 'original' always, and of the others the newest (Settings: up to 10); a new one sends the older one
to the Recycle Bin:
  original              the first read of the real figure
  saved <time>          a current copy that differed from the figure when it was placed again
  before restore <time> what the figure held just before a restore wrote to it
Real portal (plugged in): placing a figure backs it up (if it has no backup) and copies it into a
free virtual slot; lifting it empties that slot. Unplugging the real portal keeps the copies loaded.
  Cemu:    start PortalSync before booting the game; the real portal can stay plugged in. Cemu
           counts every portal when a game boots ("too many Portals" with real + virtual), so
           PortalSync loads portal_hide.dll into each Cemu it sees, which hides the real portal from
           Cemu while the virtual one is attached (see portal_hide.c). Without the DLL: plug the
           real portal in after the game has started. Figures then follow the real portal live.
  Dolphin: PortalSync loads portal_hide.dll into Dolphin too. Without it, never plug the real portal
           in while Dolphin runs: Dolphin rescans, counts it ("too many USB Wireless Receivers") and
           opens it alongside PortalSync; pulling it out in that state crashed Windows (bugcheck
           0x50). Then place figures first, unplug, and start Dolphin.
  RPCS3:   start PortalSync before booting the game: with no portal at boot RPCS3 adds its own
           emulated one, and the virtual portal would then be a second portal. RPCS3 rescans USB
           every 4 seconds and hands every 1430:0150 it finds to the game, so PortalSync loads
           portal_hide.dll into it too. Without the DLL: same rule as Dolphin.
Write-back (checkbox, on by default, choice kept in settings.json): game saves to a copied figure are also written to the real
figure while it sits on the real portal, data blocks only, each verified by reading it back.
Restore (button; the pop-up also opens by itself when a "saved" copy is made): writes a figure's
backup onto it the same way; what the figure held becomes its backup ("before restore").
Right-click menu on a figure: unload, replace with another, progress history, restore, edit gold/nickname/level,
repair a damaged save, reset to a new figure (each written like a restore). Start game: launches a Skylanders
game in Cemu, RPCS3 or Dolphin. Drop .sky files on the window to load them. At start the latest GitHub release
is checked (VERSION) and the update link installs it (install_update); a daily zip of dumps/ is made (daily_zip).
Add Skylander (button): search the figures in dumps/ and load one's current copy or backup (a Swapper half
brings its other half), create a new blank figure of any figure in figure_details.json (as Dolphin's "Create
Skylander" does), or load a saved team. Real and file figures share the 16 virtual slots.
The SAVE column says whether a figure's game saves are on the real figure yet; dumps/progress.csv keeps each
Skylander's level and gold over time. Settings → Test portal: real slots, lights and speaker.
Figure data (figure_info): the save is decrypted to show level, gold, nickname (traps: the villain inside), and to catch a damaged
save (the game's "A toy on the portal has a problem"). A damaged figure placed on the portal gets a
repair offered (progress kept); a damaged copy is never offered, written or kept over an intact backup.

Portal sound (Trap Team's villain and trap sounds): played on the real Traptanium portal's speaker,
or on the PC's default audio device when there is none or the portal is away, see PortalSound.

Game writes go straight back into the loaded file.

Portal logic is ported from Dolphin Source/Core/Core/IOS/USB/Emulated/Skylanders/Skylander.cpp
(cross-checked with RPCS3 rpcs3/Emu/Io/Skylander.cpp). USB/IP framing follows the Linux
Documentation/usb/usbip_protocol.rst.
"""
import array
import csv
import glob
import ctypes
import itertools
import json
import os
import queue
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace

from figure import (  # the figure format: figure.py
    changed_blocks, crc16, crypt, DETAILS, edit, figure_fields, figure_info, figure_key, FIGURE_KINDS, figure_name,
    fix_checksums, kind_of, LEVELS, maxed, NAMES, partner, repaired, stats, upgrade_names, UPGRADES, VILLAINS)

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, 'frozen', False) else __file__))  # PortalSync.exe: its folder
DESC_FILE = os.path.join(HERE, 'portal_descriptors.json')
DUMPS = os.path.join(HERE, 'dumps')
SETTINGS = os.path.join(HERE, 'settings.json')
UNSAVED = os.path.join(os.environ.get('LOCALAPPDATA') or HERE, 'PortalSync', 'unsaved')  # Portal.rescue's copies
UNFINISHED = os.path.join(os.path.dirname(UNSAVED), 'unfinished restores.json')  # Mirror.unfinished, kept across restarts
THUMBS = os.path.join(HERE, 'thumbnails')  # optional pictures for Add Skylander, '<id>_<variant>.png', added by the user  # choices made in the window, kept between runs
VID, PID = 0x1430, 0x0150
HOST, TCP_PORT, BUSID = '127.0.0.1', 3240, '1-1'
USBIP_EXE = r'C:\Program Files\USBip\usbip.exe'
VERSION = '1.8.0'  # compared with the latest GitHub release at start (latest_release)
RELEASES = 'https://api.github.com/repos/rhsts/portalsync/releases/latest'
HIDE_DLL = os.path.join(HERE, 'portal_hide.dll')
HIDE_FROM = {'cemu.exe', 'cemu_release.exe', 'rpcs3.exe', 'dolphin.exe', 'shadps4.exe'}  # emulators that get portal_hide.dll
RUNNING_EMULATORS = {}  # pid -> exe name of the HIDE_FROM emulators running now (watch_emulators)
STATUS_PERIOD = 0.01  # seconds between 'S' reports while the host polls; Cemu's emulated portal uses 10 ms
EPIPE, ECONNRESET = 32, 104  # Linux errno values, as USB/IP expects

ADDED, READY, REMOVING, REMOVED = 3, 1, 2, 0  # Dolphin Skylander status enum


LOG_FILE = None  # main() opens portalsync.log
LOG_LINES = deque(maxlen=500)  # (number, line) for the window's log pane
LOG_NUMBERS = itertools.count(1)
LOG_LOCK = threading.Lock()  # numbers stay in order across threads


def log(*a):
    line = ' '.join([time.strftime('%H:%M:%S'), *map(str, a)])
    with LOG_LOCK:
        if sys.stdout:  # None in PortalSync.exe (no console)
            print(line, flush=True)
        if LOG_FILE:
            print(line, file=LOG_FILE, flush=True)
        LOG_LINES.append((next(LOG_NUMBERS), line))


# --------------------------------------------------------------------------- portal logic


class Slot:
    def __init__(self):
        self.status = REMOVED
        self.queued = deque()
        self.data = None  # bytearray(1024)
        self.last_id = None
        self.path = None  # dump file that game writes are saved to
        self.unsaved = None  # error of the last failed save: the progress is only in data (Portal.save)
        self.attempt, self.due = 0, 0  # failed saves in a row, time.monotonic() of the next retry

    def occupied(self):
        """A figure is in this slot: its status once the game has seen every queued one. status alone says REMOVING
        or REMOVED for a moment after a figure was swapped in (remove() then load(): restore, edit, replace)."""
        return (self.queued[-1] if self.queued else self.status) & 1

    def writable(self):
        """The game may write it: present, with no removal still owed to the game. Until the game has seen that
        removal, a write is the rest of a save it made for the figure that was here before."""
        return self.status & 1 and REMOVING not in self.queued


def unsaved_state(s):
    """(SAVE word, help) for a slot whose file could not be written, else None. App.save_state checks it first."""
    if s.unsaved is None:
        return None
    return '⚠ Not saved to disk', (
        f'Windows could not write {os.path.basename(s.path)}: {s.unsaved}. The progress is kept in PortalSync\'s memory '
        'and is saved as soon as writing works again (PortalSync keeps retrying). Free disk space, or close the program '
        'that locks the file (OneDrive, antivirus), or right-click the figure → Save copy as… to save it somewhere '
        'else. Don\'t close PortalSync until this clears.')


def dump_path(data, kind):
    """dumps/<character> (<uid>) - <kind>.sky, e.g. 'Zook (86bc1263) - current.sky'. Kinds: current (the
    copy the game plays on), loaded copy (see open_dump), and the backups, at most one per figure (see
    keep_one_backup): original (first read), saved <time> (a current copy that differed from the figure
    when it was placed), before restore <time> (what the figure held before a restore wrote to it)."""
    return os.path.join(DUMPS, f'{figure_name(data)} ({data[:4].hex()}) - {kind}.sky')


BACKUP = re.compile(r'.+ \(([0-9a-f]{8})\) - (?:original|(?:saved|before restore)'
                    r' (\d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d)(?:-(\d+))?)\.sky')


def backups(uid=None):
    """{uid: [backup paths, oldest first]} for one figure or all; 'original' counts as the oldest."""
    found = {}
    for name in os.listdir(DUMPS) if os.path.isdir(DUMPS) else []:
        m = BACKUP.fullmatch(name)
        if m and uid in (None, m[1]):
            found.setdefault(m[1], []).append(((m[2] or '', int(m[3] or 1)), os.path.join(DUMPS, name)))
    return {u: [p for _, p in sorted(v)] for u, v in found.items()}


def has_backup(uid):
    return bool(backups(uid))


DUMP_NAME = re.compile(r'(.+) \(([0-9a-f]{8})\) - (.+)\.sky')


def played():
    """Every figure in dumps/, newest played first: (name, uid, current path or None, newest backup or
    None, time last played). From file names only."""
    found, saved = {}, backups()
    for name in os.listdir(DUMPS) if os.path.isdir(DUMPS) else []:
        m = DUMP_NAME.fullmatch(name)
        if m:
            entry = found.setdefault(m[2], [m[1], m[2], None, (saved.get(m[2]) or [None])[-1], 0])
            path = os.path.join(DUMPS, name)
            if m[3] == 'current':
                entry[2] = path
            entry[4] = max(entry[4], os.path.getmtime(path))
    return sorted(map(tuple, found.values()), key=lambda e: -e[4])


A_BLOCKS = (0x00, 0x10, 0x20, 0x40, 0x50, 0x60, 0x80)  # the data blocks of a main save area, by offset


def cloned(data):
    """The same figure and progress under a new random UID, re-encrypted for it: a .sky to play virtually."""
    plain = bytearray(crypt(data))
    taken = {e[1] for e in played()}
    while (uid := os.urandom(4)).hex() in taken:
        pass
    plain[0:5] = uid + bytes([uid[0] ^ uid[1] ^ uid[2] ^ uid[3]])
    struct.pack_into('<H', plain, 0x1E, crc16(plain[:0x1E]))
    return crypt(bytes(plain), encrypt=True)


def damaged(path):
    try:
        with open(path, 'rb') as f:
            data = f.read()
        return len(data) != 1024 or figure_info(data).damaged
    except (OSError, ValueError, IndexError, KeyError, struct.error):
        return True  # unreadable or invalid is never evidence of a good backup


def new_figure(fid, var):
    """A blank figure, fresh out of the box, as Dolphin's SkylanderFigure::Create makes it: random UID,
    character id and variant, header checksum, sector trailer access bytes. Keys stay zero: the real
    portal reads them as zero too (checked on the user's figures, 2026-10-14)."""
    taken = {e[1] for e in played()}
    while (uid := os.urandom(4)).hex() in taken:
        pass
    data = bytearray(1024)
    data[0:8] = uid + bytes([uid[0] ^ uid[1] ^ uid[2] ^ uid[3], 0x81, 0x01, 0x0F])  # UID, BCC, ATQA, SAK
    struct.pack_into('<H', data, 0x10, fid)
    struct.pack_into('<H', data, 0x1C, var)
    struct.pack_into('<H', data, 0x1E, crc16(data[:0x1E]))
    for sector in range(16):
        data[sector * 64 + 54:sector * 64 + 58] = bytes.fromhex('0f0f0f69' if sector == 0 else '7f0f0869')
    return bytes(data)


def zip_dumps(path):
    """Every figure file in dumps/ into the zip at path (written whole or not at all). Returns how many."""
    import zipfile
    names = [n for n in os.listdir(DUMPS) if n.endswith('.sky')] if os.path.isdir(DUMPS) else []
    with zipfile.ZipFile(path + '.tmp', 'w', zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(os.path.join(DUMPS, n), n)
    os.replace(path + '.tmp', path)
    return len(names)


def daily_zip(keep=7):
    """Once a day: all figure files into dumps/daily backups/Skylanders <date>.zip. Only the newest `keep` zips
    stay; older ones go to the Recycle Bin. Returns the new zip's path, or None (made today already, no figures)."""
    folder = os.path.join(DUMPS, 'daily backups')
    path = os.path.join(folder, time.strftime('Skylanders %Y-%m-%d.zip'))
    if os.path.exists(path) or not os.path.isdir(DUMPS) or not any(n.endswith('.sky') for n in os.listdir(DUMPS)):
        return None  # (isdir first: before the first figure there is no dumps/ to list)
    os.makedirs(folder, exist_ok=True)
    zip_dumps(path)
    for old in sorted(glob.glob(os.path.join(glob.escape(folder), 'Skylanders ????-??-??.zip')))[:-keep]:
        recycle(old)
    return path


PROGRESS_LAST = {}  # uid -> (level, gold) last written to progress.csv (record_progress)


def record_progress(data, info, when=None):
    """Add a line (time, uid, name, level, gold) to dumps/progress.csv when a Skylander's level or gold differ
    from its last line. The window calls it for every new image of a figure on the portal."""
    if info.kind != 'skylander' or info.damaged or (info.level is None and info.gold is None):
        return
    path, uid = os.path.join(DUMPS, 'progress.csv'), data[:4].hex()
    if not PROGRESS_LAST:
        for row in progress_rows():
            PROGRESS_LAST[row[1]] = (row[3], row[4])
        PROGRESS_LAST[None] = None  # loaded, even when empty
    if PROGRESS_LAST.get(uid) == (info.level, info.gold):
        return
    PROGRESS_LAST[uid] = (info.level, info.gold)
    os.makedirs(DUMPS, exist_ok=True)
    with open(path, 'a', newline='', encoding='utf-8') as f:
        csv.writer(f).writerow([time.strftime('%Y-%m-%d %H:%M', time.localtime(when)), uid, figure_name(data),
                                info.level or '', '' if info.gold is None else info.gold])


def compare_progress(then, now, same=False):
    """How a backup (figure_info `then`) stands against what the figure holds (`now`), in words: more or less
    progress by experience, else by gold. same: the two images are identical."""
    if same:
        return 'same as the figure'
    if then.kind != 'skylander' or now.kind != 'skylander' or then.xp is None or now.xp is None:
        return 'different from the figure'
    if then.xp != now.xp:
        word = 'more' if then.xp > now.xp else 'less'
        return f'{word} progress: level {then.level} (the figure: {now.level})'
    if then.gold != now.gold:
        return f'same level, {then.gold - now.gold:+,} gold'
    return 'same progress, other small differences'


def progress_arrow(then, now, same=False):
    """'↑' when figure_info `then` has more progress than `now` (by experience, else by gold), '↓' when less, else ''."""
    if same or then.kind != 'skylander' or now.kind != 'skylander':
        return ''
    for a, b in ((then.xp, now.xp), (then.gold, now.gold)):
        if a is not None and b is not None and a != b:
            return '↑' if a > b else '↓'
    return ''


# Save values by their plain names, for Restore and Compare; MORE: the ones where a bigger value is more progress
FIELD_LABELS = {'name': 'Name', 'uid': 'Figure ID', 'kind': 'Kind', 'game': 'Game', 'element': 'Element',
                'damaged': 'Damaged save', 'level': 'Level', 'xp': 'Experience', 'gold': 'Gold',
                'time': 'Time on the portal', 'upgrades': 'Upgrades', 'placed': 'Last placed', 'nickname': 'Nickname',
                'reset': 'First used / last reset', 'owners': 'Owner changes', 'build': 'Last game build',
                'platforms': 'Played on', 'villains': 'Villains', 'gearbits': 'Gearbits'}
MORE = ('level', 'xp', 'gold', 'time', 'upgrades')
RESTORE_FIELDS = ('level', 'xp', 'gold', 'time', 'upgrades', 'placed', 'nickname', 'owners')


def field_text(key, value):
    """A figure_fields value as the user reads it."""
    if key == 'upgrades' and isinstance(value, int):
        return ', '.join(UPGRADES[i] for i in range(14) if value >> i & 1) or 'none'
    if key in ('time', 'time_') and isinstance(value, int):
        hours, rest = divmod(value, 3600)
        return f'{hours:,} h {rest // 60} min' if value < 10 ** 8 else f'{value:,} s'
    if key in ('xp', 'gold') and isinstance(value, int):
        return f'{value:,}'
    if key == 'villains':
        return ', '.join(VILLAINS.get(v, str(v)) + (' (evolved)' if e else '') for v, e in value) or 'none'
    if isinstance(value, dict):
        return ', '.join(f'{k}: {v}' for k, v in value.items())
    if isinstance(value, list):
        return ', '.join(map(str, value))
    if key == 'nickname':
        return value or 'none'
    return FIGURE_KINDS[value] if key == 'kind' else 'yes' if value is True else 'no' if value is False else str(value)


def field_arrow(key, a, b):
    """'↑' when value a is more progress than b for this field, '↓' when less, else ''."""
    if key not in MORE or not isinstance(a, int) or not isinstance(b, int) or a == b:
        return ''
    if key == 'upgrades':
        a, b = bin(a).count('1'), bin(b).count('1')
        if a == b:
            return ''
    return '↑' if a > b else '↓'


def progress_rows():
    """The lines of dumps/progress.csv: (time, uid, name, level or None, gold or None)."""
    try:
        with open(os.path.join(DUMPS, 'progress.csv'), newline='', encoding='utf-8') as f:
            return [(r[0], r[1], r[2], int(r[3]) if r[3] else None, int(r[4]) if r[4] else None)
                    for r in csv.reader(f) if len(r) == 5]
    except (OSError, ValueError):
        return []


def progress_history(uid):
    """(time, level, gold) of figure uid over time, oldest first: its backups (by their time) and progress.csv,
    with lines that repeat the one before left out."""
    found = []
    for path in backups(uid).get(uid, []):
        try:
            with open(path, 'rb') as f:
                info = figure_info(f.read())
        except (OSError, ValueError, struct.error):
            continue
        if info.kind == 'skylander' and not info.damaged:
            m = BACKUP.fullmatch(os.path.basename(path))
            when = m[2].replace('.', ':')[:16] if m[2] else time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(path)))
            found.append((when, info.level, info.gold))
    found += [(t, level, gold) for t, u, _, level, gold in progress_rows() if u == uid]
    found.sort(key=lambda r: r[0])
    return [r for k, r in enumerate(found) if k == 0 or r[1:] != found[k - 1][1:]]


def has_recycle_bin(path):
    """False on drives Windows deletes from without a Recycle Bin: USB sticks, network shares (and unknown ones)."""
    root = os.path.splitdrive(os.path.abspath(path))[0] + '\\'
    return ctypes.windll.kernel32.GetDriveTypeW(root) == 3  # DRIVE_FIXED


def recycle(path):
    """Move a file to the Recycle Bin, never a permanent delete. True when it is gone from its folder; False
    (the file kept) on a drive without a Recycle Bin."""
    if not has_recycle_bin(path):
        log(f'{os.path.basename(path)} kept: its drive has no Recycle Bin')
        return False
    from ctypes import wintypes as w

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [('hwnd', w.HWND), ('wFunc', w.UINT), ('pFrom', w.LPCWSTR), ('pTo', w.LPCWSTR),
                    ('fFlags', ctypes.c_ushort), ('fAnyOperationsAborted', w.BOOL),
                    ('hNameMappings', ctypes.c_void_p), ('lpszProgressTitle', w.LPCWSTR)]

    # FO_DELETE with FOF_ALLOWUNDO (Recycle Bin) | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI |
    # FOF_WANTNUKEWARNING (asks instead of deleting for good: bin off or too small for the file)
    op = SHFILEOPSTRUCTW(wFunc=3, pFrom=os.path.abspath(path) + '\0', fFlags=0x40 | 0x10 | 0x04 | 0x400 | 0x4000)
    ok = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not op.fAnyOperationsAborted
    return ok and not os.path.exists(path)


BACKUPS_KEPT = 1  # backups per figure (Settings), the newest intact ones


def keep_one_backup(uid, keep=None):
    """At most BACKUPS_KEPT backups per figure: keep `keep` (default: the newest whose save is not damaged, else
    the existing files are all preserved) and the next newest intact ones, and move the others to the Recycle
    Bin. An invalid `keep` is ignored. 'original', the first read of the figure, always stays as well."""
    paths = backups(uid).get(uid, [])
    if not keep or keep not in paths or damaged(keep):
        keep = next((p for p in reversed(paths) if not damaged(p)), None)
    if keep is None:
        return  # no known-good copy: preserve everything for recovery
    keepers = {os.path.normcase(keep)} | {os.path.normcase(p) for p in [p for p in reversed(paths)
                                          if p != keep and not damaged(p)][:BACKUPS_KEPT - 1]}
    for path in paths:
        if os.path.normcase(path) not in keepers and not path.endswith(' - original.sky'):
            gone = recycle(path)
            log(f'{os.path.basename(path)} ' + ('moved to the Recycle Bin' if gone else 'NOT moved to the Recycle Bin, kept')
                + f'; the backup is {os.path.basename(keep)}')


def same_lineage(figure, left, game):
    """The figure holds only what PortalSync left on it and blocks of the game's copy: a write-back that stopped
    part-way (lifted mid-save; its last block may have reached the figure without its read-back), so the game's
    copy can finish it. Any other block means it was played elsewhere."""
    return left is not None and len(game) == 1024 and all(
        figure[o:o + 16] in (left[o:o + 16], game[o:o + 16]) for o in range(0, 1024, 16))


def placed_copy(figure, left, game, write_back, game_damaged):
    """What becomes of the game's copy of a figure (its current.sky) when the figure is placed, decided from the
    images alone: 'same' (nothing to do), 'catch up' (the figure is as PortalSync left it but for blocks of this
    very save, so the game's saves that did not reach it are finished like write-back would have: lifted
    mid-write, 2026-10-11), 'offer' (progress the figure does not have: set aside as a saved backup and offered
    for restore) or 'set aside' (the same, but never offered: a save the game would refuse, or no data block
    differs)."""
    if game == figure:
        return 'same'
    if write_back and not game_damaged and same_lineage(figure, left, game):
        return 'catch up'
    return 'offer' if not game_damaged and changed_blocks(game, figure) else 'set aside'


def unfinished_restores():
    """Mirror.unfinished as the last run left it: {uid: (before-restore snapshot, what the figure held when its
    restore stopped, or None)}, only snapshots still in dumps/. Their figures' backups are not pruned at start."""
    try:
        with open(UNFINISHED) as f:
            found = {uid: (os.path.join(DUMPS, name), held and bytes.fromhex(held)) for uid, (name, held) in json.load(f).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return {uid: entry for uid, entry in found.items() if os.path.exists(entry[0])}


def stamped(data, kind, folder=None):
    """dump_path with the time added, never an existing file: 'Zook (86bc1263) - saved 2026-10-10 12.57.04.sky'.
    folder: another folder than dumps/ for it."""
    path = dump_path(data, time.strftime(f'{kind} %Y-%m-%d %H.%M.%S'))
    return fresh_name(os.path.join(folder or DUMPS, os.path.basename(path))[:-4])


def rename_old_dumps():
    """Older versions named dumps <uid>.sky, <uid>.mirror.sky, <uid>.play.sky, <uid>.mirror.<time>.sky and
    <uid>.before-restore.<time>.sky. Give them the readable names; an existing file is never overwritten."""
    kinds = {(None, False): 'original', ('mirror', False): 'current', ('play', False): 'loaded copy',
             ('mirror', True): 'saved', ('before-restore', True): 'before restore'}  # (old part, has a time)
    for name in os.listdir(DUMPS) if os.path.isdir(DUMPS) else []:
        m = re.fullmatch(r'([0-9a-f]{8})(?:\.(mirror|play|before-restore))?(?:\.(\d{8})-(\d{6})(-\d+)?)?\.sky', name)
        if not m or (m[2], bool(m[3])) not in kinds:
            continue
        with open(os.path.join(DUMPS, name), 'rb') as f:
            data = f.read()
        if len(data) != 1024:
            continue
        kind = kinds[m[2], bool(m[3])]
        if m[3]:
            kind += f' {m[3][:4]}-{m[3][4:6]}-{m[3][6:]} {m[4][:2]}.{m[4][2:4]}.{m[4][4:]}{m[5] or ""}'
        new = dump_path(data, kind)
        if os.path.exists(new):
            log(f'not renamed: {name} ({os.path.basename(new)} exists)')
        else:
            os.rename(os.path.join(DUMPS, name), new)
            log(f'renamed {name} -> {os.path.basename(new)}')
    for name in os.listdir(DUMPS) if os.path.isdir(DUMPS) else []:  # a figure that got its name later (1.5.0:
        m = DUMP_NAME.fullmatch(name)                                   # Imaginators variant 0x5000, crystals)
        if not m or ' (variant 0x' not in m[1] and not m[1].startswith('Figure '):
            continue
        with open(os.path.join(DUMPS, name), 'rb') as f:
            data = f.read(32)
        new = os.path.join(DUMPS, f'{figure_name(data)} ({m[2]}) - {m[3]}.sky') if len(data) == 32 else None
        if new and figure_name(data) != m[1] and not os.path.exists(new):
            os.rename(os.path.join(DUMPS, name), new)
            log(f'renamed {name} -> {os.path.basename(new)}')


def fresh_name(stem):
    """stem.sky, or stem-2.sky and so on when that exists: kept copies are never overwritten."""
    path, n = stem + '.sky', 1
    while os.path.exists(path):
        n += 1
        path = f'{stem}-{n}.sky'
    return path


def same_folder(a, b):
    """a and b name one folder: same path, or (both existing) the same folder by another path."""
    a, b = os.path.abspath(a), os.path.abspath(b)
    try:
        return os.path.normcase(a) == os.path.normcase(b) or os.path.samefile(a, b)
    except OSError:
        return False  # one of them does not exist (yet)


def move_dumps(src, dst):
    """Move every .sky from folder src to folder dst (Settings: dumps folder); a name already there gets -2."""
    if same_folder(src, dst):
        return 0  # one folder under two names (junction, mapped drive): moving would rename every file to -2
    os.makedirs(dst, exist_ok=True)
    moved = 0
    for name in os.listdir(src) if os.path.isdir(src) else []:
        if name.endswith('.sky'):
            target = os.path.join(dst, name)
            shutil.move(os.path.join(src, name), target if not os.path.exists(target) else fresh_name(target[:-4]))
            moved += 1
    return moved


def before_edit_folder(path):
    """Where the editor keeps what a .sky file held before an edit: beside it, but for a file in dumps/ (a loaded
    copy, a figure kept while the real portal is away) in dumps/before edit/, out of the figure files that
    backups(), keep_one_backup and Add Skylander go through. Made when missing."""
    folder = os.path.dirname(os.path.abspath(path))
    if same_folder(folder, DUMPS):
        folder = os.path.join(DUMPS, 'before edit')
        os.makedirs(folder, exist_ok=True)
    return folder


def save_dump(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())  # on the disk before it takes the old file's place: a power cut left empty files
    os.replace(tmp, path)  # never leave a half-written dump


def save_settings(prefs):
    with open(SETTINGS + '.tmp', 'w') as f:
        json.dump(prefs, f)
    os.replace(SETTINGS + '.tmp', SETTINGS)  # never a half-written file


def is_backup(path):
    path = os.path.abspath(path)
    return os.path.normcase(os.path.dirname(path)) == os.path.normcase(DUMPS) and BACKUP.fullmatch(os.path.basename(path)) is not None


def open_dump(path):
    """Return (path_to_play_with, data). A backup (original, saved, before restore) is swapped for
    '... - loaded copy.sky', made from it on first use, so the backup is never written."""
    if is_backup(path):
        play = path[:path.rfind(' - ')] + ' - loaded copy.sky'
        if not os.path.exists(play):
            shutil.copyfile(path, play)
        path = play
    with open(path, 'rb') as f:
        data = f.read()
    if len(data) != 1024:
        raise ValueError(f'{os.path.basename(path)} is {len(data)} bytes, a .sky dump is 1024')
    return os.path.abspath(path), data


class Portal:
    """Dolphin's SkylanderPortal + SkylanderUSB command switch, 16 slots."""

    def __init__(self, r_reply):
        self.r_reply = r_reply  # captured from the real portal: identifies portal type to the game
        self.slots = [Slot() for _ in range(16)]
        self.queries = deque()  # 32-byte replies waiting for an interrupt IN transfer
        self.active = False
        self.counter = 0
        self.on_command = None  # Mirror hook: sees every command after the virtual portal handled it
        self.notices = queue.Queue()  # save failures and rescues, shown by App.refresh as pop-ups

    def command(self, buf):
        if buf[:1] == b'W' and len(buf) < 19:
            self.queries.append(bytes(32))  # reject incomplete writes before padding short reports
            return
        buf = bytes(buf).ljust(32, b'\0')  # Wii sends short reports, PC/Wii U send 32 bytes
        c, q = chr(buf[0]), None
        if c == 'A':
            q = bytes([0x41, buf[1], 0xFF, 0x77])
            # Dolphin: "2nd byte ... whether to activate (0x01) or deactivate (0x00)"
            self.activate() if buf[1] else self.deactivate()
        elif c == 'J':
            q = b'J'
        elif c == 'M':
            q = bytes([0x4D, buf[1], 0x00, 0x19])
        elif c == 'Q':
            q = self.query(buf[1] & 0xF, buf[2])
        elif c == 'R':
            q = self.r_reply
        elif c == 'W':
            q = self.write(buf[1] & 0xF, buf[2], buf[3:19])
        # 'L', 'S', 'V': no interrupt reply (Dolphin)
        if c not in 'CJLS':
            log(f"portal <- {c} {buf[1:3].hex(' ')}")
        if q is not None:
            self.queries.append(q.ljust(32, b'\0'))
        if self.on_command:
            self.on_command(buf)

    def activate(self):
        if self.active:
            return
        for s in self.slots:
            if s.status & 1:
                s.queued += (ADDED, READY)
        self.active = True

    def deactivate(self):
        for s in self.slots:
            if s.queued:
                s.status = s.queued[-1]
                s.queued.clear()
            s.status &= 1
        self.active = False

    def status(self):
        st = 0
        for s in reversed(self.slots):
            if s.queued:
                s.status = s.queued.popleft()
            st = st << 2 | s.status
        r = b'S' + st.to_bytes(4, 'little') + bytes([self.counter, self.active])
        self.counter = (self.counter + 1) & 0xFF
        return r.ljust(32, b'\0')

    def next_report(self):
        return self.queries.popleft() if self.queries else self.status()

    def query(self, n, block):
        if n >= 16 or block >= 64:
            return bytes(32)
        s = self.slots[n]
        if s.status & READY:
            return bytes([0x51, 0x10 | n, block]) + s.data[block * 16:block * 16 + 16]
        return bytes([0x51, 0x01, block])

    def write(self, n, block, data):
        if not 0 <= n < 16 or not 0 <= block < 64 or len(data) != 16:
            return bytes(32)
        s = self.slots[n]
        if s.writable():
            s.data[block * 16:block * 16 + 16] = data
            if s.path:
                self.save(s)
            # success even when the file failed: the game reads this slot's memory back, and a failure reply
            # makes it report a broken toy; Slot.unsaved and retry_saves take care of the file
            return bytes([0x57, 0x10 | n, block])
        return bytes([0x57, 0x01, block])

    def save(self, s, now=None):  # cv held
        """Write slot s to its file. On an OSError the progress stays in memory, marked unsaved, and retry_saves
        tries again after 1, 2, 4… s (at most 30 s). Only the first failure and the recovery are logged."""
        try:
            save_dump(s.path, s.data)
        except OSError as e:
            first, s.unsaved, s.attempt = s.unsaved is None, str(e), s.attempt + 1
            s.due = (time.monotonic() if now is None else now) + min(30, 2 ** min(s.attempt - 1, 5))
            if first:
                log(f'SAVE FAILED {s.path}: {e} (kept in memory, retrying)')
                self.notices.put(unsaved_state(s)[1])
            return False
        if s.unsaved is not None:
            log(f'saved {os.path.basename(s.path)} after {s.attempt + 1} tries')
            s.unsaved, s.attempt = None, 0
        return True

    def retry_saves(self, now=None):  # cv held; App.refresh calls it every 200 ms
        now = time.monotonic() if now is None else now
        for s in self.slots:
            if s.unsaved is not None and now >= s.due:
                self.save(s, now)

    def rescue(self, s):  # cv held
        """Last chance for slot s's unsaved progress before the slot lets go of it: its own file, else a copy in
        UNSAVED. Returns where it went, or the OSError when it went nowhere (the slot then keeps it)."""
        if self.save(s):
            return s.path
        name = figure_name(s.data)
        try:
            os.makedirs(UNSAVED, exist_ok=True)
            where = fresh_name(os.path.join(UNSAVED, os.path.splitext(os.path.basename(s.path))[0]
                                            + time.strftime(' %Y-%m-%d %H.%M.%S')))
            save_dump(where, s.data)
        except OSError as e:
            log(f'RESCUE FAILED: the progress of {name} could not be written to {s.path} ({s.unsaved}) nor to '
                f'{UNSAVED} ({e}); it stays loaded, its progress only in memory')
            return e
        log(f'SAVE FAILED {s.path}: {s.unsaved}; the unsaved progress of {name} was RESCUED to {where}')
        self.notices.put(f'Windows could not write {os.path.basename(s.path)}: {s.unsaved}.\n\nThe unsaved progress of '
                         f'{name} was saved to this file instead:\n{where}')
        s.unsaved, s.attempt = None, 0
        return where

    def rescue_unsaved(self):  # cv held; at exit
        """rescue() every slot with unsaved progress: [(figure name, where it went or the OSError)]."""
        return [(figure_name(s.data), self.rescue(s)) for s in self.slots if s.unsaved is not None]

    def load(self, data, path=None):
        """Dolphin LoadSkylander: reuse the slot this figure last sat in, else the lowest free one."""
        serial = int.from_bytes(data[0:4], 'little')
        found = None
        for i, s in enumerate(self.slots):
            if not s.occupied():
                if s.last_id == serial:
                    found = i
                    break
                if found is None:
                    found = i
        if found is not None:
            s = self.slots[found]
            s.data, s.status, s.last_id, s.path = bytearray(data), ADDED, serial, path
            s.queued += (ADDED, READY)
        return found

    def remove(self, n):
        s = self.slots[n]
        if s.unsaved is not None and isinstance(self.rescue(s), OSError):
            return False  # its progress could go nowhere: the figure stays loaded so it isn't lost
        s.path = None
        if s.occupied():
            s.status = REMOVING
            s.queued += (REMOVING, REMOVED)
            return True
        return False


# --------------------------------------------------------------------------- portal speaker


class PortalSound:
    """The portal speaker's audio. Trap Team sends it as 64-byte blocks to the OUT endpoint once 'M'
    reports an audio firmware version (the virtual portal answers 0x19, like Dolphin and Cemu): 32
    samples of 16-bit mono at 8000 Hz (Cemu src/Cafe/OS/libs/nsyshid/Skylander.cpp). Each block goes
    to the real Traptanium portal's speaker when `speaker` takes it (Mirror.play), else to the PC's
    default audio device. The user's Traptanium portal answers 'M' with version 0 all the same, but
    its speaker played a test tone at real-time pace (2026-10-10)."""

    RATE, CHUNK, MAX_QUEUED = 8000, 5 * 64, 25  # 5 blocks = 20 ms per buffer; at most 0.5 s queued

    def __init__(self, speaker=None):
        self.speaker = speaker  # block -> True when the real portal played it
        self.volume = 1.0  # set from the window's slider
        self.mode = 'portal'  # Settings: 'portal' (its speaker, else the PC), 'pc' or 'off'
        self.out, self.pending, self.partial = None, [], b''
        self.lock = threading.Lock()  # PC playback: feed() and close() run on different threads
        self.blocks = self.on_portal = self.dropped = 0
        self.since = time.monotonic()

    def open(self):
        from ctypes import wintypes as w

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [('wFormatTag', w.WORD), ('nChannels', w.WORD), ('nSamplesPerSec', w.DWORD),
                        ('nAvgBytesPerSec', w.DWORD), ('nBlockAlign', w.WORD), ('wBitsPerSample', w.WORD),
                        ('cbSize', w.WORD)]

        class WAVEHDR(ctypes.Structure):
            _fields_ = [('lpData', ctypes.c_void_p), ('dwBufferLength', w.DWORD), ('dwBytesRecorded', w.DWORD),
                        ('dwUser', ctypes.c_size_t), ('dwFlags', w.DWORD), ('dwLoops', w.DWORD),
                        ('lpNext', ctypes.c_void_p), ('reserved', ctypes.c_size_t)]

        self.WAVEHDR, winmm = WAVEHDR, ctypes.WinDLL('winmm')
        winmm.waveOutOpen.argtypes = (ctypes.POINTER(ctypes.c_void_p), w.UINT, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.c_size_t, w.DWORD)
        for f in (winmm.waveOutPrepareHeader, winmm.waveOutWrite, winmm.waveOutUnprepareHeader):
            f.argtypes = (ctypes.c_void_p, ctypes.c_void_p, w.UINT)
        winmm.waveOutReset.argtypes = winmm.waveOutClose.argtypes = (ctypes.c_void_p,)
        self.winmm = winmm
        fmt = WAVEFORMATEX(1, 1, self.RATE, self.RATE * 2, 2, 16, 0)  # PCM, mono, 16-bit
        out = ctypes.c_void_p()
        err = winmm.waveOutOpen(ctypes.byref(out), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0)  # WAVE_MAPPER: default device
        if err:
            raise OSError(f'waveOutOpen failed ({err})')
        self.out = out
        log('portal sound: playing on the PC (default audio device)')

    def feed(self, block):  # USB/IP thread, without the server lock: the real portal may take ~4 ms
        self.blocks += 1
        if self.volume != 1:  # samples are 16-bit little-endian
            samples = array.array('h', block)
            block = array.array('h', (max(-32768, min(32767, int(x * self.volume))) for x in samples)).tobytes()
        if self.mode == 'off':
            return
        if self.mode == 'portal' and self.speaker and self.speaker(block):
            self.on_portal += 1
        else:
            with self.lock:
                self.pc(block)
        if time.monotonic() - self.since >= 5:  # how fast the game sends: 250 blocks per second is real time
            log(f'portal sound: {self.blocks / (time.monotonic() - self.since):.0f} blocks/s, '
                + (f'{self.on_portal} on the portal speaker' if self.on_portal == self.blocks
                   else f'{self.blocks - self.on_portal} on the PC')
                + (f', {self.dropped} dropped (more than 0.5 s queued)' if self.dropped else ''))
            self.blocks = self.on_portal = self.dropped = 0
            self.since = time.monotonic()

    def pc(self, block):  # self.lock held
        if self.out is None:
            try:
                self.open()
            except OSError as e:
                self.out = False
                log(f'portal sound: {e}; no sound on the PC')
        if not self.out:
            return
        self.partial += block
        if len(self.partial) >= self.CHUNK:
            self.play(self.partial)
            self.partial = b''

    def close(self):
        """Stop and release the audio device. Required before this object goes away: Windows reads the
        queued buffers from Python memory while it plays them."""
        with self.lock:
            if self.out:
                self.winmm.waveOutReset(self.out)  # stops playback and marks every buffer done
                for hdr, _ in self.pending:
                    self.winmm.waveOutUnprepareHeader(self.out, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self.pending.clear()
                self.winmm.waveOutClose(self.out)
            self.out = False  # closed for good: pc() won't open it again

    def play(self, data):
        for hdr, buf in [p for p in self.pending if p[0].dwFlags & 1]:  # WHDR_DONE: hand back finished buffers
            self.winmm.waveOutUnprepareHeader(self.out, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self.pending.remove((hdr, buf))
        if len(self.pending) >= self.MAX_QUEUED:  # the game sends faster than it plays: keep the delay short
            self.dropped += len(data) // 64
            return
        buf = ctypes.create_string_buffer(data, len(data))
        hdr = self.WAVEHDR(ctypes.cast(buf, ctypes.c_void_p), len(data), 0, 0, 0, 0, None, 0)
        self.winmm.waveOutPrepareHeader(self.out, ctypes.byref(hdr), ctypes.sizeof(hdr))
        self.winmm.waveOutWrite(self.out, ctypes.byref(hdr), ctypes.sizeof(hdr))
        self.pending.append((hdr, buf))


# --------------------------------------------------------------------------- USB/IP server


def recv_exact(conn, n):
    buf = b''
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError('client closed')
        buf += chunk
    return buf


def descriptors(config):
    i = 0
    while i < len(config) and config[i]:
        yield config[i:i + config[i]]
        i += config[i]


class Server:
    def __init__(self, portal, desc):
        self.portal, self.desc = portal, desc
        self.cv = threading.Condition()  # ponytail: one lock for portal state, pending URBs and socket writes
        self.sound = None  # PortalSound: main() turns it on
        self.imported = False  # a client has the virtual portal: a second one is refused (handle)

    def serve(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:  # main() closed the listener: PortalSync is shutting down (an uncaught error here
                return       # printed a traceback while Python shut down, and Python then crashed, 2026-10-18)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def dev_info(self, with_interfaces):
        d, cfg = self.desc.device, self.desc.config
        info = (f'/portalsync/{BUSID}'.encode().ljust(256, b'\0') + BUSID.encode().ljust(32, b'\0')
                + struct.pack('>III', 1, 1, self.desc.speed)
                + struct.pack('>HHH', *struct.unpack_from('<HHH', d, 8))
                + bytes([d[4], d[5], d[6], cfg[5], d[17], cfg[4]]))
        if with_interfaces:
            info += b''.join(bytes([x[5], x[6], x[7], 0]) for x in descriptors(cfg) if x[1] == 4 and x[3] == 0)
        return info

    def handle(self, conn):
        try:
            _, code, _ = struct.unpack('>HHI', recv_exact(conn, 8))
            if code == 0x8005:  # OP_REQ_DEVLIST
                conn.sendall(struct.pack('>HHII', 0x0111, 0x0005, 0, 1) + self.dev_info(True))
            elif code == 0x8003:  # OP_REQ_IMPORT
                busid = recv_exact(conn, 32).split(b'\0')[0].decode()
                with self.cv:
                    busy = busid != BUSID or self.imported  # one portal, one host: two would share its reports
                    self.imported = self.imported or not busy
                if busy:
                    conn.sendall(struct.pack('>HHI', 0x0111, 0x0003, 1))
                    return
                try:
                    conn.sendall(struct.pack('>HHI', 0x0111, 0x0003, 0) + self.dev_info(False))
                    log('imported by', conn.getpeername())
                    self.urbs(conn)
                finally:
                    self.imported = False
        except (ConnectionError, OSError) as e:
            log('connection closed:', e)
        finally:
            conn.close()

    def urbs(self, conn):
        cv, portal = self.cv, self.portal
        pending = deque()  # (seqnum, length) of interrupt IN URBs waiting for a report
        alive = True

        def ret_submit(seq, status=0, data=b'', actual=None):  # call with cv held
            actual = len(data) if actual is None else actual
            conn.sendall(struct.pack('>IIIIIiIIII', 3, seq, 0, 0, 0, status, actual, 0, 0xFFFFFFFF, 0)
                         + bytes(8) + data)

        def pump():
            while True:
                with cv:
                    cv.wait_for(lambda: not alive or (pending and portal.queries), timeout=STATUS_PERIOD)
                    if not alive:
                        return
                    # real portal sends 'S' reports only once activated (Dolphin's 'S' comment + your portal);
                    # Trap Team on Cemu resets forever if it gets them before 'A'
                    if pending and (portal.queries or portal.active):
                        seq, n = pending.popleft()
                        report = portal.next_report()
                        if report[0] != ord('S'):
                            log(f'portal -> {chr(report[0])} {report[1:4].hex(" ")} (seq {seq}, len {n})')
                        try:
                            ret_submit(seq, data=report[:n])
                        except OSError:
                            return

        threading.Thread(target=pump, daemon=True).start()
        try:
            while True:
                h = recv_exact(conn, 48)
                cmd, seq, _, direction, ep = struct.unpack_from('>IIIII', h)
                if cmd == 2:  # USBIP_CMD_UNLINK
                    victim = struct.unpack_from('>I', h, 20)[0]
                    with cv:
                        hit = [p for p in pending if p[0] == victim]
                        for p in hit:
                            pending.remove(p)
                        log(f'UNLINK seq {victim}', 'cancelled' if hit else 'already answered')
                        conn.sendall(struct.pack('>IIIIIi', 4, seq, 0, 0, 0, -ECONNRESET if hit else 0) + bytes(24))
                    continue
                if cmd != 1:
                    raise ConnectionError(f'unknown command {cmd:#x}')
                length = struct.unpack_from('>I', h, 24)[0]
                if direction == 0 and length > 0x10000:  # a portal report is 32 bytes, a sound block 64
                    raise ConnectionError(f'{length} bytes sent to the portal')
                setup = h[40:48]
                data = recv_exact(conn, length) if direction == 0 and length else b''
                if ep != 0 and direction == 0:  # interrupt OUT carries portal audio only (Cemu/Dolphin)
                    if self.sound and len(data) == 64:
                        self.sound.feed(data)  # not under cv: the real speaker takes ~4 ms per block
                    with cv:  # answered after the portal took it, so the game sends at playback speed
                        ret_submit(seq, actual=len(data))
                    continue
                with cv:
                    if ep == 0:
                        status, reply = self.control(setup, data)
                        wlen = struct.unpack_from('<H', setup, 6)[0]
                        if direction == 1:
                            ret_submit(seq, status, reply[:min(wlen, length)])
                        else:
                            ret_submit(seq, status, actual=len(data) if status == 0 else 0)
                        cv.notify_all()
                    else:  # interrupt IN: answered by pump()
                        pending.append((seq, length))
                        cv.notify_all()
        finally:
            with cv:
                alive = False
                cv.notify_all()

    def control(self, setup, data):
        rt, req, val, idx, wlen = struct.unpack('<BBHHH', setup)
        d = self.desc
        if req == 6 and rt in (0x80, 0x81):  # GET_DESCRIPTOR
            typ, i = val >> 8, val & 0xFF
            r = {1: d.device, 2: d.config, 3: d.strings.get(i), 0x22: d.reports.get(idx)}.get(typ)
            if typ == 0x21:  # HID descriptor lives inside the config descriptor
                r = next((x for x in descriptors(d.config) if x[1] == 0x21), None)
            log(f'GET_DESCRIPTOR type={typ:#04x} index={i} len={wlen}', 'ok' if r else 'STALL')
            return (0, r) if r else (-EPIPE, b'')
        if rt == 0x21 and req == 0x09:  # HID SET_REPORT carries portal commands
            self.portal.command(data)
            return 0, b''
        if (rt, req) in ((0x00, 9), (0x01, 11), (0x02, 1), (0x23, 3), (0x21, 0x0A), (0x21, 0x0B)):
            if (rt, req) == (0x00, 9):
                log(f'SET_CONFIGURATION {val}')
            return 0, b''  # SET_CONFIGURATION/INTERFACE, CLEAR_FEATURE, port reset, SET_IDLE, SET_PROTOCOL
        if (rt, req) == (0x80, 0):
            return 0, b'\0\0'  # GET_STATUS: bus powered
        if (rt, req) == (0x80, 8):
            return 0, bytes([d.config[5]])  # GET_CONFIGURATION
        if (rt, req) == (0x81, 10):
            return 0, b'\0'  # GET_INTERFACE
        log(f'STALL control {setup.hex(" ")}')
        return -EPIPE, b''


# --------------------------------------------------------------------------- real portal


def portal_devices():
    import libusb_package
    return list(libusb_package.find(find_all=True, idVendor=VID, idProduct=PID))


class RealPortal:
    def __init__(self, dev, cancelled=lambda: False):
        self.dev = dev
        self.cancelled = cancelled  # Mirror.stop: every wait() ends at once, so a long read or restore stops within ~1 s
        # One of: a command (control transfer) or a speaker block (OUT write). While the speaker plays
        # back to back, commands time out (measured: 2 of 4 failed after 1 s); taking turns, 40 of 40
        # took at most 26 ms and the sound stayed real time (2026-10-10). Reads (IN) don't need it.
        self.io = threading.Lock()

    @classmethod
    def find(cls, vhci_bus=None):
        """First 1430:0150 device not on usbip-win2's bus, claimed so emulators can't use it."""
        import usb.util
        for dev in portal_devices():
            if dev.bus != vhci_bus:
                usb.util.claim_interface(dev, 0)  # WinUSB/libusbK: exclusive while we hold it
                return cls(dev)
        return None

    def send(self, *cmd):
        import usb.core
        for attempt in range(3):  # this portal stalls the first SET_REPORT after open now and then
            try:
                with self.io:
                    return self.dev.ctrl_transfer(0x21, 0x09, 0x0200, 0, bytes(cmd).ljust(32, b'\0'))
            except usb.core.USBError:
                if attempt == 2:
                    raise
                time.sleep(0.05)

    def wait(self, first, timeout=1.0):
        import usb.core
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.cancelled():
                raise TimeoutError('PortalSync is closing')
            try:
                r = bytes(self.dev.read(0x81, 32, timeout=100))
            except usb.core.USBTimeoutError:
                continue
            if r[0] == ord(first):
                return r
        raise TimeoutError(f'no {first!r} reply from real portal')

    def present(self, seconds=0.5):
        """Slots with a figure, OR-ed over a few status reports. The counter in byte 6 steps by 1 per
        report; when another program (an emulator) also reads the portal it steps by 2 (measured).
        It also steps by 0: the portal sends the same report again, about 1 in 120 reports and often
        twice in a row when figures are placed or lifted (measured with Wash Buckler, 2026-10-10).
        Counting those as skips made placing a Swapper look like another program."""
        bits, end, last, gaps = 0, time.monotonic() + seconds, None, 0
        while time.monotonic() < end:
            r = self.wait('S')
            bits |= int.from_bytes(r[1:5], 'little')
            gaps += last is not None and (r[5] - last) & 0xFF > 1
            last = r[5]
        if gaps >= 2:
            raise OSError('another program is reading the real portal')
        return [i for i in range(16) if bits >> (2 * i) & 1]

    def read_block_once(self, slot, block):
        for _ in range(5):
            self.send(ord('Q'), 0x10 | slot, block)
            r = self.wait('Q')
            if r[1] == 0x10 | slot and r[2] == block:
                return r[3:19]
        raise ValueError(f'slot {slot} block {block}: read failed')

    def read_block0(self, slot):
        for _ in range(10):
            d = self.read_block_once(slot, 0)
            if d[0] ^ d[1] ^ d[2] ^ d[3] == d[4] and d == self.read_block_once(slot, 0):  # UID check byte
                return d
        raise ValueError(f'slot {slot}: block 0 never read cleanly')

    def read_block(self, slot, block, ref=None):
        """This portal sometimes answers a query with the right block number but the data of the
        previously queried block (measured live: ~3% of reads, runs of 1-5 blocks). So park its buffer
        on block 0 first: a stale answer then shows up as block 0's data and is asked again."""
        ref = ref or self.read_block0(slot)
        if block == 0:
            return ref
        for _ in range(10):
            for _ in range(10):  # until the buffer provably holds block 0
                if self.read_block_once(slot, 0) == ref:
                    break
            d = self.read_block_once(slot, block)
            if d != ref:
                return d
        raise ValueError(f'slot {slot} block {block}: only stale answers')

    def read_figure(self, slot):
        """All 64 blocks, most read once. A stale answer is the data of the previously queried block, which
        here is the previous block, already read right; so only an answer equal to it needs the slow, parked
        read_block (equal data is common: runs of empty blocks). Measured on the real portal 2026-10-17, 15
        reads each identical to the parked method: a Swapper half 1.88 s -> 1.15 s (73 reads instead of 128),
        Snap Shot 1.84 s -> 1.06 s, a trap (mostly empty blocks) 1.88 s -> 1.43 s."""
        ref = self.read_block0(slot)
        got, prev, todo = {0: ref}, ref, list(range(1, 64))
        while todo:
            block = todo[0]
            if not any(prev):  # after an empty block read a sector trailer (never empty): the empty block after
                block = next((b for b in todo if b % 4 == 3), block)  # it can then be told from a stale answer
            todo.remove(block)
            d = None if not any(prev) and block % 4 != 3 else self.read_block_once(slot, block)
            if d is None or d == prev:
                d = self.read_block(slot, block, ref)
            got[block] = prev = d
        return b''.join(got[b] for b in range(64))

    def write_block(self, slot, block, data):
        self.send(ord('W'), 0x10 | slot, block, *data)
        if self.wait('W')[2] != block:  # Dolphin: the reply echoes the block in byte 3
            raise ValueError(f'slot {slot} block {block}: write not acknowledged')


class Mirror:
    """Holds the real portal and mirrors its figures into free virtual slots.

    Lifting a figure empties its virtual slot. Unplugging the real portal, or another program
    taking it, keeps the copied figures loaded: that is how Dolphin and RPCS3 get your real
    figures, since they must never see the real portal (they open it too, see the module docstring).
    """

    WRITE_ATTEMPTS = 3
    RETRY_DELAY = 0.25
    STOP_TIMEOUT = 10  # s stop() waits for the Mirror thread; a cancelled read ends within ~1 s

    def __init__(self, server, vhci_bus):
        self.server, self.vhci_bus = server, vhci_bus
        self.real = None
        self.busy = None  # (bus, address) of a real portal another program is using; left alone until unplugged
        self.slots = {}  # real slot -> (virtual slot, mirror file, uid)
        self.kept = {}  # uid -> (virtual slot, mirror file): copies kept while the real portal is away
        self.fresh = False  # first scan after claiming decides which kept copies were lifted meanwhile
        self.failed = set()  # real slots that would not read; retried after the figure is lifted
        self.jobs = queue.Queue()  # real-portal work queued by game commands (write-back, lights)
        self.write_back = False  # UI checkbox, default off; change it with set_write_back()
        self.write_epoch = 0  # disabling cancels automatic jobs, including those already in the queue
        self.retries = {}  # (uid, block) -> failed automatic write, retained if retries are exhausted
        self.backed = set()  # uids seen with a backup in dumps/ (queue_block)
        self.known = {}  # real slot -> bytearray: what the real figure holds (read on placement, updated by writes)
        self.left = {}  # uid -> what the real figure held when it was lifted (see place())
        self.offers = queue.Queue()  # archived saved copies the window offers to restore (see add())
        self.notices = queue.Queue()  # messages the window shows as a pop-up (see lost())
        self.repairs = queue.Queue()  # uids of damaged figures just placed; the window offers to repair them
        self.finished = queue.Queue()  # restore jobs that ended (see restore_job); the window reports them
        self.speaker = False  # the claimed real portal is a Traptanium portal (see poll), which has a speaker
        self.lights = True  # Settings: the real portal's lights follow the game
        self.audio_lock = threading.Lock()  # play() writes from the USB/IP thread; release() closes the handle
        self.present = set()  # real slots with a figure on them, from the last poll
        self.stopping = False  # stop() sets it at exit: no new work, reads end (RealPortal.cancelled), run() ends
        self.thread = None  # main() starts run() in it
        # uid -> (before-restore snapshot, what the figure held when it stopped) of an incomplete restore: the
        # snapshot stays a backup (place(), main()), also after a restart (keep_unfinished)
        self.unfinished = unfinished_restores()
        self.restoring = None  # the restore job being written now (App.close asks first)
        self.state = 'real portal: looking'
        server.portal.on_command = self.on_command

    def run(self):
        import traceback
        last = None
        while not self.stopping:
            try:
                self.poll()
            except Exception as e:  # OSError: unplugged, taken by another program, or any USB error
                if self.stopping:
                    break  # the cancelled read, not a lost portal; stop() lets go of it
                if not isinstance(e, OSError) and traceback.format_exc() != last:  # a bug or odd reply: the thread
                    last = traceback.format_exc()  # lives on and claims the portal again (logged once)
                    log(f'real portal thread: unexpected error, handled like a lost portal:\n{last}')
                try:
                    self.lost(e)
                except Exception:  # e.g. pyusb's NoBackendError in portal_devices()
                    log(f'real portal thread: {traceback.format_exc()}')
                time.sleep(1)

    def lost(self, e):
        """The real portal stopped working: let it go, and say why and what to do."""
        dev = self.real.dev if self.real else None
        self.release()
        present = [(d.bus, d.address) for d in portal_devices()]
        # a timeout is the portal not answering (a figure moved, a hiccup), not another program:
        # claim it again instead of waiting for an unplug. pyusb's own timeout (Errno 10060) counts too.
        timeout = isinstance(e, TimeoutError) or type(e).__name__ == 'USBTimeoutError'
        if dev is not None and not timeout and (dev.bus, dev.address) in present:
            self.busy = (dev.bus, dev.address)
        if self.busy not in present:
            self.busy = None
        who = ', '.join(sorted(set(RUNNING_EMULATORS.values())))
        if self.busy and who:  # the emulator booted its game before PortalSync, so the game took the real portal
            state = f'real portal: in use by {who} - see the pop-up ({e})'
            if state != self.state:
                self.notices.put(f"{who} has the real portal: its game was started before PortalSync, so the game "
                                 "can't see PortalSync's portal.\n\n1. Stop the game.\n2. Unplug the real portal and "
                                 "plug it back in.\n3. Start the game again.\n\nNext time, start PortalSync first.")
        elif self.busy:
            state = f'real portal: in use by another program - unplug it to free it ({e})'
        elif dev is not None and (dev.bus, dev.address) in present:
            state = f'real portal: lost ({e}); claiming it again'
        else:
            state = f'real portal: unplugged ({e})'
        if state != self.state:
            log(state + (f'; {len(self.kept)} copied figure(s) stay loaded' if self.kept else ''))
        self.state = state

    def poll(self):
        if self.real is None:
            import usb.util
            devs = [(d.bus, d.address, d) for d in portal_devices() if d.bus != self.vhci_bus]
            if self.busy not in [d[:2] for d in devs]:
                self.busy = None  # the portal another program had was unplugged
            devs = [d for d in devs if d[:2] != self.busy]
            if not devs:
                if not self.busy:
                    self.state = 'real portal: not plugged in'
                time.sleep(1)
                return
            self.busy = devs[0][:2]  # until the handshake works
            usb.util.claim_interface(devs[0][2], 0)
            self.real = RealPortal(devs[0][2], lambda: self.stopping)
            self.real.send(ord('R'))
            r = self.real.wait('R')
            self.real.send(ord('A'), 1)
            self.real.wait('A')
            self.busy, self.fresh = None, True
            # 52 02 18 is the Traptanium portal (the user's, whose speaker played a test tone; RPCS3's
            # emulated Traptanium portal answers the same). Its 'M' version reads 0, so it can't be used.
            self.speaker = r[1:3] == b'\x02\x18'
            self.state = 'real portal: claimed' + (' (Traptanium: portal sound plays on its speaker)' if self.speaker else '')
            log(self.state)
        present = self.present = set(self.real.present(0.2))  # real slots with a figure (portal test)
        self.failed &= present
        for i in sorted(present - self.slots.keys() - self.failed):
            self.add(i)
        for i in self.slots.keys() - present:
            self.remove(i)
        if self.fresh:
            with self.server.cv:
                for uid, (v, path) in self.kept.items():
                    if self.server.portal.slots[v].path == path:
                        self.server.portal.remove(v)
                        log(f'{uid} not on the real portal any more: virtual slot {v + 1} emptied')
                self.kept.clear()
            self.fresh = False
        self.run_jobs()

    def add(self, i):
        try:
            data = self.real.read_figure(i)
        except (ValueError, TimeoutError) as e:  # figure moved mid-read
            log(f'real slot {i}: {e}; lift and replace the figure to retry')
            self.failed.add(i)
            return
        uid = data[:4].hex()
        try:
            self.place(i, uid, data)
        except OSError as e:  # a file (locked by OneDrive, antivirus...), not a lost portal: no USB call in place()
            log(f'real slot {i}: {uid} not copied: {e}; lift and replace the figure to retry')
            self.failed.add(i)

    def place(self, i, uid, data):
        """Back up a figure just read from real slot i and put it in the virtual portal."""
        os.makedirs(DUMPS, exist_ok=True)
        figure = data
        if not has_backup(uid):
            save_dump(dump_path(data, 'original'), data)
            log('backed up', os.path.basename(dump_path(data, 'original')))
        path = dump_path(data, 'current')  # game writes land here (and on the figure if write-back is on)
        with self.server.cv:
            own = {(x, p) for x, p, _ in self.slots.values()} | {self.kept.get(uid)}  # the Mirror's own copies
            for n, s in enumerate(self.server.portal.slots):  # the same figure loaded from a file: the real one
                if s.path and bytes(s.data[:4]).hex() == uid and (n, s.path) not in own:  # takes its place
                    name = os.path.basename(s.path)
                    self.server.portal.remove(n)
                    if s.path:  # Portal.remove kept it loaded: its unsaved progress could go nowhere
                        raise OSError(f'its copy from {name} is loaded and could not be saved')
                    log(f'real slot {i}: {uid} was loaded from {name}; the real figure takes its place')
            self.known[i] = bytearray(data)  # what the real figure holds right now
            v, kept_path = self.kept.pop(uid, (None, None))
            # not same: it was played elsewhere while away. Never sync over it: the path below keeps the game copy
            # as a saved backup and offers it
            same = v is not None and same_lineage(data, self.left.get(uid), self.server.portal.slots[v].data)
            if v is not None and not same and self.server.portal.slots[v].path == kept_path:
                self.server.portal.remove(v)
                if self.server.portal.slots[v].path == kept_path:  # kept loaded: its unsaved progress could go nowhere.
                    self.known.pop(i, None)  # Never take it for this figure: write-back would mix two saves on it
                    raise OSError(f'its copy from {os.path.basename(kept_path)} is loaded and could not be saved')
            if v is not None and self.server.portal.slots[v].path == kept_path:
                self.slots[i] = (v, path, uid)
                n = self.queue_sync(i) if self.write_back and same else 0
                changed = sum(self.server.portal.slots[v].data[b * 16:b * 16 + 16] != data[b * 16:b * 16 + 16]
                              for b in range(64))
                log(f'real slot {i}: {uid} back, still in virtual slot {v + 1}'
                    + (f'; writing {n} block(s) saved while unplugged to the real figure' if n
                       else f'; {changed} block(s) saved while unplugged are only in {os.path.basename(path)}'
                       if changed else ''))
                return
        offer = catch_up = None
        prune = uid not in self.unfinished  # after an incomplete restore both backups stay, until one completes
        if os.path.exists(path):
            with open(path, 'rb') as f:
                previous = f.read()
            bad = damaged(path)  # a 0-byte or stray file too (power loss): figure_info needs 1024 bytes
            what = placed_copy(data, self.left.get(uid), previous, self.write_back, bad)
            if what == 'catch up':
                catch_up = data = previous
            elif what != 'same':  # progress the real figure does not have: keep it, never overwrite
                old = stamped(data, 'saved')
                os.replace(path, old)
                log(f'{os.path.basename(path)} differed from the real figure; kept as {os.path.basename(old)}')
                if bad:  # never offer to write a save the game would refuse
                    log(f'{os.path.basename(old)}: its newest save is damaged, so it is not offered for restore')
                    if prune:
                        keep_one_backup(uid)  # keeps an intact backup if there is one
                elif what == 'offer':
                    offer = old
        save_dump(path, data)
        with self.server.cv:
            v = self.server.portal.load(data, path)
            if v is not None:
                self.slots[i] = (v, path, uid)
                n = self.queue_sync(i) if catch_up else 0
        if v is None:
            log(f'real slot {i}: virtual portal full')
            self.failed.add(i)
            return
        log(f'real slot {i} -> virtual slot {v + 1}: {uid}'
            + (f'; writing {n} block(s) the game saved that did not reach the figure' if n else ''))
        if not catch_up and figure_info(figure).damaged:  # a half-written save the catch-up is finishing is no damage
            name = figure_name(figure)
            log(f'real slot {i}: the save on {name} ({uid}) is damaged; the game will say "A toy on the portal has a problem"')
            self.repairs.put(uid)  # the window offers a repair, which keeps the progress, instead of a backup
            if offer and prune:
                keep_one_backup(uid, keep=offer)  # still the figure's backup
            offer = None
        if offer:
            if prune:
                keep_one_backup(uid, keep=offer)
            self.offers.put(offer)  # figure registered: the window asks whether to write the copy to it

    def remove(self, i):
        with self.server.cv:
            v, path, uid = self.slots.pop(i)
            self.clear_retries(uid)
            held = self.known.pop(i, None)
            if held is not None:
                self.left[uid] = bytes(held)
            if self.server.portal.slots[v].path == path:  # skip if the user already unloaded it
                self.server.portal.remove(v)
        log(f'real slot {i} lifted: virtual slot {v + 1} emptied')

    def release(self):
        with self.server.cv:
            self.write_epoch += 1
            self.retries.clear()
            for i, (v, path, uid) in self.slots.items():
                self.kept[uid] = (v, path)
                if i in self.known:  # like remove(): place() tells a figure played elsewhere meanwhile
                    self.left[uid] = bytes(self.known[i])
            self.slots.clear()
            self.known.clear()
        self.cancel_pending_restores('the real portal was unplugged or lost')  # the window says so
        dropped = 0
        while not self.jobs.empty():
            self.jobs.get_nowait()
            dropped += 1
        if dropped:
            log(f'{dropped} queued real-portal command(s) dropped (portal gone; saves stay in the current copy)')
        with self.audio_lock:  # no speaker write may be running while the handle closes
            if self.real:
                import usb.util
                try:
                    usb.util.dispose_resources(self.real.dev)
                except Exception:
                    pass
            self.real, self.speaker, self.present = None, False, set()

    def play(self, block):  # USB/IP thread
        """Write a 64-byte portal-sound block to the real portal's speaker (OUT endpoint 0x02). It takes
        about 4 ms, the block's playing time, which paces the game. False when there is no speaker."""
        with self.audio_lock:
            if not self.speaker:
                return False
            try:
                with self.real.io:  # a waiting command goes first: it waits for at most this one block
                    self.real.dev.write(0x02, block, timeout=100)
                return True
            except Exception as e:  # usb.core.USBError, or the device going away
                self.speaker = False  # until the portal is claimed again
                log(f'portal speaker: {e}; portal sound plays on the PC until the portal is claimed again')
                return False

    def on_command(self, buf):  # server thread, cv held: only queue work here
        if self.stopping:
            return
        c = chr(buf[0])
        if c in 'CJLM' and self.real and (c == 'M' or self.lights):  # lights, speaker on/off ('M'): like the game
            self.jobs.put(('raw', buf))
        elif c == 'W' and self.write_back:
            n, block = buf[1] & 0xF, buf[2]
            s = self.server.portal.slots[n]
            real = next((i for i, (v, path, uid) in self.slots.items() if v == n and s.path == path), None)
            if real is not None and s.writable():  # else: not a figure on the connected real portal, or refused
                self.queue_block(real, block, bytes(buf[3:19]))

    def queue_block(self, i, block, data):  # cv held
        uid = self.slots[i][2]
        if not 1 <= block < 64 or block % 4 == 3 or len(data) != 16:
            return log(f'write-back {uid} block {block:#04x}: refused (invalid data block)')
        if uid not in self.backed:  # looked up once per figure, not for every block the game saves
            if not has_backup(uid):
                return log(f'write-back {uid}: no backup in dumps/, not written')
            self.backed.add(uid)
        self.retries.pop((uid, block), None)  # a new save supersedes any older retry
        self.jobs.put(('write', i, block, bytes(data), uid, self.write_epoch))

    def queue_sync(self, i):  # cv held
        """Queue every data block where the game's copy differs from the real figure. Write-back only
        forwards new writes, so saves made earlier (before ticking the box, or while unplugged) would
        otherwise leave a half-updated save area on the figure."""
        v = self.slots[i][0]
        game, real = self.server.portal.slots[v].data, self.known.get(i)
        blocks = changed_blocks(game, real) if real is not None else []
        for b in blocks:
            self.queue_block(i, b, bytes(game[b * 16:b * 16 + 16]))
        return len(blocks)

    def unsynced(self, uid):
        """How many data blocks the game saved for figure uid that are not on the real figure: write-back is off, or
        still writing. Anything written onto the figure now (restore, edit, repair, reset) sets that progress aside.
        ponytail: only the copy loaded in the virtual portal is looked at, not an unloaded current.sky."""
        with self.server.cv:
            return next((len(changed_blocks(self.server.portal.slots[v].data, self.known[i]))
                         for i, (v, path, u) in self.slots.items()
                         if u == uid and i in self.known and self.server.portal.slots[v].path == path), 0)

    def figure_data(self, uid):
        """What the figure uid on the real portal holds (read on placement, updated by writes), or None."""
        with self.server.cv:
            return next((bytes(self.known[i]) for i, s in self.slots.items() if s[2] == uid and i in self.known), None)

    def compare(self, path):
        """(uid, data blocks that differ from that figure on the real portal), or None when the file is
        no figure dump or its figure is not on the real portal."""
        with open(path, 'rb') as f:
            data = f.read()
        if len(data) != 1024:
            return None
        uid = data[:4].hex()
        with self.server.cv:
            real = next((self.known[i] for i, s in self.slots.items() if s[2] == uid and i in self.known), None)
        return (uid, len(changed_blocks(data, real))) if real is not None else None

    def saved_copies(self):
        """The backups of figures now on the real portal (one per figure, see keep_one_backup), as
        (path, 'Zook (86bc1263)', 'saved 2026-10-10 12:57:04', data blocks that differ from the figure)."""
        found = []
        for paths in backups().values():
            for path in reversed(paths):  # newest first
                r = self.compare(path)
                if r:
                    label, what = os.path.basename(path)[:-4].split(') - ', 1)
                    found.append((path, label + ')', re.sub(r'(\d\d)\.(\d\d)\.(\d\d)', r'\1:\2:\3', what), r[1]))
        return found

    def restore(self, path):
        """Check a saved copy and queue writing it onto its figure on the real portal. The Mirror thread
        does the work in restore_now(), after any game writes queued before it. Returns the figure's uid."""
        with open(path, 'rb') as f:
            data = f.read()
        if len(data) != 1024:
            raise ValueError(f'{os.path.basename(path)} is {len(data)} bytes, a .sky dump is 1024')
        uid = data[:4].hex()
        with self.server.cv:
            if not any(s[2] == uid for s in self.slots.values()):
                raise ValueError(f'figure {uid} is not on the real portal')
        if not has_backup(uid):
            raise ValueError(f'figure {uid} has no backup in dumps/, so it is not written')
        return self.restore_job(uid, data, os.path.basename(path))

    def restore_job(self, uid, data, name, snapshot=None):
        """Queue writing data onto figure uid; returns the job, which goes on self.finished when it ends:
        state 'completed', 'incomplete' (written of total blocks verified) or 'cancelled' (message says why).
        A retry passes the first job's snapshot, so a half-written figure never becomes the backup."""
        job = SimpleNamespace(uid=uid, data=data, name=name, state='queued', written=0, total=0,
                              snapshot=snapshot, message='', done=None)  # done: the window's text for success
        with self.server.cv:  # stop() sets stopping under cv, then empties the queue
            if self.stopping:
                raise ValueError('PortalSync is closing')
            self.jobs.put(('restore', job))
        return job

    def write_image(self, uid, make, what):
        """Queue writing make(what the figure holds) onto figure uid on the real portal, like a restore: what
        the figure held becomes its backup first, every block is verified, and the game gets the result."""
        held = self.figure_data(uid)
        if held is None:
            raise ValueError(f'figure {uid} is not on the real portal')
        if not has_backup(uid):
            raise ValueError(f'figure {uid} has no backup in dumps/, so it is not written')
        return self.restore_job(uid, make(held), what)

    def reset(self, uid):
        """Wipe the progress on figure uid: its save blocks (8-63, not the sector trailers) become empty, as on
        a figure fresh out of the box."""
        return self.write_image(uid, lambda held: bytes(held[:128]) + b''.join(
            bytes(held[b * 16:b * 16 + 16]) if b % 4 == 3 else bytes(16) for b in range(8, 64)), 'an empty save (reset)')

    def cancel_pending_restores(self, reason):
        """Cancel the restore jobs still queued (shutdown, portal lost); other jobs stay queued in order."""
        for job in self.take_jobs():  # ponytail: a job queued during the drain lands before these; current_write drops stale data
            if job[0] == 'restore':
                job[1].message = reason
                self.finish(job[1])
            else:
                self.jobs.put(job)

    def take_jobs(self):
        """Empty the job queue and return what was in it; safe while the Mirror thread takes jobs too."""
        taken = []
        while True:
            try:
                taken.append(self.jobs.get_nowait())
            except queue.Empty:
                return taken

    def stop(self):
        """At exit: refuse new work, cancel queued jobs, end a running read (RealPortal.cancelled) and wait for the
        Mirror thread. The USB handle is let go only once that thread really ended: disposing it under a running
        read crashed Python. Never call with cv held. True when the thread ended."""
        with self.server.cv:
            self.stopping = True  # on_command, restore_job (so restore, write_image) refuse work from now on
        self.cancel_pending_restores('PortalSync is closing')
        writes = sum(job[0] == 'write' for job in self.take_jobs())
        with self.server.cv:
            writes += sum(r.attempt < self.WRITE_ATTEMPTS for r in self.retries.values())
        if writes:
            log(f'{writes} game save block(s) not written to the real figure (PortalSync is closing); '
                'the progress is in the current .sky copy')
        if self.thread:
            self.thread.join(self.STOP_TIMEOUT)
        if self.thread and self.thread.is_alive():
            log(f'the real portal thread did NOT stop within {self.STOP_TIMEOUT} s: its USB handle is left for '
                'Windows to close when PortalSync exits')
            return False
        self.release()
        return True

    def finish(self, job):
        """End a restore job and hand it to the window: a message means it stopped early."""
        if job.message:
            job.state = 'incomplete' if job.written else 'cancelled'
        else:
            job.state = 'completed' if job.written == job.total else 'incomplete'
        if job.state == 'incomplete' and job.snapshot:  # half-written figure: its snapshot stays a backup (place())
            self.unfinished[job.uid] = (job.snapshot, self.figure_data(job.uid))
            self.keep_unfinished()
        elif job.state == 'completed' and self.unfinished.pop(job.uid, None):
            self.keep_unfinished()
        log(f'restore {job.uid} from {job.name}: {job.state}, {job.written} of {job.total} block(s) written and verified'
            + (f' ({job.message})' if job.message else ''))
        self.finished.put(job)

    def keep_unfinished(self):
        """Write self.unfinished for the next start: closing mid-restore must not prune its snapshot then."""
        try:
            os.makedirs(os.path.dirname(UNFINISHED), exist_ok=True)
            save_dump(UNFINISHED, json.dumps({uid: [os.path.basename(path), held and held.hex()]
                                              for uid, (path, held) in self.unfinished.items()}).encode())
        except OSError as e:
            log(f'{UNFINISHED} not written ({e}): after a restart the unfinished restore\'s backup may be pruned')

    def restore_running(self):
        """True while a restore job is queued or being written: closing now would leave a figure half-written."""
        with self.jobs.mutex:
            return self.restoring is not None or any(job[0] == 'restore' for job in self.jobs.queue)

    def holds(self, i, uid):  # Mirror thread
        try:
            return self.real.read_block(i, 0)[:4].hex() == uid
        except (ValueError, TimeoutError):  # lifted, or not answering: never write on a guess
            return False

    def restore_now(self, job):  # Mirror thread
        """Write a saved copy onto its figure, data blocks only, each verified and retried. First: save what
        the figure really holds (read now) as '... - before restore <time>.sky', which becomes the figure's
        one backup (older ones, and a game copy with progress the figure lacks, go to the Recycle Bin),
        and give the game the restored data (the figure is lifted and placed again in the virtual portal
        so the game reads it)."""
        uid, data, job.state = job.uid, job.data, 'running'
        i = next((i for i, s in self.slots.items() if s[2] == uid), None)
        if i is None:
            job.message = 'the figure left the real portal'
            return self.finish(job)
        held = self.real.read_figure(i)
        if held[:4].hex() != uid:
            job.message = f'another figure is in real slot {i}'
            return self.finish(job)
        try:  # files only in here: an OSError is a file problem, not a lost portal
            snapshot, halfway = self.unfinished.get(uid, (None, None))
            if job.snapshot is None and halfway == held:  # still exactly as an incomplete one left it: its snapshot
                job.snapshot = snapshot  # is what the figure held; any other state is saved now
            if job.snapshot is None:  # a retry keeps the first one: the figure is half-written now
                job.snapshot = stamped(held, 'before restore')
                save_dump(job.snapshot, held)
            snapshot = job.snapshot
            with self.server.cv:
                v, mirror, _ = self.slots[i]
                portal = self.server.portal
                game = portal.slots[v]
                here = game.path == mirror
                if not here and all(s.occupied() for s in portal.slots):
                    job.message = 'the virtual portal is full'
                    return self.finish(job)
                copy = bytes(game.data) if here else None
                if not here and os.path.exists(mirror):  # unloaded: its progress is in the file save_dump replaces
                    with open(mirror, 'rb') as f:
                        copy = f.read()
                if copy is not None and copy != data and (len(copy) != 1024 or changed_blocks(copy, held)):
                    kept = stamped(held, 'saved')
                    save_dump(kept, copy)  # unsynced game progress: recoverable from the Recycle Bin
                    log(f'restore {uid}: the game copy had progress the figure lacks; saved as {os.path.basename(kept)}')
                save_dump(mirror, data)
                if here:  # the restored file supersedes unsaved game bytes (kept above): remove() must not
                    game.unsaved, game.attempt = None, 0  # rescue them over it, nor keep the slot loaded
                    portal.remove(v)
                self.known[i] = bytearray(held)
                self.slots[i] = (portal.load(data, mirror), mirror, uid)
        except OSError as e:
            job.message = f'{e}'
            return self.finish(job)
        blocks = changed_blocks(data, held)
        job.total = len(blocks)
        for b in blocks:
            for attempt in range(1, self.WRITE_ATTEMPTS + 1):
                # ponytail: the backoff sleeps in the Mirror thread (polls pause), fine for a few seconds of retries
                if self.write_verified(i, b, data[b * 16:b * 16 + 16], uid, 'restore'):
                    job.written += 1
                    break
                if self.stopping:  # first: a cancelled read also fails holds()
                    job.message = 'PortalSync is closing'
                elif not self.holds(i, uid):
                    job.message = f'the figure in real slot {i} was lifted or replaced'
                if job.message or attempt == self.WRITE_ATTEMPTS:
                    break
                time.sleep(self.RETRY_DELAY * 2 ** (attempt - 1))
            if job.message:
                break
        log(f'restore {uid}: the figure held {os.path.basename(snapshot)} before')
        keep_one_backup(uid, keep=None if damaged(snapshot) else snapshot)  # never an intact backup for a damaged one
        self.finish(job)

    def write_verified(self, i, block, data, uid, what='write-back'):  # Mirror thread
        """Write one data block to the figure in real slot i if it is still uid; True if it reads back equal."""
        if not 1 <= block < 64 or block % 4 == 3 or len(data) != 16:
            log(f'{what} {uid} block {block:#04x}: refused (invalid data block)')
            return False
        try:
            if self.real.read_block(i, 0)[:4].hex() != uid:  # figure swapped since the write was queued
                log(f'{what} {uid} block {block:#04x}: figure in real slot {i} changed, not written')
                return False
            self.real.write_block(i, block, data)
            ok = self.real.read_block(i, block) == data
        except (ValueError, TimeoutError) as e:  # the figure was lifted mid-write (Swappers, 2026-10-10)
            ok = False
            log(f'{what} {uid} block {block:#04x}: {e}')
        if ok and i in self.known:
            with self.server.cv:
                self.known[i][block * 16:block * 16 + 16] = data
        log(f'{what} {uid} block {block:#04x}: ' + ('verified' if ok else 'FAILED - real figure may differ'))
        return ok

    def set_write_back(self, on):
        with self.server.cv:
            if not on:
                self.write_epoch += 1
                self.retries.clear()
            self.write_back = on
            return sum(self.queue_sync(i) for i in self.slots) if on else 0

    def clear_retries(self, uid):  # cv held
        for key in [key for key in self.retries if key[0] == uid]:
            del self.retries[key]

    def current_write(self, i, block, data, uid, epoch):  # cv held
        if not self.write_back or epoch != self.write_epoch or i not in self.slots:
            return False
        v, path, current_uid = self.slots[i]
        game = self.server.portal.slots[v]
        return (current_uid == uid and game.path == path and game.occupied()
                and game.data[block * 16:block * 16 + 16] == data)

    def run_write(self, args, attempt=1):  # Mirror thread; never hold cv during hardware I/O
        i, block, data, uid, epoch = args
        key = (uid, block)
        with self.server.cv:
            if not self.current_write(*args):
                self.retries.pop(key, None)
                return
        ok = self.write_verified(i, block, data, uid)
        with self.server.cv:
            if ok or not self.current_write(*args):
                self.retries.pop(key, None)
                return
            due = time.monotonic() + self.RETRY_DELAY * 2 ** (attempt - 1)
            self.retries[key] = SimpleNamespace(args=args, attempt=attempt, due=due)
            if attempt == self.WRITE_ATTEMPTS:
                self.notices.put(f'Figure {uid}: block {block:#04x} could not be saved after {attempt} attempts. '
                                 'Its latest progress is in the current .sky copy. Check the portal, then turn '
                                 'write-back off and on to retry, or lift and replace the figure.')

    def sync_status(self):
        with self.server.cv:
            failed = sum(r.attempt >= self.WRITE_ATTEMPTS for r in self.retries.values())
            pending = len(self.retries) - failed
        return (f' · retrying {pending} save block(s)' if pending else '') + (f' · {failed} save block(s) FAILED' if failed else '')

    def run_jobs(self):
        while not self.stopping:  # stop() reports what is left
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                break
            if job[0] == 'raw':
                self.real.send(*job[1])
            elif job[0] == 'restore':
                with self.server.cv:
                    self.clear_retries(job[1].uid)  # explicit restore supersedes older automatic retries
                self.restoring = job[1]
                try:
                    self.restore_now(job[1])
                except (ValueError, TimeoutError) as e:  # figure moved mid-read
                    if job[1].state == 'running':
                        job[1].message = f'{e}'
                        self.finish(job[1])
                except Exception as e:  # portal lost (or a bug): run() takes over, the window still hears how far it got
                    if job[1].state == 'running':
                        job[1].message = f'the real portal stopped answering ({e})'
                        self.finish(job[1])
                    raise
                finally:
                    self.restoring = None
            else:
                self.run_write(job[1:])
        if self.stopping:
            return
        with self.server.cv:
            due = [(key, r) for key, r in self.retries.items()
                   if r.attempt < self.WRITE_ATTEMPTS and r.due <= time.monotonic()]
        for key, retry in due:
            with self.server.cv:
                if self.retries.get(key) is not retry:
                    continue
            self.run_write(retry.args, retry.attempt + 1)


def capture():
    rp = RealPortal.find()
    if rp is None:
        raise SystemExit('Real portal not found.')
    dev = rp.dev

    def get(val, idx, n, rt=0x80):
        return bytes(dev.ctrl_transfer(rt, 6, val, idx, n))

    device = get(0x0100, 0, 18)
    config = get(0x0200, 0, struct.unpack_from('<H', get(0x0200, 0, 9), 2)[0])
    langs = get(0x0300, 0, 255)
    lang = struct.unpack_from('<H', langs, 2)[0]
    idx, reports, iface = set(device[14:17]), {}, 0
    for x in descriptors(config):
        if x[1] == 2:
            idx.add(x[6])
        elif x[1] == 4:
            iface = x[2]
            idx.add(x[8])
        elif x[1] == 0x21 and x[6] == 0x22:
            reports[iface] = get(0x2200, iface, struct.unpack_from('<H', x, 7)[0], 0x81)
    strings = {0: langs, **{i: get(0x0300 | i, lang, 255) for i in sorted(idx - {0})}}
    rp.send(ord('R'))
    r_reply = rp.wait('R')
    out = {'speed': dev.speed, 'device': device.hex(), 'config': config.hex(),
           'strings': {i: s.hex() for i, s in strings.items()},
           'reports': {i: r.hex() for i, r in reports.items()}, 'r_reply': r_reply.hex()}
    with open(DESC_FILE, 'w') as f:
        json.dump(out, f, indent=1)
    log('saved', DESC_FILE)
    for k, v in out.items():
        log(f'  {k}: {v}')

    rp.send(ord('A'), 1)
    log('A reply:', rp.wait('A').hex(' '))
    os.makedirs(DUMPS, exist_ok=True)
    rename_old_dumps()
    for slot in rp.present():
        data = rp.read_figure(slot)
        path = dump_path(data, 'original')
        if os.path.exists(path):
            with open(path, 'rb') as f:
                log(f'slot {slot}: {path} exists, kept (identical: {f.read() == data})')
        else:
            save_dump(path, data)
            log(f'slot {slot}: backed up to {path}')
    rp.send(ord('A'), 0)


# --------------------------------------------------------------------------- main


def load_desc():
    with open(DESC_FILE) as f:
        j = json.load(f)
    return SimpleNamespace(speed=j['speed'], device=bytes.fromhex(j['device']), config=bytes.fromhex(j['config']),
                           strings={int(i): bytes.fromhex(s) for i, s in j['strings'].items()},
                           reports={int(i): bytes.fromhex(r) for i, r in j['reports'].items()},
                           r_reply=bytes.fromhex(j['r_reply']))


def inject(pid, dll):
    """Load dll into process pid by running LoadLibraryW there on a remote thread. True if it loaded."""
    from ctypes import wintypes as w
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.restype = w.HANDLE
    k.VirtualAllocEx.restype = ctypes.c_void_p
    k.VirtualAllocEx.argtypes = (w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, w.DWORD, w.DWORD)
    k.WriteProcessMemory.argtypes = (w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
    k.GetModuleHandleW.restype = w.HMODULE
    k.GetProcAddress.restype = ctypes.c_void_p
    k.GetProcAddress.argtypes = (w.HMODULE, ctypes.c_char_p)
    k.CreateRemoteThread.restype = w.HANDLE
    k.CreateRemoteThread.argtypes = (w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
                                     w.DWORD, ctypes.c_void_p)
    k.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    k.GetExitCodeThread.argtypes = (w.HANDLE, ctypes.POINTER(w.DWORD))
    k.VirtualFreeEx.argtypes = (w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, w.DWORD)
    k.CloseHandle.argtypes = (w.HANDLE,)
    proc = k.OpenProcess(0x043A, False, pid)  # CREATE_THREAD | QUERY_INFORMATION | VM_OPERATION/READ/WRITE
    if not proc:
        raise ctypes.WinError(ctypes.get_last_error())
    path = ctypes.create_unicode_buffer(dll)
    mem = k.VirtualAllocEx(proc, None, ctypes.sizeof(path), 0x3000, 0x04)  # MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE
    done = False
    try:
        if not mem or not k.WriteProcessMemory(proc, mem, path, ctypes.sizeof(path), None):
            raise ctypes.WinError(ctypes.get_last_error())
        # kernel32 is mapped at the same address in every process until reboot
        load = k.GetProcAddress(k.GetModuleHandleW('kernel32'), b'LoadLibraryW')
        thread = k.CreateRemoteThread(proc, None, 0, load, mem, 0, None)
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        done = k.WaitForSingleObject(thread, 10000) == 0
        code = w.DWORD()
        k.GetExitCodeThread(thread, ctypes.byref(code))
        k.CloseHandle(thread)
        return done and code.value != 0  # low 32 bits of the module handle; 0 = LoadLibraryW failed
    finally:
        if mem and done:  # never free the path while LoadLibraryW may still be reading it
            k.VirtualFreeEx(proc, mem, 0, 0x8000)
        k.CloseHandle(proc)


def processes():
    """[(exe name, pid as text)] of the running processes, from a Toolhelp snapshot (tasklist started a program
    every second)."""
    from ctypes import wintypes as w

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('th32ProcessID', w.DWORD),
                    ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', w.DWORD), ('cntThreads', w.DWORD),
                    ('th32ParentProcessID', w.DWORD), ('pcPriClassBase', w.LONG), ('dwFlags', w.DWORD),
                    ('szExeFile', w.WCHAR * 260)]
    k = ctypes.WinDLL('kernel32')
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = (w.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
    k.CloseHandle.argtypes = (w.HANDLE,)
    snap = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, w.HANDLE(-1).value):
        return []
    entry, found = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W)), []
    more = k.Process32FirstW(snap, ctypes.byref(entry))
    while more:
        found.append((entry.szExeFile, str(entry.th32ProcessID)))
        more = k.Process32NextW(snap, ctypes.byref(entry))
    k.CloseHandle(snap)
    return found


def watch_emulators():
    """Load portal_hide.dll into every emulator in HIDE_FROM running while PortalSync runs, before it boots a game."""
    seen, tries = set(), {}
    while True:
        rows = [r for r in processes() if r[0].lower() in HIDE_FROM]
        global RUNNING_EMULATORS
        RUNNING_EMULATORS = {pid: name for name, pid in rows}
        running = {pid for _, pid in rows}
        seen &= running  # an ended pid may come back as a new emulator
        tries = {pid: n for pid, n in tries.items() if pid in running}
        for name, pid in rows:
            if pid in seen:
                continue
            tries[pid] = tries.get(pid, 0) + 1
            if tries[pid] > 10 and tries[pid] % 10:  # after 10 tries: every 10 s (it may load setupapi.dll later)
                continue
            try:
                ok, why = inject(int(pid), HIDE_DLL), 'DllMain refused'
            except OSError as e:  # e.g. access denied while the process is still starting or already exiting
                ok, why = False, e
            if ok:
                seen.add(pid)
                log(f'{name} (pid {pid}): real portal hidden from it while the virtual one is attached')
            elif tries[pid] == 10:
                log(f'{name} (pid {pid}): portal_hide.dll did NOT load after 10 tries: {why}; trying on every 10 s')
        time.sleep(1)


def newer(tag, current=VERSION):
    """True when a release tag like 'v1.3.0' is a later version than current."""
    try:
        return tuple(map(int, tag.lstrip('v').split('.'))) > tuple(map(int, current.split('.')))
    except ValueError:
        return False


def latest_release():
    """(tag, page url, zip url, the zip's 'sha256:…' digest as GitHub lists it, its .sig's url; each None when the
    release has none) of the latest GitHub release, or None when it can't be reached."""
    import urllib.request
    try:
        req = urllib.request.Request(RELEASES, headers={'User-Agent': f'PortalSync/{VERSION}'})
        with urllib.request.urlopen(req, timeout=10) as r:
            j = json.load(r)
        assets = {a.get('name', ''): a for a in j.get('assets', [])}
        name = next((n for n in assets if re.fullmatch(r'PortalSync-v[\d.]+\.zip', n)), None)
        zipped, sig = assets.get(name, {}), assets.get(f'{name}.sig', {})
        return (j['tag_name'], j['html_url'], zipped.get('browser_download_url'), zipped.get('digest'),
                sig.get('browser_download_url'))
    except (OSError, ValueError, KeyError) as e:
        log(f'update check: {e}')
        return None


DOWNLOADS = 'https://github.com/rhsts/portalsync/releases/download/'  # the only place updates come from
PICTURES = 'https://github.com/rhsts/portalsync-pictures/releases/latest/download/thumbnails.zip'  # Get pictures


def download_pictures(url=PICTURES, folder=None):
    """Fetch the figure pictures zip and put its '<id>_<variant>.png' files into the thumbnails folder (names only:
    nothing lands elsewhere; anything else in the zip is skipped). Returns how many pictures were saved."""
    import io, urllib.request, zipfile
    folder = folder or THUMBS
    req = urllib.request.Request(url, headers={'User-Agent': f'PortalSync/{VERSION}'})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read(100 * 1024 * 1024 + 1)
    if len(data) > 100 * 1024 * 1024:
        raise ValueError('the pictures download is larger than 100 MB')
    z = zipfile.ZipFile(io.BytesIO(data))
    os.makedirs(folder, exist_ok=True)
    saved = 0
    for member in z.infolist():
        name = os.path.basename(member.filename)
        if re.fullmatch(r'\d+_\d+\.png', name) and member.file_size <= 5 * 1024 * 1024:  # a picture is ~100 KB
            with z.open(member) as packed:
                picture = packed.read(5 * 1024 * 1024 + 1)  # bounded: file_size can lie
            if len(picture) != member.file_size:
                continue
            with open(os.path.join(folder, name), 'wb') as f:
                f.write(picture)
            saved += 1
    return saved


REQUIRED_FILES = ('PortalSync.exe', 'portal_hide.dll', 'portal_descriptors.json', 'figure_names.json', 'figure_details.json')
OPTIONAL_FILES = ('README.md', 'LICENSE', 'upgrade_names.json')  # nothing else in a release zip is ever written: user data stays put
UPDATE_MAX = 200 * 1024 * 1024  # the download, and all files unpacked together
UPDATE_FILE_MAX = 100 * 1024 * 1024  # one file unpacked
UPDATE_JOURNAL = 'update-journal.json'  # exists only while files are being swapped (see recover_update)
# The release signing key's public half (X and Y of an ECDSA P-256 key, hex), printed by tools/sign_release.py keygen.
# With it set, install_update takes only a zip signed with that key (the release asset <zip>.sig): every release
# needs its .sig (python tools/sign_release.py <key file> <zip>). Were it empty, a download would only be checked
# against the SHA-256 GitHub lists for it: that catches a damaged or swapped download, not a release someone else
# published on the account.
UPDATE_KEY = 'e54af529a25211b90a9bd76ab90feef082131e9273edf26f2c6c5203bd9e56e1eedf653fa35f3dc2aa0cc2344bf5f8043fdf2fd8321b11a2b044170e5ac052d2'


def signed_by(key, digest, signature):
    """True when signature (64 bytes: r, s) is the ECDSA P-256 signature of digest (a SHA-256) by the key whose
    public half is key (64 bytes: X, Y). Windows checks it (bcrypt.dll), as it does the figures' AES."""
    bc = ctypes.WinDLL('bcrypt')
    alg, h = ctypes.c_void_p(), ctypes.c_void_p()
    if len(key) != 64 or len(signature) != 64 or bc.BCryptOpenAlgorithmProvider(ctypes.byref(alg), 'ECDSA_P256', None, 0):
        return False
    try:
        blob = struct.pack('<II', 0x31534345, 32) + key  # BCRYPT_ECCKEY_BLOB: 'ECS1' (a public P-256 key), key size
        if bc.BCryptImportKeyPair(alg, None, 'ECCPUBLICBLOB', ctypes.byref(h), blob, len(blob), 0):
            return False
        try:
            return bc.BCryptVerifySignature(h, None, digest, len(digest), signature, len(signature), 0) == 0
        finally:
            bc.BCryptDestroyKey(h)
    finally:
        bc.BCryptCloseAlgorithmProvider(alg, 0)


def install_update(url, folder=None, digest=None, sig_url=None):
    """Put the files of a release zip next to PortalSync.exe, all or none. The download must be the file the release
    lists (digest: its 'sha256:…', from latest_release) and, with UPDATE_KEY set, signed with the release key
    (sig_url). Only REQUIRED_FILES and OPTIONAL_FILES are taken, checked before anything is written. Files in use
    (PortalSync.exe itself, portal_hide.dll in a running emulator) can be renamed but not overwritten, so every new
    file is written as <name>.new first; then, with UPDATE_JOURNAL written, each old file becomes <name>.old
    (recycled at the next start) and each new one takes its place. Any failure puts the old files back. Returns the
    names of the files put in place."""
    import hashlib, io, urllib.request, zipfile, zlib
    folder = folder or HERE
    if not url.startswith(DOWNLOADS):
        raise ValueError(f'not a PortalSync release: {url}')
    req = urllib.request.Request(url, headers={'User-Agent': f'PortalSync/{VERSION}'})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(UPDATE_MAX + 1)
    if len(data) > UPDATE_MAX:
        raise ValueError(f'the update download is larger than {UPDATE_MAX // 2**20} MB')
    sha = hashlib.sha256(data).digest()
    if digest != 'sha256:' + sha.hex():
        raise ValueError('the update download is not the file the release lists (its SHA-256 differs)')
    if UPDATE_KEY:
        if not (sig_url or '').startswith(DOWNLOADS):
            raise ValueError('the release has no signature for its zip')
        req = urllib.request.Request(sig_url, headers={'User-Agent': f'PortalSync/{VERSION}'})
        with urllib.request.urlopen(req, timeout=60) as r:
            signature = r.read(65)
        if not signed_by(bytes.fromhex(UPDATE_KEY), sha, signature):
            raise ValueError('the update is not signed with the PortalSync release key')
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        found = {}
        for info in z.infolist():
            name = os.path.basename(info.filename)  # names only: nothing lands elsewhere
            if not info.is_dir() and name in REQUIRED_FILES + OPTIONAL_FILES:
                found.setdefault(name, []).append(info)
        missing = [n for n in REQUIRED_FILES if n not in found]
        if missing:
            raise ValueError(f'the release zip has no {", ".join(missing)}')
        twice = [n for n, infos in found.items() if len(infos) > 1]
        if twice:
            raise ValueError(f'the release zip has more than one {", ".join(twice)}')
        found = {n: infos[0] for n, infos in found.items()}
        big = [n for n, info in found.items() if info.file_size > UPDATE_FILE_MAX]
        if big or sum(info.file_size for info in found.values()) > UPDATE_MAX:
            raise ValueError(f'the release zip unpacks too large ({", ".join(big) or "all files"})')
        blobs = {}
        for n in [n for n in REQUIRED_FILES + OPTIONAL_FILES if n in found]:
            with z.open(found[n]) as f:
                blobs[n] = f.read(found[n].file_size + 1)  # bounded: file_size can lie
            if len(blobs[n]) != found[n].file_size:
                raise ValueError(f'{n} in the release zip is not the size it claims')
    except (zipfile.BadZipFile, zlib.error, EOFError) as e:
        raise ValueError(f'the update download is not a valid zip: {e}') from None
    if not blobs['PortalSync.exe'].startswith(b'MZ'):
        raise ValueError('PortalSync.exe in the release zip is not a Windows program')
    recover_update(folder)  # a journal left over (its undo failed at start): its .old files are no stale ones
    journal, staged, plan = os.path.join(folder, UPDATE_JOURNAL), [], {}
    try:
        for name, blob in blobs.items():
            staged.append(os.path.join(folder, name + '.new'))
            with open(staged[-1], 'wb') as f:
                f.write(blob)
            if os.path.getsize(staged[-1]) != len(blob):
                raise OSError(f'{name}.new was not written in full')
        for name in blobs:  # an earlier update's .old goes first: from here on, a .old means "swapped"
            target = os.path.join(folder, name)
            if os.path.exists(target + '.old') and not recycle(target + '.old'):
                os.replace(target + '.old', f'{target}.{time.time_ns()}.old')  # still loaded somewhere
            plan[name] = 'replace' if os.path.exists(target) else 'add'
        with open(journal, 'w') as f:
            json.dump({'files': plan}, f)
    except Exception:
        for path in staged + [journal]:  # ours: nothing was swapped yet
            if os.path.exists(path):
                os.remove(path)
        raise
    try:
        for name, kind in plan.items():
            target = os.path.join(folder, name)
            if kind == 'replace':
                os.replace(target, target + '.old')
            os.replace(target + '.new', target)
    except Exception as e:
        try:
            recover_update(folder)
        except Exception as e2:
            raise OSError(f'{e}; putting the old version back failed too ({e2}), it is retried at the next start') from e
        raise OSError(f'{e}; the old version is kept') from e
    os.remove(journal)
    return sorted(plan)


def recover_update(folder=None):
    """Undo an update that stopped while swapping files (a failure, crash or kill in install_update): with
    UPDATE_JOURNAL present, each <name>.old goes back in place, files the update added and leftover .new files go,
    then the journal. Returns the names put back, or None when there is no journal."""
    folder = folder or HERE
    journal = os.path.join(folder, UPDATE_JOURNAL)
    if not os.path.exists(journal):
        return None
    with open(journal) as f:
        plan = json.load(f)['files']
    restored = []
    for name, kind in reversed(list(plan.items())):
        target = os.path.join(folder, name)
        if os.path.exists(target + '.old'):
            try:
                os.replace(target + '.old', target)
            except OSError:
                if not os.path.exists(target):
                    raise
                os.replace(target, f'{target}.{time.time_ns()}.failed')  # in use (maybe this very exe): renaming works
                os.replace(target + '.old', target)
            restored.append(name)
        elif kind == 'add' and os.path.exists(target):  # new in that update; recycled at the next start
            os.replace(target, f'{target}.{time.time_ns()}.failed')
        if os.path.exists(target + '.new'):
            os.remove(target + '.new')
    os.remove(journal)
    log(f'unfinished update undone: {", ".join(sorted(restored)) or "nothing"} put back')
    if 'PortalSync.exe' in restored:
        log('PortalSync.exe was put back: restart PortalSync to run that version')
    return sorted(restored)


def accept_drops(hwnd, on_files):
    """Let files be dropped on a window: on_files(paths) runs for each drop (WM_DROPFILES), inside Tk's event
    handling, so it must not call Tk itself. Returns the window procedure, to keep alive with the window."""
    u, sh, P, L = ctypes.windll.user32, ctypes.windll.shell32, ctypes.c_void_p, ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(L, P, ctypes.c_uint, ctypes.c_size_t, L)
    u.SetWindowLongPtrW.restype = u.CallWindowProcW.restype = L
    u.SetWindowLongPtrW.argtypes = (P, ctypes.c_int, P)
    u.CallWindowProcW.argtypes = (L, P, ctypes.c_uint, ctypes.c_size_t, L)
    sh.DragQueryFileW.argtypes = (P, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint)
    sh.DragFinish.argtypes = (P,)
    sh.DragAcceptFiles.argtypes = (P, ctypes.c_bool)
    old = None

    def proc(h, msg, wp, lp):
        if msg != 0x233:  # WM_DROPFILES
            return u.CallWindowProcW(old, h, msg, wp, lp)
        paths = []
        for k in range(sh.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)):
            buf = ctypes.create_unicode_buffer(1024)
            sh.DragQueryFileW(wp, k, buf, len(buf))
            paths.append(buf.value)
        sh.DragFinish(wp)
        on_files(paths)
        return 0

    proc = WNDPROC(proc)
    old = u.SetWindowLongPtrW(hwnd, -4, ctypes.cast(proc, P))  # GWLP_WNDPROC
    sh.DragAcceptFiles(hwnd, True)
    return proc


EMULATOR_EXES = {'Cemu': ('Cemu.exe', 'Cemu_release.exe'), 'RPCS3': ('rpcs3.exe',), 'Dolphin': ('Dolphin.exe',),
                 'shadPS4': ('shadPS4.exe',)}


def find_emulators(names=EMULATOR_EXES):
    """{emulator: exe} found in the usual places, up to three folders deep."""
    home = os.path.expanduser('~')
    roots = [os.path.join(home, x) for x in ('Documents', 'Desktop', 'Downloads')]
    roots += [os.environ.get(x, '') for x in ('LOCALAPPDATA', 'ProgramFiles', 'ProgramFiles(x86)')]
    roots += [os.path.join(os.environ.get('APPDATA', ''), 'shadPS4QtLauncher', 'versions')]  # the launcher's builds
    roots += [f'{c}:\\' for c in 'CDEFG' if os.path.isdir(f'{c}:\\')]
    found = {}
    for name, exes in ((n, EMULATOR_EXES[n]) for n in names):
        hits = [h for r in roots if r for exe in exes for depth in range(4)
                for h in glob.glob(os.path.join(glob.escape(r), *['*'] * depth, exe))]
        if hits:
            # the official name wins (Cemu.exe over a Cemu_release.exe hybrid build), then the newest
            found[name] = max(hits, key=lambda h: (os.path.basename(h).lower() == exes[0].lower(), os.path.getmtime(h)))
    return found


def title_of(path):
    """'Skylanders Trap Team' from 'Skylanders Trap Team [Game] [0005000010181f00]' or '... (Europe) (En,Fr).rvz'.
    For an .rpx inside a game folder, the folder's name ('.../Skylanders SuperChargers [BS5P52]/content/x.rpx')."""
    if path.lower().endswith('.rpx'):
        path = next((part for part in reversed(re.split(r'[/\\]', path)) if 'skylanders' in part.lower()), path)
    name = os.path.basename(path.rstrip('/\\'))
    name = re.sub(r'\.(wua|wud|wux|rpx|iso|wbfs|rvz|gcz|ciso|wia)$', '', name, flags=re.I)
    return re.sub(r'\s+', ' ', re.sub(r'\[.*?\]|\(.*?\)|™', '', name)).strip()


def sfo_title(path):
    """The TITLE of a PS4 game's sce_sys/param.sfo, or None."""
    try:
        with open(path, 'rb') as f:
            b = f.read()
        key_table, data_table, count = struct.unpack_from('<III', b, 8)
        for i in range(count):
            key, _, length, _, at = struct.unpack_from('<HHIII', b, 20 + 16 * i)
            if b[key_table + key:b.index(0, key_table + key)] == b'TITLE':
                return b[data_table + at:data_table + at + length].rstrip(b'\0').decode('utf-8', 'replace')
    except (OSError, ValueError, struct.error):
        return None


def find_games(emulators):
    """[(title, emulator, path)] of the Skylanders games each emulator knows, from its own settings:
    Cemu's GamePaths, RPCS3's games.yml, Dolphin's ISOPath folders, shadPS4's game folders."""
    games = []
    cemu = emulators.get('Cemu')
    if cemu:
        xml = os.path.join(os.path.dirname(cemu), 'settings.xml')
        xml = xml if os.path.exists(xml) else os.path.join(os.environ.get('APPDATA', ''), 'Cemu', 'settings.xml')
        try:
            entries = re.findall(r'<Entry>(.*?)</Entry>', open(xml, encoding='utf-8').read())
        except OSError:
            entries = []
        for e in entries:
            for path in [e] + (glob.glob(os.path.join(glob.escape(e), '*')) if os.path.isdir(e) and
                               not os.path.isdir(os.path.join(e, 'code')) else []):
                if re.search(r'\[(Update|DLC)\]', path, re.I) or 'skylanders' not in path.lower():
                    continue
                if os.path.isdir(path):
                    rpx = glob.glob(os.path.join(glob.escape(path), 'code', '*.rpx'))
                    if rpx:
                        games.append((title_of(path), 'Cemu', rpx[0]))
                elif re.search(r'\.(wua|wud|wux|rpx)$', path, re.I):
                    games.append((title_of(path), 'Cemu', path))
    rpcs3 = emulators.get('RPCS3')
    if rpcs3:
        try:
            lines = open(os.path.join(os.path.dirname(rpcs3), 'config', 'games.yml'), encoding='utf-8').read().splitlines()
        except OSError:
            lines = []
        for line in lines:
            m = re.match(r'\s*([A-Z]{4}\d{5}):\s*(.+?)\s*$', line)
            if m and 'skylanders' in m[2].lower():
                eboot = os.path.join(m[2], 'PS3_GAME', 'USRDIR', 'EBOOT.BIN')
                games.append((title_of(m[2]), 'RPCS3', eboot if os.path.exists(eboot) else m[2]))
    dolphin = emulators.get('Dolphin')
    if dolphin:
        here = os.path.dirname(dolphin)
        ini = (os.path.join(here, 'User', 'Config', 'Dolphin.ini') if os.path.exists(os.path.join(here, 'portable.txt'))
               else os.path.join(os.environ.get('APPDATA', ''), 'Dolphin Emulator', 'Config', 'Dolphin.ini'))
        try:
            folders = re.findall(r'^ISOPath\d+\s*=\s*(.+?)\s*$', open(ini, encoding='utf-8').read(), re.M)
        except OSError:
            folders = []
        for folder in folders:
            for path in glob.glob(os.path.join(glob.escape(folder), '*')):
                if 'skylanders' in path.lower() and re.search(r'\.(iso|wbfs|rvz|gcz|ciso|wia)$', path, re.I):
                    games.append((title_of(path), 'Dolphin', path))
    shad = emulators.get('shadPS4')
    if shad:
        config = os.path.join(os.path.dirname(shad), 'user', 'config.json')  # portable, else the user folder
        config = config if os.path.exists(config) else os.path.join(os.environ.get('APPDATA', ''), 'shadPS4', 'config.json')
        try:
            with open(config, encoding='utf-8-sig') as f:
                folders = [d['path'] for d in json.load(f)['General']['install_dirs'] if d.get('enabled', True)]
        except (OSError, ValueError, KeyError, TypeError):
            folders = []
        for folder in folders:
            for game in glob.glob(os.path.join(glob.escape(folder), '*', 'sce_sys', 'param.sfo')):
                title, eboot = sfo_title(game), os.path.join(os.path.dirname(os.path.dirname(game)), 'eboot.bin')
                if title and 'skylanders' in title.lower() and os.path.exists(eboot):
                    games.append((re.sub(r'\s+', ' ', title.replace('™', '')).strip(), 'shadPS4', eboot))
    unique = {}
    for title, emulator, path in games:  # the same game in two folders: the first one listed
        unique.setdefault((title, emulator), path)
    return sorted((t, e, p) for (t, e), p in unique.items())


def start_game(exe, emulator, path, fullscreen=False):
    """Start an emulator with a game, and load portal_hide.dll into it at once: a game booted straight from
    the command line counts the portals sooner than one picked in the emulator's window."""
    if emulator == 'Dolphin':  # options from each emulator's --help (2026-10-17)
        args = (['-C', 'Dolphin.Display.Fullscreen=True'] if fullscreen else []) + ['-e', path]
    elif emulator == 'Cemu':
        args = (['-f'] if fullscreen else []) + ['-g', path]
    elif emulator == 'shadPS4':
        args = (['-f', 'true'] if fullscreen else []) + ['-g', path]
    else:  # RPCS3 only goes fullscreen without its own window
        args = (['--no-gui', '--fullscreen'] if fullscreen else []) + [path]
    proc = subprocess.Popen([exe, *args], cwd=os.path.dirname(exe))
    log(f'started {os.path.basename(exe)} with {sfo_title(os.path.join(os.path.dirname(path), "sce_sys", "param.sfo")) or title_of(path)}')

    def hide():
        for _ in range(300):  # every 50 ms for 15 s; the 1-second watch_emulators also keeps trying
            if proc.poll() is not None:
                return
            try:
                if inject(proc.pid, HIDE_DLL):
                    return log(f'{os.path.basename(exe)} (pid {proc.pid}): real portal hidden from it (started by PortalSync)')
            except OSError:
                pass
            time.sleep(0.05)
    if os.path.exists(HIDE_DLL):
        threading.Thread(target=hide, daemon=True).start()
    return proc


def monitor_area(x, y):
    """Work area (left, top, right, bottom) of the monitor at screen point x, y, or the nearest one. Tk only knows
    the main screen, so windows were pushed onto it from a second monitor (the right-click menu, 2026-10-18)."""
    from ctypes import wintypes as w

    class MONITORINFO(ctypes.Structure):
        _fields_ = [('cbSize', w.DWORD), ('rcMonitor', w.RECT), ('rcWork', w.RECT), ('dwFlags', w.DWORD)]
    u = ctypes.windll.user32
    u.MonitorFromPoint.restype, u.MonitorFromPoint.argtypes = ctypes.c_void_p, (w.POINT, w.DWORD)
    u.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(MONITORINFO))
    info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
    u.GetMonitorInfoW(u.MonitorFromPoint(w.POINT(int(x), int(y)), 2), ctypes.byref(info))  # 2: the nearest monitor
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def place_on(x, y, w, h, near):
    """x, y moved just enough that a w x h window fits the work area of the monitor that `near` (a widget) is on."""
    left, top, right, bottom = monitor_area(near.winfo_rootx() + near.winfo_width() // 2,
                                            near.winfo_rooty() + near.winfo_height() // 2)
    return max(left, min(x, right - w)), max(top, min(y, bottom - h))


ELEMENT_COLOURS = {'Air': '#3aa6dd', 'Earth': '#9a6b3c', 'Fire': '#e2502b', 'Life': '#3f9e2f', 'Magic': '#9b4fc8',
                   'Tech': '#e09a1b', 'Undead': '#7a7f95', 'Water': '#2a6fdb', 'Light': '#e6b822', 'Dark': '#5b3f8a'}
NO_ELEMENT = '#8a8a8a'  # Senseis, traps, vehicles, items: no element in figure_details.json


def element_of(data):
    """The element of a figure image ('Life'), or '' when figure_details.json has none."""
    key = figure_key(data)
    return (DETAILS.get(key) or DETAILS.get(key.split(':')[0] + ':0') or ['', ''])[1]


def badge_png(size, colour, picture=None):
    """An RGBA PNG (bytes) of a figure for the main window's slot list: a circle with a ring in the figure's
    element colour, holding its picture (rows of (r, g, b), any size; None for a see-through pixel, which stays
    see-through so the row's own colour shows), or tinted with that colour when there is none. Pure Python, so no image package is needed; drawn 3 x 3 times per pixel for smooth edges and scaling."""
    import zlib
    ring_rgb = [int(colour[i:i + 2], 16) for i in (1, 3, 5)]
    ring = max(2.0, size / 15)
    src = len(picture) if picture else 0

    def inside(px, py, inset):  # within the circle shrunk by inset
        return (px - size / 2) ** 2 + (py - size / 2) ** 2 < (size / 2 - inset) ** 2

    rows = []
    for y in range(size):
        row = bytearray([0])  # filter: none
        for x in range(size):
            acc, cover, used = [0, 0, 0], 0, 0
            for sy in range(3):
                for sx in range(3):
                    px, py = x + (sx + 0.5) / 3, y + (sy + 0.5) / 3
                    if not inside(px, py, 0):
                        continue
                    cover += 1
                    if not inside(px, py, ring):
                        c = ring_rgb
                    elif picture:
                        c = picture[min(src - 1, int(py * src / size))][min(src - 1, int(px * src / size))]
                        if c is None:  # see-through in the picture (a cut-out figure): not black
                            cover -= 1
                            continue
                    else:
                        c = ring_rgb
                        cover -= 0.8  # a light tint of the element colour
                    acc = [a + v for a, v in zip(acc, c)]
                    used += 1
            row += bytes([round(v / max(1, used)) for v in acc] + [round(255 * max(0, cover) / 9)])
        rows.append(bytes(row))
    chunk = lambda kind, data: (struct.pack('>I', len(data)) + kind + data
                                + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b''.join(rows), 9)) + chunk(b'IEND', b''))


PLAIN_HIDDEN = re.compile(r'(USB/IP server on|imported by|virtual portal on libusb bus|connection closed|usbip detach)')
SKY_FILE = re.compile(r'(?P<name>[^;:,]+?) \((?P<uid>[0-9a-f]{8})\) - (?P<kind>[^;:]+?)\.sky')


def plain_line(text, names, slots=None):
    """The Activity pane's wording of a log line (portalsync.log keeps the original), or None to leave it out there.
    names: uid -> figure name; slots: virtual slot number (from 1) -> name of the figure last seen there."""
    name = lambda uid: names.get(uid) or f'figure {uid}'
    slots = slots or {}
    if PLAIN_HIDDEN.match(text):
        return None
    m = re.match(r'usbip attach .*-> 0\b', text)
    if m:
        return 'Virtual portal attached'
    m = re.fullmatch(r'backed up (.+?) \(([0-9a-f]{8})\) - original\.sky', text)
    if m:
        return f'Backed up {m[1]}'
    m = re.fullmatch(r'real slot \d+ -> virtual slot (\d+): ([0-9a-f]{8})(?:; (.*))?', text, re.S)
    if m:
        return f'{name(m[2])} is on the portal (slot {m[1]})' + (f'; {m[3]}' if m[3] else '')
    m = re.fullmatch(r'real slot \d+ lifted: virtual slot (\d+) emptied', text)
    if m:
        return f'{slots.get(int(m[1]), "A figure")} lifted from the portal'
    m = re.fullmatch(r'(?:write-back|restore) ([0-9a-f]{8}) block 0x[0-9a-f]+: verified', text)
    if m:
        return f'Save written to {name(m[1])} and checked'
    m = re.fullmatch(r'write-back to real figures (ON|off)', text)
    if m:
        return 'Game saves go onto your real figures' if m[1] == 'ON' else \
            'Game saves stay on this PC ("Write saves to real figures" is off)'
    m = SKY_FILE.match(text)
    if m and ' differed from the real figure; kept as ' in text:
        return f'{m["name"]}: the copy on this PC had saves the figure lacks, kept as a backup'
    m = re.fullmatch(r'(\S+?)(?:\.exe)? \(pid \d+\): real portal hidden from it.*', text, re.S | re.I)
    if m:
        return f'{m[1]} sees only the virtual portal'
    text = re.sub(r'\breal slot (\d+)', lambda r: f'real slot {int(r[1]) + 1}', text)  # counted from 1, as in the window
    text = SKY_FILE.sub(lambda f: f'{f["name"]} ({f["kind"]})', text)  # 'Zook (86bc1263) - current.sky' -> 'Zook (current)'
    text = re.sub(r'\b[0-9a-f]{8}\b', lambda u: names.get(u[0], u[0]), text)
    return text[:1].upper() + text[1:]


def dark_title(window, dark=True):
    """Windows 10/11 dark (or, with dark=False, light again) title bar for a Tk window
    (DWMWA_USE_IMMERSIVE_DARK_MODE)."""
    try:
        on = ctypes.c_int(1 if dark else 0)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(int(window.wm_frame(), 16)), 20, ctypes.byref(on), 4)
    except (OSError, ValueError, AttributeError):
        pass


def take_foreground(hwnd):
    """Bring a window in front of a fullscreen game. Topmost alone is not enough: Windows keeps a background
    program from taking the foreground, and a fullscreen game (Cemu's borderless Vulkan window, 2026-10-14)
    then stays in front. Sharing the game's input queue for a moment lets SetForegroundWindow through."""
    u, k, P = ctypes.windll.user32, ctypes.windll.kernel32, ctypes.c_void_p
    u.GetForegroundWindow.restype = P
    u.GetWindowThreadProcessId.argtypes = (P, P)
    u.SetForegroundWindow.argtypes = u.BringWindowToTop.argtypes = (P,)
    u.SetWindowPos.argtypes = (P, P, *[ctypes.c_int] * 4, ctypes.c_uint)
    front = u.GetWindowThreadProcessId(u.GetForegroundWindow(), None)
    me = k.GetCurrentThreadId()
    attached = front and front != me and u.AttachThreadInput(me, front, True)
    try:
        u.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x40)  # HWND_TOPMOST, NOSIZE|NOMOVE|SHOWWINDOW
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        if attached:
            u.AttachThreadInput(me, front, False)
    return u.GetForegroundWindow() == hwnd


GUIDE = 'https://github.com/rhsts/portalsync#getting-started'


def portal_pnp():
    """[(device class, instance id)] of the 1430:0150 devices Windows has now, from Get-PnpDevice. The real portal
    reads "libusbk devices" once Zadig gave it libusbK (the user's, 2026-10-18), "HIDClass" before that; the
    virtual portal is HIDClass too."""
    ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_1430&PID_0150*' } | "
          "ForEach-Object { $_.Class + '|' + $_.InstanceId }")
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True, text=True, timeout=20,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [tuple(line.split('|', 1)) for line in r.stdout.splitlines() if '|' in line]


def setup_checks(attached, emulators):
    """[(what, ok, what to do)] for the things PortalSync needs; ok is None when it can't be told yet."""
    devices = portal_pnp()
    usbk = [d for d in devices if re.search(r'libusb|winusb', d[0], re.I)]
    hid = [d for d in devices if 'hid' in d[0].lower()]
    plugged = bool(usbk) or len(hid) > (1 if attached else 0)  # the virtual portal is one of the HID ones
    tools = os.path.exists(USBIP_EXE)
    return [
        ('usbip-win2 installed', tools, '' if tools else
         'Install usbip-win2 with its default settings, so it lands in C:\\Program Files\\USBip (Getting started, step 1).'),
        ('Portal plugged in', plugged, '' if plugged else
         'Plug the Portal of Power into a USB port on this PC, then check again.'),
        ('Portal driver (libusbK)', bool(usbk) if plugged else None, '' if usbk or not plugged else
         'Windows still uses its own driver for the portal. Give it libusbK with Zadig (Getting started, step 2).'),
        ('Virtual portal attached', attached, '' if attached else
         'The virtual portal is not working. Check usbip-win2 (step 1), then start PortalSync again.'),
        ('Emulators found', bool(emulators), ', '.join(sorted(emulators)) if emulators else
         'None found. Pick Cemu, RPCS3, Dolphin or shadPS4 under Settings → Emulators.'),
    ]


def setup_rows(parent, checks, colours, width=340):
    """One row per check, split by 1 px lines: a square mark (green ✓, red ✗ or grey – when it can't be checked
    yet), the name, and under it what to do (or what was found)."""
    import tkinter as tk
    c = colours
    edge = tk.Frame(parent, background=c['LINE'])
    box = tk.Frame(edge, background=c['CARD'])
    box.pack(fill='both', expand=True, padx=1, pady=1)
    for row, (what, ok, todo) in enumerate(checks):
        if row:
            tk.Frame(box, background=c['LINE'], height=1).pack(fill='x', padx=14)
        r = tk.Frame(box, background=c['CARD'], padx=14, pady=10)
        r.pack(fill='x')
        mark, fg, bg = ('✓', 'GOOD', 'GOOD_SOFT') if ok else ('–', 'FAINT', 'LINE') if ok is None else ('✗', 'BAD', 'BAD_SOFT')
        sign = tk.Canvas(r, width=20, height=20, background=c[bg], highlightthickness=0)
        sign.create_text(10, 10, text=mark, fill=c[fg], font=('Segoe UI Semibold', 10))
        sign.pack(side='left', anchor='n', padx=(0, 12))
        words = tk.Frame(r, background=c['CARD'])
        words.pack(side='left', fill='x', expand=True)
        tk.Label(words, text=what, foreground=c['TEXT'], background=c['CARD'], font=('Segoe UI', 10),
                 anchor='w').pack(fill='x')
        if todo:
            tk.Label(words, text=todo, foreground=c['MUTED'] if ok else c['BAD'], background=c['CARD'],
                     font=('Segoe UI', 9), wraplength=width, justify='left', anchor='w').pack(fill='x')
    return edge


def dark_wanted(settings):
    """True for dark mode: the 'dark' setting, or Windows' own app mode when it is 'system' (Like Windows)."""
    dark = settings.get('dark')
    if dark != 'system':
        return bool(dark)
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as k:
            return winreg.QueryValueEx(k, 'AppsUseLightTheme')[0] == 0
    except (ImportError, OSError):
        return False


def setup_failed(checks):
    """At start, when the virtual portal can't be attached: what is missing and what to do, in a window of its
    own (the main window needs the virtual portal). Returns when it is closed."""
    import tkinter as tk
    import webbrowser
    c = App.DARK if dark_wanted(App.settings()) else App.LIGHT
    root = tk.Tk()
    root.title('PortalSync: setup')
    root.configure(background=c['BG'], padx=26, pady=20)
    root.resizable(False, False)
    tk.Label(root, text='PortalSync can\'t start yet', background=c['BG'], foreground=c['TEXT'],
             font=('Segoe UI Semibold', 15)).pack(anchor='w')
    tk.Label(root, text='Something it needs is missing. Fix the red ones, then start PortalSync again.',
             background=c['BG'], foreground=c['MUTED'], font=('Segoe UI', 10)).pack(anchor='w', pady=(4, 14))
    setup_rows(root, checks, c, width=420).pack(fill='x')
    bar = tk.Frame(root, background=c['BG'])
    bar.pack(fill='x', pady=(18, 0))
    tk.Button(bar, text='Close', command=root.destroy, relief='flat', padx=14, pady=4, background=c['ACCENT'],
              foreground=c['ACCENT_TEXT'], activebackground=c['ACCENT_HOVER'], activeforeground=c['ACCENT_TEXT'],
              font=('Segoe UI Semibold', 10), borderwidth=0).pack(side='right')
    tk.Button(bar, text='Open the Getting started guide', command=lambda: webbrowser.open(GUIDE), relief='flat',
              padx=14, pady=4, background=c['BUTTON'], foreground=c['TEXT'], activebackground=c['HOVER'],
              highlightthickness=1, highlightbackground=c['EDGE'], borderwidth=0).pack(side='right', padx=(0, 8))
    root.update_idletasks()
    root.geometry(f'+{(root.winfo_screenwidth() - root.winfo_reqwidth()) // 2}+{(root.winfo_screenheight() - root.winfo_reqheight()) // 3}')
    root.mainloop()


def usbip(*args):
    r = subprocess.run([USBIP_EXE, *args], capture_output=True, text=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    out = (r.stdout + r.stderr).strip()
    log('usbip', *args, '->', r.returncode, out)
    return r.returncode, out


class App:
    # The window's colours: greyscale with one blue for actions; colour otherwise comes only from the figures (their
    # element) and from save states (GOOD, WARN, BAD and their light *_SOFT backgrounds). DARK when Settings says so.
    LIGHT = dict(BG='#f4f5f7', CARD='#ffffff', LINE='#e3e6eb', TEXT='#17202b', MUTED='#586271', FAINT='#7d8693',
                 ACCENT='#1d5fd0', ACCENT_HOVER='#2a6ddc', ACCENT_DOWN='#174ba6', ACCENT_TEXT='#ffffff',
                 SELECTED='#e8f0fd', BAD='#b3261e', ODD='#fafbfc', HOVER='#f0f2f5', BUTTON='#ffffff', PRESSED='#e6e9ee',
                 EDGE='#c9ced6', FIELD_EDGE='#c9ced6', THUMB='#dfe2e7', THUMB_HOVER='#c9ced6', DISABLED='#9aa2ad',
                 DISABLED_BG='#e3e6eb', BOX_EDGE='#8a93a0', BOX_EDGE_HOVER='#586271', CHANGED='#fff3dc',
                 WARN='#9a5a00', GOOD='#1d7a4b', GOOD_SOFT='#e6f4ec', WARN_SOFT='#fff3dc', BAD_SOFT='#fce9e7')
    DARK = dict(BG='#16191e', CARD='#1f242b', LINE='#2f363f', TEXT='#e8ebef', MUTED='#a3acb8', FAINT='#8a94a1',
                ACCENT='#5b93f0', ACCENT_HOVER='#77a6f3', ACCENT_DOWN='#4a80dc', ACCENT_TEXT='#0e1726',
                SELECTED='#1f2e47', BAD='#f2867d', ODD='#232930', HOVER='#2a3039', BUTTON='#252b33', PRESSED='#2f363f',
                EDGE='#444c57', FIELD_EDGE='#444c57', THUMB='#3a414b', THUMB_HOVER='#4a525d', DISABLED='#6b7480',
                DISABLED_BG='#2f363f', BOX_EDGE='#7d8794', BOX_EDGE_HOVER='#a3acb8', CHANGED='#362a14',
                WARN='#f0b04a', GOOD='#5cc48c', GOOD_SOFT='#17301f', WARN_SOFT='#362a14', BAD_SOFT='#3a1f1d')
    locals().update(LIGHT)  # class defaults; __init__ switches to DARK when chosen
    STATE_COLOURS = (('claimed', 'GOOD'), ('not plugged in', 'FAINT'), ('', 'WARN'))  # first match wins: a palette key
    BADGE = 44  # pixels: a figure's picture in the slot list (the thumbnails are 96 x 96)
    QUIET = re.compile(r'\S+ (portal [<-]|GET_DESCRIPTOR|SET_CONFIGURATION|UNLINK|portal sound: \d)')  # portalsync.log only
    BAD_LINE = re.compile(r'FAILED|failed|in use|lost|error|not copied|not written|could not|did NOT', re.I)

    def __init__(self, server, mirror=None, first_start=False):
        import tkinter as tk
        from tkinter import font, ttk
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled displays
        except (AttributeError, OSError):
            pass
        self.server, self.portal, self.mirror = server, server.portal, mirror
        self.dialog, self.log_seen, self.rows, self.queue, self.done, self.current = None, 0, None, [], 0, None
        self.dropped = queue.Queue()  # files dropped on the window, loaded by refresh()
        self.replace = None  # the virtual slot the picker replaces the figure of (open_picker)
        if dark_wanted(self.settings()):
            self.__dict__.update(self.DARK)
        self.root = root = tk.Tk()
        root.title('PortalSync')
        root.configure(background=self.BG)
        root.minsize(720, 480)
        icon = tk.PhotoImage(width=32, height=32)  # a portal: blue ring, light centre
        for y in range(32):
            r = [(x - 15.5) ** 2 + (y - 15.5) ** 2 for x in range(32)]
            icon.put('{' + ' '.join(self.ACCENT if d < 225 and d >= 64 else '#9ccbf0' if d < 64 else self.CARD
                                    for d in r) + '}', to=(0, y))
        root.iconphoto(True, icon)
        font.nametofont('TkDefaultFont').configure(family='Segoe UI', size=10)
        self.style(ttk.Style(root), font.nametofont('TkDefaultFont').metrics('linespace'))
        if first_start:  # the welcome window first; its choice of dark mode applies to the main window at once
            root.withdraw()
            self.welcome()
            if dark_wanted(self.settings()):
                self.__dict__.update(self.DARK)
                root.configure(background=self.BG)
                self.style(ttk.Style(root), font.nametofont('TkDefaultFont').metrics('linespace'))
            root.deiconify()

        header = ttk.Frame(root, style='Card.TFrame', padding=(24, 14))
        header.pack(fill='x')
        header.columnconfigure(0, weight=1)
        state = ttk.Frame(header, style='Card.TFrame')  # the real portal: a coloured dot, its state, what that means
        state.grid(row=0, column=0, sticky='w')
        self.dot = tk.Canvas(state, width=10, height=10, background=self.CARD, highlightthickness=0)
        self.dot.create_oval(1, 1, 9, 9, fill=self.FAINT, outline='', tags='dot')
        self.dot.grid(row=0, column=0, padx=(0, 8))
        self.real = ttk.Label(state, style='Section.TLabel')
        self.real.grid(row=0, column=1, sticky='w')
        self.real_sub = ttk.Label(state, style='CardMuted.TLabel')
        self.real_sub.grid(row=1, column=1, sticky='w')
        if mirror:
            gear = ttk.Button(header, text='⚙', style='Icon.TButton', command=self.open_settings, takefocus=False)
            gear.grid(row=0, column=1, sticky='e', padx=(18, 0))
            self.tip(gear, 'Settings')
            ttk.Button(header, text='Start game', style='Accent.TButton', command=self.open_games).grid(
                row=0, column=2, sticky='e', padx=(8, 0))
        self.update_link = ttk.Label(header, style='Link.TLabel', cursor='hand2')  # shown by refresh()
        self.new_version = None  # latest_release()'s tuple, set by the update check thread
        self.updating, self.update_done = False, queue.Queue()  # update_now's thread puts (tag, names or error)
        if self.settings().get('check_updates', True):
            threading.Thread(target=lambda: setattr(self, 'new_version', (latest_release() or (None,))), daemon=True).start()
        tk.Frame(root, background=self.LINE, height=1).pack(fill='x')

        body = ttk.Frame(root, style='Plain.TFrame', padding=(24, 18, 24, 0))
        body.pack(fill='both', expand=True)
        top = ttk.Frame(body, style='Plain.TFrame')
        top.pack(fill='x')
        ttk.Label(top, text='On the virtual portal', style='Plain.TLabel').pack(side='left')
        self.count = ttk.Label(top, style='PlainMuted.TLabel')
        self.count.pack(side='left', padx=(10, 0))
        ttk.Button(top, text='Add Skylander', command=self.open_picker).pack(side='right')

        self.detail_cache = {}  # figure image -> 'level 11 · 2,594 gold' (decrypting every 200 ms is wasteful)
        self.badges = {}  # ('id:variant', element) -> the slot list's picture (badge), or None without one
        self.slot_names = {}  # virtual slot (from 1) -> the figure last seen there, for the Activity pane
        self.picked = None  # the virtual slot of the figure clicked in the list (select_slot)
        self.pictures = self.settings().get('pictures', True)  # figure pictures, or a dot in the element's colour
        # the figures on the virtual portal: one row each (draw_rows), in a card that scrolls when there are many
        edge = tk.Frame(body, background=self.LINE)
        edge.pack(fill='both', expand=True, pady=(12, 0))
        self.list_canvas = tk.Canvas(edge, background=self.CARD, highlightthickness=0)
        self.list_scroll = ttk.Scrollbar(edge, command=self.list_canvas.yview)
        self.list_canvas.configure(yscrollcommand=self.list_scroll.set)
        self.list_canvas.pack(side='left', fill='both', expand=True, padx=1, pady=1)
        self.slot_list = tk.Frame(self.list_canvas, background=self.CARD)
        inside = self.list_canvas.create_window(0, 0, window=self.slot_list, anchor='nw')
        self.list_canvas.bind('<Configure>', lambda e: (self.list_canvas.itemconfigure(inside, width=e.width),
                                                        self.fit_list()))
        self.slot_list.bind('<Configure>', lambda e: self.fit_list())
        self.placeholder = tk.Label(self.list_canvas, background=self.CARD, foreground=self.MUTED, justify='center',
                                    font=('Segoe UI', 10),
                                    text='No figures yet.\nPlace one on the real portal, or add one with Add Skylander.')
        self.wheel(self.list_canvas)  # also over the empty part of the list
        self.save_help = {}  # virtual slot -> what its save state means and what to do (save_state)
        legend = ttk.Frame(body, style='Plain.TFrame')  # what the save icons' colours mean; hover one for more
        legend.pack(fill='x', pady=(8, 0))
        for colour, text in (('GOOD', 'Saved to figure'), ('WARN', 'Saving, keep it on'), ('EDGE', 'On this PC only'),
                             ('BAD', 'Needs attention')):
            tk.Frame(legend, background=getattr(self, colour), width=9, height=9).pack(side='left', padx=(0, 6))
            ttk.Label(legend, text=text, style='PlainMuted.TLabel', font=('Segoe UI', 9)).pack(side='left', padx=(0, 16))
        ttk.Label(legend, text='Point at an icon for details', style='PlainMuted.TLabel', font=('Segoe UI', 9)
                  ).pack(side='right')
        # the choices on the Settings page (open_settings), kept in settings.json
        self.wb = tk.BooleanVar(value=self.settings().get('write_back', True))  # on unless turned off
        self.volume = tk.IntVar(value=self.settings().get('volume', 100))
        self.show_log = tk.BooleanVar(value=self.settings().get('show_log', True))
        if mirror:
            mirror.set_write_back(self.wb.get())
            log('write-back to real figures ' + ('ON' if self.wb.get() else 'off'))
        self.set_volume()
        if getattr(server, 'sound', None):
            server.sound.mode = self.settings().get('sound', 'portal')
        if mirror:
            mirror.lights = self.settings().get('lights', True)

        # Activity: one line (the newest) while folded, the whole list when open
        edge = tk.Frame(body, background=self.LINE)
        edge.pack(fill='x', pady=(14, 0))
        self.activity = edge  # hidden when the log is switched off in Settings
        activity = ttk.Frame(edge, style='Card.TFrame', padding=(16, 10))
        activity.pack(fill='both', expand=True, padx=1, pady=1)
        head = ttk.Frame(activity, style='Card.TFrame')
        head.pack(fill='x')
        fold = ttk.Label(head, style='Strong.TLabel', cursor='hand2')
        fold.pack(side='left')
        self.last_line = ttk.Label(head, style='CardMuted.TLabel')  # the newest line, while folded
        more = ttk.Label(head, style='CardMuted.TLabel', cursor='hand2', font=('Segoe UI', 9))
        more.pack(side='right')
        logbox = ttk.Frame(activity, style='Card.TFrame')

        log_open = [self.settings().get('log_open', False)]

        def show_log_lines(open_):
            log_open[0] = open_
            fold.configure(text=('▾   ' if open_ else '▸   ') + 'Activity')
            more.configure(text='Hide' if open_ else 'Show all')
            if open_:
                self.last_line.pack_forget()
                logbox.pack(fill='x', pady=(8, 0))
                self.log.see('end')
            else:
                logbox.pack_forget()
                self.last_line.pack(side='left', fill='x', expand=True, padx=(14, 8))
        for w in (fold, more):
            w.bind('<Button-1>', lambda e: (show_log_lines(not log_open[0]), self.remember(log_open=log_open[0])))
        self.log = tk.Text(logbox, height=8, wrap='word', font=('Segoe UI', 9), relief='flat', borderwidth=0,
                           background=self.CARD, foreground=self.TEXT, highlightthickness=0, state='disabled',
                           selectbackground=self.SELECTED, selectforeground=self.TEXT)
        self.log.tag_configure('time', foreground=self.FAINT, font=('Segoe UI', 8))
        self.log.configure(spacing1=2, spacing3=2)
        self.last_plain = None  # the Activity pane leaves out a line that repeats the one before (plain_line)
        self.log.tag_configure('bad', foreground=self.BAD)
        scroll = ttk.Scrollbar(logbox, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.log.pack(side='left', fill='both', expand=True)
        show_log_lines(log_open[0])
        self.status = ttk.Label(root, style='Muted.TLabel', padding=(24, 8, 24, 10))
        self.status.pack(fill='x')
        if not self.show_log.get():
            self.activity.pack_forget()
        if self.dark:  # dark title bars too, for this window and every one it opens (apply_theme switches them)
            root.update_idletasks()
            dark_title(root)
        root.bind_class('Toplevel', '<Map>', lambda e: self.dark and dark_title(e.widget), add='+')
        if not self.settings().get('tip_shown'):
            self.status.configure(text='Tip: click a figure to edit it or see its backups; right-click it for everything else.')
            self.remember(tip_shown=True)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.refresh()
        root.after(300, self.log.see, 'end')  # see() before the window is drawn does nothing
        root.update_idletasks()
        self.drop_proc = accept_drops(int(root.wm_frame(), 16), lambda paths: [self.dropped.put(p) for p in paths])

    def close(self):
        """The window's X: ask first while progress is only in memory (main()'s shutdown tries once more, then rescues)
        or a figure is being written (shutdown stops that half-way)."""
        from tkinter import messagebox
        if self.mirror and self.mirror.restore_running() and not messagebox.askyesno(
                'PortalSync', 'A figure on the real portal is being written right now. Closing stops that half-way: '
                'the figure is left with part old, part new progress (what it held before stays as its backup). '
                'Close anyway?', parent=self.root):
            return
        with self.server.cv:
            n = sum(s.unsaved is not None for s in self.portal.slots)
        if not n or messagebox.askyesno('PortalSync', f'{n} figure(s) are not saved to disk yet. Close anyway? '
                                        'PortalSync will try once more, and if that fails it saves them to '
                                        f'{UNSAVED} instead.', parent=self.root):
            self.root.destroy()

    @property
    def dark(self):
        return self.BG == self.DARK['BG']

    def apply_theme(self):
        """Switch every open window between light and dark at once, after Look changed in Settings. Tk widgets
        keep the colours they were made with, so each colour of the old palette is swapped for the same entry of
        the new one: ttk widgets through their styles, plain Tk widgets, canvas items and text tags one by one."""
        import tkinter as tk
        from tkinter import font, ttk
        new = self.DARK if dark_wanted(self.settings()) else self.LIGHT
        old = {k: getattr(self, k) for k in self.LIGHT}
        if old == new:
            return
        swap = {}
        for k in self.LIGHT:
            swap.setdefault(old[k].lower(), new[k])
        self.__dict__.update(new)
        self.style(ttk.Style(self.root), font.nametofont('TkDefaultFont').metrics('linespace'))

        def recolour(get, put, options):
            for o in options:
                try:
                    v = str(get(o)).lower()
                except tk.TclError:
                    continue
                if v in swap:
                    put(**{o: swap[v]})
        options = ('background', 'foreground', 'highlightbackground', 'highlightcolor', 'activebackground',
                   'activeforeground', 'insertbackground', 'selectbackground', 'selectforeground',
                   'disabledforeground', 'troughcolor', 'readonlybackground', 'fill', 'outline')
        todo = [self.root]
        while todo:
            w = todo.pop()
            todo.extend(w.winfo_children())
            recolour(w.cget, w.configure, options)  # a ttk widget's own colours (most come from its style)
            if isinstance(w, tk.Canvas):
                for item in w.find_all():
                    recolour(lambda o, i=item: w.itemcget(i, o), lambda i=item, **kw: w.itemconfigure(i, **kw),
                             ('fill', 'outline', 'activefill'))
            if isinstance(w, tk.Text):
                for tag in w.tag_names():
                    recolour(lambda o, t=tag: w.tag_cget(t, o), lambda t=tag, **kw: w.tag_configure(t, **kw),
                             ('background', 'foreground'))
            if isinstance(w, (tk.Tk, tk.Toplevel)):
                dark_title(w, self.dark)
        self.rows = None  # drawn again
        self.refresh()

    def style(self, s, line):
        s.theme_use('clam')  # the only built-in theme whose colours can all be set
        C, A, flat = self.CARD, self.ACCENT, lambda c: {'background': c, 'lightcolor': c, 'darkcolor': c}
        s.configure('.', background=self.BG, foreground=self.TEXT, font=('Segoe UI', 10), bordercolor=self.LINE,
                    focuscolor=A, troughcolor=C)
        s.configure('Card.TFrame', background=C)
        s.configure('Card.TLabel', background=C)
        s.configure('CardMuted.TLabel', background=C, foreground=self.MUTED)
        s.configure('Muted.TLabel', foreground=self.MUTED)
        s.configure('Title.TLabel', background=C, font=('Segoe UI Semibold', 17))
        s.configure('Section.TLabel', background=C, font=('Segoe UI Semibold', 12))
        s.configure('Figure.TLabel', background=C, font=('Segoe UI Semibold', 15))
        s.configure('Strong.TLabel', background=C, font=('Segoe UI Semibold', 10))
        s.configure('Plain.TFrame', background=self.BG)
        s.configure('Plain.TLabel', background=self.BG, font=('Segoe UI Semibold', 11))
        s.configure('PlainMuted.TLabel', background=self.BG, foreground=self.FAINT)
        s.configure('PlainStrong.TLabel', background=self.BG, font=('Segoe UI Semibold', 10))
        s.configure('PlainTitle.TLabel', background=self.BG, font=('Segoe UI Semibold', 17))
        s.configure('Hint.TLabel', background=C, foreground=self.MUTED, font=('Segoe UI', 9))
        s.configure('TButton', padding=(14, 5), bordercolor=self.EDGE, **flat(self.BUTTON))
        s.map('TButton', **{k: [('pressed', self.PRESSED), ('active', self.HOVER)] for k in flat('')})
        s.configure('Small.TButton', padding=(6, 0), width=0)  # as tall as an entry box and no wider than its text
        s.configure('Accent.TButton', foreground=self.ACCENT_TEXT, bordercolor=A, font=('Segoe UI Semibold', 10), **flat(A))
        s.configure('Quiet.TButton', bordercolor=C, foreground=self.MUTED, **flat(C))  # a secondary action that should not compete
        s.map('Quiet.TButton', bordercolor=[('pressed', self.EDGE), ('active', self.EDGE)])
        s.configure('Icon.TButton', bordercolor=C, foreground=self.MUTED, font=('Segoe UI Symbol', 14), padding=(8, 0),
                    width=0, **flat(C))  # the Settings gear
        s.map('Icon.TButton', bordercolor=[('pressed', self.EDGE), ('active', self.EDGE)], foreground=[('active', self.TEXT)])
        accent_states = [('disabled', self.DISABLED_BG), ('pressed', self.ACCENT_DOWN), ('active', self.ACCENT_HOVER)]
        s.map('Accent.TButton', foreground=[('disabled', self.DISABLED)],
              **{k: accent_states for k in ('bordercolor', *flat(''))})
        self.box = round(line * 1.15)  # Windows 11 checkbox: clam's own is a tiny box with an X
        # style() runs again after the welcome and on every switch of Look (apply_theme): each theme's elements are
        # made once, and their images kept for good (Tk drops an image Python lets go of, and the element shows nothing)
        self.indicator_images = getattr(self, 'indicator_images', {})
        box = 'BoxDark.indicator' if self.dark else 'Box.indicator'
        if box not in s.element_names():
            self.indicator_images[box] = [self.checkbox(self.box, on, hover) for on in (False, True)
                                          for hover in (False, True)]
            off, off_hover, on, on_hover = self.indicator_images[box]
            s.element_create(box, 'image', off, ('selected', 'active', on_hover), ('selected', on),
                             ('active', off_hover), width=self.box + 10, sticky='w')
        switch = 'SwitchDark.indicator' if self.dark else 'Switch.indicator'
        if switch not in s.element_names():
            self.indicator_images[switch] = [self.switch(round(self.box * 2), self.box + 2, on, hover)
                                             for on in (False, True) for hover in (False, True)]
            off, off_hover, on, on_hover = self.indicator_images[switch]
            s.element_create(switch, 'image', off, ('selected', 'active', on_hover), ('selected', on),
                             ('active', off_hover), sticky='e')
        s.layout('Switch.TCheckbutton', [('Checkbutton.padding', {'sticky': 'nswe', 'children': [
            (switch, {'side': 'right', 'sticky': ''})]})])  # an on/off switch at the end of a Settings row
        s.configure('Switch.TCheckbutton', background=C, padding=0)
        s.map('Switch.TCheckbutton', background=[('active', C)])
        s.layout('Card.TCheckbutton', [('Checkbutton.padding', {'sticky': 'nswe', 'children': [
            (box, {'side': 'left', 'sticky': ''}),
            ('Checkbutton.focus', {'side': 'left', 'sticky': 'w', 'children': [('Checkbutton.label', {'sticky': 'nswe'})]})]})])
        s.configure('Card.TCheckbutton', background=C)
        s.configure('Card.TRadiobutton', background=C, indicatorbackground=C, indicatorforeground=A)
        s.map('Card.TRadiobutton', background=[('active', C)], indicatorbackground=[('active', self.HOVER)])
        s.configure('CardFaint.TLabel', background=C, foreground=self.FAINT, font=('Segoe UI', 9))
        s.configure('Bad.TLabel', background=C, foreground=self.BAD, font=('Segoe UI Semibold', 10))
        s.map('Card.TCheckbutton', background=[('active', C)])
        s.configure('Treeview', fieldbackground=C, rowheight=int(line * 2.1), bordercolor=C, **flat(C))
        s.map('Treeview', background=[('selected', self.SELECTED)], foreground=[('selected', self.TEXT)])
        s.configure('Portal.Treeview', rowheight=max(int(line * 2.1), self.BADGE + 8), indent=0)
        s.layout('Portal.Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])
        s.configure('Treeview.Heading', foreground=self.MUTED, font=('Segoe UI', 9), relief='flat',
                    padding=(6, 4), bordercolor=C, **flat(C))
        s.map('Treeview.Heading', background=[('active', C)])
        s.layout('Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])  # no frame around the rows
        s.configure('TScrollbar', arrowcolor=self.MUTED, bordercolor=C, gripcount=0, arrowsize=12, **flat(self.THUMB))
        s.map('TScrollbar', **{k: [('active', self.THUMB_HOVER)] for k in flat('')})
        for kind in ('TEntry', 'TSpinbox'):
            s.configure(kind, fieldbackground=C, foreground=self.TEXT, insertcolor=self.TEXT, bordercolor=self.FIELD_EDGE,
                        lightcolor=C, darkcolor=C, arrowcolor=self.MUTED, background=self.BUTTON)
        s.configure('TCombobox', fieldbackground=C, foreground=self.TEXT, background=self.BUTTON, arrowcolor=self.MUTED,
                    bordercolor=self.FIELD_EDGE, lightcolor=C, darkcolor=C, padding=(8, 4))
        s.map('TCombobox', fieldbackground=[('readonly', C)], selectbackground=[('readonly', C)],
              selectforeground=[('readonly', self.TEXT)], background=[('active', self.HOVER)])
        for option, value in (('background', C), ('foreground', self.TEXT), ('selectBackground', self.SELECTED),
                              ('selectForeground', self.TEXT), ('font', 'TkDefaultFont'), ('borderWidth', 0)):
            self.root.option_add(f'*TCombobox*Listbox.{option}', value)  # its drop-down list
        s.configure('Search.TEntry', fieldbackground=C, bordercolor=self.FIELD_EDGE, lightcolor=C, darkcolor=C, padding=(10, 7))
        s.map('Search.TEntry', bordercolor=[('focus', A)], lightcolor=[('focus', A)])
        s.configure('Link.TLabel', background=C, foreground=A, font=('Segoe UI', 10, 'underline'))
        s.configure('Search.TLabel', background=C, foreground=self.FAINT, font=('Segoe UI', 11))
        # a choice of a few: buttons side by side, the chosen one filled (Look, Trap portal sound)
        s.layout('Segment.TRadiobutton', [('Button.border', {'sticky': 'nswe', 'border': '1', 'children': [
            ('Radiobutton.padding', {'sticky': 'nswe', 'children': [('Radiobutton.label', {'sticky': 'nswe'})]})]})])
        s.configure('Segment.TRadiobutton', padding=(12, 4), bordercolor=self.EDGE, foreground=self.MUTED, relief='raised',
                    **flat(self.BUTTON))
        s.map('Segment.TRadiobutton', foreground=[('selected', A), ('active', self.TEXT)],
              font=[('selected', ('Segoe UI Semibold', 10))],
              bordercolor=[('selected', A)], **{k: [('selected', self.SELECTED), ('active', self.HOVER)] for k in flat('')})
        s.layout('Tab.TRadiobutton', [('Radiobutton.padding', {'sticky': 'nswe', 'children': [
            ('Radiobutton.label', {'sticky': 'nswe'})]})])
        s.configure('Tab.TRadiobutton', background=C, foreground=self.MUTED, padding=(12, 8), font=('Segoe UI', 10))
        s.map('Tab.TRadiobutton', foreground=[('selected', self.TEXT), ('active', self.TEXT)],
              font=[('selected', ('Segoe UI Semibold', 10))], background=[('active', self.HOVER), ('selected', C)])

    def checkbox(self, n, on, hover):
        """An n x n antialiased checkbox image on the card colour: square box, white tick when on."""
        import tkinter as tk
        rgb = lambda c: [int(c[i:i + 2], 16) for i in (1, 3, 5)]
        fill = rgb(self.ACCENT_HOVER if hover else self.ACCENT) if on else rgb(self.HOVER if hover else self.CARD)
        edge = fill if on else rgb(self.BOX_EDGE_HOVER if hover else self.BOX_EDGE)
        card, white, r, bw = rgb(self.CARD), rgb('#ffffff'), 0.6, max(1.0, n / 18)  # square corners
        tick = [(0.26, 0.52), (0.43, 0.68), (0.75, 0.35)]

        def seg(px, py, a, b):  # distance from (px, py) to segment ab
            (ax, ay), (bx, by) = a, b
            t = max(0, min(1, ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
            return ((px - ax - t * (bx - ax)) ** 2 + (py - ay - t * (by - ay)) ** 2) ** 0.5

        img = tk.PhotoImage(width=n, height=n)
        for y in range(n):
            row = []
            for x in range(n):
                acc = [0.0, 0.0, 0.0]
                for sy in range(4):
                    for sx in range(4):
                        px, py = x + (sx + 0.5) / 4, y + (sy + 0.5) / 4
                        qx, qy = abs(px - n / 2) - (n / 2 - 0.5 - r), abs(py - n / 2) - (n / 2 - 0.5 - r)
                        d = (max(qx, 0) ** 2 + max(qy, 0) ** 2) ** 0.5 + min(max(qx, qy), 0) - r  # rounded box
                        c = (card if d > 0 else edge if d > -bw else
                             white if on and min(seg(px / n, py / n, tick[0], tick[1]),
                                                 seg(px / n, py / n, tick[1], tick[2])) < 0.07 else fill)
                        acc = [a + v / 16 for a, v in zip(acc, c)]
                row.append('#%02x%02x%02x' % tuple(round(v) for v in acc))
            img.put('{' + ' '.join(row) + '}', to=(0, y))
        return img

    def switch(self, w, h, on, hover):
        """A w x h on/off switch image: a square track (the accent colour when on) with a square knob."""
        import tkinter as tk
        track = (self.ACCENT_HOVER if hover else self.ACCENT) if on else (self.BOX_EDGE_HOVER if hover else self.BOX_EDGE)
        img = tk.PhotoImage(width=w, height=h)
        img.put(track, to=(0, 0, w, h))
        k = h - 6  # the knob, 3 px in from the edges
        x = w - 3 - k if on else 3
        img.put(self.CARD if not on else self.ACCENT_TEXT, to=(x, 3, x + k, 3 + k))
        return img

    def card(self, parent, **pack):
        import tkinter as tk
        from tkinter import ttk
        edge = tk.Frame(parent, background=self.LINE)  # 1 px border
        edge.pack(**pack)
        inner = ttk.Frame(edge, style='Card.TFrame', padding=(18, 14))
        inner.pack(fill='both', expand=True, padx=1, pady=1)
        return inner

    def refresh(self):  # also called every 200 ms: the mirror and server threads change things too
        m = self.mirror
        with self.server.cv:
            self.portal.retry_saves()
            unsaved = sum(s.unsaved is not None for s in self.portal.slots)
            real = {v: (i, uid) for i, (v, path, uid) in m.slots.items() if self.portal.slots[v].path == path} if m else {}
            kept = {v for v, path in m.kept.values() if self.portal.slots[v].path == path} if m else set()
            images = {n: bytes(s.data) for n, s in enumerate(self.portal.slots) if s.path}
            self.uid_names = {bytes(s.data[:4]).hex(): figure_name(s.data) for s in self.portal.slots if s.path}
            saves = {n: self.save_state(n, real, kept) for n, s in enumerate(self.portal.slots) if s.path}
            self.save_help = {n: h for n, (_, h) in saves.items()}
            rows = {n: (n + 1, figure_name(s.data), '', saves[n][0],
                        f'Real portal, slot {real[n][0] + 1}' if n in real else
                        'Kept (real portal unplugged)' if n in kept else 'File')
                    for n, s in enumerate(self.portal.slots) if s.path}
        for n, image in images.items():  # outside the lock: decrypting takes a moment
            if image not in self.detail_cache:
                if len(self.detail_cache) > 64:
                    self.detail_cache.clear()
                info = figure_info(image)
                self.detail_cache[image] = stats(info)[3:]
                try:
                    record_progress(image, info)
                except OSError as e:
                    log(f'progress.csv: {e}')
            rows[n] = rows[n][:2] + (self.detail_cache[image],) + rows[n][3:]
        self.slot_names.update((n + 1, values[1]) for n, values in rows.items())
        if (rows, self.save_help) != (self.rows, getattr(self, 'drawn_help', None)):  # the help shows too: under
            self.rows, self.drawn_help = rows, self.save_help  # the selected row and in the save icon's tip
            self.draw_rows(images)
            if rows:
                self.placeholder.place_forget()
            else:
                self.placeholder.place(relx=0.5, rely=0.45, anchor='center')
            self.count.configure(text=f'{len(rows)} of {len(self.portal.slots)} slots')
        while not self.dropped.empty():  # files dropped on the window (see accept_drops)
            self.load(self.dropped.get_nowait())
        while not self.update_done.empty():
            self.finish_update(*self.update_done.get_nowait())
        if self.new_version and self.new_version[0] and newer(self.new_version[0]) and not self.update_link.winfo_ismapped():
            tag = self.new_version[0]
            self.update_link.configure(text=f'PortalSync {tag.lstrip("v")} is available')
            self.update_link.bind('<Button-1>', lambda e: self.update_now())
            self.update_link.grid(row=2, column=0, columnspan=3, sticky='w', pady=(6, 0))
            log(f'PortalSync {tag} is available (this is {VERSION}): {self.new_version[1]}')
        warn = f'{unsaved} figure(s) NOT saved to disk' if unsaved else ''
        if not m:  # the real portal is not used this run (main(): the virtual portal was not visible over USB)
            self.real.configure(text='Real portal not in use')
            self.real_sub.configure(text=warn or 'Figures come from files: add them with Add Skylander. Details are in '
                                    'portalsync.log.', foreground=self.BAD if warn else self.MUTED)
        while not self.portal.notices.empty():  # a save that failed, progress rescued to another file
            self.alert(self.portal.notices.get_nowait())
        if m:
            colour = next(c for key, c in self.STATE_COLOURS if key in m.state)
            self.dot.itemconfigure('dot', fill=getattr(self, colour))
            self.real.configure(text=self.short_state(m.state))
            trouble = '. '.join(x for x in [*m.sync_status().split(' · ')[1:], warn] if x)
            on_real = len(real)
            advice = re.search(r' - (.+?)(?: \(|$)', m.state)  # 'in use by another program - unplug it to free it (…)'
            self.real_sub.configure(
                text=trouble[:1].upper() + trouble[1:] if trouble else
                advice[1][:1].upper() + advice[1][1:] + '.' if advice else
                'The figures stay in the game. ' + ('Saves go onto them when it is back.' if m.write_back else
                                                   'Their saves stay on this PC.') if kept else
                (f'{on_real} figure{"s" * (on_real != 1)} on the real portal, ' if 'claimed' in m.state else '')
                + ('saves go onto the figures' if m.write_back else 'saves stay on this PC'),
                foreground=self.BAD if trouble else self.MUTED)
            while not m.offers.empty():
                offer = m.offers.get_nowait()
                if self.settings().get('restore_popup', True):
                    self.open_restore(select=offer)
                else:
                    log(f'{os.path.basename(offer)} has progress the figure lacks: see "Restore progress…" in Settings')
            while not m.notices.empty():
                self.alert(m.notices.get_nowait())
            while not m.repairs.empty():
                self.offer_repair(m.repairs.get_nowait())
            while not m.finished.empty():
                self.restore_ended(m.finished.get_nowait())
        lines = list(LOG_LINES)
        new = [line for n, line in lines if n > self.log_seen and not self.QUIET.match(line)]
        if lines:
            self.log_seen = lines[-1][0]
        names = getattr(self, 'uid_names', {})
        new = [(line, plain_line(line[9:], names, self.slot_names)) for line in new]
        new = [(line, text) for line, text in new if text]
        if new:
            at_end = self.log.yview()[1] >= 0.999
            self.log.configure(state='normal')
            for line, text in new:
                if text == self.last_plain:  # e.g. one "Save written" for the many blocks of one save
                    continue
                self.last_plain = text
                self.log.insert('end', line[:5] + '   ', 'time', text + '\n', 'bad' if self.BAD_LINE.search(line) else ())
                self.last_line.configure(text=f'{line[:5]}   {text}',
                                         foreground=self.BAD if self.BAD_LINE.search(line) else self.MUTED)
            self.log.delete('1.0', f'end-{LOG_LINES.maxlen + 1}l')
            self.log.configure(state='disabled')
            if at_end:
                self.log.see('end')

    def badge(self, data, size=None):
        """The slot list's picture of a figure image (badge_png): its picture from the thumbnails folder, framed in
        its element's colour; None when there is no picture or pictures are off (Settings)."""
        import base64
        import tkinter as tk
        if not self.pictures:  # checked on every call: Settings switches it while the window is open
            return None
        key, element, size = figure_key(data), element_of(data), size or self.BADGE
        if (key, element, size) not in self.badges:
            path = os.path.join(THUMBS, key.replace(':', '_') + '.png')
            if not os.path.exists(path):  # e.g. a created figure with variant 0: the real figure's picture
                path = (sorted(glob.glob(os.path.join(glob.escape(THUMBS), key.split(':')[0] + '_*.png'))) or [path])[0]
            try:
                img = tk.PhotoImage(master=self.root, file=path)
                rgb = lambda c: tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))
                picture = [[None if img.transparency_get(x, y) else rgb(c)  # 'data' gives see-through as black
                            for x, c in enumerate(self.root.tk.splitlist(line))]
                           for y, line in enumerate(self.root.tk.splitlist(img.tk.call(img, 'data')))]
            except tk.TclError:
                picture = None  # no picture: draw_rows shows a dot in the element's colour instead
            png = picture and badge_png(size, ELEMENT_COLOURS.get(element, NO_ELEMENT), picture)
            self.badges[key, element, size] = png and tk.PhotoImage(master=self.root, data=base64.b64encode(png).decode())
        return self.badges[key, element, size]

    def save_state(self, n, real, kept):  # cv held
        """(SAVE word, what it means and what to do) for virtual slot n: are its game saves on the real figure?"""
        m = self.mirror
        if unsaved_state(self.portal.slots[n]):  # first: the file on this PC is behind too
            return unsaved_state(self.portal.slots[n])
        if n in kept:
            return 'Waiting for portal', ('The real portal is away. The figure stays in the game, and its saves are '
                                          'written to it when the portal is back.')
        if n not in real:
            return 'Saved on PC only', 'This figure comes from a file: the game saves into that file.'
        i, uid = real[n]
        if any(key[0] == uid and r.attempt >= m.WRITE_ATTEMPTS for key, r in m.retries.items()):
            return 'Needs attention', ('A save could not be written to the figure after 3 tries. The progress is safe '
                                       'in the copy on this PC. Put the figure flat on the portal, then lift and place '
                                       'it again, or turn "Write saves to real figures" off and on in Settings.')
        known = m.known.get(i)
        waiting = len(changed_blocks(self.portal.slots[n].data, known)) if known is not None else 0
        if not waiting:
            return '✓ Saved to figure', 'Every game save is on the real figure.'
        if m.write_back:
            return 'Saving… keep on portal', ('The game just saved and PortalSync is writing it to the figure. Leave '
                                              'the figure on the portal for a moment.')
        return 'Saved on PC only', ('"Write saves to real figures" is off (Settings), so the latest saves are only in '
                                    'the copy on this PC. Turn it on to write them to the figure.')

    def draw_rows(self, images):
        """The slot list: one row per figure on the virtual portal (self.rows), with its picture (or a dot in its
        element's colour), name, progress, where it comes from and an icon for its save state. A click selects
        it and shows what can be done with it; a right-click opens the full menu."""
        import tkinter as tk
        y = self.list_canvas.canvasy(0)  # where the list is scrolled to, kept through the redraw
        for w in self.slot_list.winfo_children():
            w.destroy()
        self.row_parts = {}
        if self.picked not in self.rows:
            self.picked = None
        for k, (n, (slot, name, details, word, source)) in enumerate(self.rows.items()):
            if k:
                tk.Frame(self.slot_list, background=self.LINE, height=1).pack(fill='x')
            row = tk.Frame(self.slot_list, background=self.CARD)
            row.pack(fill='x')
            line = tk.Frame(row, background=self.CARD)
            line.pack(fill='x', padx=16, pady=8)
            parts = [row, line, tk.Label(line, text=str(slot), foreground=self.FAINT, font=('Segoe UI', 9), width=2,
                                         anchor='w')]
            parts[-1].pack(side='left')
            picture = self.badge(images[n])
            element = element_of(images[n])
            if picture:
                parts.append(tk.Label(line, image=picture))
                parts[-1].pack(side='left', padx=(6, 12))
            else:  # no picture: a dot in the element's colour, and the element's name
                dot = tk.Canvas(line, width=10, height=10, highlightthickness=0)
                dot.create_oval(1, 1, 9, 9, fill=ELEMENT_COLOURS.get(element, NO_ELEMENT), outline='')
                dot.pack(side='left', padx=(6, 6))
                parts.append(dot)
                parts.append(tk.Label(line, text=element or ' ', foreground=self.MUTED, font=('Segoe UI', 9), width=7,
                                      anchor='w'))
                parts[-1].pack(side='left', padx=(0, 8))
            texts = tk.Frame(line)
            texts.pack(side='left', fill='x', expand=True, pady=(0 if picture else 2))
            parts += [texts, tk.Label(texts, text=name, foreground=self.TEXT, font=('Segoe UI Semibold', 10), anchor='w'),
                      tk.Label(texts, text=details[:1].upper() + details[1:] or ' ', foreground=self.MUTED,
                               font=('Segoe UI', 9), anchor='w')]
            for label in parts[-2:]:
                label.pack(fill='x')
            icon = self.save_icon(line, word, self.save_help.get(n, ''))
            icon.keep_colour = True
            icon.pack(side='right')
            row.texts = texts  # the buttons of a selected row line up with its name (select_slot)
            parts += [icon, tk.Label(line, text=source, foreground=self.FAINT, font=('Segoe UI', 9), anchor='w')]
            parts[-1].pack(side='right', padx=(0, 18))
            self.row_parts[n] = parts
            for w in parts:
                if w is not icon:
                    w.configure(background=self.CARD)
                w.bind('<Button-1>', lambda e, n=n: self.select_slot(n))
                w.bind('<Double-1>', lambda e, n=n: (self.select_slot(n), self.edit_figure()))
                w.bind('<Button-3>', lambda e, n=n: self.figure_menu(e, n))
        self.wheel(self.slot_list)
        self.select_slot(self.picked, scroll=False)  # drawn again (a game save): the list stays where it was
        self.slot_list.update_idletasks()
        self.fit_list()
        self.list_canvas.yview_moveto(y / max(1, self.slot_list.winfo_reqheight()))

    def wheel(self, widget):
        """The mouse wheel scrolls the slot list over `widget` and everything in it (rows, lines, buttons)."""
        widget.bind('<MouseWheel>', lambda e: self.list_canvas.yview_scroll(-e.delta // 120 * 2, 'units')
                    if self.list_scroll.winfo_ismapped() else None)
        for child in widget.winfo_children():
            self.wheel(child)

    def select_slot(self, n, scroll=True):
        """Select the figure in virtual slot n (None: none): its row is highlighted and gets its buttons.
        scroll: bring the row into view (a click; not when the list is only drawn again)."""
        import tkinter as tk
        from tkinter import ttk
        self.picked = n if n in (self.rows or {}) else None
        if getattr(self, 'row_actions', None) is not None:
            self.row_actions.destroy()
            self.row_actions = None
        for k, parts in getattr(self, 'row_parts', {}).items():
            for w in parts:
                if not getattr(w, 'keep_colour', False):  # the save icon keeps its own colour
                    w.configure(background=self.SELECTED if k == self.picked else self.CARD)
        if self.picked is None:
            return
        row = self.row_parts[self.picked][0]
        a = self.row_actions = tk.Frame(row, background=self.SELECTED)
        row.update_idletasks()
        a.pack(fill='x', padx=(16 + row.texts.winfo_x(), 16), pady=(0, 12))
        tk.Label(a, text=self.save_help.get(self.picked, ''), background=self.SELECTED, foreground=self.MUTED,
                 font=('Segoe UI', 9), anchor='w', justify='left', wraplength=520).pack(fill='x', pady=(0, 8))
        buttons = tk.Frame(a, background=self.SELECTED)
        buttons.pack(fill='x')
        for text, command in (('Edit…', self.edit_figure), ('Backups…', self.show_backups), ('Unload', self.unload_selected)):
            ttk.Button(buttons, text=text, command=command).pack(side='left', padx=(0, 8))
        more = ttk.Button(buttons, text='More  ▾')
        more.configure(command=lambda: self.popup(more.winfo_rootx(), more.winfo_rooty() + more.winfo_height() + 2,
                                                  self.figure_items(self.picked, short=True)))
        more.pack(side='left')
        self.wheel(a)
        if scroll:
            self.root.after_idle(self.see_picked)

    def see_picked(self):
        """Scroll the slot list so the selected row (with its buttons) is in view."""
        if self.picked is None or self.picked not in getattr(self, 'row_parts', {}):
            return
        row = self.row_parts[self.picked][0]
        total = max(1, self.slot_list.winfo_height())
        top, bottom = row.winfo_y() / total, (row.winfo_y() + row.winfo_height()) / total
        first, last = self.list_canvas.yview()
        if bottom > last:
            self.list_canvas.yview_moveto(max(0, bottom - (last - first)))
        elif top < first:
            self.list_canvas.yview_moveto(top)

    def fit_list(self):
        """The slot list scrolls (with a scroll bar) only when its rows don't fit."""
        c = self.list_canvas
        c.configure(scrollregion=(0, 0, c.winfo_width(), self.slot_list.winfo_reqheight()))
        if self.slot_list.winfo_reqheight() > c.winfo_height() + 1:
            if not self.list_scroll.winfo_ismapped():
                self.list_scroll.pack(side='right', fill='y', before=c)
        elif self.list_scroll.winfo_ismapped():
            self.list_scroll.pack_forget()
            c.yview_moveto(0)

    SAVE_LOOKS = (('✓', 'GOOD', 'check'), ('Saving', 'WARN', 'clock'), ('Waiting', 'WARN', 'clock'),
                  ('Saved on PC', 'EDGE', 'pc'), ('', 'BAD', 'alert'))  # first match wins: SAVE word -> colour, icon

    def save_icon(self, parent, word, help):
        """A small square icon for a figure's save state (save_state), in its colour; pointing at it says what
        the state means and what to do."""
        import tkinter as tk
        colour, shape = next((c, sh) for start, c, sh in self.SAVE_LOOKS if word.startswith(start))
        soft = {'GOOD': self.GOOD_SOFT, 'WARN': self.WARN_SOFT, 'BAD': self.BAD_SOFT}.get(colour, self.BG)
        ink = self.MUTED if colour == 'EDGE' else getattr(self, colour)
        c = tk.Canvas(parent, width=30, height=30, background=soft, highlightthickness=1 if colour == 'EDGE' else 0,
                      highlightbackground=self.LINE)
        if shape == 'check':
            c.create_line(9, 15.5, 13.5, 20, 21.5, 11, fill=ink, width=2.4, capstyle='round', joinstyle='round')
        elif shape == 'clock':
            c.create_oval(8, 8, 22, 22, outline=ink, width=2)
            c.create_line(15, 11, 15, 15.5, 18.5, 17.5, fill=ink, width=2, capstyle='round')
        elif shape == 'pc':
            c.create_rectangle(8, 9, 22, 18, outline=ink, width=1.8)
            c.create_line(12, 22, 18, 22, fill=ink, width=1.8)
            c.create_line(15, 18, 15, 22, fill=ink, width=1.8)
        else:
            c.create_polygon(15, 7.5, 23, 21.5, 7, 21.5, outline=ink, fill='', width=2, joinstyle='round')
            c.create_line(15, 12.5, 15, 16.5, fill=ink, width=2)
            c.create_line(15, 18.7, 15, 19.3, fill=ink, width=2.2, capstyle='round')
        self.tip(c, help, title=word.lstrip('✓⚠ '), colour=ink)
        return c

    def tip(self, widget, text, title=None, colour=None):
        """A small box beside `widget` after a moment's hover: an optional coloured title, then `text` (or text()
        when it is a function). Also used by the Settings gear and the save icons."""
        import tkinter as tk
        tip = {'win': None, 'job': None}

        def show():
            hide()
            w = tip['win'] = tk.Toplevel(widget, background=self.EDGE)  # the 1 px border
            w.overrideredirect(True)
            w.attributes('-topmost', True)
            inner = tk.Frame(w, background=self.CARD, padx=12, pady=8)
            inner.pack(padx=1, pady=1)
            if title:
                tk.Label(inner, text=title, background=self.CARD, foreground=colour or self.TEXT,
                         font=('Segoe UI Semibold', 10), anchor='w').pack(fill='x')
            body = text() if callable(text) else text
            if body:
                tk.Label(inner, text=body, background=self.CARD, foreground=self.MUTED if title else self.TEXT,
                         font=('Segoe UI', 9), wraplength=300, justify='left', anchor='w').pack(fill='x')
            w.update_idletasks()
            right = monitor_area(widget.winfo_rootx(), widget.winfo_rooty())[2]
            x = min(widget.winfo_rootx(), right - w.winfo_reqwidth() - 8)
            w.geometry(f'+{x}+{widget.winfo_rooty() + widget.winfo_height() + 6}')

        def hide(*_):
            if tip['job']:
                widget.after_cancel(tip['job'])
                tip['job'] = None
            if tip['win'] is not None and tip['win'].winfo_exists():
                tip['win'].destroy()
            tip['win'] = None
        widget.bind('<Enter>', lambda e: tip.__setitem__('job', widget.after(350, show)), add='+')
        widget.bind('<Leave>', hide, add='+')
        widget.bind('<Destroy>', hide, add='+')
        widget.show_tip = show  # for screenshots and tests

    def cell_tips(self, tree):
        """Show a cell's whole text in a small box when the column is too narrow for it."""
        import tkinter as tk
        from tkinter import font
        body, tip = font.nametofont('TkDefaultFont'), {'win': None, 'cell': None}

        def hide(*_):
            if tip['win'] is not None and tip['win'].winfo_exists():
                tip['win'].destroy()
            tip['win'] = tip['cell'] = None

        def move(e):
            row, col = tree.identify_row(e.y), tree.identify_column(e.x)
            if (row, col) == tip['cell']:
                return
            hide()
            if not row or not col.startswith('#') or col == '#0':
                return
            shown = tree['displaycolumns']  # the slot list leaves out its SLOT column
            name = (tree['columns'] if tuple(shown) == ('#all',) else shown)[int(col[1:]) - 1]
            text = str(tree.set(row, name))
            if body.measure(text) <= tree.column(name, 'width') - 12:
                return
            w = tip['win'] = tk.Toplevel(tree, background=self.LINE)
            tip['cell'] = (row, col)
            w.overrideredirect(True)
            w.attributes('-topmost', True)
            tk.Label(w, text=text, background=self.CARD, foreground=self.TEXT, font=('Segoe UI', 9),
                     padx=8, pady=4).pack(padx=1, pady=1)
            w.geometry(f'+{e.x_root + 14}+{e.y_root + 16}')
        tree.bind('<Motion>', move, add='+')
        tree.bind('<Leave>', hide, add='+')

    def offer_repair(self, uid):
        data = self.mirror.figure_data(uid)
        if data is None:  # lifted again already
            return
        name, info = figure_name(data), figure_info(data)
        if self.alert(f'The save on {name} is damaged, so the game will say "A toy on the portal has a problem".\n\n'
                      f'Repair it now? Its newest save gets valid checksums again and it keeps all its progress{stats(info)}. '
                      'What it holds now is kept as its backup.', ask=True):
            self.write(uid, repaired, 'a repair', f'Repaired {name} ({uid}): its save is intact again.')

    def restore_ended(self, job):
        """Say how a restore job (see Mirror.restore_job) really ended; offer to retry an incomplete one."""
        if job.state == 'completed':
            return self.say(job.done or f'Restored {job.name} to figure {job.uid}: {job.total} block(s) written and verified.')
        if job.state == 'cancelled':
            return self.say(f'Not written to figure {job.uid}: {job.message}')
        if self.alert(f'Writing {job.name} to figure {job.uid} is incomplete: {job.written} of {job.total} blocks were '
                      'written and verified. The figure may now hold a mix of old and new progress, so the game may call '
                      'it damaged. What the figure held before is kept as its backup '
                      f'({os.path.basename(job.snapshot or "")}). Keep the figure flat on the portal and choose Yes to '
                      'try again, or restore the backup later from Restore progress.', ask=True):
            self.mirror.restore_job(job.uid, job.data, job.name, job.snapshot).done = job.done
            self.say(f'Writing {job.name} to figure {job.uid}…')

    def alert(self, msg, ask=False):
        """A warning (ask: a yes/no question, answered True for yes) in front of everything, a fullscreen game
        included; the game gets the focus back after."""
        import tkinter as tk
        from tkinter import messagebox
        ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
        game = ctypes.windll.user32.GetForegroundWindow()
        holder = tk.Toplevel(self.root)  # invisible topmost owner, so the message box opens on top
        holder.attributes('-alpha', 0.0)
        holder.attributes('-topmost', True)
        holder.geometry(f'1x1+{holder.winfo_screenwidth() // 2}+{holder.winfo_screenheight() // 3}')
        holder.update_idletasks()
        take_foreground(int(holder.wm_frame(), 16))
        answer = (messagebox.askyesno if ask else messagebox.showwarning)('PortalSync', msg, parent=holder)
        holder.destroy()
        if game:
            take_foreground(game)
        return answer

    @staticmethod
    def settings():
        try:
            with open(SETTINGS, encoding='utf-8-sig') as f:  # also when saved by Notepad (BOM)
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def say(self, msg):
        log(msg)
        self.status.configure(text=msg)

    def open_restore(self, select=None):
        """Pop-up that offers backups for the figures on the real portal one figure at a time, above every other
        window (a game may be in front). Opens by itself when a placed figure differs from its backup
        (Mirror.offers, select = that backup); the button lists every backup that differs from its figure."""
        copies = [c for c in self.mirror.saved_copies() if (c[0] == select if select else c[3])]
        seen = set()  # with several backups per figure: its newest only (saved_copies lists newest first)
        copies = [c for c in copies if not (c[1] in seen or seen.add(c[1]))]
        if select and not copies:  # figure lifted again already
            return
        if self.dialog is not None and self.dialog.winfo_exists():
            for c in copies:  # one entry per figure: a newer backup replaces a queued older one
                self.queue = [q for q in self.queue if q[1] != c[1]]
                if self.current and self.current[1] == c[1]:
                    self.current = c
                    self.show(c)
                else:
                    self.queue.append(c)
            self.update_counter()
            return self.raise_dialog()
        self.queue, self.done, self.current = copies, 0, None
        self.build_dialog()
        self.next_figure(first=True)

    def build_dialog(self):
        import tkinter as tk
        from tkinter import ttk
        d = self.dialog = tk.Toplevel(self.root)  # not transient: it must show while the main window is minimised
        d.title('Restore saved progress')
        d.configure(background=self.CARD)
        d.resizable(False, False)
        d.attributes('-topmost', True)
        body = ttk.Frame(d, style='Card.TFrame', padding=(24, 20, 24, 0))
        body.pack(fill='both', expand=True)
        head = ttk.Frame(body, style='Card.TFrame')
        head.pack(fill='x')
        ttk.Label(head, text='Restore saved progress', style='Section.TLabel').pack(side='left')
        self.counter = ttk.Label(head, style='CardMuted.TLabel')
        self.counter.pack(side='right')
        self.figure_label = ttk.Label(body, style='Strong.TLabel', font=('Segoe UI Semibold', 11))
        self.figure_label.pack(anchor='w', pady=(14, 0))
        self.uid_label = ttk.Label(body, style='CardMuted.TLabel')
        self.uid_label.pack(anchor='w')
        self.values = tk.Frame(body, background=self.LINE)  # the save values side by side (show)
        self.values.pack(fill='x', pady=(12, 0))
        self.explain = ttk.Label(body, style='CardMuted.TLabel', wraplength=460, justify='left')
        self.explain.pack(anchor='w', pady=(12, 18))
        tk.Frame(d, background=self.LINE, height=1).pack(fill='x')
        bar = ttk.Frame(d, padding=(24, 14))
        bar.pack(fill='x')
        ttk.Button(bar, text='Other file…', command=self.restore_other).pack(side='left')
        self.write_button = ttk.Button(bar, text='Write to figure', style='Accent.TButton', command=self.restore_current)
        self.write_button.pack(side='right')
        self.skip_button = ttk.Button(bar, command=self.next_figure)
        self.skip_button.pack(side='right', padx=(0, 8))
        # no <Return> here: the pop-up takes the focus from a running game, and an Enter meant for the game must
        # never start a write (with a confirm that defaulted to Yes, two of them overwrote the figure)
        d.bind('<Escape>', lambda e: d.destroy())

    def show(self, copy):
        path, label, when, n = copy
        name, uid = label.rsplit(' (', 1)
        self.figure_label.configure(text=f"Put {name}'s backup back on the figure?")
        try:
            with open(path, 'rb') as f:
                data = f.read()
            backup = figure_info(data)
        except OSError:
            data, backup = None, SimpleNamespace(kind='other', damaged=False)
        self.uid_label.configure(text=f'Backup {when}  ·  figure ID {uid[:-1]}' + ('  ·  damaged save' if backup.damaged else ''))
        now = self.mirror.figure_data(uid[:-1])
        real = figure_info(now) if now else None
        self.value_table(now, data)
        self.explain.configure(text=(
            "This backup's newest save is damaged: the game would refuse the figure, so it can't be written." if backup.damaged else
            'The save on the figure is damaged, so the game says "A toy on the portal has a problem". Writing this '
            'backup fixes it. What the figure holds now is kept as its backup.' if real and real.damaged else
            'This backup has less progress than the figure. Writing it puts the figure back to this older state. '
            'What the figure holds now is kept as its backup, so you can undo this here.'
            if real and compare_progress(backup, real, not n).startswith('less') else
            'This backup holds progress the figure does not have. Writing it replaces the progress on the figure. '
            'What the figure holds now is kept as its backup, so you can undo this here.'))
        self.write_button.state(['!disabled'] if n and not backup.damaged else ['disabled'])

    def value_table(self, now, backup):
        """The Restore dialog's save values: what the figure holds and what the backup holds, row by row, with an
        arrow where the backup has more (↑) or less (↓) progress. Equal values are grey."""
        import tkinter as tk
        box = self.values
        for w in box.winfo_children():
            w.destroy()
        inner = tk.Frame(box, background=self.CARD, padx=14, pady=8)
        inner.pack(fill='both', expand=True, padx=1, pady=1)
        a = figure_fields(now) if now else {}
        b = figure_fields(backup) if backup else {}
        cell = lambda r, c, text, fg, font=('Segoe UI', 10), anchor='w': tk.Label(
            inner, text=text, foreground=fg, background=self.CARD, font=font, anchor=anchor).grid(
            row=r, column=c, sticky='we', padx=(0, 18) if c < 3 else 0, pady=3)
        for c, text in enumerate(('Save value', 'On the figure', 'In the backup')):
            cell(0, c, text, self.MUTED, ('Segoe UI', 9))
        tk.Frame(inner, background=self.LINE, height=1).grid(row=1, column=0, columnspan=4, sticky='we', pady=(2, 4))
        keys = [k for k in RESTORE_FIELDS if k in a or k in b]
        if not keys:
            cell(2, 0, 'This figure has no progress values to compare.', self.MUTED)
        for r, key in enumerate(keys, start=2):
            va, vb = a.get(key), b.get(key)
            show = lambda v: '—' if v is None else f'{bin(v).count("1")} of 14' if key == 'upgrades' else field_text(key, v)
            arrow = field_arrow(key, vb, va)
            fg = self.TEXT if va != vb else self.FAINT
            cell(r, 0, FIELD_LABELS.get(key, key), self.MUTED if va == vb else self.TEXT)
            cell(r, 1, show(va), fg)
            cell(r, 2, show(vb), fg, ('Segoe UI Semibold', 10) if arrow else ('Segoe UI', 10))
            cell(r, 3, arrow, self.GOOD if arrow == '↑' else self.BAD, ('Segoe UI Semibold', 10))
        inner.columnconfigure(0, weight=1)

    def next_figure(self, first=False):  # Skip, Close, or after a restore
        if not first:
            self.done += self.current is not None
            if not self.queue:
                return self.dialog.destroy()
        self.current = self.queue.pop(0) if self.queue else None
        if self.current:
            self.show(self.current)
        else:  # opened with the button, nothing to offer: only "Other file…"
            self.figure_label.configure(text='Nothing to restore')
            self.uid_label.configure(text='')
            self.value_table(None, None)
            self.explain.configure(text='No backup differs from the figures on the real portal. '
                                        'To write another dump, use "Other file…".')
            self.write_button.state(['disabled'])
        self.update_counter()
        self.raise_dialog()

    def update_counter(self):
        total = self.done + (self.current is not None) + len(self.queue)
        self.counter.configure(text=f'Figure {self.done + 1} of {total}' if total > 1 else '')
        self.skip_button.configure(text='Skip' if self.queue else 'Close')

    def raise_dialog(self):
        d = self.dialog
        d.update_idletasks()
        if not hasattr(d, 'centred'):  # first show: centre on the screen, the main window may be hidden
            d.centred = True
            d.geometry(f'+{(d.winfo_screenwidth() - d.winfo_reqwidth()) // 2}'
                       f'+{(d.winfo_screenheight() - d.winfo_reqheight()) // 3}')
        d.deiconify()
        d.lift()
        d.update_idletasks()
        hwnd = int(d.wm_frame(), 16)
        ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
        game = ctypes.windll.user32.GetForegroundWindow()
        if game and game != hwnd and not hasattr(d, 'back_to'):  # the game gets the focus back when it closes
            d.back_to = game
            d.bind('<Destroy>', lambda e: e.widget is d and take_foreground(d.back_to))
        take_foreground(hwnd)
        d.focus_force()
        d.bell()

    def restore_current(self):
        if self.current and self.current[3]:
            self.restore_file(self.current[0])

    def restore_other(self):
        from tkinter import filedialog
        types = [('Skylander dumps', '*.sky'), ('All files', '*.*')]
        if self.current:  # this figure's dumps first
            types.insert(0, (f'{self.current[1]} dumps', f'*{self.current[1][-10:]}*.sky'))
        path = filedialog.askopenfilename(parent=self.dialog, initialdir=DUMPS, filetypes=types)
        if path:
            self.restore_file(path)

    def restore_file(self, path):
        from tkinter import messagebox
        name = os.path.basename(path)
        try:
            r = self.mirror.compare(path)
        except OSError as e:
            return messagebox.showerror('Not restored', str(e), parent=self.dialog)
        if r is None:
            return messagebox.showerror('Not restored', f'{name} is not a dump of a figure on the real portal. '
                                        'Place the figure first.', parent=self.dialog)
        uid, n = r
        if not n:
            return messagebox.showinfo('Nothing to write', f'{name} is the same as figure {uid}.', parent=self.dialog)
        if damaged(path):
            return messagebox.showerror('Not restored', f"{name}'s newest save is damaged: the game would refuse the "
                                        'figure, so it is not written.', parent=self.dialog)
        if not messagebox.askyesno('Write to figure?', (
                f'Write {n} block(s) from {name} to figure {uid}?\n\n'
                'This replaces the progress on the figure. What the figure holds now becomes its backup '
                f'("... ({uid}) - before restore <time>.sky"); its older backup goes to the Recycle Bin.'),
                icon='warning', default='no', parent=self.dialog) or not self.unsynced_ok(uid, self.dialog):
            return
        try:
            self.mirror.restore(path)
        except (OSError, ValueError) as e:
            return messagebox.showerror('Not restored', str(e), parent=self.dialog)
        self.say(f'Writing {name} to figure {uid}…')  # restore_ended() says how it went
        self.next_figure()

    def toggle_write_back(self):
        n = self.mirror.set_write_back(self.wb.get())
        self.remember(write_back=self.wb.get())
        self.say('write-back to real figures ' + ('ON' if self.wb.get() else 'off')
                 + (f': catching up {n} block(s) saved earlier' if n else ''))

    def load(self, path):
        try:
            path, data = open_dump(path)
        except (OSError, ValueError) as e:
            return self.say(f'Not loaded: {e}')
        with self.server.cv:
            if any(s.path and os.path.normcase(s.path) == os.path.normcase(path) for s in self.portal.slots):
                return self.say(f'{os.path.basename(path)} is already on the portal')
            if any(s.path and bytes(s.data[:4]) == data[:4] for s in self.portal.slots):  # two copies of one figure:
                return self.say(f'{figure_name(data)} ({data[:4].hex()}) is already on the portal, '  # the game sees two
                                'from another file: unload it first')  # identical toys, each saving its own progress
            n = self.portal.load(data, path)
        self.say(f'{os.path.basename(path)} -> slot {n + 1}' if n is not None else 'Portal full')
        self.refresh()

    def ask_load(self):
        from tkinter import filedialog
        paths = filedialog.askopenfilenames(initialdir=DUMPS, filetypes=[('Skylander dumps', '*.sky'), ('All files', '*.*')])
        if paths and self.replace is not None:  # opened from "Replace with…": the figure being replaced goes first
            with self.server.cv:
                if self.portal.slots[self.replace].path:
                    self.portal.remove(self.replace)
        self.replace = None
        for p in paths:
            self.load(p)

    def open_picker(self, replace=None):
        """In-app window to add a figure: the figures in dumps/ (current copy or backup), a new blank figure of
        any Skylander in figure_details.json, or a team. The file explorer is only behind "Open a .sky file…".
        replace: a virtual slot whose figure the picked one takes the place of (right-click, "Replace with…")."""
        import tkinter as tk
        from tkinter import ttk
        if getattr(self, 'picker', None) is not None and self.picker.winfo_exists():
            if replace is None and self.replace is None:
                return self.picker.lift()
            self.picker.destroy()
        self.replace = replace
        self.yours = {e[1]: e for e in played()}
        self.health = {}  # uid -> (figure_info of the current copy or None, backup damaged)
        self.keys = {}  # uid -> "id:variant"
        for name, uid, current, backup, when in self.yours.values():
            try:
                with open(current or backup, 'rb') as f:
                    self.keys[uid] = figure_key(f.read(32))
            except (OSError, TypeError, struct.error):
                pass
        self.owned = set(self.keys.values())  # "id:variant" of every figure in dumps/
        # read from the real portal: such a figure always keeps a backup (original, saved or before restore);
        # created and imported figures never get one
        held = backups()
        self.physical = {self.keys[u] for u in held if u in self.keys}
        for name, uid, current, backup, when in self.yours.values():
            try:
                with open(current, 'rb') as f:
                    info = figure_info(f.read())
            except (OSError, TypeError):
                info = None
            self.health[uid] = (info, bool(backup) and damaged(backup))
        p = self.picker = tk.Toplevel(self.root)
        with self.server.cv:
            replaced = self.portal.slots[replace].path if replace is not None else None
        title = f'Replace {figure_name(self.portal.slots[replace].data)}' if replaced else 'Add a Skylander'
        p.title(title)
        p.configure(background=self.CARD)
        p.transient(self.root)
        p.minsize(640, 480)
        body = ttk.Frame(p, style='Card.TFrame', padding=(22, 18, 22, 14))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=title, style='Section.TLabel').pack(anchor='w')

        self.query = tk.StringVar()
        box = ttk.Frame(body, style='Card.TFrame')
        box.pack(fill='x', pady=(12, 10))
        search = ttk.Entry(box, textvariable=self.query, style='Search.TEntry', font=('Segoe UI', 11))
        search.pack(fill='x')
        hint = ttk.Label(box, text='Search by name, game or element', style='Search.TLabel')
        hint.place(x=12, rely=0.5, anchor='w')
        hint.bind('<Button-1>', lambda e: search.focus_set())

        def typed(*_):
            if self.query.get():
                hint.place_forget()
            else:
                hint.place(x=12, rely=0.5, anchor='w')
            self.fill_picker()
        self.query.trace_add('write', typed)

        self.tab = tk.StringVar(value='yours' if self.yours else 'all')
        tabs = ttk.Frame(body, style='Card.TFrame')
        tabs.pack(fill='x')
        self.tab_buttons = {}
        for key in ('yours', 'all') if replace is not None else ('yours', 'all', 'teams'):
            self.tab_buttons[key] = ttk.Radiobutton(tabs, variable=self.tab, value=key, style='Tab.TRadiobutton',
                                                    command=self.switch_tab)
            self.tab_buttons[key].pack(side='left', padx=(0, 4))
        self.filters = ttk.Frame(body, style='Card.TFrame')  # Your and All Skylanders; hidden for Teams
        self.game, self.element, self.have = (tk.StringVar(value=v) for v in ('All games', 'All elements', 'Everything'))
        for var, values, width in ((self.game, ['All games', *dict.fromkeys(g for g, _ in DETAILS.values())], 18),
                                   (self.element, ['All elements', *sorted({e for _, e in DETAILS.values() if e})], 14),
                                   (self.have, list(self.HAVE), 14)):
            box = ttk.Combobox(self.filters, textvariable=var, state='readonly', width=width, values=values)
            box.pack(side='left', padx=(0, 8), pady=(8, 0))
            box.bind('<<ComboboxSelected>>', lambda e: (e.widget.selection_clear(), self.fill_picker()))
        self.sort = {}  # tab -> (column, descending): a click on a column heading
        self.view = tk.StringVar(value=self.settings().get('picker_view', 'table') if os.path.isdir(THUMBS) else 'table')
        if os.path.isdir(THUMBS):  # pictures only when there is a thumbnails folder (Get pictures, or the user's own)
            for value, text in (('pictures', 'Pictures' if self.pictures else 'Cards'), ('table', 'List')):
                ttk.Radiobutton(self.filters, text=text, value=value, variable=self.view, style='Tab.TRadiobutton',
                                command=lambda: (self.remember(picker_view=self.view.get()), self.fill_picker())
                                ).pack(side='right', pady=(8, 0), padx=(0, 4))
        else:
            ttk.Button(self.filters, text='Get pictures…', command=self.get_pictures).pack(side='right', pady=(8, 0))
        # All Skylanders: what you have per game; a click on a game filters on it (Text: it wraps, and tags take clicks)
        self.summary = tk.Text(body, height=1, wrap='word', relief='flat', borderwidth=0, highlightthickness=0,
                               background=self.CARD, foreground=self.MUTED, font=('Segoe UI', 10), cursor='arrow')
        self.summary.tag_configure('on', foreground=self.ACCENT, font=('Segoe UI Semibold', 10))
        self.summary.tag_bind('game', '<Enter>', lambda e: self.summary.configure(cursor='hand2'))
        self.summary.tag_bind('game', '<Leave>', lambda e: self.summary.configure(cursor='arrow'))
        self.summary_anchor = tk.Frame(body, background=self.LINE, height=1)
        self.summary_anchor.pack(fill='x', pady=(8, 0))
        self.filters.pack(fill='x', before=self.summary_anchor)

        table = ttk.Frame(body, style='Card.TFrame')
        table.pack(fill='both', expand=True, pady=(6, 0))
        self.lists = {}
        for key, cols in (('yours', (('figure', 'Skylander', 200), ('villain', 'Villain', 120), ('level', 'Level', 55),
                                     ('gold', 'Gold', 70), ('have', 'You have', 80), ('uid', 'ID', 85),
                                     ('played', 'Last played', 125), ('backup', 'Backup', 170))),
                          ('all', (('figure', 'Skylander', 280), ('game', 'Game', 140), ('element', 'Element', 90),
                                   ('owned', 'You have', 90))),
                          ('teams', (('team', 'Team', 160), ('size', 'Size', 60), ('figures', 'Figures', 420)))):
            t = ttk.Treeview(table, columns=[c[0] for c in cols], show='headings', selectmode='browse')
            for c, title, width in cols:
                t.heading(c, text=title, anchor='w', command=lambda tab=key, c=c: self.sort_by(tab, c))
                t.column(c, width=width, minwidth=60, anchor='w', stretch=c in ('figure', 'figures'))
            t.tag_configure('odd', background=self.ODD)
            t.tag_configure('loaded', foreground=self.FAINT)
            t.tag_configure('broken', foreground=self.BAD)
            if key == 'yours':  # the figure ID stays searchable, but is not a column of its own
                t['displaycolumns'] = [c[0] for c in cols if c[0] != 'uid']
            t.bind('<<TreeviewSelect>>', lambda e: self.picker_buttons())
            t.bind('<Double-1>', lambda e: self.pick(self.DEFAULT_PICK[self.tab.get()]))
            self.cell_tips(t)
            self.lists[key] = t
        self.pick_scroll = ttk.Scrollbar(table)
        self.pick_scroll.pack(side='right', fill='y')
        self.cards = tk.Canvas(table, background=self.CARD, highlightthickness=0)  # the Pictures view (draw_cards)
        self.cards.bind('<Configure>', lambda e: self.draw_cards() if self.cards.winfo_manager() else None)
        self.cards.bind('<MouseWheel>', lambda e: self.cards.yview_scroll(-e.delta // 120 * 2, 'units'))
        self.thumbs = {}  # 'id:variant' -> PhotoImage, or None when there is no picture
        self.nothing = ttk.Label(table, style='CardMuted.TLabel')

        bar = ttk.Frame(p, padding=(22, 12))  # packed before the list, so the buttons always keep their room
        bar.pack(fill='x', side='bottom', before=body)
        tk.Frame(p, background=self.LINE, height=1).pack(fill='x', side='bottom', before=body)
        ttk.Button(bar, text='Open a .sky file…', command=lambda: (p.destroy(), self.ask_load())).pack(side='left')
        self.actions = {'yours': ttk.Frame(bar), 'all': ttk.Frame(bar), 'teams': ttk.Frame(bar)}
        self.pick_current = ttk.Button(self.actions['yours'], text='Put on portal', style='Accent.TButton',
                                       command=lambda: self.pick('current'))
        self.pick_current.pack(side='right')
        self.pick_backup = ttk.Button(self.actions['yours'], text='Put backup on portal', command=lambda: self.pick('backup'))
        self.pick_backup.pack(side='right', padx=(0, 8))
        self.pick_new = ttk.Button(self.actions['all'], text='Create new figure', style='Accent.TButton',
                                   command=lambda: self.pick('new'))
        self.pick_new.pack(side='right')
        self.fav_buttons = {}  # Your and All Skylanders: ★ Favourite / Remove ★
        for tab in ('yours', 'all'):
            self.fav_buttons[tab] = ttk.Button(self.actions[tab], text='★ Favourite', command=self.toggle_favourite)
            self.fav_buttons[tab].pack(side='right', padx=(0, 8))
        self.pick_team = ttk.Button(self.actions['teams'], text='Put team on portal', style='Accent.TButton',
                                    command=lambda: self.pick('team'))
        self.pick_team.pack(side='right')
        self.drop_team = ttk.Button(self.actions['teams'], text='Remove', command=self.remove_team)
        self.drop_team.pack(side='right', padx=(0, 8))
        self.edit_team_button = ttk.Button(self.actions['teams'], text='Edit…', command=self.edit_team)
        self.edit_team_button.pack(side='right', padx=(0, 8))
        ttk.Button(self.actions['teams'], text='Save the portal as a team…', command=self.save_team).pack(side='right', padx=(0, 8))
        p.bind('<Return>', lambda e: self.pick(self.DEFAULT_PICK[self.tab.get()]))
        p.bind('<Escape>', lambda e: p.destroy())
        self.switch_tab()
        left, top, right, bottom = monitor_area(self.root.winfo_rootx() + self.root.winfo_width() // 2,
                                                self.root.winfo_rooty() + self.root.winfo_height() // 2)
        w, h = min(max(780, p.winfo_reqwidth()), right - left - 40), 600  # wide enough for the fitted columns
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2  # centred over the main window,
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
        x, y = place_on(x, y, w, h, self.root)  # but on its monitor
        p.geometry(f'{w}x{h}+{x}+{y}')
        search.focus_set()

    MAX_COLUMN = 300  # pixels; fit_columns

    def fit_columns(self, tree, rows, window, extra):
        """Size each column to its widest text (heading included), so nothing is cut off, and widen the
        window when the columns need more room (up to the screen). extra: the window's own margins."""
        from tkinter import font
        body, head = font.nametofont('TkDefaultFont'), font.Font(family='Segoe UI Semibold', size=9)
        total = 0
        for k, col in enumerate(tree['columns']):
            w = min(max([head.measure(tree.heading(col, 'text'))] + [body.measure(str(r[k])) for r in rows]) + 24,
                    self.MAX_COLUMN)  # a long name no longer widens the window: cell_tips shows it whole
            tree.column(col, width=w, minwidth=min(w, 120))
            shown = tree['displaycolumns']
            total += w if tuple(shown) == ('#all',) or col in shown else 0
        window.update_idletasks()
        left, top, right, bottom = monitor_area(window.winfo_rootx() + window.winfo_width() // 2,
                                                window.winfo_rooty() + window.winfo_height() // 2)
        need = min(total + extra, right - left - 40)
        if window.winfo_width() < need:
            x = max(left, min(window.winfo_x() - (need - window.winfo_width()) // 2, right - need))
            height = max(window.winfo_height(), window.winfo_reqheight())  # never shorter than its contents
            window.geometry(f'{need}x{height}+{x}+{window.winfo_y()}')

    def switch_tab(self):
        for key, t in self.lists.items():
            t.pack_forget()
            self.actions[key].pack_forget()
        t = self.lists[self.tab.get()]
        t.pack(side='left', fill='both', expand=True)
        t.configure(yscrollcommand=self.pick_scroll.set)
        self.pick_scroll.configure(command=t.yview)
        self.cards.pack_forget()
        self.actions[self.tab.get()].pack(side='right')
        if self.tab.get() == 'teams':
            self.filters.pack_forget()
        elif not self.filters.winfo_ismapped():
            self.filters.pack(fill='x', before=self.summary_anchor)
        self.fill_picker()

    def fill_picker(self):
        q = self.query.get().strip().lower()
        with self.server.cv:
            loaded = {bytes(s.data[:4]).hex() for s in self.portal.slots if s.path}
        held, favs = backups(), self.favourites()
        if self.tab.get() == 'teams':
            rows = [(name, (name, f'{len(paths)} figure{"s" * (len(paths) != 1)}', ', '.join(
                        (DUMP_NAME.fullmatch(os.path.basename(p)) or [None, os.path.basename(p)])[1]
                        + ('' if os.path.exists(self.team_file(p)) else ' (file missing)') for p in paths)), False)
                    for name, paths in self.teams().items()]
        elif self.tab.get() == 'yours':
            rows = []
            for name, uid, current, backup, when in self.yours.values():
                kind = os.path.basename(backup)[:-4].split(') - ', 1)[1] if backup else 'none'
                kind = re.sub(r'(\d\d)\.(\d\d)\.\d\d(-\d+)?$', r'\1:\2', kind)  # 'saved 2026-10-11 13:12'
                info, backup_bad = self.health[uid]
                label = ('★ ' if self.keys.get(uid) in favs else '') + name + (f' "{info.nickname}"' if info and info.nickname else '')
                label += ' (damaged save)' if info and info.damaged else ' (on the portal)' if uid in loaded else ''
                rows.append((uid, (label, info.villains[0] if info and info.villains else '', info.level if info and info.level else '', f'{info.gold:,}' if info and info.gold is not None else '',
                                   self.have_word(self.keys.get(uid), uid in held), uid,
                                   time.strftime('%Y-%m-%d %H:%M', time.localtime(when)),
                                   kind + (' (damaged)' if backup_bad else '')), uid in loaded))
        else:
            rows = [(key, (('★ ' if key in favs else '') + NAMES.get(key, key), *details, self.have_word(key)), False)
                    for key, details in sorted(DETAILS.items(), key=lambda kv: NAMES.get(kv[0], kv[0]).lower())]
        game = self.game.get() if self.tab.get() != 'teams' else 'All games'
        if self.tab.get() != 'teams':
            key_of = (lambda r: r[0]) if self.tab.get() == 'all' else (lambda r: self.keys.get(r[0]))
            have_col = 3 if self.tab.get() == 'all' else 4
            element, have = self.element.get(), self.HAVE[self.have.get()]
            rows = [r for r in rows if (game == 'All games' or DETAILS.get(key_of(r), ('',))[0] == game)
                    and (element == 'All elements' or DETAILS.get(key_of(r), ('', ''))[1] == element)
                    and (have is None or (key_of(r) in favs if have == '★' else r[1][have_col] == have))]
            col, down = self.sort.get(self.tab.get(), (None, False))
            if col is not None:
                k = self.lists[self.tab.get()]['columns'].index(col)
                number = lambda v: (0, float(str(v).replace(',', ''))) if re.fullmatch(r'[\d,.]+', str(v)) else (1, str(v).lower())
                rows = sorted((r for r in rows if str(r[1][k])), key=lambda r: number(r[1][k]), reverse=down) + [
                    r for r in rows if not str(r[1][k])]  # empty cells last, either way round
        shown = [r for r in rows if not q or q in r[0] or any(q in str(v).lower() for v in r[1][:3])]
        t = self.lists[self.tab.get()]
        if not getattr(t, 'fitted', False) or self.tab.get() == 'teams':  # teams change while the window is open
            t.fitted = True
            self.fit_columns(t, [r[1] for r in rows], self.picker, extra=60)
        t.delete(*t.get_children())
        for n, (iid, values, on) in enumerate(shown):
            info = self.health.get(iid, (None,))[0] if self.tab.get() == 'yours' else None
            tags = (('odd',) if n % 2 else ()) + (('loaded',) if on else ()) + (('broken',) if info and info.damaged else ())
            t.insert('', 'end', iid=iid, values=values, tags=tags)
        pictures = self.view.get() == 'pictures' and self.tab.get() != 'teams'
        if pictures != self.cards.winfo_ismapped():  # the table stays filled: it holds the selection for the buttons
            if pictures:
                t.pack_forget()
                self.cards.pack(side='left', fill='both', expand=True)
                self.cards.configure(yscrollcommand=self.pick_scroll.set)
                self.pick_scroll.configure(command=self.cards.yview)
            else:
                self.cards.pack_forget()
                t.pack(side='left', fill='both', expand=True)
                self.pick_scroll.configure(command=t.yview)
        self.shown = shown
        if shown:
            t.selection_set(shown[0][0])
            self.nothing.place_forget()
        else:
            self.nothing.configure(text=f"Nothing matches '{self.query.get().strip()}'." if q else
                                   'Nothing with these filters.' if self.tab.get() != 'teams' and (game, self.element.get(),
                                   self.have.get()) != ('All games', 'All elements', 'Everything') else
                                   'No teams yet. Put figures on the portal and click "Save portal as team…".'
                                   if self.tab.get() == 'teams' else
                                   'No figures yet. Place one on the real portal, or create one under All Skylanders.')
            self.nothing.place(relx=0.5, rely=0.4, anchor='center')
        if self.tab.get() == 'all':  # how much of each game's figures you have
            games = {}
            for key, (g, _) in DETAILS.items():
                games.setdefault(g, [0, 0])[1] += 1
                games[g][0] += key in self.physical  # figures you hold; created and imported ones are extra
            extra = len({k for k in self.owned if k in DETAILS} - self.physical)
            text = self.summary
            text.configure(state='normal')
            text.delete('1.0', 'end')
            text.insert('end', f'You own {sum(v[0] for v in games.values())} of {len(DETAILS)}'
                               + (f' (+{extra} on PC only)' if extra else '') + ':  ')
            for k, (g, (have, total)) in enumerate(games.items()):
                text.insert('end', f'{g} {have}/{total}', ('game', f'game{k}') + (('on',) if g == game else ()), '   ')
                text.tag_bind(f'game{k}', '<Button-1>', lambda e, g=g: self.filter_game(g))
            text.configure(state='disabled')
            text.pack(fill='x', pady=(6, 0), before=self.summary_anchor)
            text.update_idletasks()
            lines = text.count('1.0', 'end', 'displaylines')  # a tuple, or an int with newer Tk wrappers
            text.configure(height=max(1, lines[0] if isinstance(lines, tuple) else lines or 1))
        else:
            self.summary.pack_forget()
        if pictures:
            self.cards.yview_moveto(0)
            self.cards.after_idle(self.draw_cards)  # once the canvas has its width
        self.tab_buttons['yours'].configure(text=f'Yours ({len(self.yours)})')
        self.tab_buttons['all'].configure(text=f'All Skylanders ({len(DETAILS)})')
        if 'teams' in self.tab_buttons:
            self.tab_buttons['teams'].configure(text=f'Teams ({len(self.teams())})')
        self.picker_buttons()

    HAVE = {'Everything': None, 'Physical': '✓ Physical', 'On PC only': 'On PC', 'Favourites': '★',
            'Not yet': ''}  # the "what you have" filter -> its word in the YOU HAVE column ('★': favourites)

    def have_word(self, key, physical=None):
        """'✓ Physical' (read from your real portal), 'On PC' (a file only: created or imported), or '' for a figure
        ('id:variant'). physical: for one figure in Yours, whether it has a backup."""
        if physical if physical is not None else key in self.physical:
            return '✓ Physical'
        return 'On PC' if physical is not None or key in self.owned else ''

    def favourites(self):
        """'id:variant' of the figures marked with a ★ (shared by Your and All Skylanders)."""
        return set(self.settings().get('favourites') or [])

    def toggle_favourite(self):
        tab = self.tab.get()
        sel = self.lists[tab].selection()
        key = sel and (sel[0] if tab == 'all' else self.keys.get(sel[0]))
        if key:
            self.remember(favourites=sorted(self.favourites() ^ {key}))
            self.fill_picker()
            if self.lists[tab].exists(sel[0]):
                self.lists[tab].selection_set(sel[0])
                self.lists[tab].see(sel[0])
                self.picker_buttons()

    def get_pictures(self):
        """Download the figure pictures (download_pictures) without blocking the window, then reopen Add Skylander
        with the Table / Pictures switch."""
        from tkinter import messagebox
        if not messagebox.askyesno('Get pictures', (
                'Download pictures of all figures (about 13 MB) from github.com/rhsts/portalsync-pictures?\n\n'
                'They are put in the "thumbnails" folder next to PortalSync. The artwork belongs to Activision; the '
                'pictures were collected by fans.'), parent=self.picker):
            return
        result = {}
        threading.Thread(target=lambda: result.update(done=self.try_download()), daemon=True).start()
        self.say('Downloading figure pictures…')

        def wait():
            if 'done' not in result:
                return self.root.after(200, wait)
            n, error = result['done']
            if error:
                return self.say(f'Pictures not downloaded: {error}')
            self.say(f'{n} figure pictures downloaded')
            self.remember(picker_view='pictures')
            if getattr(self, 'picker', None) is not None and self.picker.winfo_exists():
                self.picker.destroy()
            self.open_picker()
        wait()

    @staticmethod
    def try_download():
        try:
            return download_pictures(), None
        except (OSError, ValueError, __import__('zipfile').BadZipFile) as e:
            return 0, e

    CARD_W, CARD_H = 136, 176  # a picture card in the Pictures view

    def thumb(self, key):
        """The picture for 'id:variant' from the thumbnails folder (scaled down to fit 96 x 96), or None."""
        import tkinter as tk
        if not self.pictures:  # Settings: no figure pictures (the view is then called Cards)
            return None
        if key not in self.thumbs:
            try:
                path = os.path.join(THUMBS, key.replace(':', '_') + '.png')
                if not os.path.exists(path):  # e.g. a created Golden Queen, variant 0: the real figure's picture
                    path = (sorted(glob.glob(os.path.join(glob.escape(THUMBS), key.split(':')[0] + '_*.png'))) or [path])[0]
                img = tk.PhotoImage(master=self.picker, file=path)
                scale = max(1, -(-max(img.width(), img.height()) // 96))
                self.thumbs[key] = img.subsample(scale) if scale > 1 else img
            except (tk.TclError, AttributeError):
                self.thumbs[key] = None
        return self.thumbs[key]

    def draw_cards(self):
        """The Pictures view: a card per shown figure (picture, name, what you have), in rows that fill the width.
        A click selects the figure in the (hidden) table, so the buttons work as usual; a double-click picks it."""
        c, tab = self.cards, self.tab.get()
        c.delete('all')
        t = self.lists[tab]
        sel = set(t.selection())
        per_row = max(1, c.winfo_width() // self.CARD_W)
        for k, (iid, values, on) in enumerate(getattr(self, 'shown', [])):
            key = iid if tab == 'all' else self.keys.get(iid, '')
            x, y = k % per_row * self.CARD_W + 4, k // per_row * self.CARD_H + 4
            tag = f'card{k}'
            c.create_rectangle(x, y, x + self.CARD_W - 8, y + self.CARD_H - 8, tags=(tag,), width=1,
                               fill=self.SELECTED if iid in sel else self.CARD, outline=self.LINE)
            img = self.thumb(key) if key else None
            if img:
                c.create_image(x + self.CARD_W // 2 - 4, y + 56, image=img, tags=(tag,))
            else:
                c.create_text(x + self.CARD_W // 2 - 4, y + 56, text=NAMES.get(key, values[0])[:2], tags=(tag,),
                              fill=self.FAINT, font=('Segoe UI Semibold', 22))
            name = ('★ ' if key in self.favourites() else '') + (  # without "(on the portal)"
                NAMES.get(key, values[0]) if tab == 'all' else self.yours[iid][0])
            c.create_text(x + self.CARD_W // 2 - 4, y + 112, text=name, width=self.CARD_W - 18, justify='center',
                          anchor='n', tags=(tag,), font=('Segoe UI', 9), fill=self.FAINT if on else self.TEXT)
            have = values[3] if tab == 'all' else values[4]
            if have:
                c.create_text(x + self.CARD_W // 2 - 4, y + self.CARD_H - 16, text=have, tags=(tag,),
                              font=('Segoe UI', 8), fill=self.MUTED)
            c.tag_bind(tag, '<Button-1>', lambda e, iid=iid: (t.selection_set(iid), t.see(iid), self.draw_cards()))
            c.tag_bind(tag, '<Double-1>', lambda e, iid=iid: (t.selection_set(iid), self.pick(self.DEFAULT_PICK[tab])))
        rows = -(-len(getattr(self, 'shown', [])) // per_row)
        c.configure(scrollregion=(0, 0, per_row * self.CARD_W, rows * self.CARD_H + 8))

    def sort_by(self, tab, column):
        """A click on a column heading: sort by it, a second click the other way round (▲ / ▼ in the heading)."""
        col, down = self.sort.get(tab, (None, False))
        self.sort[tab] = (column, not down if col == column else False)
        t = self.lists[tab]
        for c in t['columns']:
            text = t.heading(c, 'text').rstrip(' ▲▼')
            t.heading(c, text=text + ((' ▼' if self.sort[tab][1] else ' ▲') if c == column else ''))
        self.fill_picker()

    def filter_game(self, game):
        """A click on a game's count: show only that game, or all games again when it is shown already."""
        self.game.set('All games' if self.game.get() == game else game)
        self.fill_picker()

    def picker_buttons(self):
        sel = self.lists[self.tab.get()].selection()
        e = self.yours.get(sel[0]) if sel and self.tab.get() == 'yours' else None
        on = e is not None and 'loaded' in self.lists['yours'].item(e[1], 'tags')
        info, backup_bad = self.health.get(e[1], (None, False)) if e else (None, False)
        self.pick_current.state(['!disabled'] if e and e[2] and not on and not (info and info.damaged) else ['disabled'])
        self.pick_backup.state(['!disabled'] if e and e[3] and not on and not backup_bad else ['disabled'])
        self.pick_new.state(['!disabled'] if sel and self.tab.get() == 'all' else ['disabled'])
        tab = self.tab.get()
        if tab in self.fav_buttons:
            key = sel and (sel[0] if tab == 'all' else self.keys.get(sel[0]))
            self.fav_buttons[tab].state(['!disabled'] if key else ['disabled'])
            self.fav_buttons[tab].configure(text='Remove ★' if key and key in self.favourites() else '★ Favourite')
        for b in (self.pick_team, self.drop_team, self.edit_team_button):
            b.state(['!disabled'] if sel and self.tab.get() == 'teams' else ['disabled'])

    DEFAULT_PICK = {'yours': 'current', 'all': 'new', 'teams': 'team'}  # Enter and double-click

    def pick(self, what):
        from tkinter import messagebox
        sel = self.lists[self.tab.get()].selection()
        if not sel:
            return
        if what == 'team':
            self.picker.destroy()
            paths = [self.team_file(p) for p in self.teams()[sel[0]]]
            for path in paths:
                if os.path.exists(path):
                    self.load(path)
            missing = [os.path.basename(p) for p in paths if not os.path.exists(p)]
            if missing:
                messagebox.showwarning('Team', f'{len(missing)} file(s) of "{sel[0]}" are missing, so they were not '
                                       'loaded:\n\n' + '\n'.join(missing), parent=self.root)
            return
        with self.server.cv:  # Swapper halves on the portal now (1 bottom, 2 top), and the figures loaded
            halves = {struct.unpack_from('<H', s.data, 0x10)[0] // 1000 for s in self.portal.slots if s.path}
            loaded = {bytes(s.data[:4]).hex() for s in self.portal.slots if s.path}
        paths = []
        if what == 'new':
            for key in filter(None, (sel[0], None if self.replace is not None else partner(sel[0]))):
                data = new_figure(*map(int, key.split(':')))  # a Swapper comes with its other half
                path = dump_path(data, 'current')
                try:
                    os.makedirs(DUMPS, exist_ok=True)
                    save_dump(path, data)
                except OSError as e:
                    return self.say(f'Not created: {e}')
                log(f'created new figure {figure_name(data)} ({data[:4].hex()})')
                paths.append(path)
        else:
            e = self.yours[sel[0]]
            path = e[2] if what == 'current' else e[3]
            if not path or 'loaded' in self.lists['yours'].item(sel[0], 'tags'):
                return
            paths.append(path)
            other = partner(self.keys.get(sel[0], '0:0'))
            mine = other and next((u for u in self.yours if self.keys.get(u) == other and self.yours[u][2]
                         and u not in loaded), None)  # the newest played one
            if mine and self.replace is None and int(other.split(':')[0]) // 1000 not in halves:
                paths.append(self.yours[mine][2])  # its other half too, unless a half of that kind is on already
        self.picker.destroy()
        if self.replace is not None:
            with self.server.cv:
                if self.portal.slots[self.replace].path:
                    self.portal.remove(self.replace)
        for path in paths:
            self.load(path)
        if what == 'new' and 600 <= int(sel[0].split(':')[0]) < 700:
            messagebox.showinfo('Imaginators figure', (
                'Imaginators checks a signature that only factory-made figures have, so a created Imaginators '
                'figure needs a patch.\n\nCemu: Options → Graphic packs → Skylanders Imaginators → Mods → '
                'Signature Patch.\n\nRPCS3 has no such patch yet, so there the game calls the figure corrupted.'),
                parent=self.root)

    def teams(self):
        """{team name: [figure files]} from settings.json; files in the figures folder by name only."""
        return self.settings().get('teams') or {}

    @staticmethod
    def team_file(path):
        """A team member's file: a name alone is in the figures folder."""
        return path if os.path.isabs(path) else os.path.join(DUMPS, path)

    def edit_team(self):
        """Rename the selected team, take figures out, or add the figures on the portal now."""
        import tkinter as tk
        from tkinter import ttk
        sel = self.lists['teams'].selection()
        if not sel:
            return
        old = sel[0]
        members = list(self.teams()[old])
        d = tk.Toplevel(self.picker)
        d.title('Edit team')
        d.configure(background=self.CARD)
        d.transient(self.picker)
        d.resizable(False, False)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18))
        body.pack(fill='both')
        ttk.Label(body, text='Name', style='Card.TLabel').pack(anchor='w')
        name = tk.StringVar(value=old)
        ttk.Entry(body, textvariable=name, width=36).pack(fill='x', pady=(4, 12))
        ttk.Label(body, text='Figures', style='Card.TLabel').pack(anchor='w')
        box = tk.Listbox(body, height=8, activestyle='none', relief='flat', highlightthickness=1,
                         highlightbackground=self.FIELD_EDGE, background=self.CARD, foreground=self.TEXT,
                         selectbackground=self.SELECTED, selectforeground=self.TEXT, font=('Segoe UI', 10))
        box.pack(fill='x', pady=(4, 8))

        def show():
            box.delete(0, 'end')
            for p in members:
                box.insert('end', os.path.basename(p)[:-4] + ('' if os.path.exists(self.team_file(p)) else '  (file missing)'))

        def take_out():
            for k in reversed(box.curselection()):
                del members[k]
            show()

        def add_portal():
            with self.server.cv:
                here = [s.path for s in self.portal.slots if s.path]
            for p in here:
                p = os.path.basename(p) if os.path.normcase(os.path.dirname(p)) == os.path.normcase(DUMPS) else p
                if p not in members:
                    members.append(p)
            show()

        def save():
            new = name.get().strip()
            if new and members:
                self.remember(teams={**{k: v for k, v in self.teams().items() if k != old}, new: members})
                d.destroy()
                self.fill_picker()
                if self.lists['teams'].exists(new):
                    self.lists['teams'].selection_set(new)
        row = ttk.Frame(body, style='Card.TFrame')
        row.pack(fill='x')
        ttk.Button(row, text='Take out', command=take_out).pack(side='left')
        ttk.Button(row, text='Add the figures on the portal', command=add_portal).pack(side='left', padx=(8, 0))
        bar = ttk.Frame(d, padding=(22, 0, 22, 18), style='Card.TFrame')
        bar.pack(fill='x')
        ttk.Button(bar, text='Save', style='Accent.TButton', command=save).pack(side='right')
        ttk.Button(bar, text='Cancel', command=d.destroy).pack(side='right', padx=(0, 8))
        d.bind('<Escape>', lambda e: d.destroy())
        show()

    def save_team(self):
        """Save the figures now on the virtual portal as a team, under a name typed in a small window."""
        import tkinter as tk
        from tkinter import ttk
        with self.server.cv:
            paths = [s.path for s in self.portal.slots if s.path]
        if not paths:
            return self.say('Put figures on the portal first, then save them as a team.')
        paths = [os.path.basename(p) if os.path.normcase(os.path.dirname(p)) == os.path.normcase(DUMPS) else p
                 for p in paths]
        d = tk.Toplevel(self.picker)
        d.title('Save team')
        d.configure(background=self.CARD)
        d.transient(self.picker)
        d.resizable(False, False)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18))
        body.pack(fill='both')
        ttk.Label(body, text=f'Name for these {len(paths)} figures', style='Card.TLabel').pack(anchor='w')
        name = tk.StringVar(value=f'Team {len(self.teams()) + 1}')
        box = ttk.Entry(body, textvariable=name, width=32)
        box.pack(fill='x', pady=(8, 14))
        box.select_range(0, 'end')
        box.focus_set()

        def save():
            if name.get().strip():
                self.remember(teams={**self.teams(), name.get().strip(): paths})
                d.destroy()
                self.tab.set('teams')
                self.switch_tab()
        ttk.Button(body, text='Save', style='Accent.TButton', command=save).pack(side='right')
        ttk.Button(body, text='Cancel', command=d.destroy).pack(side='right', padx=(0, 8))
        d.bind('<Return>', lambda e: save())
        d.bind('<Escape>', lambda e: d.destroy())

    def remove_team(self):
        """Forget the selected team; its figure files stay."""
        sel = self.lists['teams'].selection()
        if sel:
            self.remember(teams={k: v for k, v in self.teams().items() if k != sel[0]})
            self.fill_picker()

    def popup(self, x, y, items):
        """A menu in the window's own style at screen position x, y (Windows' own menus can't be styled).
        items: (label, command, enabled) tuples, None for a line between groups. It closes on a choice, on
        Escape, and on a click anywhere else."""
        import tkinter as tk
        if getattr(self, 'menu', None) is not None and self.menu.winfo_exists():
            self.menu.destroy()
        m = self.menu = tk.Toplevel(self.root, background=self.LINE)  # the 1 px border
        m.overrideredirect(True)
        m.attributes('-topmost', True)
        inner = tk.Frame(m, background=self.CARD, padx=4, pady=4)
        inner.pack(padx=1, pady=1)

        def close(event=None):
            if m.winfo_exists():
                m.grab_release()
                m.destroy()

        def choose(command):
            close()
            command()
        for item in items:
            if item is None:
                tk.Frame(inner, background=self.LINE, height=1).pack(fill='x', padx=6, pady=4)
                continue
            label, command, enabled = item
            w = tk.Label(inner, text=label, anchor='w', background=self.CARD, padx=14, pady=6, font=('Segoe UI', 10),
                         foreground=self.TEXT if enabled else self.DISABLED, cursor='hand2' if enabled else '')
            w.pack(fill='x')
            if enabled:
                w.bind('<Enter>', lambda e, w=w: w.configure(background=self.HOVER))
                w.bind('<Leave>', lambda e, w=w: w.configure(background=self.CARD))
                w.bind('<ButtonRelease-1>', lambda e, c=command: choose(c))
        m.update_idletasks()
        left, top, right, bottom = monitor_area(x, y)  # the monitor clicked on
        x = max(left, min(x, right - m.winfo_reqwidth()))
        y = y if y + m.winfo_reqheight() <= bottom else max(top, y - m.winfo_reqheight())
        m.geometry(f'+{x}+{y}')
        m.bind('<Escape>', close)
        m.bind('<FocusOut>', close)  # clicked another program
        m.bind('<Button-1>', lambda e: close() if not (0 <= e.x_root - m.winfo_rootx() < m.winfo_width() and
                                                       0 <= e.y_root - m.winfo_rooty() < m.winfo_height()) else None)
        m.focus_force()
        m.grab_set()  # a click elsewhere in this program comes here first, and closes the menu

    @staticmethod
    def short_state(state):
        """'Portal connected' for 'real portal: claimed (Traptanium: ...)'; the full state is in the log."""
        state = re.split(r' \(| - ', state.removeprefix('real portal: '))[0]
        return {'claimed': 'Portal connected', 'looking': 'Looking for the portal'}.get(state, f'Portal {state}')

    def open_settings(self):
        """The Settings page: one column of cards (Saving, Emulators, Portal, All figures, Window), each row a name,
        a short hint and its switch or button. Changes are saved as they are made. Scrolls when the screen is short."""
        import tkinter as tk
        from tkinter import ttk
        if getattr(self, 'settings_window', None) is not None and self.settings_window.winfo_exists():
            return self.settings_window.lift()
        d = self.settings_window = tk.Toplevel(self.root)
        d.title('Settings')
        d.configure(background=self.BG)
        d.transient(self.root)
        d.resizable(False, False)
        bar = self.footer(d, 'Changes are saved as you make them.')
        body = self.scroll_body(d)
        ttk.Label(body, text='Settings', style='PlainTitle.TLabel').pack(anchor='w')
        switch = self.switch_button
        if self.mirror:
            g = self.group(body, 'Saving')
            switch(g.add('Write saves to real figures', 'Game progress goes onto the figure, not only into its copy '
                                                        'on this PC. Every block is read back to check it.'),
                   self.wb, self.toggle_write_back)
            restore_popup = tk.BooleanVar(value=self.settings().get('restore_popup', True))
            switch(g.add('Offer to put newer progress back on a figure',
                         'When a placed figure is behind its copy on this PC, PortalSync asks to update it.'),
                   restore_popup, lambda: self.remember(restore_popup=restore_popup.get()))
            daily = tk.BooleanVar(value=self.settings().get('daily_zip', True))
            switch(g.add('Daily backup', 'Once a day, every figure file goes into a zip in the daily backups '
                                         'folder. The last 7 are kept.'),
                   daily, lambda: self.remember(daily_zip=daily.get()))
            kept = tk.StringVar(value=str(self.settings().get('backups', 1)))

            def set_kept(*_):
                global BACKUPS_KEPT
                if kept.get().isdigit() and 1 <= int(kept.get()) <= 10:
                    BACKUPS_KEPT = int(kept.get())
                    self.remember(backups=BACKUPS_KEPT)
            kept.trace_add('write', set_kept)
            ttk.Spinbox(g.add('Backups kept per figure', 'Older copies beyond this go to the Recycle Bin. The first '
                                                         'copy ("original") always stays.'),
                        from_=1, to=10, textvariable=kept, width=4, state='readonly').pack()
            folder = self.settings().get('dumps') or DUMPS
            r = g.add('Figures folder', folder)

            def pick_folder():
                from tkinter import filedialog
                path = filedialog.askdirectory(parent=d, title='Folder for your figure files', initialdir=DUMPS)
                if not path:
                    return
                path = os.path.normpath(path)
                if same_folder(path, DUMPS):
                    self.remember(dumps=DUMPS, dumps_move_from=None)
                    r.hint.configure(text=DUMPS)
                else:
                    self.remember(dumps=path, dumps_move_from=DUMPS)
                    r.hint.configure(text=path + '\nYour files move there the next time PortalSync starts.')
            ttk.Button(r, text='Change…', command=pick_folder).pack()
            if not same_folder(folder, DUMPS):
                r.hint.configure(text=folder + '\nYour files move there the next time PortalSync starts.')

            g = self.group(body, 'Emulators')
            self.emulator_rows(g, d)
            full = tk.BooleanVar(value=self.settings().get('fullscreen', False))
            switch(g.add('Start games fullscreen', 'RPCS3 then starts without its own window.'), full,
                   lambda: self.remember(fullscreen=full.get()))

            g = self.group(body, 'Portal')
            lights = tk.BooleanVar(value=self.settings().get('lights', True))

            def set_lights():
                self.mirror.lights = lights.get()
                self.remember(lights=lights.get())
            switch(g.add('Lights', "The real portal's lights follow the game, as on a console."), lights, set_lights)
            sound = tk.StringVar(value=self.settings().get('sound', 'portal'))

            def set_sound():
                if getattr(self.server, 'sound', None):
                    self.server.sound.mode = sound.get()
                self.remember(sound=sound.get())
            self.segments(g.add('Trap sounds play on', 'The portal speaker needs a Traptanium Portal; without one '
                                                       'the sound plays on the PC.'),
                          sound, (('portal', 'Portal'), ('pc', 'PC'), ('off', 'Off')), set_sound)
            r = g.add('Portal speaker volume')
            percent = ttk.Label(r, style='CardMuted.TLabel', width=5, anchor='e')
            percent.pack(side='right')
            scale = ttk.Scale(r, from_=0, to=100, variable=self.volume, length=180,
                              command=lambda v: (self.set_volume(), percent.configure(text=f'{self.volume.get()} %')))
            scale.pack(side='right', padx=(0, 6))
            scale.bind('<ButtonRelease-1>', lambda e: self.remember(volume=self.volume.get()))
            percent.configure(text=f'{self.volume.get()} %')
            r = g.add('Something not working?', 'Test portal shows the real slots, the lights and the speaker. '
                                                'Check setup looks at usbip-win2, the driver and the emulators.')
            ttk.Button(r, text='Check setup…', command=self.open_setup_check).pack(side='right', padx=(8, 0))
            ttk.Button(r, text='Test portal…', command=self.open_portal_test).pack(side='right')

            g = self.group(body, 'All figures')
            ttk.Button(g.add('Back up every figure into one zip'), text='Back up…', command=self.backup_all).pack()
            ttk.Button(g.add('Put a backup back on a figure', 'For a figure on the real portal.'), text='Restore…',
                       command=self.open_restore).pack()

        g = self.group(body, 'Window')
        theme = tk.StringVar(value={True: 'dark', 'system': 'system'}.get(self.settings().get('dark'), 'light'))

        def set_theme():
            self.remember(dark={'dark': True, 'system': 'system'}.get(theme.get(), False))
            self.apply_theme()  # at once: before 1.8.0 it waited for the next start, which looked like it did nothing
        self.segments(g.add('Look'), theme, (('light', 'Light'), ('dark', 'Dark'), ('system', 'Like Windows')),
                      set_theme)
        switch(g.add('Show activity', 'The list of what happened, under the figures. Everything is also kept in '
                                      'portalsync.log.'), self.show_log, self.toggle_log)
        pictures = tk.BooleanVar(value=self.pictures)

        def set_pictures():
            self.pictures = pictures.get()
            self.remember(pictures=self.pictures)
            self.rows = None  # drawn again, with pictures or with element dots
        switch(g.add('Show figure pictures', 'Off: each figure shows a dot in its element colour instead.'),
               pictures, set_pictures)
        updates = tk.BooleanVar(value=self.settings().get('check_updates', True))
        switch(g.add('Check for a new version at start', 'When there is a newer one, a link in the main window '
                                                         'installs it.'),
               updates, lambda: self.remember(check_updates=updates.get()))

        def close():
            d.focus_set()
            d.update()
            d.destroy()
        ttk.Button(bar, text='Done', style='Accent.TButton', command=close).pack(side='right')
        d.bind('<Escape>', lambda e: close())
        d.protocol('WM_DELETE_WINDOW', close)
        self.fit_scroll(d)
        x = self.root.winfo_rootx() + (self.root.winfo_width() - d.winfo_reqwidth()) // 2  # over the main window,
        y = self.root.winfo_rooty() + 40
        d.geometry('+%d+%d' % place_on(x, y, d.winfo_reqwidth(), d.winfo_reqheight(), self.root))  # on its monitor

    def scroll_body(self, d, padding=(24, 20, 24, 24)):
        """The page of a window that scrolls when it is taller than the screen allows (Settings, Welcome).
        fit_scroll(d) sizes it once it is filled."""
        import tkinter as tk
        from tkinter import ttk
        canvas = tk.Canvas(d, background=self.BG, highlightthickness=0, borderwidth=0)
        scroll = ttk.Scrollbar(d, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side='left', fill='both', expand=True)
        body = ttk.Frame(canvas, style='Plain.TFrame', padding=padding)
        canvas.create_window(0, 0, window=body, anchor='nw')
        d.bind('<MouseWheel>', lambda e: canvas.yview_scroll(-e.delta // 120, 'units')
               if canvas.yview() != (0.0, 1.0) else None)
        d.page = canvas, scroll, body
        return body

    def fit_scroll(self, d):
        canvas, scroll, body = d.page
        d.update_idletasks()
        w, h = body.winfo_reqwidth(), body.winfo_reqheight()
        room = d.winfo_screenheight() - 200
        canvas.configure(width=w, height=min(h, room), scrollregion=(0, 0, w, h))
        if h > room:
            scroll.pack(side='right', fill='y', before=canvas)
        d.update_idletasks()

    def footer(self, d, note='', before=None):
        """A window's bottom bar, above a 1 px line: a muted note on the left; the buttons go on the right.
        Make it before the window's body (or pass before=body), so the buttons keep their room."""
        import tkinter as tk
        from tkinter import ttk
        bar = ttk.Frame(d, style='Card.TFrame', padding=(24, 12))
        bar.pack(side='bottom', fill='x', **({'before': before} if before else {}))
        tk.Frame(d, background=self.LINE, height=1).pack(side='bottom', fill='x', **({'before': before} if before else {}))
        if note:
            ttk.Label(bar, text=note, style='CardMuted.TLabel').pack(side='left')
        return bar

    def group(self, parent, title=None, width=380):
        """A titled card of rows split by 1 px lines. Its add(name, hint) makes a row and returns the row's right
        side, for its switch or buttons; the hint label is that frame's .hint."""
        import tkinter as tk
        from tkinter import ttk
        if title:
            ttk.Label(parent, text=title, style='PlainStrong.TLabel').pack(anchor='w', pady=(20, 6))
        edge = tk.Frame(parent, background=self.LINE)
        edge.pack(fill='x')
        box = tk.Frame(edge, background=self.CARD)
        box.pack(fill='both', expand=True, padx=1, pady=1)

        def add(name, hint=None):
            if box.winfo_children():
                tk.Frame(box, background=self.LINE, height=1).pack(fill='x', padx=16)
            r = ttk.Frame(box, style='Card.TFrame', padding=(16, 10))
            r.pack(fill='x')
            right = ttk.Frame(r, style='Card.TFrame')
            right.pack(side='right', padx=(20, 0))
            words = ttk.Frame(r, style='Card.TFrame')
            words.pack(side='left', fill='x', expand=True)
            ttk.Label(words, text=name, style='Card.TLabel').pack(anchor='w')
            right.hint = ttk.Label(words, text=hint or '', style='Hint.TLabel', wraplength=width, justify='left')
            if hint:
                right.hint.pack(anchor='w', pady=(1, 0))
            return right
        box.add = add
        return box

    def switch_button(self, parent, var, command):
        from tkinter import ttk
        ttk.Checkbutton(parent, variable=var, style='Switch.TCheckbutton', command=command, takefocus=False).pack()

    def segments(self, parent, var, choices, command=None):
        """Joined buttons where one is chosen (a 'segmented control'), packed right to left in `parent`."""
        from tkinter import ttk
        for value, text in reversed(choices):
            ttk.Radiobutton(parent, text=text, value=value, variable=var, style='Segment.TRadiobutton',
                            command=command).pack(side='right')

    def emulator_rows(self, group, dialog):
        """A row in `group` per emulator: its program file (or that none was found) and Change… or Choose…."""
        emulators = self.emulators()
        from tkinter import ttk

        def browse(name, row, button):
            from tkinter import filedialog
            exe = filedialog.askopenfilename(parent=dialog, title=f'Where is {name}?', filetypes=[('Programs', '*.exe')])
            if exe:
                emulators[name] = os.path.normpath(exe)
                self.remember(emulators=emulators)
                row.hint.configure(text=emulators[name])
                button.configure(text='Change…')
        for name in EMULATOR_EXES:
            row = group.add(name, emulators.get(name) or 'Not found. Choose its program file to use it.')
            button = ttk.Button(row, text='Change…' if emulators.get(name) else 'Choose…')
            button.configure(command=lambda n=name, r=row, b=button: browse(n, r, b))
            button.pack()

    def welcome(self):
        """First start: the setup checklist and the main choices in one window, before the main window is built
        (so dark mode applies at once). Everything can be changed later in Settings."""
        import tkinter as tk
        from tkinter import ttk
        d = tk.Toplevel(self.root)
        d.title('Welcome to PortalSync')
        d.configure(background=self.BG)
        d.resizable(False, False)
        bar = self.footer(d, 'You can change all of these later in Settings.')
        body = self.scroll_body(d, padding=(28, 22, 28, 24))
        ttk.Label(body, text='Welcome to PortalSync', style='PlainTitle.TLabel').pack(anchor='w')
        ttk.Label(body, text='Your real Portal of Power, inside the emulator. Check the setup, pick a few options, '
                             'and start.', style='PlainMuted.TLabel', wraplength=440).pack(anchor='w', pady=(4, 0))
        ttk.Label(body, text='Setup', style='PlainStrong.TLabel').pack(anchor='w', pady=(20, 6))
        colours = {k: getattr(self, k) for k in self.LIGHT}
        setup_rows(body, setup_checks(self.mirror is not None, self.emulators()), colours, width=380).pack(fill='x')
        g = self.group(body, 'Choices', width=300)
        wb = tk.BooleanVar(value=self.settings().get('write_back', True))
        self.switch_button(g.add('Write saves to real figures', 'Game progress goes onto the figure, not only into '
                                                                'its copy on this PC.'), wb, None)
        lights = tk.BooleanVar(value=self.settings().get('lights', True))
        self.switch_button(g.add('Portal lights', 'The real portal glows like it does on a console.'), lights, None)
        sound = tk.StringVar(value=self.settings().get('sound', 'portal'))
        self.segments(g.add('Portal sound', 'Where Trap Team plays its trap sounds.'), sound,
                      (('portal', 'Portal'), ('pc', 'PC'), ('off', 'Off')))
        theme = tk.StringVar(value={True: 'dark', 'system': 'system'}.get(self.settings().get('dark'), 'light'))
        self.segments(g.add('Look'), theme, (('light', 'Light'), ('dark', 'Dark'), ('system', 'Like Windows')))
        updates = tk.BooleanVar(value=self.settings().get('check_updates', True))
        self.switch_button(g.add('Check for a new version at start'), updates, None)

        def done():
            self.remember(dark={'dark': True, 'system': 'system'}.get(theme.get(), False), write_back=wb.get(), sound=sound.get(), lights=lights.get(),
                          check_updates=updates.get(), setup_done=True)
            d.destroy()
        ttk.Button(bar, text='Start', style='Accent.TButton', command=done).pack(side='right')
        d.protocol('WM_DELETE_WINDOW', done)
        d.bind('<Return>', lambda e: done())
        self.fit_scroll(d)
        d.geometry(f'+{(d.winfo_screenwidth() - d.winfo_reqwidth()) // 2}+{(d.winfo_screenheight() - d.winfo_reqheight()) // 3}')
        d.focus_force()
        self.root.wait_window(d)

    def toggle_log(self):
        if self.show_log.get():
            self.activity.pack(fill='x', pady=(12, 0))
            self.log.see('end')
        else:
            self.activity.pack_forget()
        self.remember(show_log=self.show_log.get())

    def selected_slot(self):
        """(virtual slot, image) of the figure selected in the slot table, or None."""
        n = self.picked
        with self.server.cv:
            s = self.portal.slots[n] if n is not None else None
            return (n, bytes(s.data)) if s is not None and s.path and s.occupied() else None

    def edit_figure(self):
        picked = self.selected_slot()
        if picked:
            FigureEditor(self, picked[0])

    def clone_figure(self):
        """A copy of the selected figure under a new ID, as a file in dumps/: Add Skylander lists it."""
        from tkinter import messagebox
        picked = self.selected_slot()
        if not picked:
            return
        data = cloned(picked[1])
        path = dump_path(data, 'current')
        try:
            save_dump(path, data)
        except OSError as e:
            return messagebox.showerror('Clone figure', f'Not saved: {e}', parent=self.root)
        log(f'cloned {figure_name(data)} {picked[1][:4].hex()} as {os.path.basename(path)}')
        self.say(f'Cloned as {os.path.basename(path)} (new ID {data[:4].hex()}): find it under Add Skylander.')

    def compare_figure(self):
        """The selected figure side by side with one of its own copies in dumps/ or another loaded figure."""
        import tkinter as tk
        from tkinter import ttk
        picked = self.selected_slot()
        if not picked:
            return
        mine, uid = picked[1], picked[1][:4].hex()
        others = []
        for path in sorted(glob.glob(os.path.join(glob.escape(DUMPS), f'*({uid})*.sky')), key=os.path.getmtime, reverse=True):
            try:
                with open(path, 'rb') as f:
                    data = f.read()
            except OSError:
                continue
            if len(data) == 1024 and data != mine:
                others.append((os.path.basename(path)[:-4], data))
        with self.server.cv:
            others += [(f'{figure_name(s.data)} (slot {i + 1})', bytes(s.data)) for i, s in enumerate(self.portal.slots)
                       if s.path and s.occupied() and i != picked[0]]
        if not others:
            return self.say(f'Nothing to compare {figure_name(mine)} with: no other copy and no other figure loaded.')
        d = tk.Toplevel(self.root)
        d.title('Compare figures')
        d.configure(background=self.CARD)
        d.transient(self.root)
        name = figure_name(mine)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18, 22, 12))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=f'Compare {name} with', style='Section.TLabel').pack(anchor='w')
        choice = tk.StringVar(value=others[0][0])
        ttk.Combobox(body, textvariable=choice, values=[x[0] for x in others], state='readonly', width=64
                     ).pack(anchor='w', pady=(8, 0))
        line = ttk.Frame(body, style='Card.TFrame')
        line.pack(fill='x', pady=(10, 8))
        summary = ttk.Label(line, style='CardMuted.TLabel')
        summary.pack(side='left')
        only = tk.StringVar(value='diff')
        self.segments(line, only, (('diff', 'Only differences'), ('all', 'Everything')), lambda: fill())
        table = ttk.Treeview(body, columns=('this', 'other'), show='tree headings', height=16)
        for col, text, width in (('#0', 'Field', 200), ('this', f'{name} now', 270), ('other', 'Other', 270)):
            table.heading(col, text=text, anchor='w')
            table.column(col, width=width)
        table.tag_configure('diff', background=self.CHANGED)
        table.tag_configure('same', foreground=self.MUTED)
        table.pack(fill='both', expand=True)
        self.cell_tips(table)
        bar = self.footer(d, '↑ marks the copy with more progress.', before=body)
        ttk.Button(bar, text='Close', style='Accent.TButton', command=d.destroy).pack(side='right')
        d.bind('<Escape>', lambda e: d.destroy())

        def fill(*_):
            table.delete(*table.get_children())
            label = choice.get()
            other = dict(others)[label]
            table.heading('other', text=label if len(label) < 40 else label[:38] + '…')
            a, b = figure_fields(mine), figure_fields(other)
            for key in [k for k in a if k in b] + [k for k in b if k not in a]:
                if key in ('id', 'variant', 'wowpow_ok', 'blank', 'old_damaged'):
                    continue
                va, vb = (field_text(key, x.get(key, '')) if key in x else '—' for x in (a, b))
                if va == vb and only.get() == 'diff':
                    continue
                up = field_arrow(key, a.get(key), b.get(key))
                text = FIELD_LABELS.get(key) or key.rstrip('_').replace('_', ' ').capitalize()
                table.insert('', 'end', text=text + (' (unverified)' if key.endswith('_') else ''),
                             values=(va + (' ↑' if up == '↑' else ''), vb + (' ↑' if up == '↓' else '')),
                             tags=('diff',) if va != vb and only.get() == 'all' else ('same',) if va == vb else ())
            n = len(changed_blocks(crypt(mine), crypt(other)) if mine[:32] == other[:32] else changed_blocks(mine, other))
            same = 'Same figure' if a.get('uid') == b.get('uid') else 'Another figure'
            summary.configure(text=f'{n} of 64 data blocks differ. {same}, ID {b.get("uid")}.' if n else
                              f'The data is the same. {same}, ID {b.get("uid")}.')
            if not table.get_children():
                table.insert('', 'end', text='No differences', values=('', ''), tags=('same',))
        choice.trace_add('write', fill)
        fill()

    def figure_menu(self, event, n):
        """Right-click on a figure in the slot list: everything that can be done with it."""
        self.select_slot(n)
        self.popup(event.x_root, event.y_root, self.figure_items(n))

    def figure_items(self, n, short=False):
        """The menu of the figure in virtual slot n (popup items). short: without what the row's own buttons do."""
        with self.server.cv:
            real = any(v == n and self.portal.slots[v].path == path
                       for v, path, u in (self.mirror.slots.values() if self.mirror else ()))
            unsaved = self.portal.slots[n].unsaved is not None
        items = [] if short else [('Edit figure…', self.edit_figure, True)]
        items += [('Compare with…', self.compare_figure, True),
                  ('Progress history…', self.show_history, True),
                  ('Clone as a new figure', self.clone_figure, True),
                  ('Replace with…', lambda: self.open_picker(replace=n), not real)]
        if not short:
            items += [None, ('Unload', self.unload_selected, True), ('Backups…', self.show_backups, True)]
        if unsaved:  # its own file can't be written: the progress is only in memory
            items.append(('Save copy as…', self.save_copy, True))
        if self.mirror:  # these write to the figure, so it must be on the real portal
            items += [None, ('Restore progress…', self.restore_selected_figure, real),
                      ('Repair damaged save…', self.repair_selected, real),
                      ('Reset to a new figure…', self.reset_selected, real)]
        return items

    def save_copy(self):
        """The selected figure's progress from memory to a file the user picks. Its own file is still behind, so
        it stays unsaved and retry_saves keeps trying."""
        from tkinter import filedialog, messagebox
        n = self.picked
        with self.server.cv:
            s = self.portal.slots[n] if n is not None else None
            if s is None or not s.path:
                return
            path, data = s.path, bytes(s.data)
        target = filedialog.asksaveasfilename(parent=self.root, defaultextension='.sky', initialfile=os.path.basename(path),
                                              filetypes=[('Skylander dumps', '*.sky'), ('All files', '*.*')])
        if not target:
            return
        try:
            save_dump(target, data)
        except OSError as e:
            return messagebox.showerror('Not saved', str(e), parent=self.root)
        log(f'copy of {os.path.basename(path)} saved as {target}')

    def show_history(self):
        """Level and gold of the selected figure over time (progress_history), as a list and a small chart."""
        import tkinter as tk
        from tkinter import ttk
        n = self.picked
        if n is None:
            return
        with self.server.cv:
            data = bytes(self.portal.slots[n].data)
        uid, name, rows = data[:4].hex(), figure_name(data), progress_history(data[:4].hex())
        d = tk.Toplevel(self.root)
        d.title(f'Progress of {name}')
        d.configure(background=self.CARD)
        d.transient(self.root)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=f'Progress of {name}', style='Section.TLabel').pack(anchor='w')
        levels = [r[1] for r in rows if r[1]]
        ttk.Label(body, style='CardMuted.TLabel', text=(
            f'Level {levels[0]} to {levels[-1]} since {rows[0][0][:10]}' if len(levels) > 1 and levels[0] != levels[-1]
            else f'Kept since {rows[0][0][:10]}' if rows else '') + f'{"  ·  " if rows else ""}figure ID {uid}'
                  ).pack(anchor='w', pady=(2, 0))
        if not rows:
            ttk.Label(body, style='CardMuted.TLabel', wraplength=360, justify='left', text=(
                'No progress kept yet. From now on PortalSync notes the level and gold each time they change.'
                if figure_info(data).kind == 'skylander' else 'Only Skylanders have a level and gold.'
            )).pack(anchor='w', pady=(14, 0))
        else:
            w, h, pad = 420, 120, 24
            ttk.Label(body, text='Level', style='CardMuted.TLabel').pack(anchor='w', pady=(14, 0))
            chart = tk.Canvas(body, width=w, height=h, background=self.CARD, highlightthickness=0)
            chart.pack(anchor='w')
            levels = [r[1] or 0 for r in rows]
            top = max(20, max(levels))
            xs = [pad + (w - 2 * pad) * k / max(1, len(rows) - 1) for k in range(len(rows))]
            ys = [h - pad - (h - 2 * pad) * lv / top for lv in levels]
            chart.create_line(pad, h - pad, w - pad, h - pad, fill=self.LINE)
            chart.create_text(pad - 6, h - pad, text='0', fill=self.FAINT, anchor='e', font=('Segoe UI', 8))
            chart.create_text(pad - 6, pad, text=str(top), fill=self.FAINT, anchor='e', font=('Segoe UI', 8))
            if len(rows) > 1:
                chart.create_line(*[v for xy in zip(xs, ys) for v in xy], fill=self.ACCENT, width=2)
            for x, y in zip(xs, ys):
                chart.create_oval(x - 3, y - 3, x + 3, y + 3, fill=self.ACCENT, outline=self.ACCENT)
            t = ttk.Treeview(body, columns=('when', 'level', 'gold'), show='headings', height=min(10, len(rows)))
            for c, title in (('when', 'Date'), ('level', 'Level'), ('gold', 'Gold')):
                t.heading(c, text=title, anchor='w')
                t.column(c, width=150 if c == 'when' else 90, anchor='w')
            t.tag_configure('odd', background=self.ODD)
            for k, (when, level, gold) in enumerate(reversed(rows)):  # newest first
                t.insert('', 'end', values=(when, level or '', '' if gold is None else f'{gold:,}'),
                         tags=('odd',) if k % 2 else ())
            t.pack(fill='both', expand=True, pady=(10, 0))
        bar = ttk.Frame(d, padding=(22, 0, 22, 16), style='Card.TFrame')
        bar.pack(fill='x')
        ttk.Button(bar, text='Done', style='Accent.TButton', command=d.destroy).pack(side='right')
        d.bind('<Escape>', lambda e: d.destroy())

    def show_backups(self):
        """The selected figure's backups, newest first: when, kind, level, gold, nickname and how each compares with
        the figure. "Put on figure" writes one onto the real figure (like Restore), saying which way it goes."""
        import tkinter as tk
        from tkinter import messagebox, ttk
        n = self.picked
        if n is None:
            return
        with self.server.cv:
            now = bytes(self.portal.slots[n].data)
            real = self.mirror is not None and any(v == n and self.portal.slots[v].path == path
                                                   for v, path, u in self.mirror.slots.values())
        uid, name, now_info = now[:4].hex(), figure_name(now), figure_info(now)
        rows = []
        for path in reversed(backups(uid).get(uid, [])):
            try:
                with open(path, 'rb') as f:
                    data = f.read()
                info = figure_info(data)
            except (OSError, ValueError, struct.error):
                continue
            kind = os.path.basename(path)[:-4].split(') - ', 1)[1]
            kind = re.sub(r'(\d\d)\.(\d\d)\.\d\d(-\d+)?$', r'\1:\2', kind)
            rows.append((path, data, info, (kind, info.level or '', '' if info.gold is None else f'{info.gold:,}',
                                            info.nickname or 'none', 'damaged save: can\'t be used' if info.damaged else
                                            ' '.join(filter(None, (progress_arrow(info, now_info, data == now),
                                                                   compare_progress(info, now_info, data == now)))))))
        d = tk.Toplevel(self.root)
        d.title(f'Backups of {name}')
        d.configure(background=self.CARD)
        d.transient(self.root)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=f'Backups of {name}', style='Section.TLabel').pack(anchor='w')
        ttk.Label(body, style='CardMuted.TLabel', text=f'The figure now: {stats(now_info)[3:] or "—"}  ·  figure ID {uid}'
                  ).pack(anchor='w', pady=(2, 0))
        t = ttk.Treeview(body, columns=('kind', 'level', 'gold', 'nick', 'vs'), show='headings', selectmode='browse',
                         height=max(3, min(10, len(rows))))
        for c, title in (('kind', 'Backup'), ('level', 'Level'), ('gold', 'Gold'), ('nick', 'Nickname'),
                         ('vs', 'Progress')):
            t.heading(c, text=title, anchor='w')
        t.tag_configure('odd', background=self.ODD)
        t.tag_configure('broken', foreground=self.BAD)
        for k, (path, data, info, values) in enumerate(rows):
            t.insert('', 'end', iid=str(k), values=values,
                     tags=(('odd',) if k % 2 else ()) + (('broken',) if info.damaged else ()))
        t.pack(fill='both', expand=True, pady=(12, 0))
        self.cell_tips(t)
        note = ttk.Label(body, style='CardMuted.TLabel', wraplength=520, justify='left', text=(
            'No backups yet. A figure gets one when it is first read from the real portal.' if not rows else
            '↑ more progress than the figure, ↓ less. Putting a backup on the figure keeps what the figure holds now as '
            'a new backup, so you can undo it.' if real else 'Put the figure on the real portal to put one of these backups on it.'))
        note.pack(anchor='w', pady=(10, 0))
        bar = ttk.Frame(d, padding=(22, 0, 22, 16), style='Card.TFrame')
        bar.pack(fill='x')

        def put():
            sel = t.selection()
            if not sel:
                return
            path, data, info, values = rows[int(sel[0])]
            if not messagebox.askyesno('Put backup on figure?', (
                    f'Put the backup "{values[0]}" on {name}?\n\nThe figure now: {stats(now_info)[3:] or "—"}\n'
                    f'After this: {stats(info)[3:] or "—"}\n\nWhat the figure holds now is kept as a backup, so this can '
                    'be undone here.'), icon='warning', default='no', parent=d) or not self.unsynced_ok(uid, d):
                return
            try:
                self.mirror.restore(path)
            except (OSError, ValueError) as e:
                return messagebox.showerror('Not written', str(e), parent=d)
            d.destroy()
            self.say(f'Writing {os.path.basename(path)} to figure {uid}…')
        button = ttk.Button(bar, text='Put on figure…', style='Accent.TButton', command=put)
        button.pack(side='right')
        ttk.Button(bar, text='Close', command=d.destroy).pack(side='right', padx=(0, 8))
        ttk.Button(bar, text='Compare…', command=lambda: (d.destroy(), self.compare_figure())).pack(side='left')

        def chosen(*_):
            sel = t.selection()
            ok = real and sel and not rows[int(sel[0])][2].damaged and rows[int(sel[0])][1] != now
            button.state(['!disabled'] if ok else ['disabled'])
        t.bind('<<TreeviewSelect>>', chosen)
        if rows:
            t.selection_set('0')
        chosen()
        self.fit_columns(t, [r[3] for r in rows] or [('', '', '', '', '')], d, extra=60)
        d.bind('<Escape>', lambda e: d.destroy())

    def open_setup_check(self):
        """Settings → Check setup: the setup checks, with a button to check again."""
        import tkinter as tk
        import webbrowser
        from tkinter import ttk
        d = tk.Toplevel(self.root)
        d.title('Check setup')
        d.configure(background=self.CARD)
        d.transient(self.root)
        d.resizable(False, False)
        bar = self.footer(d)
        body = ttk.Frame(d, style='Card.TFrame', padding=(24, 20, 24, 20))
        body.pack(fill='both')
        ttk.Label(body, text='Check setup', style='Section.TLabel').pack(anchor='w', pady=(0, 12))
        holder = ttk.Frame(body, style='Card.TFrame', width=400)
        holder.pack(fill='x')

        def check():
            for w in holder.winfo_children():
                w.destroy()
            ttk.Label(holder, text='Checking…', style='CardMuted.TLabel').pack(anchor='w')
            d.update()
            checks = setup_checks(self.mirror is not None, self.emulators())
            holder.winfo_children()[0].destroy()
            setup_rows(holder, checks, {k: getattr(self, k) for k in self.LIGHT}).pack(fill='x')
        ttk.Button(bar, text='Check again', style='Accent.TButton', command=check).pack(side='right')
        ttk.Button(bar, text='Close', command=d.destroy).pack(side='right', padx=(0, 8))
        ttk.Button(bar, text='Getting started guide', command=lambda: webbrowser.open(GUIDE)).pack(side='left')
        d.bind('<Escape>', lambda e: d.destroy())
        d.after(50, check)

    def open_portal_test(self):
        """The real portal at a glance: its state, which slots hold a figure, and buttons that try its lights and
        its speaker (Traptanium portal), sent through the Mirror thread like the game's own commands."""
        import tkinter as tk
        from tkinter import ttk
        m = self.mirror
        d = tk.Toplevel(self.root)
        d.title('Test portal')
        d.configure(background=self.CARD)
        d.transient(self.root)
        d.resizable(False, False)
        bar = self.footer(d, 'Place or lift a figure to see it here.')
        body = ttk.Frame(d, style='Card.TFrame', padding=(24, 20))
        body.pack(fill='both')
        ttk.Label(body, text='Test portal', style='Section.TLabel').pack(anchor='w')
        line = ttk.Frame(body, style='Card.TFrame')
        line.pack(anchor='w', pady=(6, 14))
        dot = tk.Canvas(line, width=12, height=12, background=self.CARD, highlightthickness=0)
        dot.create_rectangle(1, 1, 11, 11, outline='', tags='dot')
        dot.pack(side='left', padx=(0, 8))
        state = ttk.Label(line, style='Card.TLabel', wraplength=420, justify='left')
        state.pack(side='left')
        ttk.Label(body, text='What the real portal sees', style='Strong.TLabel').pack(anchor='w', pady=(0, 6))
        grid = ttk.Frame(body, style='Card.TFrame')
        grid.pack(anchor='w')
        blank = tk.PhotoImage(master=d, width=1, height=1)  # so a cell's size is in pixels, with or without a picture
        cells, d.images = [], {}
        for k in range(8):  # the game uses up to 8 real slots (Swappers and traps take one each)
            c = tk.Label(grid, image=blank, compound='top', width=112, height=84, font=('Segoe UI', 9),
                         wraplength=104, highlightthickness=1, highlightbackground=self.LINE, borderwidth=0)
            c.grid(row=k // 4, column=k % 4, padx=(0, 6), pady=(0, 6))
            cells.append(c)

        def picture(data):
            img = self.badge(data, 40)
            if img is None:  # no picture: a dot in the element's colour
                colour = ELEMENT_COLOURS.get(element_of(data), NO_ELEMENT)
                if colour not in d.images:  # a filled circle; the pixels left unset stay see-through
                    img = d.images[colour] = tk.PhotoImage(master=d, width=14, height=14)
                    for y in range(14):
                        xs = [x for x in range(14) if (x - 6.5) ** 2 + (y - 6.5) ** 2 <= 42]
                        if xs:
                            img.put(colour, to=(xs[0], y, xs[-1] + 1, y + 1))
                img = d.images[colour]
            return img

        def update():
            if not d.winfo_exists():
                return
            with self.server.cv:
                slots = {i: bytes(self.portal.slots[v].data) for i, (v, path, uid) in m.slots.items()}
                failed, present = set(m.failed), set(m.present)
            state.configure(text=self.short_state(m.state) + ('. Traptanium Portal: it has a speaker.' if m.speaker else '.'))
            dot.itemconfigure('dot', fill=self.GOOD if m.real else self.FAINT)
            for k, c in enumerate(cells):
                if k in slots:
                    c.configure(text=figure_name(slots[k]), image=picture(slots[k]), background=self.CARD,
                                foreground=self.TEXT, highlightbackground=self.EDGE)
                else:
                    text, bg, fg = ('Not read', self.BAD_SOFT, self.BAD) if k in failed else \
                                   ('Reading…', self.HOVER, self.MUTED) if k in present else ('Empty', self.BG, self.FAINT)
                    c.configure(text=text, image=blank, background=bg, foreground=fg, highlightbackground=self.LINE)
            d.after(300, update)
        update()

        def light(r, g, b):
            if m.real:
                m.jobs.put(('raw', bytes([ord('C'), r, g, b])))

        def tone():
            """Half a second of 440 Hz through the portal sound path (the speaker, or the PC without one)."""
            if m.real:
                m.jobs.put(('raw', bytes([ord('M'), 1])))
            sound = getattr(self.server, 'sound', None)
            if sound is None:
                return
            import math
            samples = [int(12000 * math.sin(2 * math.pi * 440 * t / PortalSound.RATE)) for t in range(PortalSound.RATE // 2)]
            pcm = array.array('h', samples).tobytes()
            threading.Thread(target=lambda: [sound.feed(pcm[k:k + 64]) for k in range(0, len(pcm), 64)],
                             daemon=True).start()
        row = ttk.Frame(body, style='Card.TFrame')
        row.pack(fill='x', pady=(12, 0))
        ttk.Label(row, text='Lights', style='Strong.TLabel', width=9).pack(side='left')
        for name, rgb in (('Red', (255, 0, 0)), ('Green', (0, 255, 0)), ('Blue', (0, 0, 255)), ('White', (255, 255, 255))):
            swatch = tk.Label(row, image=blank, width=26, height=26, background='#%02x%02x%02x' % rgb, cursor='hand2',
                              highlightthickness=1, highlightbackground=self.EDGE, borderwidth=0)
            swatch.pack(side='left', padx=(0, 8))
            swatch.bind('<Button-1>', lambda e, c=rgb: light(*c))
            self.tip(swatch, name)
        ttk.Button(row, text='Off', command=lambda: light(0, 0, 0)).pack(side='left')
        row = ttk.Frame(body, style='Card.TFrame')
        row.pack(fill='x', pady=(12, 0))
        ttk.Label(row, text='Speaker', style='Strong.TLabel', width=9).pack(side='left')
        ttk.Button(row, text='Play a test tone', command=tone).pack(side='left')
        ttk.Button(bar, text='Done', style='Accent.TButton', command=d.destroy).pack(side='right')
        d.bind('<Escape>', lambda e: d.destroy())

    def update_now(self):
        """The update link: install the new release and restart (PortalSync.exe), else open its page."""
        from tkinter import messagebox
        if self.updating:  # one at a time
            return
        tag, page, url, digest, sig_url = (self.new_version + (None,) * 4)[:5]
        if not getattr(sys, 'frozen', False) or not url:
            return __import__('webbrowser').open(page)
        if not messagebox.askyesno('Update PortalSync', f'Install PortalSync {tag.lstrip("v")} and restart?\n\n'
                                   'Your figures and settings stay as they are.', parent=self.root):
            return
        self.updating = True
        self.say(f'Downloading PortalSync {tag}…')

        def work():  # off the Tk thread, so no Tk here: refresh() hands the result to finish_update
            try:
                self.update_done.put((tag, install_update(url, digest=digest, sig_url=sig_url)))
            except Exception as e:
                self.update_done.put((tag, e))
        threading.Thread(target=work, daemon=True).start()

    def finish_update(self, tag, names):
        """update_now's download is done: restart into the new version, or say why not (names is then the error)."""
        self.updating = False
        if isinstance(names, Exception):
            return self.say(f'Update failed: {names}. PortalSync {VERSION} is unchanged.')
        log(f'updated to {tag}: {", ".join(names)}; restarting')
        subprocess.Popen([os.path.join(HERE, 'PortalSync.exe'), '--updated'], cwd=HERE)
        self.root.quit()  # main() detaches the virtual portal; the new one waits for the port

    def restore_selected_figure(self):
        """The restore pop-up for the right-clicked figure only, on its backup."""
        from tkinter import messagebox
        picked = self.selected_real('Restore progress')
        if not picked:
            return
        uid, data, name = picked
        backup = (backups(uid).get(uid) or [None])[-1]
        if backup is None:
            return messagebox.showinfo('Restore progress', f'{name} has no backup yet.', parent=self.root)
        self.open_restore(select=backup)
        if self.dialog is None or not self.dialog.winfo_exists():
            messagebox.showinfo('Restore progress', f"{name}'s backup is the same as the figure: nothing to restore.",
                                parent=self.root)

    def selected_real(self, what):
        """(uid, data, name) of the figure selected in the slot table if it is on the real portal, else None."""
        from tkinter import messagebox
        n = self.picked
        with self.server.cv:
            uid = next((u for i, (v, path, u) in self.mirror.slots.items()
                        if v == n and self.portal.slots[v].path == path), None)
        if uid is None:
            messagebox.showinfo(what, 'Select a figure that is on the real portal first.', parent=self.root)
            return None
        data = self.mirror.figure_data(uid)
        return uid, data, figure_name(data)

    def unsynced_ok(self, uid, parent=None):
        """Asked right before anything is written onto figure uid. False when the game's copy has saves the figure
        lacks (Mirror.unsynced) and the user would rather keep them: the write sets that copy aside."""
        from tkinter import messagebox
        n = self.mirror.unsynced(uid)
        if not n:
            return True
        off = not self.mirror.write_back
        return messagebox.askyesno('Unsaved game progress', (
            f'The game has saved progress for this figure that is not on the figure yet ({n} block(s): '
            + ('"Write saves to real figures" is off' if off else 'still being written') + ').\n\n'
            'Writing now replaces that progress. A copy is set aside as "... - saved <time>.sky", which '
            + ('stays as a backup.' if BACKUPS_KEPT > 1 else 'goes to the Recycle Bin (you keep 1 backup per figure).')
            + '\n\nTo keep it, choose No and '
            + ('turn on "Write saves to real figures" in Settings first.' if off else
               'wait until SAVE says "✓ Saved to figure".') + '\n\nWrite anyway?'),
            icon='warning', default='no', parent=parent or self.root)

    def write(self, uid, make, what, done):
        from tkinter import messagebox
        if not self.unsynced_ok(uid):
            return
        try:
            job = self.mirror.write_image(uid, make, what)
        except ValueError as e:
            return messagebox.showerror('Not written', str(e), parent=self.root)
        job.done = done  # said by restore_ended() once every block is verified
        self.say(f'Writing {what} to figure {uid}…')

    def repair_selected(self):
        from tkinter import messagebox
        picked = self.selected_real('Repair figure')
        if not picked:
            return
        uid, data, name = picked
        info = figure_info(data)
        if not info.damaged:
            return messagebox.showinfo('Nothing to repair', f'The save on {name} is not damaged.', parent=self.root)
        if messagebox.askyesno('Repair figure?', (
                f'Repair {name}{stats(info)}?\n\nIts newest save gets valid checksums again and keeps all its progress, '
                'as SuperChargers did for Snap Shot. What it holds now is kept as its backup.'), parent=self.root):
            self.write(uid, repaired, 'a repair', f'Repaired {name} ({uid}): its save is intact again.')

    def backup_all(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension='.zip', filetypes=[('Zip files', '*.zip')],
                                            initialfile=time.strftime('Skylanders backup %Y-%m-%d.zip'))
        if not path:
            return
        try:
            n = zip_dumps(path)
        except OSError as e:
            return self.say(f'Backup failed: {e}')
        self.say(f'{n} figure files backed up to {path}')

    def set_volume(self):
        if getattr(self.server, 'sound', None):
            self.server.sound.volume = self.volume.get() / 100

    def remember(self, **values):
        """Save choices into settings.json, keeping the others. Read first: opening the file for writing empties
        it, and reading inside the open wiped every other choice (until 2026-10-17)."""
        try:
            with open(SETTINGS, encoding='utf-8-sig') as f:  # not settings(): its {} on an error would wipe the rest
                old = json.load(f)
            if not isinstance(old, dict):
                raise ValueError('not a JSON object')
        except FileNotFoundError:
            old = {}
        except ValueError as e:  # broken (hand-edited): kept aside once, then a fresh file
            broken = SETTINGS + time.strftime('.broken-%Y-%m-%d %H.%M.%S')
            log(f'settings.json does not parse ({e}): kept as {os.path.basename(broken)}')
            try:
                os.replace(SETTINGS, broken)
            except OSError as e:
                return log(f'choice not remembered: {e}')
            old = {}
        except OSError as e:  # could not be read just now: writing would lose the other choices
            return log(f'choice not remembered: {e}')
        try:
            save_settings({**old, **values})
        except OSError as e:
            log(f'choice not remembered: {e}')

    def emulators(self):
        """{emulator: exe} from settings.json; looked for on the first use (find_emulators)."""
        emulators = self.settings().get('emulators') or {}
        new = [n for n in EMULATOR_EXES if n not in emulators and n not in self.settings().get('looked_for', [])]
        if emulators and new:  # an emulator PortalSync learned later (shadPS4 in 1.5.1): looked for once
            emulators.update(find_emulators(new))
            self.remember(emulators=emulators, looked_for=list(EMULATOR_EXES))
        if not emulators:
            if hasattr(self, 'status'):  # not yet there on the first start (welcome window)
                self.say('Looking for your emulators…')
                self.root.update()
            emulators = find_emulators()
            self.remember(emulators=emulators, looked_for=list(EMULATOR_EXES))
        return emulators

    def open_games(self):
        """Start a Skylanders game from here, so PortalSync is always running first."""
        import tkinter as tk
        from tkinter import ttk
        emulators = self.emulators()
        d = tk.Toplevel(self.root)
        d.title('Start a game')
        d.configure(background=self.CARD)
        d.transient(self.root)
        body = ttk.Frame(d, style='Card.TFrame', padding=(22, 18))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='Start a game', style='Section.TLabel').pack(anchor='w')
        tree = ttk.Treeview(body, columns=('game', 'emulator', 'path'), show='headings', height=7, selectmode='browse')
        for c, title in (('game', 'Game'), ('emulator', 'Emulator'), ('path', 'File')):
            tree.heading(c, text=title, anchor='w')
        tree.pack(fill='both', expand=True, pady=(10, 0))
        none = ttk.Label(body, style='CardMuted.TLabel', text='No Skylanders games found. Check your emulators in Settings.')
        tree.tag_configure('odd', background=self.ODD)

        def fill():
            tree.delete(*tree.get_children())
            games = find_games(emulators)
            for k, (title, emulator, path) in enumerate(games):
                tree.insert('', 'end', iid=path, values=(title, emulator, path), tags=('odd',) if k % 2 else ())
            tree.tag_configure('odd', background=self.ODD)
            last = self.settings().get('last_game')
            if tree.get_children():
                tree.selection_set(last if last in tree.get_children() else tree.get_children()[0])
            if not games:
                none.pack(anchor='w', pady=(10, 0))
            self.fit_columns(tree, games or [('', '', '')], d, extra=60)  # last: the window fits everything above

        def start():
            sel = tree.selection()
            if not sel:
                return
            title, emulator, path = tree.item(sel[0], 'values')
            self.remember(last_game=path)
            d.destroy()
            try:
                start_game(emulators[emulator], emulator, path, self.settings().get('fullscreen', False))
            except (OSError, KeyError) as e:
                self.say(f'Could not start {emulator}: {e}')
        bar = self.footer(d, "Found in your emulators' game lists.", before=body)
        ttk.Button(bar, text='Start', style='Accent.TButton', command=start).pack(side='right')
        ttk.Button(bar, text='Cancel', command=d.destroy).pack(side='right', padx=(0, 8))
        tree.bind('<Double-1>', lambda e: start())
        d.bind('<Return>', lambda e: start())
        d.bind('<Escape>', lambda e: d.destroy())
        fill()

    def reset_selected(self):
        from tkinter import messagebox
        picked = self.selected_real('Reset figure')
        if not picked:
            return
        uid, data, name = picked
        if not messagebox.askyesno('Reset figure?', (
                f'Erase all progress on {name}{stats(figure_info(data))}?\n\n'
                'It becomes a figure fresh out of the box: the game asks for a name and it starts again at '
                'level 1. What it holds now is kept as its backup ("before restore"), so "Restore progress…" '
                'can undo this.'), icon='warning', parent=self.root) or not self.unsynced_ok(uid):
            return
        try:
            self.mirror.reset(uid)
        except ValueError as e:
            return messagebox.showerror('Not reset', str(e), parent=self.root)
        self.say(f'Writing an empty save (reset) to figure {uid}…')

    def unload_selected(self):
        for n in [self.picked] if self.picked is not None else []:
            with self.server.cv:
                name = os.path.basename(self.portal.slots[n].path or '')
                self.portal.remove(n)
            if name:
                self.say(f'{name} removed from slot {n + 1}')
        self.refresh()


class FigureEditor:
    """The figure editor window (right-click → Edit figure…): stats, upgrades, trapped villain, vehicle gearbits
    and the raw blocks of one loaded figure. Only fields proven on real figures can be changed (figure_fields).
    A real figure is written like a restore (Mirror.write_image: its backup first, every block checked); a .sky
    figure on the virtual portal is saved to its file, the old one kept as '... - before edit <time>.sky', and
    put back in its slot so the game reads it again."""

    def __init__(self, app, n):
        import tkinter as tk
        self.app, self.n = app, n
        self.w = tk.Toplevel(app.root)
        self.w.title('Edit figure')
        self.w.configure(background=app.CARD)
        self.w.transient(app.root)
        self.w.minsize(760, 640)
        self.picture = None
        self.load()

    def where(self):
        """('real', uid, image the figure holds) or ('file', path, image in the slot), or None when it left."""
        app = self.app
        with app.server.cv:
            s = app.portal.slots[self.n]
            if not s.path or not s.occupied():
                return None
            uid = next((u for v, path, u in (app.mirror.slots.values() if app.mirror else ()) if v == self.n and path == s.path), None)
            if uid is None:
                return 'file', s.path, bytes(s.data)
        data = app.mirror.figure_data(uid)
        return ('real', uid, data) if data is not None else None

    def load(self):
        """Read the figure again and (re)build the window: also Revert."""
        from tkinter import ttk
        for child in self.w.winfo_children():
            child.destroy()
        self.current = self.where()
        if self.current is None:
            ttk.Label(self.w, text='This figure is no longer on the portal.', style='Card.TLabel', padding=24).pack()
            return
        self.base, self.override, self.vars, self.bits, self.hex = self.current[2], None, {}, [], None
        self.f = figure_fields(self.base)
        self.build()

    def build(self):
        import tkinter as tk
        from tkinter import ttk
        app, f = self.app, self.f
        body = ttk.Frame(self.w, style='Card.TFrame', padding=(24, 20))
        body.pack(fill='both', expand=True)
        head = ttk.Frame(body, style='Card.TFrame')
        head.pack(fill='x')
        # its picture in a ring of its element's colour (as in the slot list), or a dot in that colour
        self.picture = app.badge(self.base, 72) if hasattr(app, 'badge') else None
        if self.picture:
            ttk.Label(head, image=self.picture, style='Card.TLabel').pack(side='left', padx=(0, 16))
        else:
            dot = tk.Canvas(head, width=20, height=20, background=app.CARD, highlightthickness=0)
            dot.create_oval(3, 3, 17, 17, fill=ELEMENT_COLOURS.get(f['element'], NO_ELEMENT), outline='')
            dot.pack(side='left', anchor='n', padx=(0, 10), pady=(8, 0))
        top = ttk.Frame(head, style='Card.TFrame')
        top.pack(side='left', fill='x', expand=True)
        ttk.Label(top, text=f.get('nickname') or f['name'], style='Figure.TLabel').pack(anchor='w')
        sub = [f['name'] if f.get('nickname') else '', f['game'], f['element'], FIGURE_KINDS[f['kind']], f'ID {f["uid"]}',
               'on the real portal' if self.current[0] == 'real' else os.path.basename(self.current[1])]
        ttk.Label(top, text='  ·  '.join(x for x in sub if x), style='CardMuted.TLabel', wraplength=520,
                  justify='left').pack(anchor='w', pady=(2, 0))
        if f.get('damaged'):
            ttk.Label(top, text='Damaged save: the game says "A toy on the portal has a problem". Repair it first '
                      '(right-click → Repair damaged save…).', style='Bad.TLabel', wraplength=520,
                      justify='left').pack(anchor='w', pady=(6, 0))
        tabs = {'skylander': ['Stats', 'Upgrades'], 'trap': ['Trap'], 'vehicle': ['Vehicle'],
                'crystal': ['Crystal']}.get(f['kind'], ['Figure']) + ['Hex']
        self.tab = tk.StringVar(value=tabs[0])
        bar = ttk.Frame(body, style='Card.TFrame')
        bar.pack(fill='x', pady=(12, 0))
        tk.Frame(body, background=app.LINE, height=1).pack(fill='x')
        holder = ttk.Frame(body, style='Card.TFrame')
        holder.pack(fill='both', expand=True, pady=(14, 0))
        self.pages = {}
        for name in tabs:
            page = self.pages[name] = ttk.Frame(holder, style='Card.TFrame')
            getattr(self, 'page_' + name.lower())(page)
            ttk.Radiobutton(bar, text={'Stats': 'Progress'}.get(name, name), value=name, variable=self.tab,
                            style='Tab.TRadiobutton', command=self.switch).pack(side='left')
        foot = ttk.Frame(body, style='Card.TFrame')
        foot.pack(fill='x', pady=(12, 0))
        self.note = ttk.Label(foot, style='CardMuted.TLabel')
        self.note.pack(side='left')
        ttk.Button(foot, text='Write to figure' if self.current[0] == 'real' else 'Save', style='Accent.TButton',
                   command=self.save).pack(side='right')
        ttk.Button(foot, text='Revert', command=self.load).pack(side='right', padx=(0, 8))
        if f['kind'] == 'skylander' and not f.get('damaged'):
            ttk.Button(foot, text='Max out', command=self.max_out).pack(side='right', padx=(0, 8))
        self.switch()

    def switch(self):
        for name, page in self.pages.items():
            page.pack(fill='both', expand=True) if name == self.tab.get() else page.pack_forget()

    def row(self, page, label, value=None, widget=None, note='', faint=False):
        from tkinter import ttk
        r = page.grid_size()[1]
        ttk.Label(page, text=label, style='CardFaint.TLabel' if faint else 'CardMuted.TLabel').grid(
            row=r, column=0, sticky='w', pady=4, padx=(0, 24))
        (widget or ttk.Label(page, text=value if value not in (None, '') else '–', style='Card.TLabel')).grid(
            row=r, column=1, sticky='w', pady=4)
        if note:
            ttk.Label(page, text=note, style='CardFaint.TLabel').grid(row=r, column=2, sticky='w', padx=(12, 0))

    def heading(self, page, text, sub=''):
        from tkinter import ttk
        r = page.grid_size()[1]
        ttk.Label(page, text=text, style='Card.TLabel', font=('Segoe UI Semibold', 10)).grid(
            row=r, column=0, columnspan=3, sticky='w', pady=(14 if r else 0, 2))
        if sub:
            ttk.Label(page, text=sub, style='CardFaint.TLabel').grid(row=r + 1, column=0, columnspan=3, sticky='w', pady=(0, 4))

    def field(self, page, key, label, value, widget, note=''):
        import tkinter as tk
        from tkinter import ttk
        v = self.vars[key] = tk.StringVar(value=value)
        if widget[0] == 'entry':
            w = ttk.Entry(page, textvariable=v, width=22)
        elif widget[0] == 'combo':
            w = ttk.Combobox(page, textvariable=v, width=24, state='readonly', values=widget[1])
        else:
            w = ttk.Spinbox(page, textvariable=v, from_=widget[1], to=widget[2], increment=widget[3], width=10)
        self.row(page, label, widget=w, note=note)

    def page_stats(self, page):
        f = self.f
        self.heading(page, 'Progress')
        self.field(page, 'nickname', 'Nickname', f['nickname'], ('entry',), 'up to 15 letters')
        if f['gold'] is not None:
            self.field(page, 'gold', 'Gold', f['gold'], ('spin', 0, 65000, 100), '0 - 65,000')
        if f['level'] is not None:
            self.field(page, 'level', 'Level', f['level'], ('spin', 1, 20, 1), f'{f["xp"]:,} XP now; a new level sets its first XP')
        elif 1000 <= f['id'] < 2000:
            self.row(page, 'Level and gold', 'kept on the top half of this Swapper')
        hours, rest = divmod(f['time'], 3600)
        self.heading(page, 'History')
        self.row(page, 'Time on the portal', f'{hours:,} h {rest // 60} min' if f['time'] < 10 ** 8 else
                 f'{f["time"]:,} s (not a believable value)')
        self.row(page, 'Last placed', f['placed'])
        self.row(page, 'First used / last reset', f['reset'])
        self.row(page, 'Played on', ', '.join(f['platforms']))
        self.row(page, 'Owner changes', f['owners'])
        self.row(page, 'Last game build', f['build'])

    def page_upgrades(self, page):
        import tkinter as tk
        from tkinter import ttk
        f, up = self.f, self.f['upgrades']
        n = self.names = upgrade_names(f['id'])
        sensei, swapper = 600 <= f['id'] < 700, 1000 <= f['id'] < 3000
        if sensei:
            self.row(page, 'Read-only', "Imaginators keeps a Sensei's upgrades another way, so they can't be changed here.")
        self.heading(page, 'Path', 'Path upgrades need a chosen path. Saving writes them as the game does.')
        self.bits = [tk.BooleanVar(value=bool(up >> bit & 1)) for bit in range(11)]
        self.path = tk.StringVar(value='bottom' if up & 3 == 3 else 'top' if up & 1 else 'none')
        line = ttk.Frame(page, style='Card.TFrame')
        line.grid(row=page.grid_size()[1], column=0, columnspan=3, sticky='w', pady=(2, 6))
        fixed = sensei or self.path_fixed()
        for value, text in (('none', 'No path yet'), ('top', n['paths'][0] or 'Top path'), ('bottom', n['paths'][1] or 'Bottom path')):
            r = ttk.Radiobutton(line, text=text, value=value, variable=self.path, style='Card.TRadiobutton',
                                command=self.path_chosen)
            r.pack(side='left', padx=(0, 18))
            if fixed and value != self.path.get():
                r.state(['disabled'])
        if fixed and not sensei:
            ttk.Label(page, style='CardFaint.TLabel', text='The path stays while path upgrades are bought: how the game '
                      'moves them is not known yet.').grid(row=page.grid_size()[1], column=0, columnspan=3, sticky='w')
        self.heading(page, 'Upgrades', 'Names from the Skylanders Wiki, in its order.' if n['page'] else '')
        self.path_boxes = []
        for bit in range(2, 11):
            if bit == 5 and swapper:
                continue  # box 4 of a Swapper half: no upgrade the game sells (the wiki lists 3); kept as it is
            c = ttk.Checkbutton(page, variable=self.bits[bit], style='Card.TCheckbutton')
            if sensei or bit == 10 and not f['wowpow_ok'] or bit == 8 and swapper and not up >> 8 & 1:
                c.state(['disabled'])  # Wow Pow: reposed figures and Senseis only; a Swapper half has 2 path upgrades
            c.grid(row=page.grid_size()[1], column=0, columnspan=3, sticky='w', pady=3)
            name = n['basic'][bit - 2] if 2 <= bit <= 5 else n['soulgem'] if bit == 9 else n['wowpow'] if bit == 10 else ''
            c.configure(text=UPGRADES[bit] + (f'  ·  {name}' if name else ''))
            if 6 <= bit <= 8:
                self.path_boxes.append(c)
        other = n['path1'] if up & 2 else n['path2']  # the path not chosen: the one bits 11-13 remember
        kept = [UPGRADES[b] + (f' ({other[b - 11]})' if other[b - 11] else '') for b in range(11, 14) if up >> b & 1]
        self.row(page, 'Kept from the other path', ', '.join(kept) or 'none', note='read-only')
        self.path_chosen()

    def path_fixed(self):
        """True when the figure has a path and upgrades on either path (bits 6-8, 11-13): switching would need to
        move them the way the game does, which no figure has shown yet."""
        up = self.f['upgrades']
        return bool(up & 1 and (up >> 6 & 7 or up >> 11 & 7))

    def path_chosen(self):
        """The path buttons set bits 0 and 1, and the path upgrades take that path's names."""
        p = self.path.get()
        self.bits[0].set(p != 'none')
        self.bits[1].set(p == 'bottom')
        names = self.names['path2' if p == 'bottom' else 'path1'] if p != 'none' else ['', '', '']
        for i, c in enumerate(self.path_boxes):
            c.configure(text=f'Path upgrade {i + 1}' + (f'  ·  {names[i]}' if names[i] else ''))

    def page_trap(self, page):
        f = self.f
        if f['villains']:
            current = VILLAINS.get(f['villains'][0][0], f'villain {f["villains"][0][0]}')
            self.field(page, 'villain', 'Villain in the trap', current, ('combo', [VILLAINS[i] for i in sorted(VILLAINS)]),
                       'any villain fits any trap')
            self.heading(page, 'Villains caught before')
            for vid, evolved in f['villains'][1:]:
                self.row(page, VILLAINS.get(vid, f'villain {vid}'), 'evolved' if evolved else '')
        else:
            self.row(page, 'Villain', 'none caught yet')

    def page_vehicle(self, page):
        f = self.f
        self.field(page, 'gearbits', 'Gearbits', f['gearbits'], ('spin', 0, 33000, 100), '0 - 33,000')
        self.row(page, 'Last placed', f['placed'])
        self.heading(page, 'Not proven on real figures', "Read-only: the checked vehicle doesn't prove them.")
        self.row(page, 'Racing XP', f'{f["vehicle_xp_"]:,}', faint=True)
        flags = f['vehicle_flags_']
        self.row(page, 'Shield / weapon levels', f'{bin(flags & 0x1F).count("1")} / {bin(flags >> 5 & 0x1F).count("1")}', faint=True)
        self.row(page, 'Decoration, topper, neon, shout ids', ', '.join(map(str, f['cosmetics_'])), faint=True)
        self.row(page, 'Mods', f'performance {f["mods_"] & 15}, specialty {f["mods_"] >> 4 & 15}, horn {f["mods_"] >> 8 & 15}', faint=True)

    def page_crystal(self, page):
        f = self.f
        if f['blank']:
            return self.row(page, 'Imaginator', 'none created on this crystal yet')
        self.heading(page, 'Not proven on real figures', "Read-only: the crystal layout isn't known for sure.")
        self.row(page, 'Gold', f['money_'], faint=True)
        self.row(page, 'Time on the portal', f'{f["time_"] // 3600} h', faint=True)
        self.row(page, 'Last placed', f['placed_'], faint=True)

    def page_figure(self, page):
        from tkinter import ttk
        ttk.Label(page, style='CardMuted.TLabel', wraplength=560, justify='left', text=(
            'This figure has no save yet: put it in a game once, then its progress can be edited here.'
            if self.f['kind'] == 'new' else 'Items, trophies and other toys keep no data that can be edited here.')).pack(anchor='w')

    def page_hex(self, page):
        import tkinter as tk
        from tkinter import ttk
        app = self.app
        ttk.Label(page, style='CardFaint.TLabel', wraplength=640, justify='left', text=(
            "Decrypted blocks. Blocks 0-7 and sector trailers (grey) can't be changed. The checksums of the "
            'newest save are fixed when saving.')).pack(anchor='w', pady=(0, 6))
        self.hex = tk.Text(page, font=('Consolas', 10), wrap='none', relief='flat', borderwidth=0, height=22,
                           background=app.CARD, foreground=app.TEXT, insertbackground=app.TEXT, undo=True,
                           highlightthickness=1, highlightbackground=app.LINE, highlightcolor=app.ACCENT,
                           selectbackground=app.SELECTED, selectforeground=app.TEXT)
        scroll = ttk.Scrollbar(page, command=self.hex.yview)
        self.hex.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.hex.pack(fill='both', expand=True)
        self.hex.tag_configure('locked', foreground=app.FAINT)
        plain = crypt(self.base)
        self.hex_text = '\n'.join(f'{b:02x}   ' + plain[b * 16:b * 16 + 16].hex(' ') for b in range(64))
        self.hex.insert('1.0', self.hex_text)
        for b in range(64):
            if b < 8 or b % 4 == 3:
                self.hex.tag_add('locked', f'{b + 1}.0', f'{b + 1}.end')

    def hex_plain(self):
        """The Hex tab's image, or None when unchanged. ValueError for a malformed or locked line."""
        if self.hex is None:
            return None
        text = self.hex.get('1.0', 'end-1c')
        if text == self.hex_text:
            return None
        lines = [line for line in text.splitlines() if line.strip()]
        if len(lines) != 64:
            raise ValueError(f'The hex editor needs 64 lines, one per block (it has {len(lines)}).')
        plain = bytearray()
        for b, line in enumerate(lines):
            try:
                n, data = line.split(maxsplit=1)
                block = bytes.fromhex(data)
            except ValueError:
                raise ValueError(f'Hex line {b + 1} is not "block  16 bytes".') from None
            if int(n, 16) != b or len(block) != 16:
                raise ValueError(f'Hex line {b + 1}: block {b:02x} must hold 16 bytes.')
            plain += block
        old = crypt(self.base)
        if any(plain[b * 16:b * 16 + 16] != old[b * 16:b * 16 + 16] for b in range(64) if b < 8 or b % 4 == 3):
            raise ValueError("Blocks 0-7 and sector trailers can't be changed.")
        return bytes(plain)

    def changes(self):
        """The edits made in the form, checked against the game's limits. ValueError says what is wrong."""
        f, v, out = self.f, {k: x.get() for k, x in self.vars.items()}, {}

        def number(key, low, high, what):
            n = int(v[key]) if v[key].strip().isdigit() else -1
            if not low <= n <= high:
                raise ValueError(what)
            return n
        if 'nickname' in v and v['nickname'] != f['nickname']:
            if len(v['nickname']) > 15:
                raise ValueError('A nickname has at most 15 letters.')
            out['nickname'] = v['nickname']
        if 'gold' in v and number('gold', 0, 65000, 'Gold goes from 0 to 65,000.') != f['gold']:
            out['gold'] = int(v['gold'])
        if 'level' in v and number('level', 1, 20, 'Levels go from 1 to 20.') != f['level']:
            out['xp'] = LEVELS[int(v['level']) - 1]
        if self.bits and not 600 <= f['id'] < 700:  # a Sensei's upgrades are read-only
            up = sum(1 << b for b, x in enumerate(self.bits) if x.get()) | (f['upgrades'] & 0b11100000000000)
            if up != f['upgrades']:
                if not up & 1 and up & 0b111000010:
                    raise ValueError('Path upgrades need a path: choose one first.')
                if up & 3 != f['upgrades'] & 3 and self.path_fixed():
                    raise ValueError("The path can't be switched while path upgrades are bought.")
                out['upgrades'] = up
        if 'gearbits' in v and number('gearbits', 0, 33000, 'Gearbits go from 0 to 33,000.') != f['gearbits']:
            out['gearbits'] = int(v['gearbits'])
        if 'villain' in v and f['villains'] and v['villain'] != VILLAINS.get(f['villains'][0][0]):
            out['villain'] = next(i for i, name in VILLAINS.items() if name == v['villain'])
        return out

    def result(self):
        """The image a save writes, or None when nothing changed. ValueError says what is wrong."""
        plain = self.hex_plain()
        if plain is not None:
            if self.override or self.changes():
                raise ValueError('Save the hex edits on their own: revert the other changes first.')
            return fix_checksums(self.base, plain)
        if self.override:
            return self.override
        changes = self.changes()
        return edit(self.base, **changes) if changes else None

    def max_out(self):
        m = figure_fields(maxed(self.base))
        for key in ('gold', 'level'):
            if key in self.vars and m[key] is not None:
                self.vars[key].set(m[key])
        if self.bits and not 600 <= self.f['id'] < 700:  # maxed() keeps a Sensei's upgrades anyway
            for bit, v in enumerate(self.bits):
                v.set(bool(m['upgrades'] >> bit & 1))
            self.path.set('bottom' if m['upgrades'] & 3 == 3 else 'top')
            self.path_chosen()
        self.note.configure(text='Maxed out here: save to keep it.')

    def save(self):
        from tkinter import messagebox
        app, (kind, key, _), base = self.app, self.current, self.base
        try:
            new = self.result()
            what = 'the hex edits' if self.hex_plain() is not None else ', '.join(self.changes())
        except ValueError as e:
            return messagebox.showerror('Edit figure', str(e), parent=self.w)
        if new is None or new == base:
            return self.note.configure(text='Nothing changed.')
        if kind_of(new) != 'new' and figure_fields(new).get('damaged') and not self.f.get('damaged'):
            return messagebox.showerror('Edit figure', 'These edits leave the save with wrong checksums, so the game '
                                        'would call the figure damaged. Not saved.', parent=self.w)
        name = f'{figure_name(base)} ({base[:4].hex()})'
        warn = ("\n\nHex edits change raw save data. A wrong value can make the game reject the figure; the backup "
                'is how to undo it.') if what == 'the hex edits' else ''
        if not messagebox.askyesno('Edit figure', f'Write {what} to {name}? What it holds now is kept as a backup '
                                   f'first.{warn}', icon='warning' if warn else 'question', parent=self.w):
            return
        if kind == 'real':
            if not app.unsynced_ok(key, self.w):
                return

            def make(held):  # what the figure holds now: refused when a game saved since the editor read it
                if held != base:
                    raise ValueError('the figure changed since the editor read it (a game save?): press Revert, then edit again')
                return new
            try:
                job = app.mirror.write_image(key, make, f'edits ({what})')
            except ValueError as e:
                return messagebox.showerror('Not written', str(e), parent=self.w)
            job.done = f'Wrote {what} to {name}.'  # said by restore_ended once every block is checked
            app.say(f'Writing {what} to figure {key}…')
            return self.w.destroy()
        try:
            with app.server.cv:
                s = app.portal.slots[self.n]
                if s.path != key or bytes(s.data) != base:
                    raise ValueError('the game saved this figure since the editor read it: press Revert, then edit again')
                save_dump(stamped(base, 'before edit', before_edit_folder(key)), base)
                save_dump(key, new)
                s.unsaved, s.attempt = None, 0
                app.portal.remove(self.n)  # lifted and placed again: the game reads the edited figure
                app.portal.load(new, key)
        except (OSError, ValueError) as e:
            return messagebox.showerror('Not saved', str(e), parent=self.w)
        log(f'edited {os.path.basename(key)}: {what}')
        app.say(f'Saved {what} to {os.path.basename(key)}.')
        self.w.destroy()


def shutdown(server, mirror, port, listener):
    """main()'s exit, in this order: the real portal (let go only once its thread stopped: Python cleaning up libusb
    under a running read crashed it), detach, then progress that never reached disk. Each step runs even when one
    before it failed; no thread join or USB I/O with cv held."""
    def step(f, *a):
        try:
            return f(*a)
        except Exception as e:
            log(f'closing: {getattr(f, "__name__", f)} failed: {e!r}')

    def sound():
        server.sound.close()  # takes PortalSound.lock itself

    def last_saves():
        with server.cv:
            server.portal.retry_saves(float('inf'))  # due or not: the last try
            return server.portal.rescue_unsaved()  # logs each one
    if mirror:
        step(mirror.stop)
    if port:
        step(usbip, 'detach', '-p', port.group(1))
    step(listener.close)
    step(sound)
    lost = [(name, where) for name, where in step(last_saves) or []
            if isinstance(where, OSError) or os.path.dirname(where) == UNSAVED]
    if lost:
        msg = 'PortalSync could not save every figure to its own file:\n\n' + '\n'.join(
            f'{name}: NOT SAVED, the progress is lost ({where})' if isinstance(where, OSError) else
            f'{name}: saved to {where}' for name, where in lost)
        log(msg)  # printed too when there is a console
        if not sys.stdout:  # PortalSync.exe: Tk is gone, so a plain message box
            step(ctypes.windll.user32.MessageBoxW, None, msg, 'PortalSync', 0x30)


def main():
    global LOG_FILE
    updated = '--updated' in sys.argv  # started by the old version after an update: it is still shutting down
    sys.argv = [a for a in sys.argv if a != '--updated']
    for attempt in range(30 if updated else 1):  # first: a second copy must stop before it touches the running one's files
        try:
            listener = socket.create_server((HOST, TCP_PORT))
            break
        except OSError:
            if attempt == (29 if updated else 0):
                raise SystemExit(f'Port {TCP_PORT} is in use. Is PortalSync already running?')
            time.sleep(0.5)
    try:  # the last run's log stays: it is what tells what happened to a figure
        os.replace(os.path.join(HERE, 'portalsync.log'), os.path.join(HERE, 'portalsync.previous.log'))
    except OSError:
        pass
    LOG_FILE = open(os.path.join(HERE, 'portalsync.log'), 'w')
    global DUMPS, BACKUPS_KEPT
    prefs = App.settings()
    DUMPS = prefs.get('dumps') or DUMPS
    try:  # settings.json can be edited by hand
        BACKUPS_KEPT = max(1, min(10, int(prefs.get('backups', 1))))
    except (TypeError, ValueError):
        BACKUPS_KEPT = 1
    if prefs.get('dumps_move_from'):  # the figures folder was changed in Settings
        n = move_dumps(prefs['dumps_move_from'], DUMPS)
        log(f'{n} figure file(s) moved from {prefs["dumps_move_from"]} to {DUMPS}')
        save_settings({**prefs, 'dumps_move_from': None})
    rename_old_dumps()
    unfinished = unfinished_restores()
    for uid in backups():
        if uid not in unfinished:  # closed mid-restore: its before-restore snapshot stays until a restore completes
            keep_one_backup(uid)
    try:
        recover_update()  # first: while its journal exists, the .old files are the version to go back to
    except (OSError, ValueError, KeyError) as e:
        log(f'undoing the unfinished update failed: {e}')
    if not os.path.exists(os.path.join(HERE, UPDATE_JOURNAL)):
        for old in glob.glob(os.path.join(glob.escape(HERE), '*.old')) + glob.glob(os.path.join(glob.escape(HERE), '*.failed')):
            if recycle(old):  # left by an update (install_update, recover_update)
                log(f'{os.path.basename(old)} (from before the update) moved to the Recycle Bin')
    if prefs.get('daily_zip', True):
        try:
            made = daily_zip()
            if made:
                log(f'daily backup: {made}')
        except OSError as e:
            log(f'daily backup failed: {e}')
    desc = load_desc()
    server = Server(Portal(desc.r_reply), desc)
    server.sound = PortalSound()
    threading.Thread(target=server.serve, args=(listener,), daemon=True).start()
    log(f'USB/IP server on {HOST}:{TCP_PORT}')
    before = {(d.bus, d.address) for d in portal_devices()}
    rc, out = usbip('attach', '-r', HOST, '-b', BUSID) if os.path.exists(USBIP_EXE) else (1, 'usbip-win2 not installed')
    if rc != 0:  # show what is missing instead of only "attach failed"
        setup_failed(setup_checks(False, App.settings().get('emulators') or {}))
        raise SystemExit(1)
    port, mirror = re.search(r'port\D*(\d+)', out), None
    try:
        vhci_bus = None  # the virtual portal is the 1430:0150 that appears after attach
        for _ in range(50):
            vhci_bus = next((d.bus for d in portal_devices() if (d.bus, d.address) not in before), None)
            if vhci_bus is not None:
                break
            time.sleep(0.1)
        if vhci_bus is None:
            log('virtual portal not visible to libusb: real portal mirroring off')
        else:
            log(f'virtual portal on libusb bus {vhci_bus}; mirroring real portal from other buses')
            mirror = Mirror(server, vhci_bus)
            server.sound.speaker = mirror.play
            if os.path.exists(HIDE_DLL):  # first, so lost() knows which emulators run when the portal is busy
                threading.Thread(target=watch_emulators, daemon=True).start()
            else:
                log('portal_hide.dll not built: emulators will also see the real portal')
            mirror.thread = threading.Thread(target=mirror.run, daemon=True)
            mirror.thread.start()
        app = App(server, mirror, first_start=not App.settings().get('setup_done'))
        for p in sys.argv[1:]:
            app.load(p)
        for sig in (signal.SIGINT, signal.SIGBREAK):  # Ctrl+C / console closed: leave the UI, then detach
            signal.signal(sig, lambda *_: app.root.quit())

        def tick():  # every 200 ms: show mirror changes; also lets Python run signal handlers while Tk waits
            app.root.after(200, tick)  # first, so an error in refresh() doesn't stop the updates
            try:
                app.refresh()
            except Exception:  # PortalSync.exe has no console: without this the window just stops updating
                import traceback
                if traceback.format_exc() != failed[0]:  # once, not every 200 ms
                    failed[0] = traceback.format_exc()
                    log(f'window update failed:\n{failed[0]}')
        failed = [None]
        tick()
        app.root.mainloop()
    finally:
        shutdown(server, mirror, port, listener)


if __name__ == '__main__':
    try:
        capture() if sys.argv[1:] == ['capture'] else main()
    except Exception as e:  # PortalSync.exe has no console: say why it stopped instead of vanishing
        import traceback
        log(traceback.format_exc())
        if not sys.stdout:
            ctypes.windll.user32.MessageBoxW(None, f'PortalSync stopped:\n{e}\n\nDetails are in portalsync.log.',
                                             'PortalSync', 0x10)
        raise
    except SystemExit as e:
        if isinstance(e.code, str) and not sys.stdout:
            ctypes.windll.user32.MessageBoxW(None, f'PortalSync stopped: {e.code}', 'PortalSync', 0x10)
        raise
