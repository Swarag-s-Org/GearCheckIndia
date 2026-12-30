"""Reads Reel scripts aloud with Kokoro-82M (open source, Apache 2.0): runs locally, no account or key.

The package and model (~350 MB, checksum-verified) are fetched only when a Reel needs a voice.
VOICE_DIR overrides where the model is kept.
"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import requests

PACKAGE = "kokoro-onnx==0.7.0"
BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
FILES = {
    "kokoro.onnx": ("kokoro-v1.0.onnx", "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"),
    "voices.bin": ("voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
}
LEAD, GAP, TAIL = 0.15, 0.28, 0.5   # seconds of silence before, between and after the spoken lines
_engine = None


def _fetch(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for local, (remote, sha) in FILES.items():
        f = folder / local
        if f.exists():
            continue
        part, h = f.with_suffix(".part"), hashlib.sha256()
        with requests.get(BASE + remote, stream=True, timeout=60) as r, part.open("wb") as out:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 20):
                h.update(chunk)
                out.write(chunk)
        if h.hexdigest() != sha:
            part.unlink()
            raise RuntimeError(f"checksum mismatch for {remote}")
        part.rename(f)


def _load():
    global _engine
    if _engine is None:
        try:
            from kokoro_onnx import Kokoro
        except ImportError:
            if not os.environ.get("GITHUB_ACTIONS"):
                raise
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", PACKAGE], check=True, timeout=300)
            import importlib
            importlib.invalidate_caches()
            from kokoro_onnx import Kokoro
        folder = Path(os.environ.get("VOICE_DIR") or Path(tempfile.gettempdir()) / "kokoro")
        _fetch(folder)
        _engine = Kokoro(str(folder / "kokoro.onnx"), str(folder / "voices.bin"))
    return _engine


def speakable(text: str) -> str:
    """Safety net for symbols the voice misreads (Claude is asked to write them out already)."""
    text = re.sub(r"(?:\u20b9|\bRs\.?)\s*([\d.,]+(?:\s*(?:lakh crore|lakh|crore|thousand|million|billion))?)", r"\1 rupees", text)
    text = text.replace("%", " percent").replace("&", " and ")
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F#*_@]", "", text)
    text = " ".join(text.split())
    return text if not text or text[-1] in ".!?" else text + "."


def speak(lines: list[str], out: Path, *, voice: str, speed: float = 1.05, lang: str = "en-gb") -> dict:
    """Reads the lines into one compressed audio file (.m4a). Returns {"starts": [second each line begins], "total": seconds}."""
    k = _load()   # first: on GitHub this installs the package, which also brings numpy
    import numpy as np
    rate, parts, starts, pos = 24000, [], [], LEAD
    parts.append(np.zeros(int(LEAD * rate), dtype=np.float32))
    for i, line in enumerate(lines):
        audio, sr = k.create(speakable(line), voice=voice, speed=speed, lang=lang)
        if sr != rate or len(audio) < rate * 0.2:
            raise RuntimeError(f"voice produced no usable audio for line {i + 1}")
        gap = np.zeros(int((TAIL if i == len(lines) - 1 else GAP) * rate), dtype=np.float32)
        starts.append(round(pos, 2))
        parts += [np.asarray(audio, dtype=np.float32), gap]
        pos += (len(audio) + len(gap)) / rate
    pcm = (np.clip(np.concatenate(parts), -1, 1) * 32767).astype("<i2")
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.gettempdir()) / (out.stem + ".wav")
    with wave.open(str(raw), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    import imageio_ffmpeg
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(raw), "-c:a", "aac",
                    "-b:a", "96k", str(out)], check=True, timeout=120)
    raw.unlink(missing_ok=True)
    return {"starts": starts, "total": round(pos, 2)}
