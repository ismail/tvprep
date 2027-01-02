#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""tvprep.py — prepare mp4/mkv files for a dumb Samsung TV.

Three modes (combinable):

  -r  remux mode
      Stream-copy, but drop non-English audio/subtitle tracks — unless
      they are the main track. "Main" means: if an English audio track
      exists, English is main and the rest go; if none exists (e.g. a
      Korean movie), the original/default audio is main and stays.
      Same for subtitles: English subs stay; if there are none, the
      default subtitle track stays rather than leaving you with none.
      The main video track always stays; extra video tracks (cover
      art etc.) are dropped.

  -a  AAC mode
      Re-encode the main audio track to stereo AAC at maximum True VBR
      quality using Apple's aac_at (AudioToolbox) encoder on macOS
      (-aac_at_mode vbr -q:a 0, AudioToolbox TVBR 127). True VBR
      targets constant perceptual quality rather than a bitrate target:
      dialogue-heavy, centre-boosted film/TV audio typically averages
      ~240-260 kbps (less on band-limited web sources), while still
      bursting past 320 kbps on wide, complex stereo passages.
      No fallback encoder -- error instead of a slow encode.
      Downmixes to stereo with a simulated "Voice boost": the centre
      (dialogue) channel is weighted up in the downmix, presence EQ
      around 2.5 kHz, gentle compression, then two-pass EBU R128
      loudnorm (measure, then apply) to -14 LUFS / -1.5 dBTP, so
      dialogue sits forward and consistent on TV speakers.
      Everything else is stream-copied. Combine with -r to also drop
      the non-English tracks; without -r all tracks are kept and only
      the main audio is re-encoded.
      The track is marked, and copied as it is if the file comes by
      again: a second boost would flatten the sound further. --force
      does it anyway.

  -x  HEVC mode
      Re-encode the main video track to HEVC, but only when it is
      AV1 -- the one codec the Samsung refuses. HEVC and H.264 are
      stream-copied untouched. Uses hevc_videotoolbox on macOS; no fallback encoder --
      error instead of a slow encode.
      Everything else is stream-copied.

Usage:
  tvprep.py -r movie.mkv [more files...]
  tvprep.py -a movie.mkv
  tvprep.py -ra movie.mkv          # both
  tvprep.py -rax movie.mkv         # all three
  tvprep.py -r -o outdir/ *.mkv    # write to a directory
  tvprep.py -r --dry-run movie.mkv # print the ffmpeg command, don't run

Output: <name>.tv.<ext> next to the input (or in -o DIR), same
container as the input. Existing outputs are skipped unless --force,
and so are inputs that are such outputs themselves (*.tv.mkv), so
running it on *.mkv again only does the new files.
Inputs are never modified.

Results are written to a hidden temp file next to the output and get
their name only when ffmpeg has finished, so an interrupted run leaves
nothing that looks complete. If parts of the input are missing from
the result (undecodable audio, a half-finished download), it is kept,
with a warning and exit status 1.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGLISH = {"eng", "en", "english"}
# ffprobe reports these for tracks with no real language tag
# (MP4/MakeMKV write "und"); they count as untagged.
UNTAGGED = {"", "und", "zxx", "mis"}

# Share of frames that may fail to decode before the result counts as
# incomplete: about 1.5 seconds of a two-hour film. ffmpeg's own limit
# is two thirds, so it calls a file with a quarter of its audio
# missing a success.
MAX_ERROR_RATE = "0.0002"
# ffmpeg's exit status when that limit is exceeded. The output is
# finished and playable, but has holes.
ERROR_RATE_EXCEEDED = 69
# How much shorter than its source a track may be, in seconds.
LENGTH_TOLERANCE = 2.0


def probe(path: Path) -> list[dict]:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            media(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout).get("streams", [])


def media(path: Path) -> str:
    """The path as ffmpeg takes it. Without file:, "Mission: x.mkv"
    is an address with an unknown protocol, "-x.mkv" an option."""
    return f"file:{path}"


def lang(stream: dict) -> str:
    """Language without the region: en for en-US."""
    tag = (stream.get("tags", {}).get("language") or "").strip().lower()
    return re.split("[-_]", tag)[0]


def is_default(stream: dict) -> bool:
    return bool(stream.get("disposition", {}).get("default"))


