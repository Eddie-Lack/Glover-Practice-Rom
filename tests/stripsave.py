"""The timing strip from the menu, and its saved setting: on the title, Inspect, "Timing strip" on, then Settings,
Save settings. The strip must start when the menu closes, and the EEPROM's settings block must hold its bit (bit 14
of hudOn). stripboot.py starts from this run's save."""
import glob
import os

import layout
import trace
from menunav import goto

C_ALL = ("CUP", "CDOWN", "CLEFT", "CRIGHT")
STRIP_ON, STRIP_VIS = 0x00, 0x04
SAVED_HUD_ON = 4  # SavedSettings.hudOn, a big-endian u16
STRIP_BIT = 14


def press(emu, *buttons):
    emu.hold(*buttons)
    yield 8
    emu.release()
    yield 8


def run(emu, sym, args):
    gi = sym("gameInfo")
    strip = sym("strip")
    while not (emu.r8(gi + 1) == trace.PRESENT and emu.r32(sym("frameCount")) >= 200):
        yield 1
    yield from press(emu, "START")
    yield 600
    if emu.r8(strip + STRIP_ON) or emu.r32(strip + STRIP_VIS):
        emu.fail("the strip ran before it was turned on")
    yield from press(emu, *C_ALL)
    if not emu.r8(sym("menuOpen")):
        emu.fail("the menu did not open")
    yield from goto(emu, sym, "Inspect", "Timing strip")
    if emu.r8(sym("settings") + layout.SETTINGS_TIMING_STRIP) != 1:
        emu.fail("the Timing strip item did not turn the setting on")
    yield from goto(emu, sym, "Settings", "Save settings")
    yield 120
    status = emu.r8(sym("settingsStatus"))
    if status != 1:
        emu.fail(f"the settings status is {status}, not 1 (saved)")
    files = glob.glob(os.path.join(args.out, "save", "*.eep"))
    if not files:
        emu.fail("the emulator wrote no EEPROM file")
    block = open(files[0], "rb").read()[0x1C0:0x200]
    hud_on = block[SAVED_HUD_ON] << 8 | block[SAVED_HUD_ON + 1]
    if block[:2] != layout.SAVED_MAGIC or not hud_on >> STRIP_BIT & 1:
        emu.fail(f"the saved settings do not hold the strip's bit: {block[:8].hex()}")
    yield from press(emu, *C_ALL)
    yield 60
    vis = emu.r32(strip + STRIP_VIS)
    yield 120
    if not emu.r8(strip + STRIP_ON) or emu.r32(strip + STRIP_VIS) <= vis:
        emu.fail("the strip did not start after the menu closed")
    emu.shot("stripsave")
