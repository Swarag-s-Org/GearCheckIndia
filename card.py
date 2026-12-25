"""Renders an original 1080x1350 news card (JPEG) - no publisher photos are used."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1350
MARGIN = 80
BG_TOP = (15, 23, 42)       # slate-900
BG_BOTTOM = (2, 6, 23)      # slate-950
WHITE = (248, 250, 252)
MUTED = (203, 213, 225)
DIM = (148, 163, 184)

_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
_REGULAR = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    for path in _BOLD if bold else _REGULAR:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def _hex(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _wrap(draw, text, font, max_w):
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            line = trial
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _fit(draw, text, bold, max_size, min_size, max_w, max_h, spacing=1.22):
    """Largest font size whose wrapped text fits the box; ellipsizes at min size."""
    for size in range(max_size, min_size - 1, -2):
        font = _font(bold, size)
        lines = _wrap(draw, text, font, max_w)
        line_h = int(size * spacing)
        if len(lines) * line_h <= max_h:
            return font, lines, line_h
    font = _font(bold, min_size)
    line_h = int(min_size * spacing)
    lines = _wrap(draw, text, font, max_w)[: max(1, max_h // line_h)]
    lines[-1] = lines[-1].rstrip(".,;:") + "…"
    return font, lines, line_h


def render_photo_card(out_path: Path, photo: Image.Image, *, headline: str, summary: str,
                      category_label: str, accent: str, source: str, brand: str) -> Path:
    """Article photo shown whole across the top, headline + summary on a dark panel below."""
    acc = _hex(accent)
    img = Image.new("RGB", (W, H), BG_BOTTOM)
    draw = ImageDraw.Draw(img)

    # photo area: full width, 16:9-ish, cover-fit with minimal cropping and no big upscaling
    ph = 640
    photo = photo.convert("RGB")
    scale = max(W / photo.width, ph / photo.height)
    photo = photo.resize((round(photo.width * scale), round(photo.height * scale)), Image.LANCZOS)
    left, top = (photo.width - W) // 2, max(0, (photo.height - ph) // 3)
    img.paste(photo.crop((left, top, left + W, top + ph)), (0, 0))
    draw.rectangle([0, ph, W, ph + 10], fill=acc)

    # category pill over the photo, image credit chip bottom-right of the photo
    pill_font = _font(True, 30)
    pill_w = draw.textlength(category_label, font=pill_font) + 48
    draw.rounded_rectangle([MARGIN - 30, 40, MARGIN - 30 + pill_w, 96], radius=28, fill=acc)
    draw.text((MARGIN - 6, 68), category_label, font=pill_font, fill=BG_BOTTOM, anchor="lm")
    credit = f"Image: {source}"
    cf = _font(False, 24)
    cw = draw.textlength(credit, font=cf) + 32
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle([W - 30 - cw, ph - 62, W - 30, ph - 20], radius=20,
                                               fill=(0, 0, 0, 165))
    img.paste(overlay, (0, 0), overlay)
    draw = ImageDraw.Draw(img)
    draw.text((W - 30 - cw / 2, ph - 41), credit, font=cf, fill=WHITE, anchor="mm")

    # headline + summary panel
    footer_top = H - 120
    y = ph + 60
    font, lines, lh = _fit(draw, headline, True, 64, 40, W - 2 * MARGIN, 300)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=WHITE)
        y += lh
    y += 24
    room = footer_top - 30 - y
    if summary and room > 80:
        font, lines, lh = _fit(draw, summary, False, 36, 26, W - 2 * MARGIN, room, 1.35)
        for line in lines:
            draw.text((MARGIN, y), line, font=font, fill=MUTED)
            y += lh

    draw.line([(MARGIN, footer_top), (W - MARGIN, footer_top)], fill=(51, 65, 85), width=2)
    draw.text((MARGIN, footer_top + 55), f"Source: {source}", font=_font(False, 30), fill=DIM, anchor="lm")
    draw.text((W - MARGIN, footer_top + 55), brand, font=_font(True, 30), fill=WHITE, anchor="rm")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True)
    return out_path


def render_card(out_path: Path, *, headline: str, summary: str, category_label: str,
                accent: str, source: str, date_text: str, brand: str) -> Path:
    img = Image.new("RGB", (W, H), BG_TOP)
    draw = ImageDraw.Draw(img)
    # vertical gradient background
    for y in range(H):
        t = y / H
        draw.line([(0, y), (W, y)], fill=tuple(
            int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3)))
    acc = _hex(accent)
    content_w = W - 2 * MARGIN

    # top bar: category pill + date
    draw.rectangle([0, 0, W, 14], fill=acc)
    pill_font = _font(True, 30)
    pill_w = draw.textlength(category_label, font=pill_font) + 48
    draw.rounded_rectangle([MARGIN, 90, MARGIN + pill_w, 146], radius=28, fill=acc)
    draw.text((MARGIN + 24, 118), category_label, font=pill_font, fill=BG_BOTTOM, anchor="lm")
    date_font = _font(False, 30)
    draw.text((W - MARGIN, 118), date_text, font=date_font, fill=DIM, anchor="rm")

    # headline
    y = 210
    font, lines, lh = _fit(draw, headline, True, 84, 46, content_w, 560)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=WHITE)
        y += lh
    y += 30
    draw.rectangle([MARGIN, y, MARGIN + 140, y + 10], fill=acc)
    y += 60

    # summary
    footer_top = H - 170
    font, lines, lh = _fit(draw, summary, False, 44, 28, content_w, footer_top - 40 - y, 1.38)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=MUTED)
        y += lh

    # footer
    draw.line([(MARGIN, footer_top), (W - MARGIN, footer_top)], fill=(51, 65, 85), width=2)
    foot_font = _font(False, 30)
    foot_bold = _font(True, 30)
    draw.text((MARGIN, footer_top + 60), f"Source: {source}", font=foot_font, fill=DIM, anchor="lm")
    draw.text((W - MARGIN, footer_top + 60), brand, font=foot_bold, fill=WHITE, anchor="rm")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True)
    return out_path