def is_commentary(stream: dict) -> bool:
    if stream.get("disposition", {}).get("comment"):
        return True
    title = (stream.get("tags", {}).get("title") or "").lower()
    return bool(re.search(r"\bcommentary\b", title))


def is_descriptive(stream: dict) -> bool:
    """Descriptive / audio-description track: narration for blind
    viewers, not the film audio. Same trap as commentary -- neatly
    tagged eng, sometimes more channels than the main track."""
    if stream.get("disposition", {}).get("visual_impaired"):
        return True
    title = (stream.get("tags", {}).get("title") or "").lower()
    return bool(
        re.search(r"descriptive|audio description|audio described|\bdescribed\b", title)
    )


def is_score_or_effects(stream: dict) -> bool:
    """Isolated-score / music-and-effects track: no dialogue, not
    the film audio. Same trap again -- eng-tagged, often more
    channels than a stereo main, so it would win on channels."""
    if stream.get("disposition", {}).get("clean_effects"):
        return True
    title = (stream.get("tags", {}).get("title") or "").lower()
    return bool(
        re.search(r"isolated score|score only|music only|music (and|&) effects", title)
    )


def pick_main(streams: list[dict]) -> dict | None:
    """Main track of one type: English if present, else the default
    track, else the first. For audio, prefer the best English track
    (most channels, then highest bitrate) when several exist.

    Commentary/descriptive tracks are never main while another track
    exists, and for audio an untagged default track outranks tagged
    English: Criterion-style remuxes often leave the main track
    untagged while the commentary is neatly labelled eng, which used
    to make the commentary "main" and drop the actual film audio.
    Subtitles keep the old order (English first): an untagged default
    subtitle must not displace English subs."""
    if not streams:
        return None
    pool = [
        s
        for s in streams
        if not is_commentary(s) and not is_descriptive(s) and not is_score_or_effects(s)
    ] or streams
    if streams[0]["codec_type"] == "audio":
        for s in pool:
            if is_default(s) and lang(s) in UNTAGGED:
                return s
    english = [s for s in pool if lang(s) in ENGLISH]
    if english:
        return max(
            english,
            key=lambda s: (s.get("channels", 0), int(s.get("bit_rate", 0) or 0)),
        )
    for s in pool:
        if is_default(s):
            return s
    return pool[0]


def select(
    streams: list[dict],
    remux: bool,
) -> tuple[list[dict], dict | None, dict | None]:
    """Return (streams to keep, main audio, main video)."""
    video = [
        s
        for s in streams
        if s["codec_type"] == "video"
        and not s.get("disposition", {}).get("attached_pic")
    ]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    subs = [s for s in streams if s["codec_type"] == "subtitle"]

    main_video = pick_main(video)
    main_audio = pick_main(audio)
    main_sub = pick_main(subs)

    if remux:
        keep = [s for s in (main_video, main_audio, main_sub) if s]
        # Keep any additional English subtitle tracks (forced/SDH etc.),
        # they cost nothing and Samsung handles text subs fine.
        keep += [
            s
            for s in subs
            if s is not main_sub and lang(s) in ENGLISH and not is_commentary(s)
        ]
    else:
        keep = [
            s
            for s in streams
            if s["codec_type"] in ("video", "audio", "subtitle")
            and not s.get("disposition", {}).get("attached_pic")
        ]
    keep.sort(key=lambda s: s["index"])
    return keep, main_audio, main_video


def has_encoder(name: str) -> bool:
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return f" {name} " in out


def needs_reencode(stream: dict | None) -> bool:
    """True only for AV1: HEVC/H.264 play fine on the Samsung,
    AV1 is the one codec it refuses."""
    return bool(stream) and stream.get("codec_name") == "av1"


def is_10bit(stream: dict) -> bool:
    return "10" in (stream.get("pix_fmt") or "")


def video_encoder(stream: dict) -> tuple[str, list[str]] | None:
    """hevc_videotoolbox only (Samsung plays HEVC fine, hardware
    fast, no H.264 level geometry traps). No fallback: error
    instead of a slow encoder. 10-bit sources stay 10-bit
    (Main10): the TV is HDR10+ capable, no tonemapping."""
    if not has_encoder("hevc_videotoolbox"):
        return None
    profile = "main10" if is_10bit(stream) else "main"
    return "hevc_videotoolbox", [
        "-q:v",
        "65",
        "-profile:v",
        profile,
        "-realtime",
        "0",
        "-tag:v",
        "hvc1",
    ]


