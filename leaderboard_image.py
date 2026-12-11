"""Pillow renderer for the RT progress leaderboard template."""

from functools import lru_cache
from io import BytesIO
from pathlib import Path
from random import Random

from PIL import Image, ImageDraw, ImageOps

if __package__:
    from . import profile_theme as theme
    from .rating import format_total_rt
    from .report_image import _font
else:
    import profile_theme as theme
    from rating import format_total_rt
    from report_image import _font


BACKGROUND = Path(__file__).parent / "resource" / "progress_leaderboard.webp"
LIMIT = 20
INK = "#f4f5ff"
MUTED = "#acbde1"
GAIN = "#74e2b7"
PODIUM = (
    (561, 228, 178, 646, 151, 82, 343, 372, 403, 480, "crown-ap.png", "#fff2b9"),
    (258, 244, 156, 337, 181, 74, 343, 374, 406, 488, "crown-fc.png", "#dce6ef"),
    (857, 251, 156, 937, 185, 74, 347, 377, 407, 495, "crown-clear.png", "#f2dfeb"),
)


def _fit_label(label, width, size):
    font = _font(size)
    if font.getlength(label) <= width:
        return label
    while label and font.getlength(label + "…") > width:
        label = label[:-1]
    return label + "…"


@lru_cache(maxsize=14)
def _drum_face(i):
    """The fourteen drum portraits from the group leaderboard preview."""
    color, bg = [
        ("#ff634e", "#ffcb62"),
        ("#41c4dc", "#4779df"),
        ("#fc91ae", "#a9559b"),
        ("#82dbab", "#468887"),
        ("#bb9cef", "#6561b8"),
        ("#ffb656", "#ce5a46"),
        ("#7fbdfc", "#5574ad"),
    ][i % 7]
    pic = Image.new("RGB", (400, 400), bg)
    pen = ImageDraw.Draw(pic)
    black = "#232039"
    for x, y, r in [
        (45, 91, 10),
        (350, 88, 16),
        (65, 300, 11),
        (337, 335, 9),
        (156, 20, 6),
        (255, 37, 7),
    ]:
        pen.ellipse((x - r, y - r, x + r, y + r), fill="#ffeebd")
    pen.ellipse((21, 48, 379, 406), fill="#fffae6", outline=black, width=11)
    pen.ellipse((51, 78, 349, 376), fill=color, outline=black, width=6)
    for x in (135, 265):
        if i % 3 == 0 or i % 3 == 2 and x == 265:
            pen.arc((x - 24, 161, x + 24, 216), 185, 355, fill=black, width=12)
        else:
            pen.ellipse((x - 14, 158, x + 14, 197), fill=black)
        x2 = 106 if x == 135 else 294
        pen.ellipse(
            (x2 - 19, 211, x2 + 19, 227), fill="#ffb899" if i % 7 != 2 else "#ff628d"
        )
    if i % 3 == 0:
        pen.chord((145, 182, 255, 288), 0, 180, fill=black)
        pen.chord((169, 235, 231, 278), 0, 180, fill="#ff9390")
    elif i % 3 == 1:
        pen.arc((149, 177, 251, 253), 10, 170, fill=black, width=12)
    else:
        for x in (176, 224):
            pen.arc((x - 25, 183, x + 25, 231), 0, 180, fill=black, width=10)
    pic = pic.rotate(
        [9, -9, 7, 0][i % 4], resample=Image.Resampling.BICUBIC, fillcolor=bg
    )
    return pic


def _decode_portrait(data, size):
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > 4_000_000:
                return None
            portrait = ImageOps.exif_transpose(source).convert("RGBA")
            if not portrait.getchannel("A").getbbox():
                return None
            return ImageOps.fit(
                portrait.convert("RGB"), (size, size), Image.Resampling.LANCZOS
            )
    except Exception:  # noqa: BLE001 -- isolate malformed third-party image data
        return None


def _portrait(data, owner, size):
    portrait = _decode_portrait(data, size) if data else None
    if portrait is not None:
        return portrait
    # Keep the random choice stable across renders and plugin restarts.
    return _drum_face(Random(str(owner)).randrange(14)).resize(
        (size, size), Image.Resampling.LANCZOS
    )


