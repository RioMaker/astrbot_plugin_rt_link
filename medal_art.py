"""勋章图样与 QQ 勋章册。固定图样目录，管理端只传图样编号。"""

import base64
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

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
PAGE_SIZE = 8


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


def medal_text(items, page=1):
    start = (page - 1) * PAGE_SIZE
    return "\n".join(
        [f"我的勋章 · 共 {len(items)} 枚 · 第 {page} 页"]
        + [
            f"「{m['name']}」 {_date(m)} · {_caption(m)}"
            for m in items[start : start + PAGE_SIZE]
        ]
    )


def medal_page(items, page=1):
    """每次只绘制一页，图片不落盘、不展示账号标识。"""
    start = (page - 1) * PAGE_SIZE
    rows = items[start : start + PAGE_SIZE]
    canvas = Image.new("RGB", (960, 156 + 230 * len(rows)), "#f5f1e7")
    draw = ImageDraw.Draw(canvas)
    txt(draw, "RTLINK   /   COLLECTION", 46, 30, 19, "#866121")
    txt(draw, "我的勋章", 44, 66, 42, bold=True)
    pages = (len(items) + PAGE_SIZE - 1) // PAGE_SIZE
    count = f"共 {len(items)} 枚"
    if pages > 1:
        count += f"     {page} / {pages}"
    txt(draw, count, 914, 78, 25, "#866121", align="right")
    for i, medal in enumerate(rows):
        y = 136 + 230 * i
        box(draw, 30, y, 900, 214, outline="#e0d7c5", r=24)
        icon = _icon(medal["icon"])
        canvas.paste(icon, (46, y + 7), icon)
        txt(draw, _caption(medal), 276, y + 35, 23, "#926015")
        txt(draw, _date(medal) + " 获得", 894, y + 35, 22, "#697471", align="right")
        txt(draw, ellipsize(medal["name"], 615, 38), 275, y + 81, 38, bold=True)
        note = " ".join(medal["description"].split())
        if note:
            txt(draw, ellipsize(note, 615, 25), 276, y + 147, 25, "#586568")
    return _png(canvas)
