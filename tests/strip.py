"""The timing strip, read back from the emulator's picture (docs/build.md, "The timing strip").

The test turns the strip on (settings.timingStrip) and plays a route: the logos, the title, the level select,
Atlantis 1 with fixed random input, its end (which saves to the EEPROM), the end of level screen and the start of
Atlantis 2. On each frame that the emulator shows, it keeps the picture (the VI's output, as a capture card sees it)
and the values that the practice ROM logged for each video frame (strip.log).

Then it makes five captures with ffmpeg and runs tools/stripdecode.py on each:

- lossless, at the emulator's size;
- scaled to 1280 by 720 and compressed with H.264 at a low quality;
- the lossless one with every frame of one video frame in 50 left out (a capture that drops frames);
- every two pictures woven into one interlaced frame of a 480i capture, at half the rate;
- the same, marked with the wrong field order.

Every frame that decodes must hold exactly the values that the ROM logged for its video frame count. Nearly every
frame that shows the strip must decode. The decoder must find the frames left out, the level visits of Atlantis 1
and 2 with the game frames that the ROM counted, the load between them and the save at the end of Atlantis 1.

The strip's log is also checked against the game frame count read from RAM on each frame of the emulator. The
emulator never shows two video frames in a row, so the log itself, as a capture without gaps, must give each game
frame's length and the video rate by the CPU clock.

It needs ffmpeg with libx264."""
import concurrent.futures
import csv
import ctypes
import json
import os
import subprocess
import sys

import emu as gwemu
import trace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import stripdecode  # noqa: E402
DECODER = os.path.join(ROOT, "tools", "stripdecode.py")

SETTINGS_TIMING_STRIP = 0x53
STRIP_ON, STRIP_VIS, STRIP_COST_MAX, STRIP_COST_SUM, STRIP_LOG_COUNT, STRIP_LOG = 0x00, 0x04, 0x0C, 0x10, 0x14, 0x18
STRIP_LOG_SIZE = 64
PAYLOAD = 24
COUNTER_HZ = 46875000

LEVEL_FRAMES = 300  # game frames of Atlantis 1 before its end is forced
NEXT_LEVEL_FRAMES = 60


def screen(emu):
    """The emulator's picture as RGB rows from the top, with its size."""
    size = ctypes.c_int()
    emu.core.CoreDoCommand(gwemu.CMD_STATE_QUERY, gwemu.CORE_VIDEO_SIZE, ctypes.byref(size))
    w, h = size.value >> 16, size.value & 0xFFFF
    buf = ctypes.create_string_buffer(w * h * 3)
    emu.core.CoreDoCommand(gwemu.CMD_READ_SCREEN, 0, buf)
    return w, h, buf.raw


def ffmpeg(args):
    subprocess.run(["ffmpeg", "-v", "error", "-y"] + args, check=True)


def decode(capture, out, extra=()):
    proc = subprocess.run([sys.executable, DECODER, capture, "--out", out] + list(extra), capture_output=True,
                          text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"stripdecode failed on {capture}: {proc.stderr[-2000:]}")
    rows = list(csv.DictReader(open(out + ".frames.csv")))
    levels = list(csv.DictReader(open(out + ".levels.csv"))) if os.path.exists(out + ".levels.csv") else []
    loads = list(csv.DictReader(open(out + ".loads.csv")))
    return rows, levels, loads, open(out + ".summary.txt").read(), proc.stderr


