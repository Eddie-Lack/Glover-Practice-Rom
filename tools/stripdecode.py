#!/usr/bin/env python3
"""Decodes the practice ROM's timing strip from a video capture.

    stripdecode.py CAPTURE [--out PREFIX] [--fields auto|off|on] [--geometry X,Y,W,H] [--start S] [--duration D]
                   [--debug-image]

The timing strip (docs/build.md, "The timing strip") is a band of black and white blocks at the bottom of the
picture. The practice ROM writes it on every video frame (VI frame). This tool reads the capture with ffmpeg, finds
the band, reads its values on each frame of the capture and checks each frame's CRC. It writes:

- PREFIX.frames.csv: one row for each frame of the capture, with the capture's own time and the values read;
- PREFIX.levels.csv: one row for each level visit (a level and its start), with its game frames, lag and draws;
- PREFIX.loads.csv: one row for each load, each save and each wait for the music;
- PREFIX.summary.txt: the video rate, the frames that did not decode, gaps in the capture, and the tables above in
  short.

PREFIX defaults to the capture's name without its extension. The tool needs Python 3.8 or later and ffmpeg (with
ffprobe) on the PATH; nothing else. docs/timing-strip.md is the guide for a capture.

--fields on reads each field of an interlaced capture as its own picture: a capture card that takes the console's
240-line picture as 480i weaves two video frames into one capture frame. --fields auto (the default) tries both and
keeps the one that decodes more frames. --geometry gives the band's place in the capture by hand (the top left
corner of the ruler row, and the width and height of the whole band, in the capture's pixels); --debug-image writes
PREFIX.strip.pgm, the calibration picture with the place found. --start and --duration read a part of the capture.
"""
import argparse
import collections
import csv
import os
import re
import subprocess
import sys
import threading

# The band's layout in the console's 320 by 240 frame buffer (practice/include/strip.h).
FB_W, FB_H = 320, 240
STRIP_X, STRIP_Y = 16, 204
BLOCK_W, BLOCK_H = 8, 4
COLS = 36
DATA_ROWS = 6
ROWS = DATA_ROWS + 1  # the ruler, then the data
PAYLOAD = 24
VERSION = 1
CPU_HZ = 46875000  # the CPU's count register: half of 93.75 MHz
COST_UNIT_US = 32

# The game thread's activity (practice/src/strip.c).
ACTIVITY = ["wait frame", "run", "wait DMA", "wait other", "music", "decompress", "wait draw", "practice", "other"]
FLAGS = ["msg", "gfx_pending", "draw_request_off", "drawing_off", "eeprom_request", "eeprom_busy", "paused",
         "practice_menu"]
LEVELS = ["Hub 1", "Hub 2", "Hub 3", "Hub 4", "Hub 5", "Hub 6", "Hub 7", "Hub 8", "Cave", "Training",
          "Atlantis 1", "Atlantis 2", "Atlantis 3", "Atlantis boss", "Atlantis bonus",
          "Carnival 1", "Carnival 2", "Carnival 3", "Carnival boss", "Carnival bonus",
          "Pirates 1", "Pirates 2", "Pirates 3", "Pirates boss", "Pirates bonus",
          "Prehistoric 1", "Prehistoric 2", "Prehistoric 3", "Prehistoric boss", "Prehistoric bonus",
          "Fear 1", "Fear 2", "Fear 3", "Fear boss", "Fear bonus",
          "Space 1", "Space 2", "Space 3", "Space boss 1", "Space boss 2", "Space boss 3", "Space bonus",
          "Wayroom", "Logos", "Title", "Title 2", "Intro", "Outro"]
MODES = {1: "menu", 2: "level select", 4: "level", 5: "cameo", 7: "end of level", 8: "end of sub-level",
         9: "end of world", 10: "new world", 13: "error", 14: "language", 15: "time trial"}
# The calibration picture is at most this wide.
CAL_WIDTH = 720
CAL_FRAMES = 24


class DecodeError(Exception):
    pass


def level_name(n):
    if n == 255:
        return "none"  # gameInfo.level is -1 until the game starts its first level
    return LEVELS[n] if 0 <= n < len(LEVELS) else f"level {n}"


# ffmpeg