def video_filter(stream: dict) -> str:
    """Preserve bit depth and colour: 10-bit/HDR sources stay
    10-bit (p010le) for the HDR10+ TV; 8-bit stays 8-bit. These
    are the formats VideoToolbox decodes to, and hwdownload offers
    no others: asking it for yuv420p fails.
    No tonemapping, no zscale needed."""
    fmt = "p010le" if is_10bit(stream) else "nv12"
    return f"hwdownload,format={fmt}"


def aac_encoder() -> tuple[str, list[str]] | None:
    """aac_at on macOS at max True VBR quality (q0 = TVBR 127;
    typically ~240-260 kbps on dialogue-heavy film audio, bursting
    past 320 kbps on wide/complex stereo). No native-aac fallback:
    wrong encoder, error instead."""
    if has_encoder("aac_at"):
        return "aac_at", ["-aac_at_mode", "vbr", "-q:a", "0"]
    return None


def audio_decoder(stream: dict) -> list[str]:
    """Input options for decoding the main audio. ffmpeg's own AAC
    decoder drops frames of xHE-AAC, up to a quarter of a file;
    macOS's decodes all of it. Only for xHE-AAC: it gets HE-AAC
    wrong (half the sample rate)."""
    if stream.get("codec_name") == "aac" and stream.get("profile") == "xHE-AAC":
        return [f"-c:{stream['index']}", "aac_at"]
    return []


# --- Voice boost -------------------------------------------------------
# Samsung's "Voice boost" is dialogue-forward processing for TV speakers.
# Simulation: centre-weighted downmix + presence EQ + compression
# + two-pass loudnorm. Targets chosen for living-room TV, not broadcast.
# Strengthened 2026-12-15 after Ish found -16 LUFS / centre x1.4 too
# quiet at his usual 15/100 volume vs Prime's Dialogue Boost, and
# noted some dialogue boosted but background dialogue not: centre
# weighting only helps centre-channel dialogue, so the fix is not
# just more centre. -14 LUFS overall, centre x1.6, surrounds kept
# at x0.6 (background voices live there), more presence, firmer
# compression, plus dynaudnorm to lift quiet passages wherever in
# the mix the voices sit.
TARGET_LUFS = -14.0
TARGET_TP = -1.5  # dBTP ceiling
# Marks a track that has been through this. A handler name, because
# that survives in MP4, and in Matroska like any other tag.
BOOSTED = "tvprep voice boost"


def is_boosted(stream: dict) -> bool:
    tags = {k.lower(): v for k, v in stream.get("tags", {}).items()}
    return tags.get("handler_name") == BOOSTED


