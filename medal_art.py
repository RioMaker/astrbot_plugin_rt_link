"""勋章图样与 QQ 勋章册。固定图样目录，管理端只传图样编号。"""

import base64
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from math import cos, pi, sin, tau
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageOps

if __package__:
    from .auto_sync import BEIJING
    from .profile_theme import box, ellipsize, txt
    from .report_image import _font
else:
    from auto_sync import BEIJING
    from profile_theme import box, ellipsize, txt
    from report_image import _font


REFERENCE = Path(__file__).resolve().parent / "resource" / "medals" / "reference"
ACTIVE_ART = "gold-v4"
ART = {
    "bound": ("双鼓", ""),
    "rating": ("RT 目标", "RT"),
    "sync": ("勤练", "勤"),
    "event": ("祭典", "祭"),
}
COLUMNS = 4
PAGE_SIZE = COLUMNS * 4


@lru_cache(maxsize=len(ART))
def _icon(key):
    # 仅将小图留在内存中。原图用作以后创作同系列勋章的基准。
    _, mark = ART[key]
    file = "blank.png" if mark else "bound.png"
    with Image.open(REFERENCE / ACTIVE_ART / file) as source:
        icon = source.convert("RGBA")
        icon.thumbnail((200, 200), Image.Resampling.LANCZOS)
    if mark:
        draw = ImageDraw.Draw(icon)
        font = _font(90)
        for y, ink, edge in [(103, "#8d4c09", "#783c05"), (99, "#fff0ac", "#aa620c")]:
            draw.text(
                (icon.width / 2, y),
                mark,
                fill=ink,
                font=font,
                anchor="mm",
                stroke_width=3,
                stroke_fill=edge,
            )
    return icon


def _png(image):
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


@lru_cache(maxsize=len(ART))
def _data_uri(key):
    try:
        image = _icon(key).resize((112, 112), Image.Resampling.LANCZOS)
        return "data:image/png;base64," + base64.b64encode(_png(image)).decode("ascii")
    except (OSError, RuntimeError):
        return ""


def art_choices():
    return [
        {"id": key, "name": name, "image": _data_uri(key)}
        for key, (name, _) in ART.items()
    ]