def run(cmd, data=False):
    try:
        p = subprocess.run(cmd, capture_output=True)
    except FileNotFoundError:
        raise DecodeError(f"{cmd[0]} was not found. Install ffmpeg (it brings ffprobe) and put it on the PATH.")
    if p.returncode != 0:
        raise DecodeError(f"{' '.join(cmd[:3])}... failed: {p.stderr.decode(errors='replace')[-800:]}")
    return p.stdout if data else p.stdout.decode(errors="replace")


def probe(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height,avg_frame_rate,r_frame_rate,field_order:format=duration", "-of",
               "default=noprint_wrappers=1", path])
    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    if "width" not in info:
        raise DecodeError(f"{path} has no video stream")

    def rate(s):
        try:
            a, b = s.split("/")
            return float(a) / float(b) if float(b) else 0.0
        except ValueError:
            return 0.0

    try:
        duration = float(info.get("duration", "0"))
    except ValueError:
        duration = 0.0
    return {"w": int(info["width"]), "h": int(info["height"]), "fps": rate(info.get("avg_frame_rate", "0/0"))
            or rate(info.get("r_frame_rate", "0/0")), "field_order": info.get("field_order", "unknown"),
            "duration": duration}


def passthrough_option():
    """ffmpeg 5.1 and later take -fps_mode; older ones -vsync. Either keeps every frame with its own time."""
    try:
        p = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "nullsrc=s=16x16:d=0.1",
                            "-fps_mode", "passthrough", "-f", "null", "-"], capture_output=True)
    except FileNotFoundError:
        raise DecodeError("ffmpeg was not found. Install ffmpeg and put it on the PATH.")
    return ["-fps_mode", "passthrough"] if p.returncode == 0 else ["-vsync", "passthrough"]


def grab_gray(path, at, fields, w, h):
    """One gray picture at time AT, scaled to W by H. Returns its bytes (empty at the end of the capture)."""
    vf = ("separatefields," if fields else "") + f"scale={w}:{h}:flags=area,format=gray"
    return run(["ffmpeg", "-v", "error", "-ss", f"{at:.3f}", "-i", path, "-vf", vf, "-frames:v", "1",
                "-f", "rawvideo", "-"], data=True)


# Finding the band


def mean_picture(path, meta, fields, width):
    """The mean of CAL_FRAMES gray pictures spread over the capture, at calibration size."""
    h_full = meta["h"] // (2 if fields else 1)
    w = width
    h = max(2, int(round(h_full * width / meta["w"])))
    duration = meta["duration"] or 1.0
    sums = [0] * (w * h)
    frames = []
    n = 0
    for i in range(CAL_FRAMES):
        at = duration * (i + 0.5) / CAL_FRAMES
        data = grab_gray(path, at, fields, w, h)
        if len(data) < w * h:
            continue
        pic = data[:w * h]
        frames.append(pic)
        for j, v in enumerate(pic):
            sums[j] += v
        n += 1
    if not n:
        raise DecodeError("ffmpeg gave no pictures from the capture")
    return w, h, [s / n for s in sums], frames


def row_periodicity(row, lo, hi):
    """The best (score, period) for a row: the autocorrelation at a period minus that at half the period."""
    m = sum(row) / len(row)
    p = [v - m for v in row]
    e = sum(v * v for v in p)
    if e < 1e-6:
        return 0.0, 0

    def ac(lag):
        lag = int(round(lag))
        return sum(p[x] * p[x + lag] for x in range(len(p) - lag)) / e

    best = (0.0, 0)
    for period in range(lo, hi + 1):
        s = ac(period) - ac(period / 2)
        if s > best[0]:
            best = (s, period)
    return best


def block_means(prefix, x0, bw, cols, inner=0.5):
    """The mean of the middle INNER part of each of COLS blocks along a row (PREFIX: prefix sums of the row)."""
    out = []
    for c in range(cols):
        a = x0 + (c + (1 - inner) / 2) * bw
        b = x0 + (c + (1 + inner) / 2) * bw
        ia, ib = int(round(a)), max(int(round(b)), int(round(a)) + 1)
        if ia < 0 or ib >= len(prefix):
            return None
        out.append((prefix[ib] - prefix[ia]) / (ib - ia))
    return out


