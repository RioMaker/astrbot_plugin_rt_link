"""Approved V7 Profile and configuration detail renderer. No network or player globals."""
from __future__ import annotations
import copy, math, os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from PIL import Image,ImageDraw,ImageFilter,ImageColor,ImageChops
if __package__:
    from . import profile_theme as theme
    from .profile_theme import txt,box,PAPER,WHITE,INK,MUTED,LINE,TEAL,RED
    from .report_image import _font,_draw_galaxy,build_report_data,RHYTHM_META,_stage,draw_delta_badge
    from .score_rank import SCORE_RANK_RATIOS
    from .rating import MAX_PLAYER_RATING, best20, best20_count_label, calc_rating, format_total_rt
    from .profile_data import build_profile_data, profile_overview_counts
else:
    import profile_theme as theme
    from profile_theme import txt,box,PAPER,WHITE,INK,MUTED,LINE,TEAL,RED
    from report_image import _font,_draw_galaxy,build_report_data,RHYTHM_META,_stage,draw_delta_badge
    from score_rank import SCORE_RANK_RATIOS
    from rating import MAX_PLAYER_RATING, best20, best20_count_label, calc_rating, format_total_rt
    from profile_data import build_profile_data, profile_overview_counts
ASSETS=theme.ASSETS
def title(row):
    return str(row.get('title') or row.get('titleJa') or row.get('id') or '未知曲目')

TEXT_RAINBOW = ['#ca3861', '#b96813', '#948211', '#328759', '#237f9e', '#546cc2', '#9b51b0']
RANK_COLORS = {1: '#69747d', 2: '#fffefa', 3: '#a36534', 4: '#7687a4', 5: '#aa7c15', 6: '#cf5892', 7: '#8660bc'}
TEXT_RANK_COLORS = {**RANK_COLORS, 2: RANK_COLORS[1]}
STAGE_STARTS = tuple(v * MAX_PLAYER_RATING / 15.5 for v in (0, 1, 5, 7, 9, 10, 13))
STAGES = [{**_stage(float(value)), 'startsAt': value} for value in STAGE_STARTS]
PLANET_COLORS = ['#ef967e', '#e7c565', '#b69bdd', '#80cfba', '#81b8dc', '#df96b8', '#aabcc9']
TAG_COLORS = ['#2d615a', '#59877b']
BEST_CARD_STEP = 260
NEXT_CARD_HEIGHT = 312
NEXT_CARD_STEP = 330
NEXT_NOTE_HEIGHT = 88
DIFFICULTY_ASSETS = {4: 'oni', 5: 'ura'}
MAX_SYNC_CHANGE_ITEMS = 24
SYNC_COLUMNS = 3
SYNC_CARD_STEP = 144
SYNC_OVERFLOW_HEIGHT = 56


def _parse_iso_dt(value):
    text = str(value or "")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def recommendation_routes(item):
    """Summarize existing route results without implying an unavailable alternative."""
    if item.get('unreachable'):
        return '现有资料下，理论最高分不足目标', '请用 /rtlink improve 更换目标评价', False

    ok_count = max(0, int(item.get('okCount') or 0))
    ng_count = max(0, int(item.get('ngCount') or 0))
    ok = min(ok_count, max(0, int(item.get('okToGood') or 0)))
    ng = min(ng_count, max(0, int(item.get('ngToGood') or 0)))
    covers = bool(item.get('judgmentCovers'))
    if covers and (ok or ng):
        changes = []
        if ok:
            changes.append(f'{ok} 个「可」')
        if ng:
            changes.append(f'{ng} 个「不可」')
        judgment = ' + '.join(changes) + ' →「良」'
        if item.get('judgmentRequiresAllGood'):
            judgment += '（需全良）'
    elif item.get('judgmentShortfall'):
        judgment = f'仅靠判定不足：全良仍差 {int(item["judgmentShortfall"]):,} 分'
    elif not (ok_count or ng_count):
        judgment = '当前记录没有可改善的「可」「不可」'
    else:
        judgment = '判定单独不足，详情见 /rtlink improve'

    feasible = bool(item.get('rollFeasible')) and item.get('rollsNeeded') is not None
    if feasible:
        roll = f'黄条额外 {int(item["rollsNeeded"])} 打'
    elif not item.get('rollKnown'):
        roll = '缺少连打资料，暂无估算'
    elif not item.get('hasRolls'):
        roll = '本曲无黄条，不能通过黄条补分'
    else:
        roll = '仅靠连打补足会超出该谱理论上限'
    return judgment, roll, covers and bool(ok or ng) and feasible


def next_plays_height(count):
    if not count:
        return 144
    return math.ceil(count / 2) * NEXT_CARD_STEP - (NEXT_CARD_STEP - NEXT_CARD_HEIGHT) + NEXT_NOTE_HEIGHT

def asset(im, name, x, y, w, h):
    a = theme.load_asset_sprite(name, round(w), round(h), 100)
    im.alpha_composite(a, (round(x + (w - a.width) / 2), round(y + (h - a.height) / 2)))

def grade_ratio(current, full):
    if current is None or full is None or not math.isfinite(current) or not math.isfinite(full) or full <= 0:
        return None
    ratio = current / full
    return max((rank for (rank, bound) in SCORE_RANK_RATIOS.items() if ratio >= bound), default=1)

def colored_text(im, text, x, y, size, rank, align='left'):
    font = _font(size)
    width = font.getlength(text)
    if align == 'right':
        x -= width
    elif align == 'center':
        x -= width / 2
    if rank == 8:
        bounds = font.getbbox(text)
        ww = math.ceil(width) + 4
        hh = bounds[3] - bounds[1] + 6
        mask = Image.new('L', (ww, hh))
        ImageDraw.Draw(mask).text((1, 1), text, font=font, anchor='lt', fill=255)
        im.paste(theme.gradient((ww, hh), TEXT_RAINBOW), (round(x) - 1, round(y) - 1), mask)
    else:
        txt(ImageDraw.Draw(im), text, x, y, size, TEXT_RANK_COLORS.get(rank, MUTED))

def score_text_color(rank):
    return TEXT_RAINBOW[-1] if rank == 8 else TEXT_RANK_COLORS.get(rank, MUTED)


