"""Words inside bookmarked media: speech in videos, text in pictures.

Both readers run on this machine, whisper.cpp and macOS Vision, so nothing is
sent anywhere. Their output is stored raw, with the reader named in `text_by`.
The file is downloaded to be read and is not kept.
"""

###############################################################################
# Setup
###############################################################################

import importlib.util
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from .fetch import utc_now
from .records import MediaRecord, ResolveStatus, url_host
from .resolve import (
    REQUEST_TIMEOUT,
    USER_AGENT,
    persistable,
    read_capped,
    retry_wait_over,
)

MEDIA_HOST = "twimg.com"
MODEL_DIR = Path.home() / ".cache" / "whisper.cpp"
SPEECH_MODEL = MODEL_DIR / "ggml-large-v3-turbo.bin"
# Without the detector Whisper writes "you" or "Thank you." for a silent clip.
SPEECH_DETECTOR = MODEL_DIR / "ggml-silero-v6.2.0.bin"
SPEECH_READER = "whisper.cpp large-v3-turbo"
PICTURE_READER = "macOS Vision"
MIN_LINE_CONFIDENCE = 0.5  # Vision reports 0.3, 0.5 or 1.0 per line
# Vision reads "AI" as "Al" in fonts that draw the two alike: 84 times in the first
# 138 pictures, never once for a real "Al".
MISREAD_AI = re.compile(r"\bAl\b")
UNKNOWN_LENGTH_MS = 3_600_000
# Music can pass the detector, and Whisper then writes a stock phrase such as
# "Thank you." or "Bye.", sometimes over and over.
MAX_STOCK_WORDS = 3
NO_AUDIO = "does not contain any stream"  # ffmpeg, when no audio track is left to write
# How ffmpeg and requests report that this machine, not the file, is unreachable.
OFFLINE = re.compile(r"failed to resolve|nodename nor servname|network is (?:unreachable|down)", re.I)
OFFLINE_WAITS = (5, 30, 120)  # seconds before each new try while offline


class MediaText(TypedDict):
    """What reading one video or picture produced."""

    text: str
    text_status: ResolveStatus
    text_reason: str
    text_by: str


###############################################################################
# Speech in videos
###############################################################################