def payload_of(row):
    """The payload bytes of a decoded CSV row, rebuilt from its fields."""
    def u16(v):
        v = int(v)
        return [v >> 8, v & 255]
    flags = sum(int(row[n]) << i for i, n in enumerate(["msg", "gfx_pending", "draw_request_off", "drawing_off",
                                                           "eeprom_request", "eeprom_busy", "paused",
                                                           "practice_menu"]))
    out = [1, flags] + u16(row["vi"]) + u16(row["cpu"]) + u16(row["msgs"]) + u16(row["reads"])
    out += u16(row["game_frame"]) + u16(row["level_frame"]) + u16(row["draws"]) + u16(row["swaps"])
    out += [int(row["shown"]), int(row["level"]), int(row["mode"]) | int(row["activity"]) << 4,
            int(row["level_starts"]), int(row["main_queue"]) | int(row["draw_queue"]) << 4,
            int(row["rate"]) | int(row["text"]) << 2 | int(row["missed"]) << 3 | (int(row["cost_us"]) // 32) << 4]
    return bytes(out)


def run(emu, sym, args):
    gi = sym("gameInfo")
    frame_count, frame_count2 = sym("frameCount"), sym("frameCount2")
    strip, settings = sym("strip"), sym("settings")
    inputs = trace.level_input()
    out = args.out
    raw_path = os.path.join(out, "lossless.mkv")
    enc = None
    size = None
    truth = {}  # video frame count (16 bits) -> the payload that the ROM logged, as a list (a VI count repeats
    # every 65536 frames; the route is much shorter)
    seen_count = 0
    shown = 0  # pictures given to the capture
    level_frames = {}  # level -> the most frameCount2 seen in it
    samples = []  # (video frame count, frameCount2, level) read from RAM on each frame of the emulator
    vi_count = sym("__osViIntrCount")
    step, wait = "flythrough", 0
    held = None

    def hold(*buttons, x=0, y=0):
        nonlocal held
        if held != (buttons, x, y):
            emu.hold(*buttons, x=x, y=y)
            held = (buttons, x, y)

    for f in range(1, trace.LIMIT + 1):
        mode, level, fc = emu.r8(gi), emu.r8(gi + 1), emu.r32(frame_count)
        wait += 1
        if f == 1:
            for i in range(0x0C, 0x2A):  # no bindings: the random input would fire them (trace.py)
                emu.w8(settings + i, 0)
            emu.w8(settings + SETTINGS_TIMING_STRIP, 1)
        # The values logged since the last frame.
        count = emu.r32(strip + STRIP_LOG_COUNT)
        if count - seen_count > STRIP_LOG_SIZE:
            emu.fail(f"the strip logged {count - seen_count} video frames between two frames of the emulator; "
                     f"the test keeps {STRIP_LOG_SIZE}")
        if count != seen_count:
            for i in range(STRIP_LOG_SIZE):
                entry = bytes(emu.read(strip + STRIP_LOG + i * PAYLOAD, PAYLOAD))
                if entry[0] == 1:
                    truth[entry[2] << 8 | entry[3]] = entry
            seen_count = count
        if mode in (4, 5):
            level_frames[level] = max(level_frames.get(level, 0), emu.r32(frame_count2))
        # The game's own counters, read by the emulator and not by the strip.
        samples.append((emu.r32(vi_count) & 0xFFFF, emu.r32(frame_count2) & 0xFFFF, level))
        w, h, pic = screen(emu)
        if w * h == 0:
            pass  # the video plugin shows nothing yet
        elif enc is None:
            size = (w, h)
            enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
                                    f"{w}x{h}", "-framerate", "60000/1001", "-i", "-", "-vf", "vflip", "-c:v",
                                    "ffv1", raw_path], stdin=subprocess.PIPE)
        if enc is not None and (w, h) == size:
            enc.stdin.write(pic)
            shown += 1
        # The route (trace.py).
        if step == "flythrough":
            if level == trace.PRESENT and mode == 4 and fc >= 200:
                step, wait = "start", 0
        elif step == "start":
            hold("START") if wait <= 6 else hold()
            if level == trace.FLYTHRU and mode == 4 and fc >= 60:
                emu.w8(gi, 2)
                step, wait = "select", 0
        elif step == "select":
            if wait == 200:
                emu.w32(sym("selectedLevel"), trace.ATLANTIS1)
            if 400 <= wait < 440:
                hold("START")
            elif wait >= 440:
                hold()
            if level == trace.ATLANTIS1 and mode == 4 and fc < 5:
                step, wait = "level", 0
        elif step == "level":
            if fc in inputs:
                b, x, y = inputs[fc]
                hold(*b, x=x, y=y)
            if fc >= LEVEL_FRAMES:
                hold()
                emu.w8(gi + 0x11, trace.LEVEL_EXIT)
                emu.w16(sym("newLevExitTimer"), 1)
                step, wait = "exit", 0
        elif step == "exit":
            hold("A") if wait % 300 < 10 and wait > 300 else hold()
            if level == trace.ATLANTIS2 and mode == 4 and fc >= 1:
                hold()
                step, wait = "next", 0
        elif step == "next":
            if fc >= NEXT_LEVEL_FRAMES:
                break
        yield 1
    else:
        emu.fail(f"the route did not finish (step {step})")
    enc.stdin.close()
    enc.wait()
    vis = emu.r32(strip + STRIP_VIS)
    cost = emu.r32(strip + STRIP_COST_MAX)
    mean = emu.r32(strip + STRIP_COST_SUM) / max(vis, 1)
    print(f"strip: {shown} pictures, {vis} video frames handled, {len(truth)} logged values kept; the work of one "
          f"video frame: {mean * 1e6 / COUNTER_HZ:.0f} us on average, {cost * 1e6 / COUNTER_HZ:.0f} us at most "
          f"(emulator counts)")
    if not emu.r8(strip + STRIP_ON):
        emu.fail("the strip is not on")
    # The strip's log against the game's counters read from RAM: the game frame and the level of a sample must be
    # those that the strip wrote at the start of the same video frame, or one game frame later.
    off = [(vi, fc, lv) for vi, fc, lv in samples if vi in truth and
           not (0 <= (fc - (truth[vi][10] << 8 | truth[vi][11])) & 0xFFFF <= 1)]
    print(f"strip: {len(samples)} samples of the game's counters, {len(off)} off the strip's log")
    if len(off) > len(samples) // 100:
        vi, fc, lv = off[0]
        emu.fail(f"video frame {vi}: frameCount2 was {fc} in RAM, the strip wrote {truth[vi].hex()}")
    # The values kept, for a look at the decoded files after the test.
    with open(os.path.join(out, "truth.json"), "w") as f:
        json.dump({"size": size, "level_frames": level_frames, "truth": {vi: p.hex() for vi, p in truth.items()}}, f)
    verify(emu, out, raw_path, size, truth, level_frames)


