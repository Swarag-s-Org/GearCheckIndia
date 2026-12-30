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


def _xor(data: bytes, key: str) -> bytes:
    """SHA-256 counter-mode keystream. Keeps licensed tracks unusable in the public repo without MUSIC_KEY."""
    import hashlib
    k = key.encode()
    out = bytearray(len(data))
    for i in range(0, len(data), 32):
        block = hashlib.sha256(k + (i // 32).to_bytes(8, "big")).digest()
        chunk = data[i:i + 32]
        out[i:i + len(chunk)] = bytes(a ^ b for a, b in zip(chunk, block))
    return bytes(out)


MAGIC = b"GCMUSIC1"


def encrypt_track(src: Path, music_dir: Path, key: str) -> Path:
    import hashlib
    data = src.read_bytes()
    out = music_dir / (src.name + ".enc")
    music_dir.mkdir(parents=True, exist_ok=True)
    out.write_bytes(MAGIC + hashlib.sha256(data).digest()[:8] + _xor(data, key))
    return out


def _decrypt(enc: Path, key: str) -> Path | None:
    import hashlib, tempfile
    raw = enc.read_bytes()
    if not raw.startswith(MAGIC):
        return None
    data = _xor(raw[16:], key)
    if hashlib.sha256(data).digest()[:8] != raw[8:16]:
        return None  # wrong MUSIC_KEY
    out = Path(tempfile.gettempdir()) / enc.name[:-4]
    out.write_bytes(data)
    return out


def pick_music(music_dir: Path, prefer: str | None = None) -> Path | None:
    """A random track: plain files in music/, or encrypted *.enc ones when MUSIC_KEY is set.
    prefer: a track name to use again if it is still there, so the posted Reel sounds like its preview."""
    import os
    if not music_dir.is_dir():
        return None
    key = os.environ.get("MUSIC_KEY", "")
    tracks = [p for p in music_dir.glob("*") if p.suffix.lower() in MUSIC_EXT]
    tracks += [p for p in music_dir.glob("*.enc")] if key else []
    random.shuffle(tracks)
    tracks.sort(key=lambda t: t.name.removesuffix(".enc") != prefer)
    for t in tracks:
        if t.suffix == ".enc":
            plain = _decrypt(t, key)
            if plain:
                return plain
        else:
            return t
    return None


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
    parts.append(f"[{a}:a]atrim=0:{total:.2f},asetpts=PTS-STARTPTS,loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:st=0:d=1,"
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


# ---------------------------------------------------------------- story Reel (animated text, hook first)
from card import _fit, _hex, _wrap  # noqa: E402

HOOK_S, POINT_S, END_S = 2.6, 2.4, 2.2
MUSIC_UNDER_VOICE = -32.2   # LUFS; the voice is at -15, so music sits well below it
BLOCK_BOTTOM = 1470   # keep text above Instagram's caption/buttons area
_EMOJI = __import__("re").compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B00-\u2BFF]")


def plain(text: str) -> str:
    """On-screen text without emoji (the fonts have none); captions keep theirs."""
    return " ".join(_EMOJI.sub("", text).split())


def _ease(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def _bg(photo: Image.Image | None, accent: tuple) -> Image.Image:
    """Oversized background (for a slow push-in). With a photo: the whole photo shown full-width near the top,
    over a blurred, darkened copy of itself (wide news photos are never cropped to a sliver).
    Without: a brand gradient."""
    BW, BH = int(W * 1.12), int(H * 1.12)
    if photo is not None:
        p = photo.convert("RGB")
        s = max(BW / p.width, BH / p.height)
        fill = p.resize((round(p.width * s), round(p.height * s)), Image.LANCZOS)
        l, t = (fill.width - BW) // 2, (fill.height - BH) // 2
        bg = ImageEnhance.Brightness(fill.crop((l, t, l + BW, t + BH)).filter(ImageFilter.GaussianBlur(45))).enhance(0.45)
        fw = BW
        fh = round(p.height * fw / p.width)
        if fh > BH * 0.5:  # tall photo: cap its height, centre it
            fh = int(BH * 0.5)
            fw = round(p.width * fh / p.height)
        sharp = p.resize((fw, fh), Image.LANCZOS)
        bg.paste(sharp, ((BW - fw) // 2, int(BH * 0.15)))
        start = 0.15 + fh / BH * 0.8    # darken from the lower part of the photo down
        text_top = int((BH * 0.15 + fh) / 1.12) + 40
    else:
        bg = Image.new("RGB", (BW, BH))
        d = ImageDraw.Draw(bg)
        top, bot = (15, 23, 42), (2, 6, 23)
        for y in range(BH):
            k = y / BH
            d.line([(0, y), (BW, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * k) for i in range(3)))
        d.ellipse([BW * 0.45, -BH * 0.15, BW * 1.3, BH * 0.35], fill=tuple(int(c * 0.35) for c in accent))
        bg = bg.filter(ImageFilter.GaussianBlur(120))
        start = 0.22
        text_top = 0
    shade = Image.new("L", (1, BH))
    for y in range(BH):
        shade.putpixel((0, y), int(240 * min(1.0, max(0.0, (y / BH - start) / 0.3)) ** 1.1))
    black = Image.new("RGB", (BW, BH))
    return Image.composite(black, bg, shade.resize((BW, BH))), text_top


def _text_layer(lines, font, line_h, color, width) -> Image.Image:
    layer = Image.new("RGBA", (width, max(1, len(lines) * line_h + 12)), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for i, line in enumerate(lines):
        d.text((3, i * line_h + 3), line, font=font, fill=(0, 0, 0, 160))   # soft shadow
        d.text((0, i * line_h), line, font=font, fill=color)
    return layer


def build_story_reel(out: Path, *, photo: Image.Image | None, hook: str, headline: str, points: list[str],
                     category_label: str, accent: str, source: str, brand_name: str, handle: str,
                     music: Path | None, voice: Path | None = None, voice_starts: list[float] | None = None,
                     voice_total: float = 0.0) -> Path:
    """One-story Reel: the hook is on screen from the first frame, then the headline and 2-3 key points
    slide in one by one, then a follow card. Returns the mp4 path.
    voice: narration whose lines are hook, headline, one per point, sign-off; voice_starts says when each
    begins, and the text appears in time with it. Music then plays quietly underneath."""
    out.parent.mkdir(parents=True, exist_ok=True)
    acc = _hex(accent)
    M = 80
    tw = W - 2 * M
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))

    hook, headline, points = plain(hook), plain(headline), [plain(p) for p in points if plain(p)]
    hf, hl, hlh = _fit(probe, hook, True, 96, 60, tw, 420)
    hook_layer = _text_layer(hl, hf, hlh, (255, 255, 255, 255), tw + 6)
    nf, nl, nlh = _fit(probe, headline, True, 52, 38, tw, 240)
    head_layer = _text_layer(nl, nf, nlh, (255, 255, 255, 255), tw + 6)
    pf = _font(False, 40)
    point_layers = []
    for p in points[:3]:
        lines = _wrap(probe, p, pf, tw - 70)[:3]
        point_layers.append(_text_layer(lines, pf, 52, (226, 232, 240, 255), tw - 64))

    timeline = [("hook", 0.0)]
    t = HOOK_S
    timeline.append(("head", t))
    for i in range(len(point_layers)):
        t += POINT_S if i else 1.6
        timeline.append((f"p{i}", t))
    end_at = t + POINT_S + 0.4
    total = end_at + END_S
    if voice and len(voice_starts or []) == len(timeline) + 1:
        timeline = [(name, at) for (name, _), at in zip(timeline, [0.0] + voice_starts[1:-1])]
        end_at = voice_starts[-1]
        total = max(voice_total, end_at + END_S)
    else:
        voice = None
    starts = dict(timeline)
    nframes = int(total * FPS)

    bg, text_top = _bg(photo, acc)
    block = hook_layer.height + 50 + head_layer.height + 46 + sum(pl.height + 28 for pl in point_layers)
    # stacked: hook stays and lifts, the rest appears under it. With a photo there is rarely room for that,
    # so the hook shows under the photo first, then gives way to the headline and points (text never covers the photo)
    stack = photo is None or text_top + block <= BLOCK_BOTTOM + 80
    top_final = max(250, text_top, BLOCK_BOTTOM - block) if stack else text_top
    top_start = max(top_final, BLOCK_BOTTOM - hook_layer.height - 260) if photo is None else top_final
    BW, BH = bg.size
    pill_f = _font(True, 30)

    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(music)]
    else:
        cmd += ["-f", "lavfi", "-t", f"{total:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]
    fade_out = max(total - 1.5, 0)
    level = MUSIC_UNDER_VOICE if voice else -14
    audio = (f"[1:a]atrim=0:{total:.2f},asetpts=PTS-STARTPTS,loudnorm=I={level}:TP=-1.5:LRA=11,"
             f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out:.2f}:d=1.5")
    if voice:
        cmd += ["-i", str(voice)]
        audio += (f",aresample=48000,aformat=channel_layouts=stereo[m];"
                  f"[2:a]loudnorm=I=-15:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo,apad[n];"
                  f"[m][n]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.89:level=0")
    cmd += ["-filter_complex", f"[0:v]scale=in_range=pc:out_range=tv,format=yuv420p[v];{audio}[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", "-t", f"{total:.2f}", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for f in range(nframes):
            ts = f / FPS
            z = 1.0 + 0.10 * ts / total           # slow push-in
            cw, ch = int(BW / z / 1.12 * 1.0), int(BH / z / 1.12)
            cx, cy = BW // 2, BH // 2
            frame = bg.crop((cx - cw // 2, cy - ch // 2, cx - cw // 2 + cw, cy - ch // 2 + ch)).resize((W, H))
            frame = frame.convert("RGBA")
            d = ImageDraw.Draw(frame)
            ending = ts >= end_at
            # top: brand + category pill (always visible, so the first frame already says what this is)
            d.rectangle([0, 0, W, 12], fill=acc)
            d.text((M, 120), brand_name.upper(), font=_font(True, 34), fill=(255, 255, 255, 235), anchor="lm")
            pw = d.textlength(category_label, font=pill_f) + 44
            d.rounded_rectangle([W - M - pw, 92, W - M, 148], radius=28, fill=acc)
            d.text((W - M - pw / 2, 120), category_label, font=pill_f, fill=(2, 6, 23), anchor="mm")
            if not ending and not stack:
                hook_a = 1.0 - _ease((ts - starts["head"]) / 0.3) if ts >= starts["head"] else 1.0
                if hook_a > 0:
                    pop = 0.92 + 0.08 * _ease(ts / 0.25)
                    layer = hook_layer if pop >= 0.999 else hook_layer.resize(
                        (max(1, int(hook_layer.width * pop)), max(1, int(hook_layer.height * pop))))
                    frame.alpha_composite(_fade(layer, hook_a), (M, top_final))
                y = top_final + 30
                if ts >= starts["head"] + 0.2:
                    a = _ease((ts - starts["head"] - 0.2) / 0.45)
                    frame.alpha_composite(_fade(head_layer, a), (M, y + int(40 * (1 - a))))
                    d.rectangle([M, y - 22, M + int(120 * a), y - 14], fill=acc)
                y += head_layer.height + 46
                for i, pl in enumerate(point_layers):
                    st = starts[f"p{i}"]
                    if ts < st:
                        break
                    a = _ease((ts - st) / 0.4)
                    x = M + int(-60 * (1 - a))
                    d.ellipse([x, y + 10, x + 30, y + 40], fill=acc + (int(255 * a),))
                    frame.alpha_composite(_fade(pl, a), (x + 56, y))
                    y += pl.height + 28
                if ts >= starts["head"]:
                    d.text((M, min(y + 30, H - 160)), f"Source: {source}", font=_font(False, 30),
                           fill=(203, 213, 225, 220), anchor="lm")
            elif not ending:
                # hook: on screen from frame 0, lifts up when the headline arrives
                lift = _ease((ts - starts["head"]) / 0.5) if ts >= starts["head"] else 0.0
                hy = int(top_start - (top_start - top_final) * lift)
                pop = 0.92 + 0.08 * _ease(ts / 0.25)
                layer = hook_layer if pop >= 0.999 else hook_layer.resize(
                    (max(1, int(hook_layer.width * pop)), max(1, int(hook_layer.height * pop))))
                frame.alpha_composite(layer, (M, hy))
                y = hy + hook_layer.height + 50
                if ts >= starts["head"]:
                    a = _ease((ts - starts["head"]) / 0.45)
                    frame.alpha_composite(_fade(head_layer, a), (M, y + int(40 * (1 - a))))
                    d.rectangle([M, y - 22, M + int(120 * a), y - 14], fill=acc)
                y += head_layer.height + 46
                for i, pl in enumerate(point_layers):
                    st = starts[f"p{i}"]
                    if ts < st:
                        break
                    a = _ease((ts - st) / 0.4)
                    x = M + int(-60 * (1 - a))
                    d.ellipse([x, y + 10, x + 30, y + 40], fill=acc + (int(255 * a),))
                    frame.alpha_composite(_fade(pl, a), (x + 56, y))
                    y += pl.height + 28
                d.text((M, BLOCK_BOTTOM + 40), f"Source: {source}", font=_font(False, 30),
                       fill=(203, 213, 225, 220), anchor="lm")
            else:
                a = _ease((ts - end_at) / 0.4)
                ov = Image.new("RGBA", (W, H), (2, 6, 23, int(200 * a)))
                frame.alpha_composite(ov)
                d = ImageDraw.Draw(frame)
                d.text((W // 2, H // 2 - 90), "Follow", font=_font(True, 70), fill=(255, 255, 255, int(255 * a)),
                       anchor="mm")
                d.text((W // 2, H // 2 + 10), handle, font=_font(True, 76), fill=acc + (int(255 * a),), anchor="mm")
                d.text((W // 2, H // 2 + 120), "for India's news in short", font=_font(False, 42),
                       fill=(226, 232, 240, int(255 * a)), anchor="mm")
            proc.stdin.write(frame.convert("RGB").tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait(timeout=600) != 0:
            raise RuntimeError(f"ffmpeg failed: {err.strip()[-400:]}")
    except BaseException:
        proc.kill()
        raise
    return out


def _fade(layer: Image.Image, a: float) -> Image.Image:
    if a >= 0.999:
        return layer
    r, g, b, al = layer.split()
    return Image.merge("RGBA", (r, g, b, al.point(lambda v: int(v * a))))


if __name__ == "__main__":  # python reel.py add-music track.mp3 [...]  (needs MUSIC_KEY set)
    import os
    import sys
    if len(sys.argv) < 3 or sys.argv[1] != "add-music" or not os.environ.get("MUSIC_KEY"):
        sys.exit("usage: MUSIC_KEY=... python reel.py add-music track.mp3 [...]")
    for f in sys.argv[2:]:
        print(encrypt_track(Path(f), Path(__file__).parent / "music", os.environ["MUSIC_KEY"]))