def voice_chain(stream: dict) -> str:
    """Filter chain (without loudnorm) -> stereo, dialogue forward."""
    channels = stream.get("channels", 2)
    if channels > 2:
        # swresample downmix with centre mix level raised from the
        # default 0.707 to 1.6 (dialogue forward), surrounds at
        # 0.6 -- not tucked further, background dialogue lives in
        # L/R and surrounds and Ish heard it left behind. LFE
        # dropped. (A pan= expression does this too but evaluates
        # per sample and crawls.)
        downmix = "aresample=ochl=stereo:clev=1.6:slev=0.6"
    elif channels == 1:
        downmix = "pan=stereo|c0=c0|c1=c0"
    else:
        downmix = "anull"
    return (
        # Lossless tracks (TrueHD, DTS-HD, FLAC) decode to integers,
        # and swresample scales an integer downmix down so that it
        # cannot clip. The compressor's threshold is absolute, so it
        # then hardly did anything: 3 dB quieter than the same film
        # in AC-3, and without most of the boost.
        "aformat=sample_fmts=fltp,"
        f"{downmix},"
        "highpass=f=70,"  # rumble out
        "equalizer=f=2500:width_type=o:width=1.5:g=4.5,"  # presence
        "equalizer=f=400:width_type=o:width=1:g=-2,"  # mud out
        # Firmer than broadcast-gentle: lower threshold, 4:1, more
        # makeup, so whispered dialogue rises toward the loud parts
        # instead of hiding under them (Prime Dialogue Boost envy).
        "acompressor=threshold=0.08:ratio=4:attack=5:release=200:makeup=1.8,"
        # Dynamic normalization over 300 ms frames: lifts quiet
        # passages (background/off-centre dialogue) toward the rest,
        # max +12 dB, peak capped 0.9. This is the part that helps
        # voices the centre weighting cannot reach.
        "dynaudnorm=f=300:g=15:p=0.9:m=4,"
        # aac_at (AudioToolbox) only accepts up to 48 kHz; DTS-HD MA /
        # TrueHD / FLAC sources can be 96/192 kHz. Pin the chain output
        # to 48 kHz so the encoder never sees a rate it rejects
        # (build_cmd also sets -ar 48000 as belt and braces).
        "aresample=48000"
    )


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            media(path),
        ],
        capture_output=True,
        text=True,
        check=False,  # no length is no reason to stop
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def track_length(stream: dict) -> float | None:
    """Length of one track in seconds, if the container records it.
    MP4 does for every track. Matroska has it in a DURATION tag,
    which mkvmerge and MakeMKV call DURATION-eng or the like. ffmpeg
    copies those and adds its own DURATION, the only true one then."""
    try:
        if "duration" in stream:
            return float(stream["duration"])
        tags = {k.upper(): v for k, v in stream.get("tags", {}).items()}
        for key in sorted(tags):  # DURATION before DURATION-eng
            if key.split("-")[0] == "DURATION":
                h, m, sec = tags[key].split(":")
                return int(h) * 3600 + int(m) * 60 + float(sec)
    except ValueError:
        pass
    return None


def missing_parts(src: Path, dst: Path, keep: list[dict]) -> list[str]:
    """What the result lacks compared with the source: tracks, or the
    end of one. Compares the lengths the two containers state, so a
    source that was cut off, and states more than it has, is noticed."""
    result = probe(dst)
    if len(result) < len(keep):
        return [f"{len(keep) - len(result)} track(s) missing"]
    missing = []
    compared = False
    for before, after in zip(keep, result):
        if before["codec_type"] not in ("video", "audio"):
            continue
        a, b = track_length(before), track_length(after)
        if a is None or b is None:
            continue
        compared = True
        if a - b > LENGTH_TOLERANCE:
            missing.append(f"{before['codec_type']} {_fmt_time(a)} -> {_fmt_time(b)}")
    if not compared:
        # No track says how long it is, only the file as a whole does.
        a, b = probe_duration(src), probe_duration(dst)
        if a - b > LENGTH_TOLERANCE:
            missing.append(f"length {_fmt_time(a)} -> {_fmt_time(b)}")
    return missing


def _fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def run_ffmpeg(cmd: list[str], label: str, duration: float) -> tuple[int, str]:
    """Run ffmpeg with a progress bar instead of its stats spew.
    Returns (returncode, stderr text) -- stderr is captured so
    callers can parse filter summaries; on failure the tail is
    shown. Progress comes from -progress pipe:1 (out_time_us)."""
    cmd = [cmd[0], "-nostats", "-progress", "pipe:1"] + cmd[1:]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",  # titles in old files are not always UTF-8
    )
    stderr_lines: list[str] = []

    def drain_stderr() -> None:
        assert proc.stderr is not None
        stderr_lines.extend(proc.stderr)

    import threading

    t = threading.Thread(target=drain_stderr, daemon=True)
    t.start()
    try:
        _show_progress(proc, label, duration)
        proc.wait()
    except BaseException:  # Ctrl+C: do not leave ffmpeg writing
        proc.kill()
        proc.wait()
        raise
    t.join(timeout=5)
    return proc.returncode, "".join(stderr_lines)


