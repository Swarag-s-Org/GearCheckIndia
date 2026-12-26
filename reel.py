"""Turns a draft's slides into a 9:16 Reel (H.264 + AAC, 30 fps): slow zoom per slide, cross-fades, optional music.

Music: put tracks you are licensed to use (mp3/m4a/wav/aac) in music/. One is picked at random per Reel and
faded in and out. With no tracks the Reel gets a silent audio track.
"""
import random
import subprocess
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFilter, ImageEnhance

from card import _font

W, H, FPS = 1080, 1920, 30
FADE = 0.5                          # cross-fade between slides, seconds
COVER_SECONDS, STORY_SECONDS, SINGLE_SECONDS = 3.5, 4.5, 7.0
MUSIC_EXT = {".mp3", ".m4a", ".wav", ".aac"}


def _frame(slide: Path, out: Path, brand_name: str, handle: str) -> Path:
    """Card centred on a blurred, darkened copy of itself, with brand text above and a follow line below."""
    card = Image.open(slide).convert("RGB")
    bg = ImageEnhance.Brightness(card.resize((W, H)).filter(ImageFilter.GaussianBlur(40))).enhance(0.35)
    cw = 972
    ch = round(card.height * cw / card.width)
    top = 250
    bg.paste(card.resize((cw, ch), Image.LANCZOS), ((W - cw) // 2, top))
    d = ImageDraw.Draw(bg)
    d.text((W // 2, 150), brand_name.upper(), font=_font(True, 46), fill=(255, 255, 255), anchor="mm")
    d.text((W // 2, top + ch + 80), f"Follow {handle} for daily news", font=_font(False, 38),
           fill=(220, 225, 235), anchor="mm")
    bg.save(out, quality=95)
    return out


def pick_music(music_dir: Path) -> Path | None:
    tracks = [p for p in music_dir.glob("*") if p.suffix.lower() in MUSIC_EXT] if music_dir.is_dir() else []
    return random.choice(tracks) if tracks else None


def build_reel(slides: list[Path], out: Path, *, brand_name: str, handle: str, music: Path | None) -> Path:
    """slides: cover first (if any), then one image per story. Returns the mp4 path."""
    out.parent.mkdir(parents=True, exist_ok=True)
    frames = [_frame(s, out.with_name(f"{out.stem}-f{i}.jpg"), brand_name, handle) for i, s in enumerate(slides)]
    if len(frames) == 1:
        durs = [SINGLE_SECONDS]
    else:
        durs = [COVER_SECONDS] + [STORY_SECONDS] * (len(frames) - 1)
    total = sum(durs) - FADE * (len(frames) - 1)

    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error"]
    for f, dur in zip(frames, durs):
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.2f}", "-i", str(f)]
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(music)]
    else:
        cmd += ["-f", "lavfi", "-t", f"{total:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]

    parts = []
    for i, dur in enumerate(durs):  # upscale first so the slow zoom doesn't jitter
        n = int(dur * FPS)
        parts.append(f"[{i}:v]scale=1620:2880,zoompan=z='1+0.04*on/{n}':d=1:x='iw/2-(iw/zoom/2)':"
                     f"y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS},setsar=1,format=yuv420p[v{i}]")
    last, offset = "v0", 0.0
    for i in range(1, len(durs)):
        offset += durs[i - 1] - FADE
        parts.append(f"[{last}][v{i}]xfade=transition=fade:duration={FADE}:offset={offset:.2f}[x{i}]")
        last = f"x{i}"
    parts.append(f"[{last}]scale=in_range=pc:out_range=tv,format=yuv420p[vout]")  # JPEG full range -> video range
    last = "vout"
    a = len(frames)
    fade_out = max(total - 1.5, 0)
    parts.append(f"[{a}:a]atrim=0:{total:.2f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=1,"
                 f"afade=t=out:st={fade_out:.2f}:d=1.5[a]")
    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{last}]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart",
            "-t", f"{total:.2f}", str(out)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {p.stderr.strip()[-400:]}")
    finally:
        for f in frames:
            f.unlink(missing_ok=True)
    return out
