"""FFmpeg helpers used to make downloaded videos browser-ready.

* Already H.264 (+ AAC/MP3 audio): stream copy with ``+faststart`` (seconds,
  no quality loss). Faststart moves the MP4 index to the front so viewers
  joining mid-episode can seek immediately.
* Other codecs (HEVC, MPEG-4 Part 2, ...): re-encode to H.264/AAC if allowed.

Processes run via Popen + polling (works on every Windows event loop) and are
killed if the coroutine is cancelled or times out.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from app.providers.base import EpisodeUnavailable, ProviderError

BROWSER_VIDEO = {"h264"}
BROWSER_AUDIO = {"aac", "mp3"}
_VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: (\w+)")
_AUDIO_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: (\w+)")


@dataclass
class Codecs:
    video: str | None
    audio: str | None

    @property
    def browser_safe(self) -> bool:
        return self.video in BROWSER_VIDEO and (self.audio is None or self.audio in BROWSER_AUDIO)


async def run_ffmpeg(args: list[str], timeout: float) -> tuple[int, str]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        # stderr is read in a thread so a chatty FFmpeg can never fill the pipe and block.
        reader = asyncio.ensure_future(asyncio.to_thread(proc.stderr.read))
        while proc.poll() is None:
            if loop.time() > deadline:
                raise ProviderError("FFmpeg timed out")
            await asyncio.sleep(0.2)
        stderr = (await reader).decode("utf-8", "replace")
        return proc.returncode, stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            await asyncio.to_thread(proc.wait)  # release file handles (Windows) before cleanup
        if proc.stderr:
            proc.stderr.close()


async def probe(ffmpeg: str, src: Path, timeout: float = 60) -> Codecs:
    _, stderr = await run_ffmpeg([ffmpeg, "-hide_banner", "-nostdin", "-i", str(src)], timeout)
    v = _VIDEO_RE.search(stderr)
    a = _AUDIO_RE.search(stderr)
    if not v:
        raise EpisodeUnavailable("File contains no video stream")
    return Codecs(video=v.group(1), audio=a.group(1) if a else None)


async def make_browser_ready(ffmpeg: str, src: Path, dest: Path, *, allow_transcode: bool, timeout: float) -> str:
    """Write a browser-friendly MP4 to ``dest``. Returns "remux" or "transcode"."""
    codecs = await probe(ffmpeg, src)
    common = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src),
              "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
    if codecs.browser_safe:
        mode, codec_args = "remux", ["-c", "copy"]
    elif allow_transcode:
        mode = "transcode"
        codec_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                      "-c:a", "aac", "-b:a", "128k"]
    else:
        raise EpisodeUnavailable(f"Codec {codecs.video}/{codecs.audio} is not browser-compatible")
    code, stderr = await run_ffmpeg(common + codec_args + ["-movflags", "+faststart", "-f", "mp4", str(dest)], timeout)
    if code != 0:
        raise ProviderError(f"FFmpeg {mode} failed: {stderr.strip()[-300:]}")
    return mode
