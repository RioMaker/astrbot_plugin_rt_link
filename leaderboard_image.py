"""Pillow renderer for the RT progress leaderboard template."""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

if __package__:
    from . import profile_theme as theme
    from .report_image import _font
else:
    import profile_theme as theme
    from report_image import _font


BACKGROUND = Path(__file__).parent / "resource" / "progress_leaderboard.webp"
LIMIT = 20
INK = "#f4f5ff"
MUTED = "#acbde1"
GAIN = "#71b19d"  # Positive Rating delta on the profile's dark background.
ROWS = (
    610,
    652,
    695,
    737,
    778,
    819,
    860,
    900,
    940,
    980,
    1019,
    1058,
    1097,
    1136,
    1175,
    1213,
    1251,
)


def _fit_label(label, width, size):
    font = _font(size)
    if font.getlength(label) <= width:
        return label
    while label and font.getlength(label + "…") > width:
        label = label[:-1]
    return label + "…"


def _avatar(draw, image, center, size, data, nickname):
    x, y = (value - size // 2 for value in center)
    scale = 3
    mask = Image.new("L", (size * scale, size * scale))
    ImageDraw.Draw(mask).ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    portrait = Image.new("RGB", (size, size), "#333966")
    if data:
        try:
            with Image.open(BytesIO(data)) as source:
                if source.width * source.height <= 4_000_000:
                    portrait = ImageOps.fit(
                        ImageOps.exif_transpose(source).convert("RGB"),
                        (size, size),
                        Image.Resampling.LANCZOS,
                    )
                    data = True
                else:
                    data = False
        except (OSError, ValueError, Image.DecompressionBombError):
            data = False
    if not data:
        ImageDraw.Draw(portrait).text(
            (size / 2, size / 2),
            nickname[:1],
            fill=INK,
            font=_font(size // 2),
            anchor="mm",
        )
    image.paste(portrait, (x, y), mask)
    draw.ellipse(
        (x, y, x + size - 1, y + size - 1),
        outline="#aebde8",
        width=2 if size > 50 else 1,
    )


def _rating(image, draw, entry, x, y, size, *, center=False):
    font = _font(size, True)
    start, gain = f"{entry.start:.2f}", f"{entry.gain:+.2f}"
    start_width, gain_width = (round(font.getlength(text)) for text in (start, gain))
    left = x - (start_width + gain_width) // (2 if center else 1)
    mask = Image.new("L", (start_width + 2, size * 2))
    ImageDraw.Draw(mask).text(
        (0, size), start, font=font, anchor="lm", fill=255, stroke_width=1
    )
    image.paste(
        theme.gradient(mask.size, theme.player_rating_colors(float(entry.start))),
        (left, y - size),
        mask,
    )
    draw.text(
        (left + start_width + 2, y),
        gain,
        font=font,
        anchor="lm",
        fill=GAIN,
        stroke_width=1,
    )


def _crown(image, name, x, y, size):
    with Image.open(theme.ASSETS / name) as source:
        crown = source.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    crown = crown.rotate(-12, resample=Image.Resampling.BICUBIC, expand=True)
    image.paste(crown, (x - crown.width // 2, y - crown.height // 2), crown)


def render_progress_leaderboard(entries, avatars, start, end, path):
    entries = entries[:LIMIT]
    with Image.open(BACKGROUND) as source:
        image = source.convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.text(
        (560, 45),
        "RT 进步榜",
        font=_font(72, True),
        fill=INK,
        anchor="mm",
        stroke_width=2,
    )
    date_format = "%m.%d" if start.year == end.year else "%Y.%m.%d"
    days = (end - start).days
    date_text = f"近 {days} 天 · {start:{date_format}}–{end:{date_format}}"
    draw.text((560, 107), date_text, font=_font(28, True), fill=INK, anchor="mm")

    podium = (
        (561, 228, 178, 646, 151, 82, 343, 372, 403, 480, "crown-ap.png", "#fff2b9"),
        (258, 244, 156, 337, 181, 74, 343, 374, 406, 488, "crown-fc.png", "#dce6ef"),
        (857, 251, 156, 937, 185, 74, 347, 377, 407, 495, "crown-clear.png", "#f2dfeb"),
    )
    for rank, (entry, position) in enumerate(zip(entries, podium), 1):
        (
            x,
            y,
            diameter,
            cx,
            cy,
            crown_size,
            name_y,
            id_y,
            rating_y,
            rank_y,
            crown,
            color,
        ) = position
        _avatar(draw, image, (x, y), diameter, avatars.get(entry.owner), entry.nickname)
        _crown(image, crown, cx, cy, crown_size)
        draw.text(
            (x, name_y),
            _fit_label(entry.nickname, 240, 30),
            font=_font(30, True),
            fill=INK,
            anchor="mm",
        )
        draw.text((x, id_y), entry.player_id, font=_font(22), fill=MUTED, anchor="mm")
        _rating(image, draw, entry, x, rating_y, 33, center=True)
        draw.text(
            (x, rank_y),
            str(rank),
            font=_font(54, True),
            fill=color,
            anchor="mm",
            stroke_width=1,
        )

    if len(entries) > 3:
        longest_id = max(_font(22).getlength(entry.player_id) for entry in entries[3:])
        id_font = _font(min(22, int(145 * 22 / longest_id)))
        for x, label in (
            (106, "排名"),
            (320, "玩家"),
            (584, "鼓众广场id"),
            (914, "Rating 提升"),
        ):
            draw.text((x, 560), label, font=_font(26, True), fill=INK, anchor="mm")
        for rank, (entry, y) in enumerate(zip(entries[3:], ROWS), 4):
            draw.text(
                (106, y),
                f"{rank:02d}",
                font=_font(31, True),
                fill=INK,
                anchor="mm",
                stroke_width=1,
            )
            _avatar(draw, image, (242, y), 36, avatars.get(entry.owner), entry.nickname)
            draw.text(
                (298, y),
                _fit_label(entry.nickname, 197, 28),
                font=_font(28, True),
                fill=INK,
                anchor="lm",
            )
            # Noto Sans CJK uses equal advance widths for all decimal digits.
            draw.text((640, y), entry.player_id, font=id_font, fill=MUTED, anchor="rm")
            _rating(image, draw, entry, 1018, y, 32)
        footer_y = 1330 if len(entries) == LIMIT else ROWS[len(entries) - 4] + 54
    else:
        footer_y = 574
    footer = (
        "北京时间 · 按 Rating 涨幅排名"
        if entries
        else "本期暂无可比较的 Rating 提升记录"
    )
    draw.text((560, footer_y), footer, font=_font(23), fill=MUTED, anchor="mm")
    if len(entries) < LIMIT:
        image = image.crop((0, 0, image.width, footer_y + 52))
    image.save(path, format="PNG", optimize=True)
