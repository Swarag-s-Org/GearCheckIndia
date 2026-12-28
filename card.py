"""Renders 1080x1350 slides (JPEG): original news cards, source-photo versions and carousel covers."""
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


def render_cover(out_path: Path, *, title: str, items: list[tuple[str, str, str]], kicker: str,
                 brand_name: str, brand: str) -> Path:
    """Carousel cover: roundup title and a numbered list of (category_label, color, headline)."""
    img = Image.new("RGB", (W, H), BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        draw.line([(0, y), (W, y)], fill=tuple(int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3)))
    colors = [_hex(c) for _, c, _ in items] or [(56, 189, 248)]
    seg = W / len(colors)
    for i, c in enumerate(colors):  # top bar in the categories' colours
        draw.rectangle([round(i * seg), 0, round((i + 1) * seg), 14], fill=c)

    draw.text((MARGIN, 90), brand_name.upper(), font=_font(True, 30), fill=DIM)
    draw.text((MARGIN, 136), kicker, font=_font(False, 30), fill=DIM)
    y = 220
    font, lines, lh = _fit(draw, title, True, 76, 50, W - 2 * MARGIN, 260)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=WHITE)
        y += lh
    y += 40

    footer_top = H - 150
    per = (footer_top - 30 - y) // max(1, len(items))
    num_font = _font(True, 44)
    for n, (label, color, headline) in enumerate(items, 1):
        acc = _hex(color)
        draw.rounded_rectangle([MARGIN, y + 4, MARGIN + 64, y + 68], radius=16, fill=acc)
        draw.text((MARGIN + 32, y + 36), str(n), font=num_font, fill=BG_BOTTOM, anchor="mm")
        lf = _font(True, 24)
        draw.text((MARGIN + 92, y), label, font=lf, fill=acc)
        hf, hl, hlh = _fit(draw, headline, False, 38, 28, W - 2 * MARGIN - 92, per - 50, 1.25)
        hy = y + 34
        for line in hl:
            draw.text((MARGIN + 92, hy), line, font=hf, fill=WHITE)
            hy += hlh
        y += per

    draw.line([(MARGIN, footer_top), (W - MARGIN, footer_top)], fill=(51, 65, 85), width=2)
    draw.text((MARGIN, footer_top + 70), "Swipe for the full stories  →", font=_font(True, 32), fill=WHITE, anchor="lm")
    draw.text((W - MARGIN, footer_top + 70), brand, font=_font(True, 30), fill=DIM, anchor="rm")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True)
    return out_path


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


def _gradient(img: Image.Image) -> None:
    draw = ImageDraw.Draw(img)
    w, h = img.size
    for y in range(h):
        t = y / h
        draw.line([(0, y), (w, y)], fill=tuple(int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3)))


def render_text_slide(out_path: Path, *, title: str, body: str, index: int, total: int, category_label: str,
                      accent: str, source: str, brand: str, last: bool = False) -> Path:
    """Explainer slide (2nd..nth slide of a one-story carousel): a short heading and 2-3 sentences."""
    img = Image.new("RGB", (W, H), BG_TOP)
    _gradient(img)
    draw = ImageDraw.Draw(img)
    acc = _hex(accent)
    content_w = W - 2 * MARGIN
    draw.rectangle([0, 0, W, 14], fill=acc)
    draw.text((MARGIN, 110), category_label, font=_font(True, 28), fill=acc, anchor="lm")
    draw.text((W - MARGIN, 110), f"{index}/{total}", font=_font(True, 30), fill=DIM, anchor="rm")

    y = 230
    font, lines, lh = _fit(draw, title, True, 76, 48, content_w, 250)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=WHITE)
        y += lh
    y += 26
    draw.rectangle([MARGIN, y, MARGIN + 140, y + 10], fill=acc)
    y += 64
    footer_top = H - 170
    room = footer_top - 60 - y - (110 if last else 0)
    font, lines, lh = _fit(draw, body, False, 50, 30, content_w, room, 1.4)
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=MUTED)
        y += lh
    if last:
        y = footer_top - 130
        draw.rounded_rectangle([MARGIN, y, W - MARGIN, y + 92], radius=24, fill=acc)
        draw.text((W // 2, y + 46), f"Follow {brand} for daily news", font=_font(True, 36), fill=BG_BOTTOM,
                  anchor="mm")
    else:
        draw.text((W - MARGIN, footer_top - 50), "Swipe  →", font=_font(True, 32), fill=DIM, anchor="rm")

    draw.line([(MARGIN, footer_top), (W - MARGIN, footer_top)], fill=(51, 65, 85), width=2)
    draw.text((MARGIN, footer_top + 60), f"Source: {source}", font=_font(False, 30), fill=DIM, anchor="lm")
    draw.text((W - MARGIN, footer_top + 60), brand, font=_font(True, 30), fill=WHITE, anchor="rm")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True)
    return out_path


def render_story(out_path: Path, slide: Path, *, brand_name: str, handle: str) -> Path:
    """9:16 Story image announcing a new post: the post's first slide on a blurred copy of itself."""
    from PIL import ImageEnhance, ImageFilter
    SW, SH = 1080, 1920
    card = Image.open(slide).convert("RGB")
    bg = ImageEnhance.Brightness(card.resize((SW, SH)).filter(ImageFilter.GaussianBlur(40))).enhance(0.35)
    cw = 920
    ch = round(card.height * cw / card.width)
    top = (SH - ch) // 2 + 20
    bg.paste(card.resize((cw, ch), Image.LANCZOS), ((SW - cw) // 2, top))
    d = ImageDraw.Draw(bg)
    pill = "NEW POST"
    pf = _font(True, 40)
    pw = d.textlength(pill, font=pf) + 70
    d.rounded_rectangle([(SW - pw) / 2, top - 150, (SW + pw) / 2, top - 70], radius=40, fill=WHITE)
    d.text((SW // 2, top - 110), pill, font=pf, fill=BG_BOTTOM, anchor="mm")
    d.text((SW // 2, top + ch + 90), "Full story on our profile", font=_font(True, 44), fill=WHITE, anchor="mm")
    d.text((SW // 2, top + ch + 150), handle, font=_font(False, 38), fill=MUTED, anchor="mm")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    bg.save(out_path, "JPEG", quality=92, optimize=True)
    return out_path