def verify(emu, out, raw_path, size, truth, level_frames):
    w, h = size
    caps = {
        "lossless": (raw_path, []),
        "h264": (os.path.join(out, "h264.mp4"),
                 ["-i", raw_path, "-vf", "scale=1280:720:flags=bicubic", "-c:v", "libx264", "-crf", "30",
                  "-preset", "veryfast", "-pix_fmt", "yuv420p"]),
        # Made from the lossless decode below.
        "dropped": (os.path.join(out, "dropped.mkv"), None),
        # Each picture becomes one field: half its height, then two by two into one frame of full height.
        "woven": (os.path.join(out, "woven.mkv"),
                  ["-i", raw_path, "-vf", f"scale={w}:{h // 2}:flags=area,tinterlace=mode=merge,"
                   "setfield=tff", "-c:v", "ffv1"]),
        # The same, marked with the wrong field order, as some capture cards do.
        "woven_bff": (os.path.join(out, "woven_bff.mkv"),
                      ["-i", raw_path, "-vf", f"scale={w}:{h // 2}:flags=area,tinterlace=mode=merge,"
                       "setfield=bff", "-c:v", "ffv1"]),
    }
    def produce(name, make):
        path = caps[name][0]
        if make:
            ffmpeg(make + [path])
        return decode(path, os.path.join(out, name))

    def judge(name, decoded):
        rows, levels, loads, summary, err = decoded
        results[name] = (rows, levels, loads, summary)
        ok = [r for r in rows if r["ok"] == "1"]
        wrong = [r for r in ok if truth.get(int(r["vi"])) is not None and payload_of(r) != truth[int(r["vi"])]]
        unknown = [r for r in ok if int(r["vi"]) not in truth]
        # The frames after the strip first shows: the ones before it are the console's black start.
        first = next((i for i, r in enumerate(rows) if r["ok"] == "1"), len(rows))
        after = rows[first:]
        bad = [r for r in after if r["ok"] != "1"]
        share = 1 - len(bad) / max(len(after), 1)
        print(f"strip: {name}: {len(rows)} frames, {len(ok)} decoded, {len(bad)} not decoded after the first "
              f"({share * 100:.2f}% decoded), {len(wrong)} differ from the log, {len(unknown)} not in the log; "
              + err.strip().splitlines()[0])
        if not ok:
            emu.fail(f"{name}: no frame decoded")
        if wrong:
            r = wrong[0]
            emu.fail(f"{name}: frame {r['frame']} (video frame {r['vi']}) decoded as "
                     f"{payload_of(r).hex()}, the ROM logged {truth[int(r['vi'])].hex()}")
        need = 0.995 if name != "h264" else 0.98
        if share < need:
            emu.fail(f"{name}: only {share * 100:.2f}% of the frames after the first decoded")
        if len(unknown) > len(ok) // 100:
            emu.fail(f"{name}: {len(unknown)} decoded frames have a video frame count that the ROM did not log")

    results = {}
    judge("lossless", produce("lossless", None))
    # The emulator shows most video frames on two or more frames, and a capture that loses one of them loses
    # nothing. So every frame of one video frame in 50 is left out.
    lrows = results["lossless"][0]
    frames_of = {}
    for r in lrows:
        if r["ok"] == "1":
            frames_of.setdefault(int(r["vi"]), []).append(int(r["frame"]))
    # Only video frames whose frames all decoded and follow each other.
    whole = [vi for vi, fs in frames_of.items() if fs[-1] - fs[0] == len(fs) - 1 and
             all(lrows[f]["ok"] == "1" for f in range(fs[0], fs[-1] + 1))]
    dropped = whole[25::50]
    expr = "+".join(f"eq(n\\,{n})" for vi in dropped for n in frames_of[vi])
    makes = {
        "h264": caps["h264"][1],
        "dropped": ["-i", raw_path, "-vf", f"select='not({expr})'", "-fps_mode", "passthrough", "-c:v", "ffv1"],
        "woven": caps["woven"][1],
        "woven_bff": caps["woven_bff"][1],
    }
    # The others at once: each decode is one ffmpeg and one Python process.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        jobs = {name: pool.submit(produce, name, make) for name, make in makes.items()}
        for name, job in jobs.items():
            judge(name, job.result())
    rows, levels, loads, summary = results["lossless"]
    # The level visits: Atlantis 1 and 2 with the game frames that the ROM counted.
    for lv, name in ((trace.ATLANTIS1, "Atlantis 1"), (trace.ATLANTIS2, "Atlantis 2")):
        visits = [v for v in levels if int(v["level"]) == lv and "level" in v["modes"].split(" ")]
        if not visits:
            emu.fail(f"no level visit of {name} in the decoded table")
        top = max(int(v["game_frames"]) for v in visits)
        if abs(top - level_frames[lv]) > 2:
            emu.fail(f"{name}: the decoder counted {top} game frames, the ROM {level_frames[lv]}")
        print(f"strip: {name}: {top} game frames decoded, {level_frames[lv]} in the ROM; " +
              ", ".join(f"{k} {visits[0][k]}" for k in ("video_frames", "draws", "pictures", "lag_frames",
                                                         "game_frame_lengths")))
    # The emulator skips video frames between its pictures, so a capture of it never shows two video frames in a
    # row, and the decoder cannot time a game frame. The ROM's log has every video frame: as a capture without a
    # gap, the decoder must find each game frame's length.
    vis = sorted(truth)
    full = []
    for vi in vis:
        row = dict(stripdecode.fields_of(truth[vi]), frame=len(full), time=vi / 60.0, ok=1, error="")
        full.append(row)
    lines = []
    table, full_loads = stripdecode.analyse(full, {"fps": 60.0}, lines)
    rate_line = next((l for l in lines if l.startswith("Video rate by the console's CPU clock")), "")
    cpu_rate = float(rate_line.split(": ")[1].split()[0]) if rate_line else 0.0
    if not 55 < cpu_rate < 65:
        emu.fail(f"the log as a capture: the video rate by the CPU clock is {cpu_rate}")
    if {"load", "save"} - {t["kind"] for t in full_loads}:
        emu.fail("the log as a capture: no load or no save found")
    print(f"strip: the log as a capture: {len(full)} video frames; {rate_line}")
    a1 = [t for t in table if t["level"] == trace.ATLANTIS1 and "level" in t["modes"].split(" ")]
    if not a1:
        emu.fail("the log as a capture: no level visit of Atlantis 1")
    t = max(a1, key=lambda t: t["game_frames"])
    lengths = {int(k): int(v) for k, v in (p.split(":") for p in t["game_frame_lengths"].split())}
    timed = sum(lengths.values())
    if abs(t["game_frames"] - level_frames[trace.ATLANTIS1]) > 2 or timed < t["game_frames"] * 9 // 10:
        emu.fail(f"the log as a capture: Atlantis 1 has {t['game_frames']} game frames, {timed} of them timed; "
                 f"the ROM counted {level_frames[trace.ATLANTIS1]}")
    if min(lengths) < 1 or t["lag_video_frames"] != sum((k - t["rate"]) * n for k, n in lengths.items()
                                                         if k > t["rate"]):
        emu.fail(f"the log as a capture: bad game frame lengths {t['game_frame_lengths']}")
    print(f"strip: the log as a capture: Atlantis 1: {t['game_frames']} game frames, lengths in video frames "
          f"{t['game_frame_lengths']}; lag {t['lag_frames']} game frames ({t['lag_video_frames']} video frames), "
          f"by the frame messages {t['lag_by_messages']}")
    kinds = {t["kind"] for t in loads}
    for kind in ("load", "save"):
        if kind not in kinds:
            emu.fail(f"the decoder found no {kind}")
    for t in loads:
        if t["kind"] in ("load", "save"):
            print(f"strip: {t['kind']} at {t['start_time']} s: {t['video_frames']} video frames, "
                  f"{t['level_before']} to {t['level_after']}; {t['activity']}")
    # The dropped capture: each frame left out is one more video frame lost.
    def lost(rows):
        return sum(int(r["vi_step"]) - 1 for r in rows if r["vi_step"] not in ("", "0") and int(r["vi_step"]) > 1)
    more = lost(results["dropped"][0]) - lost(rows)
    if more != len(dropped):
        emu.fail(f"dropped: the decoder found {more} more video frames lost; {len(dropped)} were left out")
    print(f"strip: dropped: {len(dropped)} video frames left out, {more} more video frames lost")
    for name in ("woven", "woven_bff"):
        if "read by field" not in results[name][3]:
            emu.fail(f"{name}: the decoder did not read the fields")
        back = [r for r in results[name][0] if r["vi_step"] not in ("", "0") and int(r["vi_step"]) < 0]
        if back:
            emu.fail(f"{name}: the video frame count goes back at frame {back[0]['frame']}")
    if "in the other order" not in results["woven_bff"][3]:
        emu.fail("woven_bff: the decoder did not put the fields in order")