def _show_progress(proc: subprocess.Popen, label: str, duration: float) -> None:
    """Draw the bar from ffmpeg's -progress output until it ends."""
    start = time.monotonic()
    width = 24
    last_draw = 0.0
    state: dict[str, str] = {}
    assert proc.stdout is not None
    for line in proc.stdout:
        if "=" not in line:
            continue
        key, value = line.strip().split("=", 1)
        state[key] = value
        if key != "progress" or duration <= 0:
            continue
        try:
            done = int(state.get("out_time_us", "0")) / 1e6
        except ValueError:
            continue
        frac = min(done / duration, 1.0)
        elapsed = time.monotonic() - start
        eta = elapsed / frac - elapsed if frac > 0.01 else 0
        extras = []
        fps = state.get("fps", "")
        if fps and fps not in ("0", "0.00"):
            extras.append(f"{float(fps):.0f} fps")
        speed = state.get("speed", "").rstrip("x")
        try:
            if float(speed) > 0:
                extras.append(f"{float(speed):.1f}x")
        except ValueError:
            pass
        size = state.get("total_size", "")
        if size.isdigit() and int(size) >= 100_000:
            extras.append(f"{int(size) / 1e6:.1f} MB")
        now = time.monotonic()
        if now - last_draw < 0.25 and frac < 1.0:
            continue
        last_draw = now
        # Size the bar to the terminal: fixed-width bars either
        # wrap (breaking \r redraw, spamming lines) or get their
        # labels truncated. The bar absorbs the slack; if even a
        # minimal bar overflows, drop extras (size, then fps)
        # rather than eating labels.
        cols = shutil.get_terminal_size().columns
        while True:
            suffix = (
                f" {frac * 100:5.1f}%  "
                f"{_fmt_time(done)}/{_fmt_time(duration)}  "
                f"eta {_fmt_time(eta)}" + "".join(f"  {e}" for e in extras)
            )
            bar_w = cols - 1 - len(label) - 6 - len(suffix)
            if bar_w >= 8 or not extras:
                break
            extras.pop()
        bar_w = max(8, min(width, bar_w))
        filled = int(bar_w * frac)
        bar = "#" * filled + "-" * (bar_w - filled)
        line = f"   {label} [{bar}]{suffix}"
        print(f"\r{line[: cols - 1]:<{cols - 1}}", end="", flush=True)
    if duration > 0:
        bar = "#" * width
        line = (
            f"   {label} [{bar}] 100.0%  "
            f"{_fmt_time(duration)}/{_fmt_time(duration)}  "
            f"in {_fmt_time(time.monotonic() - start)}"
        )
        cols = shutil.get_terminal_size().columns
        print(f"\r{line[: cols - 1]:<{cols - 1}}")


def measure_loudness(src: Path, stream: dict, duration: float) -> dict | None:
    """Pass 1: voice chain + ebur128 analysis. (ffmpeg's loudnorm
    filter upsamples to 192 kHz and crawls at ~7x realtime on a
    feature film; ebur128 measures the same EBU R128 quantities at
    native rate, far faster.)"""
    chain = f"{voice_chain(stream)},ebur128=peak=true"
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        *audio_decoder(stream),
        "-i",
        media(src),
        "-map",
        f"0:{stream['index']}",
        "-af",
        chain,
        "-f",
        "null",
        "-",
    ]
    rc, stderr = run_ffmpeg(cmd, "pass 1/2 measuring", duration)
    if rc != 0:
        return None
    summary = stderr.rsplit("Summary:", 1)[-1]
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", summary)
    tp = re.search(r"Peak:\s+(-?[\d.]+) dBFS", summary)
    if not i:
        return None
    return {"input_i": float(i[1]), "input_tp": float(tp[1]) if tp else 0.0}


def normalize_filter(stats: dict | None) -> str:
    """Pass 2: linear gain to target LUFS, capped so true peak stays
    under the ceiling, plus a limiter as seatbelt. Equivalent to
    loudnorm linear=true, without the 192 kHz crawl."""
    if not stats:
        return f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=11"
    gain = TARGET_LUFS - stats["input_i"]
    gain = min(gain, TARGET_TP - stats["input_tp"])
    limit = 10 ** (TARGET_TP / 20)
    return f"volume={gain:.2f}dB,alimiter=limit={limit:.4f}:level=false"


