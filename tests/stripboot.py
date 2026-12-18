"""The timing strip saved on, from power-on. Run after stripsave.py, with its save folder:

    harness.py stripboot --gfx angrylion --save-from build/tests/stripsave/save

The setting must load at boot, the strip must run before the first logo, and a capture of the logos must decode
with tools/stripdecode.py to the values that the ROM logged. It needs ffmpeg."""
import os
import subprocess

import layout
import strip as striptest
import trace

LOGO_FRAMES = 200  # game frames of the logos to record


def run(emu, sym, args):
    gi = sym("gameInfo")
    strip = sym("strip")
    raw_path = os.path.join(args.out, "boot.mkv")
    enc = None
    truth = {}
    seen_count = 0
    logos = False
    for _ in range(6000):
        count = emu.r32(strip + striptest.STRIP_LOG_COUNT)
        if count - seen_count > striptest.STRIP_LOG_SIZE:
            emu.fail(f"the strip logged {count - seen_count} video frames between two frames of the emulator")
        if count != seen_count:
            for i in range(striptest.STRIP_LOG_SIZE):
                entry = bytes(emu.read(strip + striptest.STRIP_LOG + i * striptest.PAYLOAD, striptest.PAYLOAD))
                if entry[0] == 1:
                    truth[entry[2] << 8 | entry[3]] = entry
            seen_count = count
        w, h, pic = striptest.screen(emu)
        if w * h:
            if enc is None:
                enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
                                        f"{w}x{h}", "-framerate", "60000/1001", "-i", "-", "-vf", "vflip", "-c:v",
                                        "ffv1", raw_path], stdin=subprocess.PIPE)
            enc.stdin.write(pic)
        if emu.r8(gi + 1) == trace.PRESENT and not logos:
            logos = True
            if emu.r8(sym("settingsStatus")) != 2:
                emu.fail(f"the settings status is {emu.r8(sym('settingsStatus'))}, not 2 (loaded)")
            if emu.r8(sym("settings") + layout.SETTINGS_TIMING_STRIP) != 1:
                emu.fail("the saved timing strip setting did not load")
            if not emu.r8(strip + striptest.STRIP_ON) or not truth:
                emu.fail("the strip did not run before the first logo")
        if logos and emu.r32(sym("frameCount")) >= LOGO_FRAMES:
            break
        yield 1
    else:
        emu.fail("the logos did not start")
    enc.stdin.close()
    enc.wait()
    rows, levels, loads, summary, err = striptest.decode(raw_path, os.path.join(args.out, "boot"))
    ok = [r for r in rows if r["ok"] == "1"]
    wrong = [r for r in ok if int(r["vi"]) in truth and striptest.payload_of(r) != truth[int(r["vi"])]]
    logo_rows = [r for r in ok if int(r["level"]) == trace.PRESENT]
    print(f"stripboot: {len(rows)} frames, {len(ok)} decoded, {len(logo_rows)} in the logos, {len(wrong)} differ "
          f"from the log; first decoded frame {ok[0]['frame'] if ok else None}; " + err.strip().splitlines()[0])
    if wrong:
        emu.fail(f"frame {wrong[0]['frame']} decoded to values that the ROM did not log")
    if len(logo_rows) < LOGO_FRAMES:
        emu.fail(f"only {len(logo_rows)} frames of the logos decoded")