@lru_cache(maxsize=1)
def _background():
    with Image.open(BACKGROUND) as source:
        return source.convert("RGB")


@lru_cache(maxsize=8)
def _circle_mask(size):
    scale = 3
    mask = Image.new("L", (size * scale, size * scale))
    ImageDraw.Draw(mask).ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=8)
def _crown_sprite(name, size):
    with Image.open(theme.ASSETS / name) as source:
        crown = source.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    return crown.rotate(-12, resample=Image.Resampling.BICUBIC, expand=True)


def _avatar(draw, image, center, size, data, owner):
    x, y = (value - size // 2 for value in center)
    mask = _circle_mask(size)
    portrait = _portrait(data, owner, size)
    image.paste(portrait, (x, y), mask)
    draw.ellipse(
        (x, y, x + size - 1, y + size - 1),
        outline="#aebde8",
        width=2 if size > 50 else 1,
    )


def _crown(image, name, x, y, size):
    crown = _crown_sprite(name, size)
    image.paste(crown, (x - crown.width // 2, y - crown.height // 2), crown)


def render_progress_leaderboard(
    entries, avatars, start, end, path, *, period, as_of, page=1, pages=1
):
    entries = entries[:LIMIT]
    ranked = [entry for entry in entries if entry.ranked]
    podium = PODIUM if page == 1 else ()
    podium_entries = ranked[: len(podium)]
    regular = ranked[len(podium) :] + [
        entry for entry in entries if entry.gain == 0 or entry.pending
    ]
    newcomers = [entry for entry in entries if entry.newcomer]
    table_y = 538 if podium else 148
    height = (
        table_y
        + 44
        + 74
        + (len(regular) + len(newcomers)) * 42
        + (66 if newcomers else 0)
    )
    if not regular and not newcomers:
        height = 626
    elif len(entries) == LIMIT and not newcomers and len(podium_entries) == 3:
        height = 1400
    image = Image.new("RGB", (1120, height), "#080f36")
    source = _background()
    image.paste(source.crop((0, 0, 1120, table_y + 44)))
    # The template's short date caption had rules on either side at y=109.
    image.paste(source.crop((0, 103, 1120, 108)), (0, 108))
    if not podium:
        image.paste(source.crop((0, 538, 1120, 582)), (0, table_y))
    draw = ImageDraw.Draw(image)
    title = {"day": "进步日榜", "week": "进步周榜", "month": "进步月榜"}[period]
    draw.text(
        (560, 45),
        f"RT {title}",
        font=_font(72, True),
        fill=INK,
        anchor="mm",
        stroke_width=2,
    )
    historical = as_of >= end
    rt_label = "期末 RT" if historical else "当前 RT"
    pending_labels = {"sync": "待同步", "comparison": "待比较"}
    status = "历史榜" if historical else f"截至 {as_of:%m.%d %H:%M}"
    date_text = f"{start:%Y.%m.%d %H:%M} – {end:%Y.%m.%d %H:%M}   ·   {status}（北京时间）"
    draw.text((560, 107), date_text, font=_font(25, True), fill=INK, anchor="mm")

    if podium and entries and not podium_entries:
        draw.text((560, 300), "本期暂无可确认的涨分", font=_font(32), fill=MUTED, anchor="mm")
    for rank, position in enumerate(podium, 1):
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
        draw.text(
            (x, rank_y), str(rank), font=_font(54, True), fill=color, anchor="mm", stroke_width=1
        )
        if rank > len(podium_entries):
            if podium_entries:
                draw.text((x, name_y), "空缺", font=_font(26), fill=MUTED, anchor="mm")
            continue
        entry = podium_entries[rank - 1]
        _avatar(draw, image, (x, y), diameter, avatars.get(entry.owner), entry.owner)
        _crown(image, crown, cx, cy, crown_size)
        draw.text(
            (x, name_y),
            _fit_label(entry.nickname, 240, 30),
            font=_font(30, True),
            fill=INK,
            anchor="mm",
            stroke_width=1,
        )
        draw.text(
            (x, id_y),
            _fit_label(str(entry.player_id or "—"), 240, 22),
            font=_font(22),
            fill=MUTED,
            anchor="mm",
        )
        draw.text(
            (x - 7, rating_y),
            format_total_rt(entry.end),
            font=_font(32),
            fill=INK,
            stroke_width=1,
            anchor="rm",
        )
        draw.text(
            (x + 7, rating_y),
            format_total_rt(entry.gain, signed=True),
            font=_font(32),
            fill=GAIN,
            stroke_width=1,
            anchor="lm",
        )

    def label(x, y, text, size, color=INK, anchor="mm", stroke=0):
        draw.text(
            (x, y),
            text,
            font=_font(size),
            fill=color,
            anchor=anchor,
            stroke_width=stroke,
        )

    def row(entry, y, index, rank=None):
        if index % 2:
            draw.rectangle((30, y - 20, 1094, y + 20), fill="#0a1650")
        if rank is not None:
            label(105, y, f"{rank:02d}", 29, stroke=1)
        else:
            label(105, y, "—", 26, MUTED)
        _avatar(draw, image, (207, y), 35, avatars.get(entry.owner), entry.owner)
        label(245, y, _fit_label(entry.nickname, 195, 26), 26, anchor="lm")
        pid_text = str(entry.player_id or "—")
        pid_width = _font(23).getlength(pid_text)
        id_size = max(12, min(23, int(184 * 23 / pid_width))) if pid_width > 0 else 23
        label(552, y, _fit_label(pid_text, 184, id_size), id_size, MUTED)
        rt = format_total_rt(entry.end)
        if entry.pending == "sync":
            label(831, y, f"上次 {rt}", 24, MUTED, "rm")
        else:
            label(831, y, rt, 28, anchor="rm")
        if entry.gain is None:
            gain_label = pending_labels.get(entry.pending, "—")
            if historical and entry.pending:
                gain_label = "缺少可比记录"
            label(978, y, gain_label, 24, MUTED)
        else:
            label(
                1030,
                y,
                format_total_rt(entry.gain, signed=True),
                28,
                GAIN if entry.ranked else MUTED,
                "rm",
                int(entry.ranked),
            )

    if regular or newcomers:
        for x, title in (
            (105, "排名"),
            (294, "玩家"),
            (552, "鼓众广场 ID"),
            (787, rt_label),
            (978, "本期涨幅"),
        ):
            label(x, table_y + 22, title, 25)
        y = table_y + 70
        first_row_rank = (page - 1) * LIMIT + len(podium_entries) + 1
        for i, entry in enumerate(regular):
            row(entry, y, i, first_row_rank + i if entry.ranked else None)
            y += 42
        if newcomers:
            y += 10
            draw.rounded_rectangle(
                (30, y - 20, 1094, y + 25), radius=10, fill="#1c2861", outline="#3e5196"
            )
            draw.rounded_rectangle((58, y - 10, 64, y + 14), radius=3, fill="#bda9ff")
            label(82, y + 1, "新加入", 26, "#e1d7ff", "lm", 1)
            label(190, y + 1, f"{len(newcomers)} 人", 22, "#c1b8f9", "lm")
            label(1042, y + 1, f"首次同步，仅显示{rt_label}", 22, "#cbd4f7", "rm")
            y += 56
            for i, entry in enumerate(newcomers):
                row(entry, y, i)
                y += 42
        draw.line((62, y - 12, 1058, y - 12), fill="#283971")
        footer = "仅 RT 上升的玩家参与排名，涨幅为 0 的玩家仍在榜上"
        if not historical and any(entry.pending for entry in entries):
            footer = "可用 /rtlink update 同步 RT，同评分版本、同来源的两条记录可计算涨幅"
        if pages > 1:
            footer += f"   ·   {page} / {pages}"
        label(560, height - 32, footer, 22, "#bfceed")
    else:
        label(
            560,
            574,
            "北京时间 · 按 RT 涨幅排名" if entries else "本群暂无可用的 RT 记录",
            23,
            MUTED,
        )
    image.save(path, format="PNG", compress_level=6)