def score_pair(im, current, full, cx, y, size=20, full_digits=2, align='center'):
    """Draw player / theoretical scores and return the player's right text edge."""
    rank = grade_ratio(current, full)
    left = f'{current:.2f}' if current is not None else '—'
    right = f'{full:.{full_digits}f}' if full is not None else '—'
    text = f'{left} / {right}'
    font = _font(size)
    x = cx - font.getlength(text) / 2 if align == 'center' else cx
    colored_text(im, left, x, y, size, rank)
    txt(ImageDraw.Draw(im), ' / ', x + font.getlength(left), y, size, MUTED)
    colored_text(im, right, x + font.getlength(left + ' / '), y, size, 8 if rank == 8 else None)
    return x + font.getlength(left)


@lru_cache(maxsize=8)
def _rainbow_border_sprite(w, h):
    pad = 16
    size = (w + 2 * pad, h + 2 * pad)
    outline = Image.new('L', size)
    d = ImageDraw.Draw(outline)
    d.rounded_rectangle((pad, pad, pad + w - 1, pad + h - 1), radius=16, outline=255, width=2)
    glow = outline.filter(ImageFilter.GaussianBlur(4)).point(lambda q: round(q * 0.52))
    canvas = theme.gradient(size, theme.RAINBOW)
    canvas.putalpha(glow)
    sharp = theme.gradient(size, theme.RAINBOW)
    sharp.putalpha(outline.point(lambda q: round(q * 0.78)))
    canvas.alpha_composite(sharp)
    return canvas


def rainbow_border(im, x, y, w, h):
    pad = 16
    im.alpha_composite(_rainbow_border_sprite(int(w), int(h)), (x - pad, y - pad))

def corner_tag(im, index, x, y):
    scale = 4
    width, height = 66, 48
    tag = theme.gradient((width * scale, height * scale), TAG_COLORS)
    triangle = Image.new('L', tag.size)
    ImageDraw.Draw(triangle).polygon(((0, 0), (tag.width - 1, 0), (0, tag.height - 1)), fill=255)
    corner = Image.new('L', tag.size)
    ImageDraw.Draw(corner).rounded_rectangle(
        (0, 0, tag.width * 2, tag.height * 2), radius=16 * scale, fill=255
    )
    d = ImageDraw.Draw(tag)
    d.line((0, tag.height - 1, tag.width - 1, 0), fill='#88a79a', width=scale)
    number = f'{index:02d}'
    font = _font(19 * scale)
    left, top, right, bottom = d.textbbox((0, 0), number, font=font)
    d.text(
        (22 * scale - (left + right) / 2, 14 * scale - (top + bottom) / 2),
        number,
        font=font,
        fill='#fffdf5',
        stroke_width=2,
        stroke_fill='#fffdf5',
    )
    tag.putalpha(ImageChops.multiply(triangle, corner))
    im.alpha_composite(tag.resize((width, height), Image.Resampling.LANCZOS), (x, y))

@lru_cache(maxsize=16)
def _judgment_icon_sprite(name, height):
    with Image.open(ASSETS / (name + '.png')) as src:
        a = src.convert('RGBA')
    bounds = a.getchannel('A').getbbox()
    if bounds:
        a = a.crop(bounds)
    width = round(a.width * height / a.height)
    return a.resize((width, height), Image.Resampling.LANCZOS)


def judgment_icon(im, name, x, y, height=32):
    a = _judgment_icon_sprite(name, int(height))
    im.alpha_composite(a, (round(x), round(y)))
    return (a.width, a.height)

def card_score_rank(row):
    try:
        value = int(row.get('bestScoreRank'))
    except (ValueError, TypeError):
        return None
    return value if 2 <= value <= 8 else None

def score_change_label(change):
    delta = change.get("delta")
    if delta is None:
        return "新收录", TEAL
    if delta == 0:
        return (
            "分数待比较"
            if change.get("previousScore") is None or change.get("highScore") is None
            else "分数持平"
        ), MUTED
    return (f"↑ +{delta:,}", TEAL) if delta > 0 else (f"↓ {delta:,}", RED)


def metric_change_label(delta, digits):
    arrow = "↑" if delta > 0 else "↓"
    return f"{arrow} {delta:+.{digits}f}", TEAL if delta > 0 else RED


def card_rating_ceiling(row):
    try:
        return calc_rating(float(row["aiConstant"]), 1.0)
    except (KeyError, TypeError, ValueError):
        return None


def _sync_grid(count, *, compact=False):
    """Return the card origin and height relative to the section heading."""
    if not count:
        return 70, 0 if compact else 98, 72
    if 0 < count < SYNC_COLUMNS:
        # Short lists leave room on the left for the heading and summary.
        left_columns = SYNC_COLUMNS - count if compact else 1
        return 70 + left_columns * 440, 0, SYNC_CARD_STEP
    rows = math.ceil(min(count, MAX_SYNC_CHANGE_ITEMS) / SYNC_COLUMNS)
    return 70, 72 if compact else 98, rows * SYNC_CARD_STEP


def sync_changes_height(changes):
    if changes is None:
        return 0
    items = changes["items"]
    _, offset, rows_height = _sync_grid(len(items))
    overflow_height = SYNC_OVERFLOW_HEIGHT if len(items) > MAX_SYNC_CHANGE_ITEMS else 0
    return offset + rows_height + overflow_height + 42


def _sync_counts(items):
    up = sum((r["delta"] or 0) > 0 for r in items)
    down = sum((r["delta"] or 0) < 0 for r in items)
    new = sum(r["delta"] is None for r in items)
    ratings = sum(bool(r.get("ratingDelta")) for r in items)
    return up, down, new, ratings


def card_rating_text(row):
    """Rounding must not make a non-perfect record look like it reached its cap."""
    value = row["rating"]
    ceiling = card_rating_ceiling(row)
    if (
        row.get("accuracy", 0) < 1
        and ceiling is not None
        and round(value, 2) >= ceiling
    ):
        return f"{ceiling - 0.01:.2f}"
    return f"{value:.2f}"


def card_accuracy_text(accuracy):
    value = min(accuracy * 100, 99.99) if accuracy < 1 else 100
    return f"{value:.2f}%"