def find_geometry(w, h, mean):
    """The band in the mean picture: (x0, y0, bw, bh) of the ruler's first block, in calibration pixels."""
    sx = w / FB_W
    sy = h / FB_H
    period = 2 * BLOCK_W * sx
    lo, hi = max(4, int(period * 0.8)), int(period * 1.2) + 1
    scores = []
    for y in range(h // 2, h):
        row = mean[y * w:(y + 1) * w]
        scores.append((row_periodicity(row, lo, hi), y))
    (best, bper), ybest = max(scores, key=lambda s: s[0][0])
    if best < 0.3:
        raise DecodeError("no ruler row was found: the capture may not show the strip")
    # The ruler's rows: the rows around the best one that score at least half as well.
    good = {y for (s, _), y in scores if s >= best * 0.5}
    y0 = ybest
    while y0 - 1 in good:
        y0 -= 1
    y1 = ybest
    while y1 + 1 in good:
        y1 += 1
    bh = max((y1 - y0 + 1) / BLOCK_H, 0.5) * BLOCK_H  # one row of blocks, in calibration lines
    # Across: the place and size of the 36 blocks that match the ruler best, on the ruler's mean row.
    rows = range(y0 + (y1 - y0) // 4, y1 - (y1 - y0) // 4 + 1)
    prof = [sum(mean[y * w + x] for y in rows) / len(rows) for x in range(w)]
    prefix = [0.0]
    for v in prof:
        prefix.append(prefix[-1] + v)
    best_fit = None
    for k in range(-12, 13):
        bw = bper / 2 * (1 + k * 0.005)
        for xi in range(0, int(w - COLS * bw)):
            for frac in (0.0, 0.5):
                means = block_means(prefix, xi + frac, bw, COLS)
                if means is None:
                    continue
                s = sum(m if c % 2 == 0 else -m for c, m in enumerate(means))
                if best_fit is None or s > best_fit[0]:
                    best_fit = (s, xi + frac, bw)
    if best_fit is None:
        raise DecodeError("the ruler's blocks were not found")
    _, x0, bw = best_fit
    return x0, float(y0), bw, bh / BLOCK_H


# Reading the band


def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def read_band(get):
    """Reads one picture. GET(col, row) gives a block's mean brightness (row 0 is the ruler). Returns
    (payload bytes or None, error text, margin)."""
    ruler = [get(c, 0) for c in range(COLS)]
    if any(v is None for v in ruler):
        return None, "outside", 0.0
    white = sum(ruler[0::2]) / (COLS / 2)
    black = sum(ruler[1::2]) / (COLS / 2)
    if white - black < 24:
        return None, "no strip", 0.0
    t = (white + black) / 2
    if min(ruler[0::2]) < t or max(ruler[1::2]) > t:
        return None, "ruler", 0.0
    vals = [get(c, r) for r in range(1, ROWS) for c in range(COLS)]
    if any(v is None for v in vals):
        return None, "outside", 0.0
    span = white - black
    margin = min(abs(v - t) for v in vals) / span * 2
    number = 0
    for v in vals:
        number = number << 1 | (v > t)
    data = number.to_bytes(len(vals) // 8, "big")[:PAYLOAD + 2]
    if crc16(data[:PAYLOAD]) != (data[PAYLOAD] << 8 | data[PAYLOAD + 1]):
        return None, "crc", margin
    if data[0] != VERSION:
        return None, f"version {data[0]}", margin
    return bytes(data[:PAYLOAD]), "", margin


def picture_reader(pic, w, x0, y0, bw, bh, inner=0.5):
    def get(c, r):
        xa = x0 + (c + (1 - inner) / 2) * bw
        xb = x0 + (c + (1 + inner) / 2) * bw
        ya = y0 + (r * BLOCK_H + (1 - inner) / 2 * BLOCK_H) * bh
        yb = y0 + (r * BLOCK_H + (1 + inner) / 2 * BLOCK_H) * bh
        ia, ib = int(round(xa)), max(int(round(xb)), int(round(xa)) + 1)
        ja, jb = int(round(ya)), max(int(round(yb)), int(round(ya)) + 1)
        if ia < 0 or ja < 0 or ib > w or jb * w > len(pic):
            return None
        s = 0
        for y in range(ja, jb):
            s += sum(pic[y * w + ia:y * w + ib])
        return s / ((ib - ia) * (jb - ja))
    return get


def calibrate(path, meta, fields, geometry=None):
    """The band's place for a mode (fields or not): (x0, y0, bw, bh in capture pixels, the share of the calibration
    pictures that decode, the calibration picture)."""
    width = min(CAL_WIDTH, meta["w"])
    w, h, mean, frames = mean_picture(path, meta, fields, width)
    scale = meta["w"] / w
    if geometry:
        gx, gy, gw, gh = geometry
        cand = [(gx / scale, gy / scale, gw / scale / COLS, gh / scale / (ROWS * BLOCK_H))]
        tests = frames
    else:
        x0, y0, bw, sy = find_geometry(w, h, mean)
        # The pictures whose ruler reads at the place found: the others show no strip.
        tests = [pic for pic in frames
                 if read_band(picture_reader(pic, w, x0, y0, bw, sy))[1] not in ("no strip", "outside", "ruler")]
        tests = tests[:8] or frames[:8]
        # The ruler repeats every two blocks, so a place two blocks off matches it almost as well; the ruler's height
        # gives the height of a row only roughly. The CRC decides between the places near the one found, the most
        # likely first.
        heights = [sy, h / FB_H, h / 237.0] + [sy * (1 + 0.02 * k) for k in range(-5, 6)]
        cand = []
        for k in (0, -2, 2, -1, 1):
            for fx in (0.0, -0.2, 0.2):
                for dy in (0.0, -1.0, 1.0, -2.0, 2.0, -BLOCK_H * sy, BLOCK_H * sy):
                    for n, s in enumerate(heights):
                        cand.append(((abs(k), n, abs(dy), abs(fx)), (x0 + (k + fx) * bw, y0 + dy, bw, s)))
        cand = [c for _, c in sorted(cand, key=lambda c: c[0])]
    best = None
    for x0, y0, bw, bh in cand:
        ok = 0
        for pic in tests:
            data, _, _ = read_band(picture_reader(pic, w, x0, y0, bw, bh))
            ok += data is not None
        if best is None or ok > best[0]:
            best = (ok, (x0, y0, bw, bh))
            if ok == len(tests):
                break
    ok, (x0, y0, bw, bh) = best
    frames = tests
    return (x0 * scale, y0 * scale, bw * scale, bh * scale, ok / max(len(frames), 1), (w, h, mean, scale,
                                                                                         (x0, y0, bw, bh)))


def write_debug(prefix, cal):
    w, h, mean, scale, (x0, y0, bw, bh) = cal
    pic = bytearray(int(max(0, min(255, v))) for v in mean)
    for r in range(ROWS + 1):
        y = int(round(y0 + r * BLOCK_H * bh))
        if 0 <= y < h:
            for x in range(int(x0), min(w, int(x0 + COLS * bw))):
                pic[y * w + x] = 255 if (x // 2) % 2 else 0
    for c in range(COLS + 1):
        x = int(round(x0 + c * bw))
        if 0 <= x < w:
            for y in range(int(y0), min(h, int(y0 + ROWS * BLOCK_H * bh))):
                pic[y * w + x] = 255 if (y // 2) % 2 else 0
    with open(prefix + ".strip.pgm", "wb") as f:
        f.write(b"P5\n%d %d\n255\n" % (w, h) + bytes(pic))


# The main pass


SAMPLE = 4  # each block becomes SAMPLE by SAMPLE pixels


def decode_frames(path, meta, fields, geom, start, duration):
    """Yields (index, time, payload or None, error, margin) for each picture of the capture."""
    x0, y0, bw, bh = geom
    cw, ch = COLS * bw, ROWS * BLOCK_H * bh
    xi, yi = int(round(x0)), int(round(y0))
    wi, hi = max(int(round(cw)), COLS), max(int(round(ch)), ROWS)
    fw, fh = meta["w"], meta["h"] // (2 if fields else 1)
    if xi < 0 or yi < 0 or xi + wi > fw or yi + hi > fh:
        raise DecodeError(f"the band ({xi},{yi} {wi}x{hi}) is not inside the picture ({fw}x{fh})")
    ow, oh = COLS * SAMPLE, ROWS * SAMPLE
    vf = (("separatefields," if fields else "") + f"crop={wi}:{hi}:{xi}:{yi},scale={ow}:{oh}:flags=area,"
          "format=gray,showinfo")
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-v", "info"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", path]
    if duration:
        cmd += ["-t", str(duration)]
    cmd += ["-vf", vf] + passthrough_option() + ["-an", "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    times = collections.deque()
    cond = threading.Condition()
    done = [False]
    tail = collections.deque(maxlen=20)
    pts = re.compile(rb"pts_time:\s*(-?[0-9.]+(?:e[-+]?\d+)?)")

    def errors():
        for line in proc.stderr:
            m = pts.search(line) if b"showinfo" in line else None
            with cond:
                if m:
                    times.append(float(m.group(1)))
                else:
                    tail.append(line.decode(errors="replace").rstrip())
                cond.notify()
        with cond:
            done[0] = True
            cond.notify()

    th = threading.Thread(target=errors, daemon=True)
    th.start()
    size = ow * oh
    inner = SAMPLE // 2
    lo = (SAMPLE - inner) // 2
    # The middle INNER by INNER pixels of each block, row by row.
    offsets = [[(r * SAMPLE + lo + dy) * ow + c * SAMPLE + lo + dx for dy in range(inner) for dx in range(inner)]
               for r in range(ROWS) for c in range(COLS)]
    index = 0
    while True:
        pic = proc.stdout.read(size)
        if len(pic) < size:
            break
        with cond:
            while not times and not done[0]:
                cond.wait()
            t = times.popleft() if times else float("nan")
        vals = [sum(pic[o] for o in block) for block in offsets]

        def get(c, r, vals=vals):
            return vals[r * COLS + c] / (inner * inner)

        data, err, margin = read_band(get)
        yield index, t + (start or 0), data, err, margin
        index += 1
    proc.wait()
    th.join()
    if proc.returncode != 0:
        raise DecodeError("ffmpeg failed: " + "\n".join(tail))


# The values


def fields_of(data):
    def u16(o):
        return data[o] << 8 | data[o + 1]
    flags = data[1]
    v = {
        "flags": flags, "vi": u16(2), "cpu": u16(4), "msgs": u16(6), "reads": u16(8), "game_frame": u16(10),
        "level_frame": u16(12), "draws": u16(14), "swaps": u16(16), "shown": data[18], "level": data[19],
        "mode": data[20] & 15, "activity": data[20] >> 4, "level_starts": data[21], "main_queue": data[22] & 15,
        "draw_queue": data[22] >> 4, "rate": data[23] & 3, "text": data[23] >> 2 & 1, "missed": data[23] >> 3 & 1,
        "cost_us": (data[23] >> 4) * COST_UNIT_US,
    }
    for i, name in enumerate(FLAGS):
        v[name] = flags >> i & 1
    return v


COLUMNS = (["frame", "time", "ok", "error", "margin", "vi_step"] +
           ["vi", "cpu", "msgs", "reads", "game_frame", "level_frame", "draws", "swaps", "shown", "level", "level_name",
            "mode", "activity", "level_starts", "main_queue", "draw_queue", "rate", "text", "missed", "cost_us"] + FLAGS)


def step16(a, b):
    """B minus A for 16-bit counters: forward steps of up to 32767."""
    d = (b - a) & 0xFFFF
    return d if d < 0x8000 else d - 0x10000


class Run:
    """A span of decoded frames in which a condition holds."""

    def __init__(self, kind, first):
        self.kind, self.first, self.last = kind, first, first
        self.acts = collections.Counter()
        self.cost_us = 0  # the strip's own time in the span, from the video frames read

    def add(self, row):
        if row is self.first or row["vi"] != self.last["vi"]:
            self.cost_us += row["cost_us"]
        self.last = row
        self.acts[ACTIVITY[row["activity"]] if row["activity"] < len(ACTIVITY) else "?"] += 1


def analyse(rows, meta, summary):
    """Writes the summary's tables; returns the level and load rows."""
    good = [r for r in rows if r["ok"]]
    out = summary
    total = len(rows)
    out.append(f"Capture frames read: {total}")
    out.append(f"Frames decoded: {len(good)} ({100.0 * len(good) / max(total, 1):.2f}%)")
    errs = collections.Counter(r["error"] for r in rows if not r["ok"])
    if errs:
        out.append("Frames that did not decode: " + ", ".join(f"{k} {v}" for k, v in errs.most_common()))
        first_bad = [r["frame"] for r in rows if not r["ok"] and r["error"] not in ("no strip",)][:10]
        if first_bad:
            out.append("  first frames with an error other than no strip: " + ", ".join(map(str, first_bad)))
    if not good:
        return [], []
    # Steps of the video frame counter between decoded capture frames.
    steps = collections.Counter()
    for a, b in zip(good, good[1:]):
        steps[step16(a["vi"], b["vi"])] += 1
    out.append("Video frames between decoded capture frames: " +
               ", ".join(f"{k}: {v}" for k, v in sorted(steps.items())))
    dup = steps.get(0, 0)
    gaps = sum(v for k, v in steps.items() if k > 1)
    back = sum(v for k, v in steps.items() if k < 0)
    out.append(f"  repeated (the capture showed a video frame twice): {dup}; gaps (video frames the capture lost): "
               f"{gaps}; backwards: {back}")
    if steps and max(steps, key=steps.get) == 2:
        out.append("  Most steps are 2: the capture keeps every second video frame. Try --fields on, or capture at "
                   "60 frames a second.")
    # The video rate.
    t0, vi_acc, pairs = None, 0, []
    prev = None
    for r in good:
        if prev is not None:
            vi_acc += step16(prev["vi"], r["vi"])
        if r["time"] == r["time"]:
            pairs.append((r["time"], vi_acc))
        prev = r
    if len(pairs) > 10 and pairs[-1][0] > pairs[0][0]:
        n = len(pairs)
        mt = sum(p[0] for p in pairs) / n
        mv = sum(p[1] for p in pairs) / n
        num = sum((p[0] - mt) * (p[1] - mv) for p in pairs)
        den = sum((p[0] - mt) ** 2 for p in pairs)
        if den > 0:
            out.append(f"Video rate by the capture's clock: {num / den:.4f} video frames a second "
                       f"(capture: {meta['fps']:.4f} frames a second)")
    periods = []
    for a, b in zip(good, good[1:]):
        if step16(a["vi"], b["vi"]) == 1:
            periods.append(((b["cpu"] - a["cpu"]) & 0xFFFF) * 256 / CPU_HZ)
    if periods:
        periods.sort()
        med = periods[len(periods) // 2]
        mean = sum(periods) / len(periods)
        out.append(f"Video rate by the console's CPU clock: {1 / mean:.4f} video frames a second (median period "
                   f"{med * 1e3:.4f} ms, from {len(periods)} pairs; the strip's own thread wakes with some jitter)")
    out.append(f"Strip cost: up to {max(r['cost_us'] for r in good)} microseconds a video frame (steps of "
               f"{COST_UNIT_US}); video frames the strip's thread missed: {sum(r['missed'] for r in good)}")
    return levels_table(good, out), loads_table(good, out)


def levels_table(good, out):
    """One row for each level visit: a run of decoded frames with the same level start count and level."""
    table = []
    # A capture frame that repeats the video frame before it adds nothing.
    good = [r for i, r in enumerate(good) if i == 0 or r["vi"] != good[i - 1]["vi"]]
    seg = [good[0]]

    def close(seg):
        if len(seg) < 2:
            return
        first, last = seg[0], seg[-1]
        vis = msgs = reads = draws = swaps = games = 0
        lengths = collections.Counter()
        draws_per = collections.Counter()
        since = None  # video frames since the last change of the game frame counter
        draws_since = 0
        for a, b in zip(seg, seg[1:]):
            dv = step16(a["vi"], b["vi"])
            if dv < 0:
                continue
            vis += dv
            msgs += max(step16(a["msgs"], b["msgs"]), 0)
            reads += max(step16(a["reads"], b["reads"]), 0)
            dd = max(step16(a["draws"], b["draws"]), 0)  # dispFrameCount starts again at a level's start
            draws += dd
            swaps += max(step16(a["swaps"], b["swaps"]), 0)
            dg = step16(a["game_frame"], b["game_frame"])
            if since is not None:
                since += dv
                draws_since += dd
            if dg != 0:
                games += max(dg, 0)
                if since is not None and dg == 1 and dv == 1:
                    lengths[since] += 1
                    draws_per[draws_since] += 1
                since = 0 if dv == 1 else None
                draws_since = 0
        rate = collections.Counter(r["rate"] for r in seg).most_common(1)[0][0]
        lag_frames = sum(n for k, n in lengths.items() if k > rate)
        lag_vis = sum((k - rate) * n for k, n in lengths.items() if k > rate)
        table.append({
            "level": first["level"], "level_name": level_name(first["level"]), "level_starts": first["level_starts"],
            "modes": " ".join(MODES.get(m, str(m)) for m in sorted({r["mode"] for r in seg})),
            "start_time": f"{first['time']:.4f}", "end_time": f"{last['time']:.4f}", "video_frames": vis,
            "frame_messages": msgs, "controller_reads": reads, "game_frames": games, "draws": draws,
            "pictures": swaps, "rate": rate, "lag_frames": lag_frames, "lag_video_frames": lag_vis,
            "lag_by_messages": vis - rate * msgs,
            "game_frame_lengths": " ".join(f"{k}:{v}" for k, v in sorted(lengths.items())),
            "draws_per_game_frame": " ".join(f"{k}:{v}" for k, v in sorted(draws_per.items())),
        })

    for r in good[1:]:
        p = seg[-1]
        if r["level_starts"] != p["level_starts"] or r["level"] != p["level"]:
            close(seg)
            seg = [r]
        else:
            seg.append(r)
    close(seg)
    out.append("")
    out.append("Level visits (game frame lengths in video frames: count; lag counts game frames longer than the rate):")
    for t in table:
        out.append(f"  {t['level_name']} ({t['modes']}), {t['start_time']} s to {t['end_time']} s: "
                   f"{t['video_frames']} video frames, {t['game_frames']} game frames, {t['draws']} draws, "
                   f"{t['pictures']} pictures, lag {t['lag_frames']} frames ({t['lag_video_frames']} video frames)")
    return table


def loads_table(good, out):
    """Loads (the game asked to stop drawing), saves (an EEPROM request or the EEPROM work) and waits for the
    music, each as a span of decoded frames."""
    table = []
    open_runs = {}
    tests = {
        "load": lambda r: r["draw_request_off"],
        "save": lambda r: r["eeprom_request"] or r["eeprom_busy"],
        "music": lambda r: r["activity"] == 4,
    }

    def close(kind, run):
        a, b = run.first, run.last
        table.append({
            "kind": kind, "start_time": f"{a['time']:.4f}", "end_time": f"{b['time']:.4f}",
            "video_frames": (step16(a["vi"], b["vi"]) & 0xFFFF) + 1,
            "level_before": level_name(a["level"]), "level_after": level_name(b["level"]),
            "game_frames": step16(a["game_frame"], b["game_frame"]),
            "activity": " ".join(f"{k}:{v}" for k, v in run.acts.most_common()),
            "strip_ms": f"{run.cost_us / 1000:.1f}",
        })

    prev = None
    for r in good:
        for kind, test in tests.items():
            run = open_runs.get(kind)
            gap = prev is not None and step16(prev["vi"], r["vi"]) > 3
            if test(r):
                if run is not None and not gap:
                    run.add(r)
                else:
                    if run is not None:
                        close(kind, run)
                    run = Run(kind, r)
                    run.add(r)
                    open_runs[kind] = run
            elif run is not None:
                close(kind, run)
                open_runs[kind] = None
        prev = r
    for kind, run in open_runs.items():
        if run is not None:
            close(kind, run)
    table.sort(key=lambda t: float(t["start_time"]))
    out.append("")
    out.append("Loads, saves and waits for the music (video frames, at the console's rate):")
    for t in table:
        out.append(f"  {t['kind']}: {t['start_time']} s, {t['video_frames']} video frames, {t['level_before']} to "
                   f"{t['level_after']}; the game thread: {t['activity']}; the strip's own time: {t['strip_ms']} ms")
    return table


def write_csv(path, columns, rows):
    with open(path, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        wr.writeheader()
        for r in rows:
            wr.writerow(r)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Decodes the practice ROM's timing strip from a video capture.")
    ap.add_argument("capture")
    ap.add_argument("--out", help="the prefix of the files written (default: the capture's name)")
    ap.add_argument("--fields", default="auto", choices=["auto", "off", "on"])
    ap.add_argument("--geometry", help="X,Y,W,H of the band in the capture's pixels")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--duration", type=float, default=0.0)
    ap.add_argument("--debug-image", action="store_true")
    a = ap.parse_args(argv)
    prefix = a.out or os.path.splitext(a.capture)[0]
    try:
        meta = probe(a.capture)
        geometry = None
        if a.geometry:
            geometry = [float(v) for v in a.geometry.split(",")]
            if len(geometry) != 4:
                raise DecodeError("--geometry takes X,Y,W,H")
        modes = {"auto": [False, True], "off": [False], "on": [True]}[a.fields]
        if a.fields == "auto" and meta.get("field_order", "progressive") not in ("progressive", "unknown", ""):
            # A capture marked as interlaced most likely weaves two fields into each frame.
            modes = [True, False]
        found = []
        for fields in modes:
            try:
                found.append((calibrate(a.capture, meta, fields, geometry), fields))
            except DecodeError as e:
                print(f"{'fields' if fields else 'frames'}: {e}", file=sys.stderr)
            # A frame that weaves two different fields can still pass now and then. Only a full pass stops the
            # search; otherwise the mode with the most passes wins.
            if found and found[-1][0][4] >= 1.0:
                break
        if not found:
            raise DecodeError("the strip was not found. Check that it is on, and try --debug-image or --geometry.")
        (x0, y0, bw, bh, share, cal), fields = max(found, key=lambda f: f[0][4])
        if a.debug_image:
            write_debug(prefix, cal)
        print(f"band at x {x0:.1f}, y {y0:.1f}, blocks {bw:.2f} by {bh * BLOCK_H:.2f} pixels, "
              f"{'each field' if fields else 'each frame'} as a picture; {share * 100:.0f}% of the calibration "
              f"pictures decode", file=sys.stderr)
        rows = []
        for index, t, data, err, margin in decode_frames(a.capture, meta, fields, (x0, y0, bw, bh), a.start,
                                                          a.duration):
            row = {"frame": index, "time": t, "ok": 1 if data else 0, "error": err, "margin": f"{margin:.2f}",
                   "vi_step": ""}
            if data:
                row.update(fields_of(data))
                row["level_name"] = level_name(row["level"])
            rows.append(row)
            if index % 3000 == 0 and index:
                print(f"  {index} frames", file=sys.stderr)
        swapped = 0
        if fields:
            # Capture cards often mark the field order wrong for the console's 240-line picture. The two fields of
            # a frame are put in the order of their video frame counts; each keeps its place's time.
            for i in range(0, len(rows) - 1, 2):
                f1, f2 = rows[i], rows[i + 1]
                if f1["ok"] and f2["ok"] and step16(f1["vi"], f2["vi"]) < 0:
                    keep1 = {k: f1[k] for k in ("frame", "time")}
                    keep2 = {k: f2[k] for k in ("frame", "time")}
                    rows[i], rows[i + 1] = dict(f2, **keep1), dict(f1, **keep2)
                    swapped += 1
        prev_vi = None
        for row in rows:
            if row["ok"]:
                if prev_vi is not None:
                    row["vi_step"] = step16(prev_vi, row["vi"])
                prev_vi = row["vi"]
        summary = [f"Capture: {a.capture} ({meta['w']}x{meta['h']}, {meta['fps']:.4f} frames a second, "
                   f"field order {meta['field_order']}); read {'by field' if fields else 'by frame'}"
                   + (f"; the fields of {swapped} frames were in the other order" if swapped else ""),
                   f"Band: x {x0:.1f}, y {y0:.1f}, block {bw:.2f} by {bh * BLOCK_H:.2f} pixels"]
        levels, loads = analyse(rows, meta, summary)
        write_csv(prefix + ".frames.csv", COLUMNS, [dict(r, time=f"{r['time']:.6f}") for r in rows])
        if levels:
            write_csv(prefix + ".levels.csv", list(levels[0].keys()), levels)
        write_csv(prefix + ".loads.csv", ["kind", "start_time", "end_time", "video_frames", "level_before",
                                          "level_after", "game_frames", "activity"], loads)
        with open(prefix + ".summary.txt", "w") as f:
            f.write("\n".join(summary) + "\n")
        print("\n".join(summary))
    except DecodeError as e:
        print(f"stripdecode: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
