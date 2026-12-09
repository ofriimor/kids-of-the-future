"""Decide how to make a browser-ready MP4 from a video file, with as little change as possible.

Browsers (Chrome, Edge, Firefox, Safari on iPhone and Mac) all play MP4 with
H.264 video (8-bit 4:2:0) and AAC audio. For each file, from ``ffprobe``:

* video already H.264 that browsers decode -> copied as is (no quality loss);
  anything else (MPEG-4 Part 2 / Xvid / DivX, VP8/9, HEVC, 10-bit H.264, ...)
  -> re-encoded with x264 at CRF 18 (visually lossless), same size and frame rate;
* audio already AAC -> copied; anything else (MP3, AC-3, Vorbis, Opus, ...)
  -> AAC at 192 kbit/s (stereo if the source had more channels);
* only the first video and audio tracks are kept (subtitle tracks can't go
  into a browser MP4), and the index is moved to the front (``+faststart``)
  so playback starts and seeks without reading the whole file.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

BROWSER_H264_PROFILES = {"baseline", "constrained baseline", "main", "high"}
BROWSER_PIX_FMTS = {"yuv420p", "yuvj420p"}
CRF = 18
PRESET = "medium"
AUDIO_BITRATE = "192k"


@dataclass(frozen=True)
class Plan:
    video: str  # "copy" or "h264"
    audio: str  # "copy", "aac" or "none"
    container: str
    video_codec: str
    audio_codec: str
    width: int
    height: int
    duration: float | None
    reason: str

    @property
    def remux_only(self) -> bool:
        return self.video == "copy" and self.audio in ("copy", "none")


def _first(streams: list[dict], kind: str) -> dict | None:
    return next((s for s in streams if s.get("codec_type") == kind and not _is_cover(s)), None)


def _is_cover(stream: dict) -> bool:
    return bool((stream.get("disposition") or {}).get("attached_pic"))


def _duration(probe: dict) -> float | None:
    for value in ((probe.get("format") or {}).get("duration"),
                  *(s.get("duration") for s in probe.get("streams", []))):
        try:
            d = float(value)
        except (TypeError, ValueError):
            continue
        if d > 0:
            return d
    return None


def plan_conversion(probe: dict) -> Plan:
    """What to do with a file, from ``ffprobe -show_format -show_streams`` JSON."""
    streams = probe.get("streams") or []
    v, a = _first(streams, "video"), _first(streams, "audio")
    if v is None:
        raise ValueError("no video track")
    vcodec = (v.get("codec_name") or "?").lower()
    profile = (v.get("profile") or "").lower()
    pix = (v.get("pix_fmt") or "").lower()
    video_ok = vcodec == "h264" and pix in BROWSER_PIX_FMTS and (not profile or profile in BROWSER_H264_PROFILES)
    acodec = (a.get("codec_name") or "?").lower() if a else "none"
    audio = "none" if a is None else ("copy" if acodec == "aac" else "aac")
    why = [f"video {vcodec}" + (f" ({profile}, {pix})" if vcodec == "h264" else "") + (" copied" if video_ok else " re-encoded to H.264"),
           "no audio" if a is None else f"audio {acodec}" + (" copied" if audio == "copy" else " re-encoded to AAC")]
    return Plan(
        video="copy" if video_ok else "h264", audio=audio,
        container=((probe.get("format") or {}).get("format_name") or "?").split(",")[0],
        video_codec=vcodec, audio_codec=acodec,
        width=int(v.get("width") or 0), height=int(v.get("height") or 0),
        duration=_duration(probe), reason="; ".join(why),
    )


def ffmpeg_args(ffmpeg: str, src: Path, dst: Path, plan: Plan, probe: dict, threads: int,
                preset: str = PRESET) -> list[str]:
    args = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-fflags", "+genpts", "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
    if plan.video == "copy":
        args += ["-c:v", "copy"]
    else:
        args += ["-c:v", "libx264", "-preset", preset, "-crf", str(CRF), "-pix_fmt", "yuv420p",
                 "-profile:v", "high", "-threads", str(threads), "-filter_threads", "1",
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]  # x264 4:2:0 needs even sizes
    if plan.audio == "copy":
        args += ["-c:a", "copy"]
    elif plan.audio == "aac":
        a = _first(probe.get("streams") or [], "audio") or {}
        args += ["-c:a", "aac", "-b:a", AUDIO_BITRATE]
        if int(a.get("channels") or 2) > 2:
            args += ["-ac", "2"]
    args += ["-movflags", "+faststart", "-f", "mp4", str(dst)]
    return args


def check_output(probe: dict, source_duration: float | None) -> str | None:
    """None if the converted file is a browser-ready MP4 as long as the source; otherwise why not."""
    fmt = (probe.get("format") or {}).get("format_name") or ""
    if "mp4" not in fmt and "mov" not in fmt:
        return f"container is {fmt}"
    streams = probe.get("streams") or []
    v, a = _first(streams, "video"), _first(streams, "audio")
    if v is None or v.get("codec_name") != "h264" or (v.get("pix_fmt") or "") not in BROWSER_PIX_FMTS:
        return "video isn't 8-bit 4:2:0 H.264"
    if a is not None and a.get("codec_name") != "aac":
        return "audio isn't AAC"
    got = _duration(probe)
    if source_duration and got and abs(got - source_duration) > max(3.0, source_duration * 0.02):
        return f"length {got:.0f}s differs from the source's {source_duration:.0f}s"
    return None


def find_tool(name: str, explicit: str = "") -> str | None:
    """ffmpeg / ffprobe: next to RKTV_FFMPEG_PATH, on PATH, or where winget installs FFmpeg on Windows."""
    if explicit:
        cand = Path(explicit).with_name(name + Path(explicit).suffix)
        if cand.exists():
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    import os

    local = os.environ.get("LOCALAPPDATA")
    if local:
        for cand in sorted(Path(local, "Microsoft", "WinGet", "Packages").glob(f"Gyan.FFmpeg*/*/bin/{name}.exe")):
            return str(cand)
    return None