def build_cmd(
    src: Path,
    dst: Path,
    keep: list[dict],
    main_audio: dict | None,
    aac: bool,
    stats: dict | None = None,
    main_video: dict | None = None,
    x264: bool = False,
) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]
    cmd += ["-max_error_rate", MAX_ERROR_RATE]
    if x264 and needs_reencode(main_video):
        # ffmpeg's native AV1 decoder is hwaccel-only and does NOT
        # create a hw device by itself: without -hwaccel it dies
        # with "Your platform doesn't support hardware accelerated
        # AV1 decoding" and zero frames (learned the hard way,
        # 2026-12-14). Ask for VideoToolbox explicitly; frames
        # come back via hwdownload in the filter chain.
        cmd += [
            "-hwaccel",
            "videotoolbox",
            "-hwaccel_output_format",
            "videotoolbox_vld",
            "-c:v",
            "av1",
        ]
    if aac and main_audio is not None and main_audio in keep:
        cmd += audio_decoder(main_audio)
    cmd += ["-i", media(src)]
    for s in keep:
        cmd += ["-map", f"0:{s['index']}"]
    cmd += ["-c", "copy"]
    if aac and main_audio is not None and main_audio in keep:
        out_idx = keep.index(main_audio)
        enc = aac_encoder()
        assert enc is not None  # checked in process()
        encoder, opts = enc
        cmd += [f"-c:{out_idx}", encoder]
        # Retarget -q:a / -b:a at the output stream being re-encoded.
        it = iter(opts)
        for opt in it:
            if opt in ("-q:a", "-b:a"):
                cmd += [f"{opt.split(':')[0]}:{out_idx}", next(it)]
            elif opt == "-aac_at_mode":
                cmd += [opt, next(it)]
        chain = f"{voice_chain(main_audio)},{normalize_filter(stats)}"
        cmd += [
            f"-filter:{out_idx}",
            chain,
            f"-ac:{out_idx}",
            "2",
            f"-ar:{out_idx}",
            "48000",
            f"-metadata:s:{out_idx}",
            f"handler_name={BOOSTED}",
        ]
    if x264 and needs_reencode(main_video) and main_video in keep:
        out_idx = keep.index(main_video)
        enc = video_encoder(main_video)
        assert enc is not None  # checked in process()
        enc_name, opts = enc
        cmd += [f"-c:{out_idx}", enc_name]
        it = iter(opts)
        for opt in it:
            if opt in ("-q:v", "-profile:v", "-realtime", "-tag:v"):
                cmd += [f"{opt.split(':')[0]}:{out_idx}", next(it)]
        cmd += [
            f"-filter:{out_idx}",
            video_filter(main_video),
            f"-pix_fmt:{out_idx}",
            "p010le" if is_10bit(main_video) else "yuv420p",
        ]
    cmd += ["-map_metadata", "0", media(dst)]
    return cmd


def describe(
    keep: list[dict],
    main_audio: dict | None,
    aac: bool,
    main_video: dict | None = None,
    x264: bool = False,
) -> str:
    parts = []
    for s in keep:
        tag = f"{s['codec_type']}:{s['codec_name']}"
        if lang(s):
            tag += f"[{lang(s)}]"
        if aac and s is main_audio:
            tag += "->aac-vbr-stereo-voice"
        if x264 and s is main_video and needs_reencode(s):
            tag += "->hevc"
        parts.append(tag)
    return " ".join(parts)


