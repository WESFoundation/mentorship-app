"""Compress a recorded voice note before it is stored.

Browsers record voice as WebM/Opus (Chrome, Firefox) or MP4/AAC (Safari) and users may upload
WAV/MP3/OGG. Everything is re-encoded to mono 32 kbps AAC in an .m4a container: about 15 KB per
10 seconds of speech, and it plays in every current browser and phone (WebM does not on iOS).

ffmpeg comes from the system if installed, otherwise from the `imageio-ffmpeg` package, which
bundles a static binary. If neither works the original bytes are stored unchanged (flagged as not
compressed) so a recording is never lost.
"""
import logging
import os
import shutil
import subprocess
import tempfile

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 25 * 1024 * 1024
FFMPEG_TIMEOUT_SECONDS = 180


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def sniff_audio(head):
    """(extension, mimetype) when the leading bytes look like audio we accept, else None.
    The browser-sent content type is not trusted; this is what decides."""
    h = head[:16]
    if h[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "audio/webm"
    if h[:4] == b"OggS":
        return "ogg", "audio/ogg"
    if h[:4] == b"RIFF" and h[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if h[4:8] == b"ftyp":
        return "m4a", "audio/mp4"
    if h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0):
        return "mp3", "audio/mpeg"
    return None


def compress_voice(data):
    """Return (bytes, mimetype, extension, compressed). `data` must already have passed sniff_audio."""
    kind = sniff_audio(data)
    ext, mime = kind if kind else ("webm", "audio/webm")
    exe = ffmpeg_path()
    if not exe:
        logger.warning("ffmpeg not available; storing the voice note uncompressed")
        return data, mime, ext, False

    with tempfile.TemporaryDirectory() as tmp:
        src, dst = os.path.join(tmp, f"in.{ext}"), os.path.join(tmp, "out.m4a")
        with open(src, "wb") as fh:
            fh.write(data)
        try:
            proc = subprocess.run(
                [exe, "-y", "-hide_banner", "-loglevel", "error", "-i", src, "-vn", "-map_metadata", "-1",
                 "-ac", "1", "-ar", "22050", "-c:a", "aac", "-b:a", "32k", "-movflags", "+faststart", dst],
                capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
        except Exception as err:
            logger.warning("voice compression failed (%s); storing the original", err)
            return data, mime, ext, False
        if proc.returncode != 0 or not os.path.isfile(dst) or os.path.getsize(dst) < 200:
            logger.warning("voice compression rejected the file: %s", (proc.stderr or b"")[:200])
            return data, mime, ext, False
        with open(dst, "rb") as fh:
            out = fh.read()
    # Keep the original only if re-encoding somehow made it clearly bigger.
    if len(out) > len(data) * 1.25 and ext in ("m4a", "mp3"):
        return data, mime, ext, False
    return out, "audio/mp4", "m4a", True