def _gold_flip(icon):
    front = _icon(icon)
    with Image.open(REFERENCE / ACTIVE_ART / "blank.png") as source:
        back = source.convert("RGBA")
    face_size = 194
    front, back = (
        face.crop(face.getbbox()).resize(
            (face_size, face_size), Image.Resampling.LANCZOS
        )
        for face in (front, back)
    )
    background = ImageOps.colorize(Image.radial_gradient("L"), "#594020", "#181211")
    y = (background.height - face_size) // 2
    frames = []
    for index in range(28):
        angle = tau * index / 28
        turn, tilt = sin(angle), cos(angle)
        width = max(1, round(face_size * abs(tilt)))
        depth = round(13 * abs(turn))
        x = (background.width - width - depth) // 2
        frame = background.copy()
        draw = ImageDraw.Draw(frame)
        for offset in range(depth + 1):
            # Exposed rim follows the turning face, with a brighter polished edge.
            shine = round(50 * sin(pi * (offset + 1) / (depth + 2)))
            draw.ellipse(
                (x + offset, y, x + offset + width - 1, y + face_size - 1),
                fill=(148 + shine, 97 + shine, 38 + shine),
            )
        face = (front if tilt >= 0 else back).resize(
            (width, face_size), Image.Resampling.LANCZOS
        )
        face = ImageEnhance.Brightness(face).enhance(0.78 + 0.22 * abs(tilt))
        frame.paste(face, (x + depth if turn >= 0 else x, y), face)
        frames.append(frame)
    durations = [60] * len(frames)
    durations[0], durations[len(frames) // 2] = 480, 180
    # 共用调色板让 GIF 只记录帧间变化，避免重复编码背景。
    sample = Image.new("RGB", (background.width, 2 * background.height))
    sample.paste(frames[0], (0, 0))
    sample.paste(frames[len(frames) // 2], (0, background.height))
    palette = sample.quantize(colors=160)
    frames = [
        frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames
    ]
    output = BytesIO()
    frames[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
    )
    return output.getvalue()


ANIMATION_TEMPLATES = {"gold_flip": ("金色翻转", _gold_flip)}


def animation_choices():
    return [{"id": key, "name": name} for key, (name, _) in ANIMATION_TEMPLATES.items()]


def render_animation(icon, template):
    return ANIMATION_TEMPLATES[template][1](icon)


def _date(medal):
    return (
        datetime.fromisoformat(medal["awarded_at"])
        .astimezone(BEIJING)
        .strftime("%Y.%m.%d")
    )


def _caption(medal):
    threshold = medal["threshold"]
    return {
        "bound": "账号绑定",
        "rating": f"RT 达到 {threshold}",
        "sync": f"成功同步 {threshold} 次",
        "event": "活动纪念",
    }[medal["kind"]]


def _page_entries(items, page):
    """持有记录由早到晚排列，只反向读取当前页。"""
    end = len(items) - (page - 1) * PAGE_SIZE
    return items[max(0, end - PAGE_SIZE) : end][::-1]


def serial_label(item):
    return f"No.{item['serial']:03d}"


def _number_line(item):
    serial = serial_label(item)
    return f"{serial} · #{item['number']}" if item.get("animation_template") else serial


def medal_detail(item):
    lines = [
        f"{item['name']}  {serial_label(item)}",
        f"{_date(item)} 获得 · {_caption(item)}",
    ]
    if item["description"]:
        lines.append(item["description"])
    if item.get("animation_template"):
        lines.append(f"播放动画  /勋章 #{item['number']}")
    return "\n".join(lines)


def _hint(page, pages, entries):
    parts = ["查看详情  /勋章 名称"]
    if any(item.get("animation_template") for item in entries):
        parts.append("播放动画  /勋章 #编号")
    if page > 1:
        parts.append(f"上一页  /勋章 {page - 1}")
    if page < pages:
        parts.append(f"下一页  /勋章 {page + 1}")
    return "      ".join(parts)


def medal_text(items, page=1):
    entries = _page_entries(items, page)
    if len(items) == 1:
        return medal_detail(items[0])
    pages = (len(items) + PAGE_SIZE - 1) // PAGE_SIZE
    return "\n".join(
        [f"我的勋章 · 共 {len(items)} 枚 · 第 {page} 页 / 共 {pages} 页"]
        + [f"「{m['name']}」 {_number_line(m)} · {_date(m)}" for m in entries]
        + [_hint(page, pages, entries)]
    )


def _wall_header(draw, total, page, pages):
    draw.rectangle((0, 0, 1120, 152), fill="#193438")
    # 青海波与勋章底纹呼应。
    for row in range(3):
        for x in range(445 - row % 2 * 52, 930, 104):
            y = 106 + row * 30
            draw.pieslice((x - 52, y - 52, x + 52, y + 52), 180, 360, fill="#193438")
            for r in range(12, 53, 10):
                draw.arc(
                    (x - r, y - r, x + r, y + r), 180, 360, fill="#325153", width=2
                )
    draw.rectangle((0, 152, 1120, 170), fill="#f5f1e7")
    draw.rectangle((0, 149, 1120, 153), fill="#d8ac59")
    txt(draw, "RTLINK    /    COLLECTION", 41, 28, 18, "#edc879")
    txt(draw, "我的勋章墙", 38, 68, 46, "#fffaf1", True)
    txt(draw, f"共 {total} 枚", 1080, 33, 34, "#ffda8b", True, "right")
    txt(draw, f"第 {page} / {pages} 页", 1080, 92, 24, "#ebf1ed", align="right")


def _wall_tile(canvas, draw, x, y, width, medal):
    mid = x + width // 2
    box(draw, x, y, width, 308, outline="#e6ddc9", r=20)
    name = medal["name"]
    size = 29 if _font(29).getlength(name) <= width - 22 else 24
    txt(
        draw,
        ellipsize(name, width - 22, size),
        mid,
        y + 17,
        size,
        bold=True,
        align="center",
    )
    numbers = ellipsize(_number_line(medal), width - 22, 23)
    txt(draw, numbers, mid, y + 56, 23, "#895813", align="center")
    icon = _icon(medal["icon"])
    canvas.paste(icon, (mid - 100, y + 74), icon)
    txt(draw, _date(medal), mid, y + 274, 20, "#63706e", align="center")


def medal_page(items, page=1):
    """每次只绘制一页，图片不落盘、不展示账号标识。"""
    entries = _page_entries(items, page)
    if len(items) == 1:
        return _single_medal(items[0])
    count = len(entries)
    rows = (count + COLUMNS - 1) // COLUMNS
    columns = min(COLUMNS, (count + rows - 1) // rows)
    pages = (len(items) + PAGE_SIZE - 1) // PAGE_SIZE
    canvas = Image.new("RGB", (1120, 254 + 324 * rows), "#f5f1e7")
    draw = ImageDraw.Draw(canvas)
    _wall_header(draw, len(items), page, pages)
    stride = 1072 // max(3, columns)
    for i, medal in enumerate(entries):
        row, col = divmod(i, columns)
        in_row = min(columns, count - row * columns)
        x = (1120 - in_row * stride) // 2 + col * stride + 8
        _wall_tile(canvas, draw, x, 182 + row * 324, stride - 16, medal)
    txt(
        draw,
        _hint(page, pages, entries),
        560,
        canvas.height - 55,
        24,
        "#385553",
        align="center",
    )
    return _png(canvas)


def _single_medal(medal):
    """首枚勋章保留大图和说明。"""
    canvas = Image.new("RGB", (960, 386), "#f5f1e7")
    draw = ImageDraw.Draw(canvas)
    txt(draw, "RTLINK   /   COLLECTION", 46, 30, 19, "#866121")
    txt(draw, "我的勋章", 44, 66, 42, bold=True)
    txt(draw, serial_label(medal), 914, 74, 32, "#866121", True, "right")
    if medal.get("animation_template"):
        txt(
            draw,
            f"播放动画  /勋章 #{medal['number']}",
            914,
            30,
            22,
            "#866121",
            align="right",
        )
    box(draw, 30, 136, 900, 214, outline="#e0d7c5", r=24)
    icon = _icon(medal["icon"])
    canvas.paste(icon, (46, 131), icon)
    txt(draw, _date(medal), 146, 321, 19, "#63706e", align="center")
    txt(draw, _caption(medal), 276, 171, 23, "#926015")
    txt(draw, ellipsize(medal["name"], 615, 38), 275, 217, 38, bold=True)
    note = " ".join(medal["description"].split())
    if note:
        txt(draw, ellipsize(note, 615, 25), 276, 283, 25, "#586568")
    return _png(canvas)
