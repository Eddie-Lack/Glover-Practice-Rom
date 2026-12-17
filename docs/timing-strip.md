# Captures with the timing strip

This guide is for the owner's video captures on a console. The timing strip is a band of black and white blocks at
the bottom of the picture. The practice ROM writes it on every video frame. A capture of it tells, for each video
frame: the game frame, the level, a load or a save, the draws and the lag. `tools/stripdecode.py` reads it back.
How the strip works is in [build.md](build.md#the-timing-strip).

## Turn it on

1. Open the practice menu (hold all four C buttons).
2. Go to **Inspect** and turn on **Timing strip**. The band shows at once.
3. Go to **Settings** and choose **Save settings**. The strip then shows from the next power-on, before the first
   logo.

The band covers 28 lines near the bottom of the picture. It changes on every video frame. Turn it off the same way, and
save again.

## Make a test clip first

Record 30 seconds with the strip on, anywhere. Run the decoder on it (below), and open `capture.summary.txt`:

- `Frames decoded` must be near 100 percent, for example `Frames decoded: 1790 (99.4%)`.
- `Video frames between decoded capture frames` should be almost all `1`. A capture at 60 frames a second sees
  each video frame once. Many `0` (repeats) and `2` (gaps) mean that the capture drops or doubles frames.

If few frames decode, or the steps are not 1, check the capture settings before the long captures.

## What to record

Record each item as its own file. Write down which console, which flash cart and which file is which.

1. **Boot.** Power on with the strip saved on. Record from power-on to the first level's first steps. Use the
   game's own menus: New game, the hub, the first portal.
2. **Each world's levels from entry.** For each world, walk into each level from the hub and play its first
   20 seconds. The loads in and out are what matter.
3. **A save.** Finish a level and wait on the end of level screen until the next level runs. The game writes the
   save there.
4. **Play at known spots.** A few minutes of normal play in the busy places that you know: the hub, Atlantis 2,
   the Pirates levels, a boss. Stand still for a few seconds in each spot, then move the camera around.
5. **The same on the second cart.** Repeat items 1 to 3 on the other flash cart.

A retail cartridge cannot run the practice ROM, so it cannot show the strip. For the cartridge, use the practice
ROM on another flash cart. A capture of the retail cartridge with the same route is still useful: its loads can be
compared with the strip's by eye.

## Capture settings

- 60 frames a second (59.94). Do not let the software drop or merge frames.
- The full picture, not cropped. The band must be in the picture. Any scale is fine.
- Deinterlacing off, or "bob". A blend or "yadif" deinterlacer mixes two video frames, and those frames do not
  decode.
- High quality: lossless, or H.264 with a low CRF (18 or less) or a high bit rate (20 Mbit/s or more). A test
  capture at CRF 30 still decoded, but more quality leaves more room.
- MKV or MP4. Keep the capture's own time stamps.
- No filters, overlays or color effects on the source.

## Run the decoder

The decoder needs Python 3.8 or later and ffmpeg with ffprobe. On Windows, install them once:

```sh
winget install Python.Python.3.12
winget install Gyan.FFmpeg
```

Then, in the repository's folder:

```sh
python tools/stripdecode.py path/to/capture.mkv
```

It writes four files next to the capture, named after it:

| File | What it holds |
| --- | --- |
| `capture.summary.txt` | the video rate, the frames that did not decode, gaps in the capture, the level visits, the loads and saves |
| `capture.frames.csv` | one row for each frame of the capture: its time, whether it decoded, and every value of the strip |
| `capture.levels.csv` | one row for each level visit: its video frames, game frames, lag and draws |
| `capture.loads.csv` | one row for each load, save and wait for the music, with its length in video frames |

Options, for a capture that does not decode:

- `--fields on` reads each field of an interlaced capture as its own picture. The default tries this too.
- `--debug-image` writes `capture.strip.pgm`, a picture with the place where the decoder looked.
- `--geometry X,Y,W,H` gives the band's place by hand, in the capture's pixels.
- `--start S --duration D` reads only a part of the capture.

## What the strip changes

The strip takes some of the console's time on each video frame. The decoder reports it: "Strip cost" in the
summary, and "the strip's own time" for each load. In the emulator a load took about 2 percent longer with the
strip on, and the first game frames after it took other time steps. Play itself was the same. Compare loads between
captures that all have the strip on.

## What to send back

For each capture: the four files the decoder wrote, and a note of the console, the flash cart and the route. Send
the test clip and one long capture as video too, if their size allows. Each frame that did not decode is listed in
`frames.csv` with its reason. A few are normal at power-on (the screen is black) and during loads.