def _sync_heading(im, row, score, x, cy, width):
    """Use the same difficulty sprites and current best badges as the profile."""
    asset(im, DIFFICULTY_ASSETS[row["level"]], x, cy - 21, 42, 42)
    right = x + width
    rank = card_score_rank(score)
    if rank is not None:
        asset(im, f"rank-{rank}", right - 37, cy - 18, 37, 36)
        right -= 42
    state = theme.crown_state(score)
    if state != "none":
        asset(im, f"crown-{state}", right - 38, cy - 18, 38, 36)
        right -= 44
    name = title(row)
    available = right - x - 56
    size = 24
    while size > 18 and _font(size).getlength(name) > available:
        size -= 1
    txt(
        ImageDraw.Draw(im), theme.ellipsize(name, available, size),
        x + 52, cy - size // 2, size, INK, True,
    )


def _sync_score(d, row, x, cy, width):
    old, new = row["previousScore"], row["highScore"]
    previous = f"{old:,}" if old is not None else "—"
    current = f"{new:,}" if new is not None else "—"
    line = f"最高分  {current}" if row["delta"] is None else f"{previous}  →  {current}"
    label, color = score_change_label(row)
    badge = max(116, math.ceil(_font(20).getlength(label)) + 18)
    fill = {TEAL: "#def1ea", RED: "#fce9e4"}.get(color, "#eef0ef")
    size = 22
    while size > 16 and _font(size).getlength(line) + badge + 8 > width:
        size -= 1
    txt(d, line, x, cy - size // 2 + 2, size, INK)
    box(d, x + width - badge, cy - 16, badge, 32, fill, None, 8)
    txt(d, label, x + width - badge // 2, cy - 10, 20, color, True, "center")


def _sync_rating(d, row, record, x, cy, width):
    if row.get("ratingDelta"):
        line = f"Rating {row['previousRating']:.2f} → {row['rating']:.2f}"
        label, color = metric_change_label(row["ratingDelta"], 2)
    elif record:
        line = f"Rating {card_rating_text(record)}"
        label = f"精度 {card_accuracy_text(record['accuracy'])}" if record["accuracy"] else ""
        color = MUTED
    else:
        txt(d, "暂无单谱 Rating", x, cy - 10, 19, MUTED)
        return
    txt(d, line, x, cy - 10, 20, MUTED)
    if label:
        txt(d, label, x + width - 5, cy - 10, 20, color, True, "right")


def _sync_card(im, row, score, record, x, y):
    d = ImageDraw.Draw(im)
    fill = "#f7f5fe" if row["level"] == 5 else WHITE
    box(d, x, y, 420, SYNC_CARD_STEP - 12, fill, LINE, 14)
    _sync_heading(im, row, score, x + 14, y + 28, 392)
    d.line((x + 16, y + 54, x + 404, y + 54), fill=LINE)
    _sync_score(d, row, x + 18, y + 77, 384)
    _sync_rating(d, row, record, x + 18, y + 110, 384)


def card(im, row, index, x, y, w=420, h=244, change=None):
    d = ImageDraw.Draw(im)
    ura = row["level"] == 5
    state = theme.crown_state(row)
    box(d, x, y, w, h, "#f7f5fe" if ura else WHITE, "#d9d3e4" if ura else LINE, 16)
    if ura:
        theme.asset(im, "ura", x + w - 158, y + 6, 156, 119, 0.08)
    if index is not None:
        corner_tag(im, index, x, y)
    if state == "ap":
        rainbow_border(im, x, y, w, h)
    if state != "none":
        theme.asset(im, "crown-" + state, x + 15, y + 34, 60, 56)
    rank = card_score_rank(row)
    if rank is not None:
        asset(im, f"rank-{rank}", x + 81, y + 37, 48, 50)
    d = ImageDraw.Draw(im)
    name = title(row)
    size = 23
    title_x = x + 142
    title_width = w - 162
    while len(theme.title_lines(d, name, title_width, size)) > 2 and size > 17:
        size -= 1
    lines = theme.title_lines(d, name, title_width, size)
    if len(lines) > 2:
        lines = [
            lines[0],
            theme.ellipsize(lines[1] + "…", title_width, size, force=True),
        ]
    text_y = y + (34 if len(lines) == 2 else 49)
    for i, line in enumerate(lines):
        txt(d, line, title_x, text_y + i * (size + 6), size, INK, True)
    for j, (key, icon) in enumerate(
        (("goodCount", "good"), ("okCount", "ok"), ("ngCount", "ng"))
    ):
        xx = x + (24, 157, 282)[j]
        judgment_icon(im, icon, xx, y + 105, 32)
        txt(
            d,
            f"{int(row.get(key) or 0):,}",
            x + (128, 259, 400)[j],
            y + 109,
            23,
            INK,
            align="right",
        )
    d.line((x + 20, y + 146, x + w - 20, y + 146), fill="#ddd9e1", width=1)
    ceiling = card_rating_ceiling(row)
    txt(d, "单谱 Rating", x + 24, y + 155, 15, MUTED)
    colored_text(
        im,
        card_rating_text(row),
        x + 24,
        y + 176,
        23,
        grade_ratio(row["rating"], ceiling),
    )
    txt(d, "AI 定数", x + 210, y + 155, 15, MUTED, align="center")
    constant = f"{row['aiConstant']:.1f}" if row["aiConstant"] is not None else "—"
    txt(d, constant, x + 210, y + 176, 23, INK, align="center")
    txt(d, "精度", x + w - 24, y + 155, 15, MUTED, align="right")
    accuracy = card_accuracy_text(row["accuracy"])
    if row["accuracy"] >= 1:
        colored_text(im, accuracy, x + w - 24, y + 176, 23, 8, "right")
    else:
        txt(d, accuracy, x + w - 24, y + 176, 23, TEAL, True, "right")

    score = row.get("highScore")
    score_text = f"{int(score):,}" if score is not None else "—"
    score_y = y + 214
    txt(d, f"最高分 {score_text}", x + 24, score_y, 18, INK)
    if change is not None and change.get("delta") != 0:
        label, color = score_change_label(change)
        txt(d, label, x + w - 24, score_y, 18, color, True, "right")

    if change is not None and change.get("ratingDelta"):
        draw_delta_badge(
            d,
            change["ratingDelta"],
            x + 24 + _font(23).getlength(card_rating_text(row)) + 5,
            y + 169,
            12,
            base_color=score_text_color(grade_ratio(row["rating"], ceiling)),
        )


def sphere(im, cx, cy, radius, color, locked=False):
    r = math.ceil(radius)
    side = 2 * r + 4
    rgb = ImageColor.getrgb(color)
    bg = ImageColor.getrgb('#101c29')
    if locked:
        rgb = tuple((round(b + (c - b) * 0.22) for (b, c) in zip(bg, rgb)))
    sprite = Image.new('RGBA', (side, side))
    pixels = sprite.load()
    for y in range(side):
        for x in range(side):
            nx = (x - r - 2) / radius
            ny = (y - r - 2) / radius
            distance = nx * nx + ny * ny
            if distance > 1:
                continue
            nz = math.sqrt(1 - distance)
            light = max(0, -0.42 * nx - 0.56 * ny + 0.71 * nz)
            gain = 0.71 + 0.22 * nz + 0.1 * light
            shine = light ** 8 * 0.1 if not locked else 0
            color = tuple((round(min(255, c * gain + (255 - c) * shine)) for c in rgb))
            pixels[x, y] = (*color, 255)
    im.alpha_composite(sprite, (round(cx - r - 2), round(cy - r - 2)))

def center_label(im, text, cx, cy, size, color):
    font = _font(size)
    w = math.ceil(font.getlength(text)) + 8
    h = size * 2
    layer = Image.new('RGBA', (w, h))
    ImageDraw.Draw(layer).text((4, 4), text, font=font, anchor='lt', fill=color)
    layer = layer.crop(layer.getchannel('A').getbbox())
    x = round(cx - layer.width / 2)
    y = round(cy - layer.height / 2)
    im.alpha_composite(layer, (x, y))
    return (x, y, x + layer.width, y + layer.height)

def stage_frame(im, data, x=106, y=1105, w=570):
    d = ImageDraw.Draw(im)
    box(d, x, y, w, 104, '#101a27', '#35465a', 14)
    current = next((i for (i, s) in enumerate(STAGES) if s['key'] == data['stage']['key']))
    txt(d, f"阶段 · {STAGES[current]['label']}", x + 21, y + 15, 16, STAGES[current]['color'])
    txt(d, f"中位 {data['center']:.2f}  ·  最大差 {data['spread']:.2f}", x + w - 21, y + 17, 13, '#aebdcc', align='right')
    start = x + 34
    step = (w - 72) / 6
    cy = y + 57
    d.line((start, cy, start + step * 6, cy), fill='#293849', width=2)
    for (i, stage) in enumerate(STAGES):
        cx = start + i * step
        locked = i > current
        if i == current:
            d.ellipse((cx - 15, cy - 15, cx + 15, cy + 15), outline=stage['color'], width=1)
        sphere(im, cx, cy, 10 if i == current else 8, stage['color'], locked)
        txt(ImageDraw.Draw(im), stage['label'], cx, y + 78, 12, '#536374' if locked else stage['color'] if i == current else '#99aabd', align='center')
    return [{'key': s['key'], 'startsAt': s['startsAt'], 'locked': i > current, 'current': i == current, 'color': s['color']} for (i, s) in enumerate(STAGES)]

def galaxy(im, data):
    data = copy.deepcopy(data)
    for (planet, color) in zip(data['planets'], PLANET_COLORS):
        planet['color'] = color
    _draw_galaxy(im, ImageDraw.Draw(im), data)
    (cx, cy) = (382, 945)
    for (index, planet) in enumerate(data['planets']):
        (rx, ry) = (72 + index * 38, 30 + index * 15)
        angle = -0.7 + index * 0.91
        (px, py) = (cx + math.cos(angle) * rx, cy + math.sin(angle) * ry)
        sphere(im, px, py, 7 + planet['normalized'] * 8, planet['color'])
    sphere(im, cx, cy, 40, data['stage']['color'])
    center_label(im, format_total_rt(data['rating']), cx, cy, 22, '#43381f' if data['stage']['key'] in ('magma', 'corona', 'solar', 'nova') else '#233745')
    stage_frame(im, data)

class ProfileRenderer:

    def __init__(self, data):
        self.data = data
        self.analysis = data['analysis']
        self.best_rows = best20(self.analysis['records'])
        self.score_by_chart = {(r["id"], r["level"]): r for r in data["scoreRows"]}
        self.improvement = data['improvement']
        self.sync_label = data['syncLabel']

    def overview(self, im):
        d = ImageDraw.Draw(im)
        rows = [r for r in self.data['scoreRows'] if r['level'] in (4, 5)]
        counts = profile_overview_counts(rows)
        ranks = {rank: counts[f"rank:{rank}"] for rank in range(1, 9)}
        states = {
            state: counts[f"crown:{state}"] for state in ("none", "clear", "fc", "ap")
        }
        deltas = (
            (self.analysis.get("profileSyncChanges") or {}).get("metricDeltas") or {}
        ).get("overview", {})
        box(d, 480, 148, 890, 340, '#fff8fb', '#e5d5e1', 24)
        txt(d, '成绩概况', 512, 178, 26, INK, True)
        columns = [510, 789, 1068]
        for (rank, col, y) in [(8, 2, 158), (5, 0, 229), (6, 1, 229), (7, 2, 229), (2, 0, 300), (3, 1, 300), (4, 2, 300)]:
            x = columns[col]
            asset(im, f'rank-{rank}', x, y, 66, 62)
            txt(d, ranks[rank], x + 237, y + 16, 37, INK, True, 'right')
            draw_delta_badge(
                d,
                deltas.get(f"rank:{rank}"),
                x + 244,
                y - 7,
                13,
                align="right",
                base_color=INK,
                digits=0,
            )
        for (col, state) in enumerate(('clear', 'fc', 'ap')):
            x = columns[col]
            theme.asset(im, 'crown-' + state, x + 3, 382, 60, 60)
            txt(d, states[state], x + 237, 397, 37, INK, True, 'right')
            draw_delta_badge(
                d,
                deltas.get(f"crown:{state}"),
                x + 244,
                375,
                13,
                align="right",
                base_color=INK,
                digits=0,
            )
        txt(d, f'已玩 {len(rows):,}', 512, 451, 17, MUTED)
        footer = [
            (f"未通过 {states['none']}", deltas.get("crown:none")),
            (f"无评价 {ranks[1]}", deltas.get("rank:1")),
        ]
        widths = [
            (
                _font(17).getlength(label),
                math.ceil(_font(11, True).getlength(f"{delta:+d}")) + 12
                if delta
                else 0,
            )
            for label, delta in footer
        ]
        cursor = 1336 - sum(a + b for a, b in widths) - 24
        for i, ((label, delta), (width, badge_width)) in enumerate(zip(footer, widths)):
            txt(d, label, cursor, 451, 17, MUTED)
            draw_delta_badge(
                d, delta, cursor + width - 4, 441, 11, base_color=MUTED, digits=0
            )
            cursor += width + badge_width
            if i == 0:
                txt(d, "·", cursor + 12, 451, 17, MUTED, align="center")
                cursor += 24
        x = 501.0
        total = max(1, len(rows))
        for rank in range(1, 9):
            width = 848 * ranks[rank] / total
            if width <= 0:
                continue
            if rank == 8:
                im.alpha_composite(theme.gradient((max(1, round(width)), 9), theme.RAINBOW), (round(x), 474))
            else:
                d.rectangle((x, 474, x + width, 483), fill=RANK_COLORS[rank])
            x += width

    def config_frame(self, im, y, data):
        d = ImageDraw.Draw(im)
        box(d, 70, y, 1300, 502)
        txt(d, "当前评分 / 理论满分", 95, y + 22, 23, INK, True)
        txt(
            d,
            "按评价比例着色 · 更多配置与历史见 /rtlink progress",
            1345,
            y + 26,
            18,
            MUTED,
            align="right",
        )
        x0 = 269
        cw = 180
        for j, label in enumerate(theme.COMPACT_LABELS):
            txt(d, label, x0 + j * cw + cw / 2, y + 69, 21, INK, align="center")
        cells = {c["key"]: c for c in data["cells"]}
        for i, (band, label, interval) in enumerate(data["bands"]):
            yy = y + 107 + i * 48
            if i % 2 == 0:
                box(d, 85, yy - 5, 1270, 47, "#f1f3ed", "#f1f3ed", 6)
            txt(d, label, 99, yy - 1, 20, TEAL if i < 6 else "#8560ac")
            txt(d, interval + " BPM", 99, yy + 24, 14, MUTED)
            for j, pat in enumerate(theme.COMPACT_PATTERNS):
                c = cells.get(pat + "|" + band)
                player_right = score_pair(
                    im,
                    c.get("score") if c else None,
                    c.get("ceiling") if c else None,
                    x0 + j * cw + cw / 2,
                    yy + 19,
                )
                if c is not None:
                    delta = (
                        (
                            (self.analysis.get("profileSyncChanges") or {}).get(
                                "metricDeltas"
                            )
                            or {}
                        )
                        .get("configurations", {})
                        .get(c["key"])
                    )
                    draw_delta_badge(
                        ImageDraw.Draw(im),
                        delta,
                        player_right - 4,
                        yy - 3,
                        11,
                        base_color=score_text_color(
                            grade_ratio(c.get("score"), c.get("ceiling"))
                        ),
                    )
        note = "分母：相关谱面全良后按同一配置算法计算。— 表示数据或样本不足。"
        if not data.get("available"):
            note = "配置资源不可用或与谱面库不匹配，请更新完整插件资源后重新同步。"
        txt(d, note, 96, y + 464, 18, MUTED)

    def best20(self, im, y):
        rows = self.best_rows
        if not rows:
            box(ImageDraw.Draw(im), 70, y, 1300, 110)
            txt(
                ImageDraw.Draw(im),
                "暂无可评级谱面，游玩后同步成绩即可生成 BEST 20。",
                98,
                y + 40,
                23,
                MUTED,
            )
        changes = {
            (r["id"], r["level"]): r
            for r in (self.analysis.get("profileSyncChanges") or {}).get("items", [])
        }
        step = BEST_CARD_STEP
        for i, row in enumerate(rows):
            key = (row["id"], row["level"])
            card(
                im,
                {**row, "highScore": self.score_by_chart.get(key, row).get("highScore")},
                i + 1,
                70 + i % 3 * 440,
                y + i // 3 * step,
                h=step - 16,
                change=changes.get(key),
            )

    def sync_changes(self, im, y):
        changes = self.analysis.get("profileSyncChanges")
        if changes is None:
            return
        items = changes["items"]
        up, down, new, ratings = _sync_counts(items)
        source = changes.get("source", "")
        if changes.get("changedAt"):
            try:
                changed_at = _parse_iso_dt(changes["changedAt"])
            except (TypeError, ValueError):
                pass
            else:
                local_time = changed_at.astimezone(timezone(timedelta(hours=8)))
                source = f"{source} · {local_time:%Y.%m.%d %H:%M}"
        d = ImageDraw.Draw(im)
        left, offset, rows_height = _sync_grid(len(items))
        summary = f"分数 ↑ {up} / ↓ {down} · Rating {ratings} 首 · 新收录 {new} 首"
        note = " · ".join(filter(None, (source, summary))) if offset else ""
        theme.section(d, "03 / SYNC CHANGES", "最近一次成绩变化", y, note)
        if not offset:
            txt(d, source, 70, y + 86, 18, MUTED)
            txt(d, summary, 70, y + 114, 19, MUTED)
        top = y + offset
        if not items:
            box(d, 70, top, 1300, 72)
            note = "暂无单曲最高分或单曲 Rating 变化。"
            if not changes["baseline"]:
                note = "首次同步已建立成绩与玩家 Rating 基线，有变化时将显示升降。"
            elif changes.get("ratingModelChanged"):
                note = "Rating 算法已升级，已重建评级基线。最高分继续与上次同步比较。"
            elif not changes.get("ratingBaseline"):
                note = "最高分无变化。玩家 Rating 基线已建立，有变化时将显示升降。"
            txt(d, note, 94, top + 24, 22, MUTED)
            return
        self._sync_cards(im, items, left, top, rows_height)

    def _sync_cards(self, im, items, left, top, rows_height):
        d = ImageDraw.Draw(im)
        visible = items[:MAX_SYNC_CHANGE_ITEMS]
        records = {(r["id"], r["level"]): r for r in self.analysis["records"]}
        for index, row in enumerate(visible):
            key = (row["id"], row["level"])
            line, column = divmod(index, SYNC_COLUMNS)
            _sync_card(
                im, row, self.score_by_chart.get(key, {}), records.get(key),
                left + column * 440, top + line * SYNC_CARD_STEP,
            )
        hidden = len(items) - len(visible)
        if hidden > 0:
            yy = top + rows_height
            box(d, 70, yy, 1300, 44, "#f4f2eb", LINE, 10)
            txt(
                d,
                f"仅展示前 {len(visible)} 条重要变化，其余 {hidden} 条已省略。",
                720,
                yy + 11,
                18,
                MUTED,
                align="center",
            )

    def next_plays(self, im, y, count=8):
        items = self.improvement["items"][:count]
        if not items:
            box(ImageDraw.Draw(im), 70, y, 1300, 110, "#edf2e9", "#ccd8ca", 14)
            txt(
                ImageDraw.Draw(im),
                "当前没有符合条件的推荐，可用 /rtlink improve 指定其他目标评价。",
                98,
                y + 40,
                23,
                MUTED,
            )
            return
        for i, item in enumerate(items):
            x = 70 + i % 2 * 665
            yy = y + i // 2 * NEXT_CARD_STEP
            box(ImageDraw.Draw(im), x, yy, 635, NEXT_CARD_HEIGHT, WHITE, LINE, 18)
            d = ImageDraw.Draw(im)
            txt(d, f'{i + 1:02d}', x + 24, yy + 26, 18, TEAL)
            name = title(item)
            size = 24
            while _font(size).getlength(name) > 475 and size > 16:
                size -= 1
            txt(d, theme.ellipsize(name, 475, size), x + 66, yy + 22, size, INK, True)
            difficulty_asset = DIFFICULTY_ASSETS.get(item.get('level'))
            if difficulty_asset:
                asset(im, difficulty_asset, x + 560, yy + 12, 50, 44)

            txt(d, '当前', x + 24, yy + 77, 17, MUTED)
            txt(d, '→', x + 131, yy + 74, 24, MUTED)
            txt(d, '目标', x + 174, yy + 77, 17, TEAL)
            current_rank = int(item.get('currentRank') or 0)
            target_rank = int(self.improvement.get('targetRank') or 0)
            for rank, xx in ((current_rank, x + 66), (target_rank, x + 218)):
                if 2 <= rank <= 8:
                    asset(im, f'rank-{rank}', xx, yy + 65, 41, 41)
                else:
                    txt(
                        ImageDraw.Draw(im),
                        '无' if rank == 1 else '—',
                        xx + 20,
                        yy + 77,
                        17,
                        MUTED,
                        align='center',
                    )

            d = ImageDraw.Draw(im)
            exact = bool(item.get('exact'))
            txt(
                d, '距目标还差' if exact else '估算差值', x + 606, yy + 61, 16, MUTED, align='right'
            )
            txt(d, f'{int(item["gap"]):,} 分', x + 607, yy + 87, 30, RED, True, 'right')
            current_score = (
                f'{int(item["currentScore"]):,}' if item.get('currentScore') is not None else '—'
            )
            target_score = (
                f'{int(item["targetScore"]):,}' if item.get('targetScore') is not None else '—'
            )
            target_label = '目标' if exact else '估算目标'
            txt(
                d,
                f'最高分 {current_score}   →   {target_label} {target_score}',
                x + 24,
                yy + 126,
                18,
                MUTED,
            )
            txt(d, '当前判定', x + 24, yy + 172, 17, MUTED)
            for j, (key, icon) in enumerate(
                (('goodCount', 'good'), ('okCount', 'ok'), ('ngCount', 'ng'))
            ):
                xx = x + 140 + j * 155
                icon_width, _ = judgment_icon(im, icon, xx, yy + 166, 28)
                value = item.get(key)
                count_text = f'{int(value):,}' if value is not None else '—'
                txt(ImageDraw.Draw(im), count_text, xx + icon_width + 10, yy + 170, 22, INK)
            d.line((x + 24, yy + 208, x + 611, yy + 208), fill=LINE, width=1)
            judgment, roll, alternative = recommendation_routes(item)
            for label, value, offset, color in (
                ('判定参考', judgment, 225, TEAL),
                ('或 · 连打' if alternative else '连打参考', roll, 268, '#986021'),
            ):
                txt(d, label, x + 24, yy + offset + 4, 17, color)
                size = 22
                while _font(size).getlength(value) > 467 and size > 15:
                    size -= 1
                txt(d, theme.ellipsize(value, 467, size), x + 140, yy + offset, size, INK)

        note_y = y + next_plays_height(len(items)) - NEXT_NOTE_HEIGHT + 28
        d = ImageDraw.Draw(im)
        txt(d, '补分方式分别估算，每种方式均假设其余得分条件保持不变。', 70, note_y, 18, MUTED)
        txt(d, '连打指黄条额外打数，不含风船；实际达成以游戏结算为准。', 70, note_y + 30, 18, MUTED)

    def player_header(self, im, *, update=False):
        d = ImageDraw.Draw(im)
        rating = (
            None
            if self.analysis.get("ratingUnavailable")
            else self.analysis["summary"]["rating"]
        )
        txt(d, "更新汇总" if update else "鼓迹", 70, 52, 35, INK, True)
        if update:
            txt(d, "RTLINK / UPDATE", 240, 65, 19, RED)
        else:
            txt(d, "RTLINK / PROFILE", 170, 65, 19, RED)
        txt(
            d,
            theme.ellipsize(
                f"PLAYER {self.data['playerId']} · {self.data['serverLabel']}",
                760,
                22,
            ),
            1370,
            54,
            22,
            INK,
            align="right",
        )
        txt(d, self.sync_label, 1370, 86, 18, MUTED, align="right")
        d.line((70, 120, 1370, 120), fill=LINE, width=1)
        box(d, 70, 148, 390, 340, "#17202a", "#17202a", 24)
        txt(d, "AI 综合 RATING", 108, 185, 22, "#b9deda")
        theme.ring(im, 265, 321, 98, rating or 0)
        d = ImageDraw.Draw(im)
        rating_text = format_total_rt(rating)
        txt(
            d,
            rating_text,
            265,
            284 if rating is not None else 316,
            min(59, 280 // len(rating_text)),
            "#ffffff",
            True,
            "center",
        )
        delta = (
            (self.analysis.get("profileSyncChanges") or {}).get("metricDeltas") or {}
        ).get("rating")
        draw_delta_badge(d, delta, 265, 252, 15, True, "center", base_color="#ffffff")
        txt(d, f"/ {MAX_PLAYER_RATING:.2f}", 265, 355, 19, "#bac7ce", align="center")
        txt(
            d,
            f"已评级 {len(self.analysis['records']):,} 张{best20_count_label(len(self.best_rows))}",
            265,
            444,
            18,
            "#c9d2d8",
            align="center",
        )
        self.overview(im)

    def update(self):
        changes = self.analysis.get("profileSyncChanges") or {}
        items = changes.get("items", [])
        count = len(items)
        y = 526
        left, offset, rows_height = _sync_grid(count, compact=True)
        top = y + offset
        bottom = (
            top
            + rows_height
            + (SYNC_OVERFLOW_HEIGHT if count > MAX_SYNC_CHANGE_ITEMS else 0)
        )
        im = Image.new("RGBA", (1440, bottom + 92), PAPER)
        self.player_header(im, update=True)
        d = ImageDraw.Draw(im)
        if items:
            up, down, new, ratings = _sync_counts(items)
            txt(d, "本次变化", 70, y + 10, 32, INK, True)
            txt(d, f"{count:,} 张谱面", 222, y + 18, 22, MUTED)
            stats = [
                ("分数提升", up, TEAL),
                ("分数下降", down, RED),
                ("新收录", new, TEAL),
                ("单谱 Rating 变化", ratings, INK),
            ]
            for i, (label, value, color) in enumerate(stats):
                if offset:
                    x, yy = 472 + i * 213, y + 12
                elif count == 1:
                    x, yy = 70 + i * 201, y + 78
                else:
                    x, yy = 70 + i % 2 * 198, y + 59 + i // 2 * 41
                txt(d, label, x, yy + 6, 20, MUTED)
                txt(
                    d,
                    f"{value:,}",
                    x + _font(20).getlength(label) + 16,
                    yy,
                    28,
                    color if value else MUTED,
                    True,
                )
            self._sync_cards(im, items, left, top, rows_height)
        else:
            if self.analysis.get("ratingUnavailable"):
                note = "当前没有可计算 Rating 的成绩。"
            elif not changes.get("baseline"):
                note = "首次同步完成。下次同步时将显示成绩变化。"
            elif changes.get("ratingModelChanged"):
                note = "Rating 算法已更新，本次重新记录起始值。最高分没有变化。"
            else:
                note = "本次同步中，最高分和单谱 Rating 均无变化。"
            box(d, 70, y, 1300, rows_height)
            txt(d, note, 96, y + 24, 23, INK)

        d.line((70, bottom + 18, 1370, bottom + 18), fill=LINE)
        cy = bottom + 53
        d.ellipse((70, cy - 12, 94, cy + 12), fill=TEAL)
        d.line([(76, cy), (81, cy + 5), (89, cy - 5)], fill=WHITE, width=3)
        txt(d, "同步完成", 106, cy - 10, 20, TEAL, True)
        if self.analysis.get("_historySaved") is False:
            txt(d, "详细历史快照未保存，请检查日志。", 210, cy - 10, 19, RED)
        else:
            txt(d, "统计范围 · 鬼 / 里鬼", 210, cy - 10, 19, MUTED)
        if not self.analysis.get("ratingUnavailable"):
            txt(
                d,
                "查看完整画像  /rtlink profile",
                1370,
                cy - 10,
                19,
                MUTED,
                align="right",
            )
        return im.convert("RGB")

    def profile(self, data):
        best_rows = max(1, math.ceil(len(self.best_rows) / 3))
        recommendation_count = min(8, len(self.improvement["items"]))
        changes = self.analysis.get("profileSyncChanges")
        changes_height = sync_changes_height(changes)
        best_heading = 1937 + changes_height
        best_y = best_heading + 101
        next_heading = (
            best_y
            + best_rows * (BEST_CARD_STEP if self.analysis["records"] else 220)
            + 42
        )
        next_y = next_heading + 98
        height = next_y + next_plays_height(recommendation_count) + 56
        im = Image.new("RGBA", (1440, height), PAPER)
        self.player_header(im)
        galaxy(im, build_report_data(self.analysis))
        d = ImageDraw.Draw(im)
        txt(d, "角标 +/- 显示最近一次成绩变化。“中位差”表示与七维中位数的差距。", 70, 1250, 19, MUTED)
        theme.section(
            d, "02 / CONFIGURATIONS", "配置评分概览", 1296, "7 个速度档 · 6 种常用配置"
        )
        self.config_frame(im, 1390, data)
        self.sync_changes(im, 1937)
        theme.section(
            ImageDraw.Draw(im),
            "04 / BEST 20" if changes is not None else "03 / BEST 20",
            "综合评分最佳 20 谱面",
            best_heading,
            "按单谱 Rating 排序 · 定数固定 · 箭头显示最近一次分数 / Rating 变化",
        )
        self.best20(im, best_y)
        theme.section(
            ImageDraw.Draw(im),
            "05 / NEXT PLAY" if changes is not None else "04 / NEXT PLAY",
            "下一步可以尝试",
            next_heading,
            f"按分数差排序 · {recommendation_count} 首 · 更多见 /rtlink improve",
        )
        self.next_plays(im, next_y)
        txt(ImageDraw.Draw(im), self.data["footer"], 70, height - 40, 18, MUTED)
        return im.convert("RGB")

    def config_details(self, data):
        has_history = len(self.data["history"]) >= 2
        height = 5430 if has_history else 3630
        im = Image.new('RGBA', (1440, height), PAPER)
        d = ImageDraw.Draw(im)
        txt(d, '配置评分 · 完整详情', 70, 48, 37, INK, True)
        txt(
            d,
            theme.ellipsize(
                f"PLAYER {self.data['playerId']} · {self.data['serverLabel']}",
                760,
                20,
            ),
            1370,
            57,
            20,
            MUTED,
            align='right',
        )
        note = '当前评分 / 理论满分；颜色按评价比例划分。样本为计分样本 / 库内谱面。' if data.get('available') else '配置资源不可用或与谱面库不匹配，请更新完整插件资源后重新同步。'
        txt(d, note, 70, 110, 22, MUTED)
        cells = {c['key']: c for c in data['cells']}
        for (i, (band, label, interval)) in enumerate(data['bands']):
            y = 166 + i * 459
            box(d, 70, y, 1300, 437)
            txt(d, label, 96, y + 20, 28, TEAL if i < 6 else '#8560ac', True)
            txt(d, interval + ' BPM', 256, y + 25, 21, MUTED)
            for col in range(2):
                x = 95 + col * 650
                txt(d, '配置', x, y + 72, 18, MUTED)
                txt(d, '当前 / 理论满分', x + 408, y + 72, 18, MUTED, align='right')
                txt(d, '样本', x + 594, y + 72, 18, MUTED, align='right')
                for (j, (pat, name)) in enumerate(list(RHYTHM_META.items())[col * 9:col * 9 + 9]):
                    yy = y + 113 + j * 33
                    if j % 2 == 0:
                        box(d, x - 9, yy - 4, 620, 32, '#f3f4ef', '#f3f4ef', 4)
                    c = cells.get(pat + '|' + band)
                    current = c.get('score') if c else None
                    full = c.get('ceiling') if c else None
                    txt(d, name, x, yy, 20, INK)
                    player_right = score_pair(im, current, full, x + 326, yy, 20)
                    delta = ((self.analysis.get('profileSyncChanges') or {}).get('metricDeltas') or {}).get('configurations',{}).get(c['key']) if c else None
                    draw_delta_badge(
                        ImageDraw.Draw(im),
                        delta,
                        player_right - 4,
                        yy - 16,
                        12,
                        base_color=score_text_color(grade_ratio(current, full)),
                    )
                    sample = str(c['playerSamples']) if c and current is not None else '—'
                    txt(d, f"{sample} / {(c['catalogSamples'] if c else 0)}", x + 594, yy, 18, MUTED, align='right')
            txt(d, '—：该档无配置或未达到评分所需样本数。', 97, y + 411, 15, MUTED)
        y = 3405
        if has_history:
            self.history_panels(im, y)
        else:
            box(d, 70, y, 1300, 132, '#e7eee6', '#ccd8ca', 14)
            txt(d, '历史曲线 · 等待更多同步记录', 97, y + 22, 25, INK, True)
            txt(d, '至少两次有成绩变化的同版本同步后显示走势；旧 BPM 分档不会混入。', 97, y + 66, 21, MUTED)
        txt(d, self.data['footer'], 70, height - 52, 18, MUTED)
        return im.convert('RGB')

    def history_panels(self, im, y):
        """All configurations on a shared time axis; missing samples break lines."""
        history = self.data['history']
        times = [_parse_iso_dt(row['captured_at']).timestamp() for row in history]
        span = max(1e-6, times[-1] - times[0])
        snapshots = [{c['key']: c.get('score') for c in row['payload']['configurations']['cells']} for row in history]
        d = ImageDraw.Draw(im)
        txt(d, f'配置走势 · 最近 {len(history)} 次有效同步', 70, y, 28, INK, True)
        txt(d, '同一玩家 / 服务器 / 数据源 / 算法版本 · 缺失样本不连线', 70, y + 43, 18, MUTED)
        for i, (_, label, _) in enumerate(self.data['configurations']['bands']):
            x = 80 + i * 184
            d.line((x, y + 89, x + 27, y + 89), fill=PLANET_COLORS[i], width=4)
            txt(d, label, x + 36, y + 79, 18, INK)
        scores = [v for snap in snapshots for v in snap.values() if v is not None]
        low = max(0, math.floor(min(scores, default=0)) - 1)
        high = max(low + 2, math.ceil(max(scores, default=1)) + 1)
        for i, (pattern, name) in enumerate(RHYTHM_META.items()):
            x = 70 + i % 3 * 440
            yy = y + 121 + i // 3 * 298
            box(d, x, yy, 420, 282)
            txt(d, name, x + 18, yy + 16, 23, INK, True)
            left, right, top, bottom = x + 44, x + 402, yy + 61, yy + 240
            for value in (low, (low + high) / 2, high):
                py = bottom - (value - low) / (high - low) * (bottom - top)
                d.line((left, py, right, py), fill=LINE, width=1)
                txt(d, f'{value:g}', left - 8, py - 7, 13, MUTED, align='right')
            has_points = False
            for j, (band, _, _) in enumerate(self.data['configurations']['bands']):
                previous = None
                for timestamp, snap in zip(times, snapshots):
                    value = snap.get(pattern + '|' + band)
                    if value is None:
                        previous = None
                        continue
                    has_points = True
                    px = left + (timestamp - times[0]) / span * (right - left)
                    py = bottom - (value - low) / (high - low) * (bottom - top)
                    if previous is not None:
                        d.line((*previous, px, py), fill=PLANET_COLORS[j], width=2)
                    d.ellipse((px - 2, py - 2, px + 2, py + 2), fill=PLANET_COLORS[j])
                    previous = (px, py)
            if not has_points:
                txt(d, '暂无足够样本', (left + right) / 2, yy + 142, 18, MUTED, align='center')
            for timestamp, xx, align in ((times[0], left, 'left'), (times[-1], right, 'right')):
                label = datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).strftime('%m/%d %H:%M')
                txt(d, label, xx, yy + 255, 13, MUTED, align=align)

def _save_image(image,out_path):
    output=os.path.abspath(out_path)
    os.makedirs(os.path.dirname(output),exist_ok=True)
    image.save(output,'PNG',compress_level=6)
    return output

def render_profile_image(analysis,out_path,generated_at=None):
    data=build_profile_data(analysis,generated_at)
    return _save_image(ProfileRenderer(data).profile(data['configurations']),out_path)

def render_update_image(analysis, out_path, generated_at=None):
    data = build_profile_data(analysis, generated_at)
    # 个人画像保留最近一次变化，更新汇总只显示本次同步实际发生的变化。
    changes = data["analysis"].get("profileSyncChanges") or {}
    if changes.get("changedAt") and changes["changedAt"] != analysis.get(
        "profileSyncedAt"
    ):
        changes["items"] = []
        changes.pop("metricDeltas", None)
    return _save_image(ProfileRenderer(data).update(), out_path)


def render_configuration_image(analysis,out_path,generated_at=None):
    data=build_profile_data(analysis,generated_at)
    return _save_image(ProfileRenderer(data).config_details(data['configurations']),out_path)