def run_tool(command: list[str], timeout: float) -> tuple[str, str]:
    """A command's output, and why it failed, else empty."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return "", f"{command[0]} did not finish in {timeout:.0f} s"
    if done.returncode:
        detail = " ".join(done.stderr.split())[-500:]
        return "", f"{command[0]} failed: {detail or f'exit {done.returncode}'}"
    return done.stdout.strip(), ""


def is_stock_phrase(text: str) -> bool:
    """True when a transcript is only a few distinct words, as Whisper writes for music."""
    return len(set(re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text.lower()))) <= MAX_STOCK_WORDS


def read_speech(item: MediaRecord) -> MediaText:
    """The words spoken in a video, in the language they were spoken in."""
    seconds = (item.get("duration_ms") or UNKNOWN_LENGTH_MS) / 1000
    with tempfile.TemporaryDirectory(prefix="x-bookmarks-") as folder:
        audio = str(Path(folder) / "audio.wav")
        _, failure = run_tool(
            ["ffmpeg", "-nostdin", "-v", "error",
             # A playlist can name other files; this keeps it to https.
             "-protocol_whitelist", "https,tls,tcp,crypto", "-i", item["url"],
             "-vn", "-ac", "1", "-ar", "16000", audio], timeout=600 + seconds)
        if NO_AUDIO in failure:
            return MediaText(text="", text_status="blocked", text_by="",
                             text_reason="the video has no audio track")
        if failure:
            return MediaText(text="", text_status="unresolved", text_reason=failure, text_by="")
        text, failure = run_tool(
            ["whisper-cli", "-m", str(SPEECH_MODEL), "-f", audio, "-l", "auto",
             "-nt", "-np", "-mc", "0", "--vad", "-vm", str(SPEECH_DETECTOR)],
            timeout=600 + 4 * seconds)
    if failure:
        return MediaText(text="", text_status="unresolved", text_reason=failure, text_by="")
    if not text:
        return MediaText(text="", text_status="blocked", text_by=SPEECH_READER,
                         text_reason="no speech found in the audio")
    # Chinese and Japanese put no spaces between words, so only ASCII text is judged.
    if is_stock_phrase(text) and text.isascii():
        return MediaText(text="", text_status="blocked", text_by=SPEECH_READER,
                         text_reason=f"no clear speech; the reader wrote only {text[:80]!r}, "
                                     "which it also writes for music")
    return MediaText(text=persistable(text), text_status="verified", text_reason="",
                     text_by=SPEECH_READER)


###############################################################################
# Text in pictures
###############################################################################


def download_picture(url: str) -> bytes:
    """The picture at its original size."""
    import requests

    with requests.get(url, params={"name": "orig"}, timeout=REQUEST_TIMEOUT,
                      headers={"User-Agent": USER_AGENT}, stream=True) as response:
        response.raise_for_status()
        payload, truncated = read_capped(response)
    if truncated:
        raise ValueError("picture larger than the byte cap")
    return payload


def recognized_lines(picture: bytes) -> list[tuple[str, float]]:
    """Each line of text macOS Vision finds in a picture, with its confidence."""
    import Vision
    from Foundation import NSData

    data = NSData.dataWithBytes_length_(picture, len(picture))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, {})
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setUsesLanguageCorrection_(True)
    request.setAutomaticallyDetectsLanguage_(True)
    done, error = handler.performRequests_error_([request], None)
    if not done:
        raise RuntimeError(f"Vision could not read the picture: {error}")
    return [(str(line.topCandidates_(1)[0].string()), float(line.confidence()))
            for line in (request.results() or [])]


def read_picture(item: MediaRecord) -> MediaText:
    """The text shown in a picture, without the lines too unclear to trust."""
    lines = recognized_lines(download_picture(item["url"]))
    clear = [MISREAD_AI.sub("AI", text) for text, confidence in lines
             if confidence >= MIN_LINE_CONFIDENCE]
    if not lines:
        return MediaText(text="", text_status="blocked", text_by=PICTURE_READER,
                         text_reason="no text found in the picture")
    if not clear:
        return MediaText(text="", text_status="blocked", text_by=PICTURE_READER,
                         text_reason=f"all {len(lines)} lines in the picture were too unclear to read")
    left_out = len(lines) - len(clear)
    return MediaText(
        text=persistable("\n".join(clear)), text_by=PICTURE_READER,
        text_status="inferred" if left_out else "verified",
        text_reason=(f"{left_out} of {len(lines)} lines were too unclear to read and were "
                     "left out") if left_out else "")


def read_gif(item: MediaRecord) -> MediaText:
    """A GIF, which has no sound and is not read as a picture."""
    return MediaText(text="", text_status="blocked", text_by="",
                     text_reason="a GIF has no sound; words in its frames are not read")


###############################################################################
# One media entry
###############################################################################

READERS: dict[str, Callable[[MediaRecord], MediaText]] = {
    "video": read_speech, "photo": read_picture, "animated_gif": read_gif,
}


def missing_tools(kind: str) -> list[str]:
    """What this machine lacks to read one kind of media."""
    if kind == "video":
        return [*(tool for tool in ("ffmpeg", "whisper-cli") if not shutil.which(tool)),
                *(str(model) for model in (SPEECH_MODEL, SPEECH_DETECTOR) if not model.exists())]
    if kind == "photo" and not importlib.util.find_spec("Vision"):
        return ["pyobjc-framework-Vision (macOS only)"]
    return []


def needs_reading(item: MediaRecord, now: datetime) -> bool:
    """True for media never read, or whose reading failed and is due another try."""
    if not item.get("url") or item.get("kind") not in READERS:
        return False
    if not item.get("text_status"):
        return True
    return item["text_status"] == "unresolved" and retry_wait_over(
        item.get("text_attempts") or 0, item.get("text_attempted_at") or "", now)


def read_words(item: MediaRecord) -> MediaText:
    """The words in one entry, or the reason there are none. Never raises."""
    host = url_host(item["url"])
    try:
        if not item["url"].startswith("https://") or not f".{host}".endswith(f".{MEDIA_HOST}"):
            raise ValueError(f"{host or 'the address'} is not an X media host")
        return READERS[item["kind"]](item)
    except Exception as exc:
        return MediaText(text="", text_status="unresolved", text_by="",
                         text_reason=f"{type(exc).__name__}: {exc}")


def with_text(item: MediaRecord) -> dict[str, Any]:
    """The entry with its words, or unchanged when this machine stayed offline."""
    found = read_words(item)
    for wait in OFFLINE_WAITS:
        if not OFFLINE.search(found["text_reason"]):
            break
        time.sleep(wait)
        found = read_words(item)
    if OFFLINE.search(found["text_reason"]):
        return dict(item)
    return {**item, **found, "text_attempts": (item.get("text_attempts") or 0) + 1,
            "text_attempted_at": utc_now()}