def process(src: Path, args: argparse.Namespace) -> bool:
    if not src.is_file():
        print(f"!! not a file: {src}", file=sys.stderr)
        return False
    if src.stem.endswith(".tv"):
        print(f"-- skip (made by tvprep): {src}")
        return True
    dst_dir = Path(args.output) if args.output else src.parent
    dst = dst_dir / f"{src.stem}.tv{src.suffix}"
    if dst.exists() and not args.force and not args.dry_run:
        print(f"-- skip (exists): {dst}")
        return True

    try:
        streams = probe(src)
    except (subprocess.CalledProcessError, ValueError):
        print(f"!! ffprobe cannot read: {src}", file=sys.stderr)
        return False
    keep, main_audio, main_video = select(streams, remux=args.remux)
    if not keep:
        print(f"!! no usable streams: {src}", file=sys.stderr)
        return False

    aac = args.aac and main_audio is not None
    # Any track, not only the main one: boosted, it is stereo, and
    # another English track may now have more channels.
    if aac and any(map(is_boosted, keep)) and not args.force:
        print(f"   audio already has the voice boost, copied: {src.name}")
        aac = False
    hevc = args.x264 and needs_reencode(main_video)
    if aac and aac_encoder() is None:
        print(
            f"!! no aac_at encoder available for {src.name}; -a needs macOS",
            file=sys.stderr,
        )
        return False
    if hevc and video_encoder(main_video) is None:
        print(
            f"!! no hevc_videotoolbox encoder available for {src.name}; -x needs macOS",
            file=sys.stderr,
        )
        return False
    duration = probe_duration(src)
    stats = None
    if aac and not args.dry_run:
        stats = measure_loudness(src, main_audio, duration)
        if stats:
            print(
                f"   measured {stats['input_i']:.1f} LUFS, "
                f"TP {stats['input_tp']:.1f} dB"
            )
        else:
            print("   measurement failed, single-pass loudnorm (slow)")
    print(
        f"{src.name}  ->  {dst.name}   [{describe(keep, main_audio, aac, main_video, args.x264)}]"
    )

    def command(output: Path) -> list[str]:
        return build_cmd(
            src,
            output,
            keep,
            main_audio,
            aac=aac,
            stats=stats,
            main_video=main_video,
            x264=args.x264,
        )

    if args.dry_run:
        print("   " + " ".join(command(dst)))
        return True
    dst_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=dst_dir, prefix=f".{dst.stem}.tvprep-", suffix=dst.suffix
    )
    os.close(fd)
    work = Path(tmp)
    label = (
        "pass 2/2 encoding "
        if aac
        else "encoding          "
        if hevc
        else "remuxing          "
    )
    try:
        return encode(src, dst, work, command(work), keep, label, duration)
    finally:
        # Gone already if it was renamed. Otherwise it is incomplete:
        # ffmpeg failed, or Ctrl+C.
        work.unlink(missing_ok=True)


def encode(
    src: Path,
    dst: Path,
    work: Path,
    cmd: list[str],
    keep: list[dict],
    label: str,
    duration: float,
) -> bool:
    """Run ffmpeg into `work`, and rename that to `dst` if it is good."""
    rc, stderr = run_ffmpeg(cmd, label, duration)
    if rc not in (0, ERROR_RATE_EXCEEDED):
        print(f"!! ffmpeg failed ({rc}): {src}", file=sys.stderr)
        print("".join(stderr.splitlines(keepends=True)[-25:]), file=sys.stderr)
        return False
    try:
        missing = missing_parts(src, work, keep)
    except (subprocess.CalledProcessError, ValueError):
        print(f"!! ffmpeg wrote an unreadable file: {src}", file=sys.stderr)
        return False
    if rc == ERROR_RATE_EXCEEDED:
        missing.append("ffmpeg could not decode all of it")
    # mkstemp makes it readable for the owner only.
    umask = os.umask(0)
    os.umask(umask)
    work.chmod(0o666 & ~umask)
    os.replace(work, dst)  # atomic, same directory/filesystem
    if missing:
        print(
            f"!! incomplete result ({', '.join(missing)}), "
            f"do not delete the original: {dst}",
            file=sys.stderr,
        )
        return False
    return True


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "-r",
        "--remux",
        action="store_true",
        help="drop non-English audio/subtitles (keep main track)",
    )
    p.add_argument(
        "-a",
        "--aac",
        action="store_true",
        help="re-encode main audio to AAC max-quality VBR (aac_at)",
    )
    p.add_argument(
        "-x",
        "--x265",
        action="store_true",
        dest="x264",
        help="re-encode AV1 video to HEVC (hevc_videotoolbox)",
    )
    p.add_argument("-o", "--output", metavar="DIR", help="output directory")
    p.add_argument(
        "--force",
        action="store_true",
        help="overwrite outputs, and redo the voice boost",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print ffmpeg commands without running them",
    )
    p.add_argument("files", nargs="+", type=Path)
    args = p.parse_args()

    if not (args.remux or args.aac or args.x264):
        p.error("pick a mode: -r (remux), -a (AAC), -x (HEVC), or combine")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            print(f"!! {tool} not found in PATH", file=sys.stderr)
            return 2

    try:
        # A list, so that one bad file does not stop the rest.
        results = [process(f, args) for f in args.files]
    except KeyboardInterrupt:
        print("\n!! interrupted, nothing half-finished left behind", file=sys.stderr)
        return 130
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
