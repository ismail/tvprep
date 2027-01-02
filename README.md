# tvprep

Prepare mp4/mkv files for a dumb Samsung TV, using ffmpeg.

## Modes

- `-r` remux: stream-copy, drop non-English audio/subtitles — unless
  they are the main track (e.g. a Korean movie keeps Korean audio;
  English subtitles stay).
- `-a` AAC: re-encode the main audio to stereo AAC at maximum True VBR
  quality using Apple's `aac_at` (AudioToolbox) encoder on macOS
  (`-aac_at_mode vbr -q:a 0`, AudioToolbox TVBR 127); no fallback
  encoder — error instead of a slow encode. True VBR targets constant
  perceptual quality rather than a fixed bitrate: dialogue-heavy,
  centre-boosted film/TV audio typically averages ~240–260 kbps (and
  less on band-limited web sources), bursting past 320 kbps on wide,
  complex stereo passages. Downmixes to stereo with a simulated
  "Voice boost": centre/dialogue channel weighted up (x1.6),
  surrounds down (x0.6), presence EQ, compression + dynaudnorm
  (lifts quiet/background dialogue), two-pass loudnorm to
  -14 LUFS / -1.5 dBTP, with progress bars.
- `-x` HEVC: re-encode video to HEVC only if it is AV1 (the one
  codec the Samsung refuses; HEVC/H.264 copied untouched) via
  `hevc_videotoolbox` on macOS (hardware, q=65, hvc1); no fallback
  encoder. 10-bit/HDR sources stay Main10 with colour/HDR metadata
  preserved (the Samsung is HDR10+ capable) — no tonemapping.
- Modes combine: `-rax` does all three.

## Usage

```sh
./tvprep.py -ra movie.mkv [more files...]
./tvprep.py -r -o outdir/ *.mkv
./tvprep.py -r --dry-run movie.mkv
```

Output is `<name>.tv.<ext>` next to the input (or in `-o DIR`), same
container, inputs untouched, existing outputs skipped unless `--force`.

Running it again only does what is new: `*.tv.*` files are not taken as
input, and audio that already has the voice boost is copied, because a
second one would flatten it further. `--force` boosts it anyway.

The result is written to a hidden temp file in the output directory and
gets its name only when it is finished, so Ctrl+C leaves nothing that
looks complete.

If the result lacks something the input has, because ffmpeg could not
decode all of it or the input is a half-finished download, tvprep says
so and exits with 1. The result is kept, but do not delete the original.

Requires [uv](https://docs.astral.sh/uv/) and ffmpeg/ffprobe in PATH.
Runs as a uv script (`#!/usr/bin/env -S uv run --script`, PEP 723
inline metadata, stdlib only — no dependencies to install).

## License

MIT — see [LICENSE](LICENSE).
