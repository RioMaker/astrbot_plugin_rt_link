"""Rank ordered configurations and route-specific public difficulty references."""

import bisect
import heapq
import json
import math
import re
import sqlite3
import zlib
from contextlib import closing
from fractions import Fraction
from functools import lru_cache
from itertools import pairwise

if __package__:
    from .configuration_index import (
        INDEX_VERSION,
        PROFILE_FIELDS,
        describe_window,
        load_notes,
    )
else:
    from configuration_index import (
        INDEX_VERSION,
        PROFILE_FIELDS,
        describe_window,
        load_notes,
    )

TIME_ORIGIN = "#START"
LIMITATIONS = [
    "公共 TJA 谱面参考；「未核对实装」表示仅有 ESE 来源。",
    "时间从 #START 起算，击速按普通击打间隔计算；无玩家小节掉点数据。",
]


def _source(library, db, args):
    candidates = library._resolve(
        db, args["song_name"], args.get("level", 0), strict_name=True
    )
    if len(candidates) != 1:
        return None, {
            "status": "ambiguous" if candidates else "not_found",
            "message": "请用候选谱面键与返回的 buildId 消歧。"
            if candidates
            else "没有找到参考谱面。",
            "candidates": candidates[:8],
        }
    candidate = candidates[0]
    key = candidate["chartKey"][4:]
    rows = db.execute(
        "SELECT route, colors, notes, profile, warnings, duplicate_of "
        "FROM configuration_routes WHERE chart_key=? ORDER BY route",
        (key,),
    ).fetchall()
    route = args.get("route") or (
        "M" if any(row[0] == "M" for row in rows) else "single"
    )
    for row in rows:
        if row[0] == route:
            return (key, candidate, row), None
    return None, {
        "status": "invalid_route",
        "message": "参考谱面没有指定路线。",
        "availableRoutes": [row[0] for row in rows],
    }


def _label(row, route, warnings, duplicate_of=None):
    ids = row["songIds"]
    return {
        **row,
        "route": route,
        "mapping": "verified" if ids else "ESE-only",
        "warnings": warnings,
        "fallbackDuplicateOf": duplicate_of,
    }


def _pattern_reference(source, args):
    if source is None:
        gaps = args["gaps"]
        bpm = args.get("bpm")
        seconds = [float(Fraction(gap)) * 60 / bpm for gap in gaps] if bpm else None
        return args["pattern"], gaps, seconds, None, None
    key, candidate, (route, colors, blob, profile, warnings, duplicate) = source
    notes = load_notes(blob)
    measure = args["start_measure"]
    start = bisect.bisect_left(notes["taps"], measure, key=lambda tap: tap[0])
    start += args.get("start_tap", 1) - 1
    count = args.get("notes", 8)
    if start < 0 or start + count > len(colors) or notes["taps"][start][0] != measure:
        raise ValueError("参考位置超出谱面，或该小节没有足够的起始击打。")
    context = describe_window(colors, notes, start, count, profile is not None)
    return (
        context["pattern"],
        context["gaps"],
        context.get("gapSeconds"),
        (key, duplicate or route, start),
        {**_label(candidate, route, json.loads(warnings), duplicate), **context},
    )


def _find(sequence, pattern):
    start = sequence.find(pattern)
    while start >= 0:
        yield start
        start = sequence.find(pattern, start + 1)


def _windows(colors, pattern, max_changes):
    if not max_changes:
        yield from _find(colors, pattern)
        return
    # A match with <= k substitutions has a verbatim fragment among k+1 parts.
    width = len(pattern)
    bounds = [i * width // (max_changes + 1) for i in range(max_changes + 2)]
    starts = set()
    for left, right in pairwise(bounds):
        starts.update(
            i - left
            for i in _find(colors, pattern[left:right])
            if 0 <= i - left <= len(colors) - width
        )
    yield from sorted(starts)


@lru_cache(maxsize=512)
def _beat_log(gap):
    value = float(Fraction(gap))
    return math.log2(value) if value > 0 else float("-inf")


@lru_cache(maxsize=32768)
def _shape_distance(observed, expected):
    if not expected:
        return 0.0
    total = 0.0
    for a, b in zip(observed, expected):
        la, lb = _beat_log(a), _beat_log(b)
        if not (math.isfinite(la) and math.isfinite(lb)):
            return float("inf")
        total += abs(la - lb)
    return total / len(expected)


def _time_distance(observed, expected):
    if not expected:
        return 0.0
    total = 0.0
    for a, b in zip(observed, expected):
        if a <= 0 or b <= 0:
            return float("inf")
        total += abs(math.log2(a / b))
    return total / len(expected)


def _patterns(library, db, rows, args, source, similar):
    pattern, gaps, target_times, origin, reference = _pattern_reference(source, args)
    gaps = tuple(gaps)
    count = len(pattern)
    max_changes = min(2, count // 4) if similar else 0
    limit = args.get("limit", 5)

    def matches():
        for row in rows:
            candidate = library._candidate(row[:6])
            key, route, colors, blob, profile, warnings = row[0], *row[6:]
            notes = None
            for start in _windows(colors, pattern, max_changes):
                if origin == (key, route, start):
                    continue
                stretch = colors[start : start + count]
                changes = (
                    sum(a != b for a, b in zip(stretch, pattern)) if similar else 0
                )
                if changes > max_changes:
                    continue
                if notes is None:
                    if blob is None:
                        note_row = db.execute(
                            "SELECT notes FROM configuration_routes "
                            "WHERE chart_key=? AND route=?",
                            (key, route),
                        ).fetchone()
                        if note_row is None or note_row[0] is None:
                            break
                        blob = note_row[0]
                    notes = load_notes(blob)
                actual = tuple(notes["gaps"][start : start + count - 1])
                if not similar and actual != gaps:
                    continue
                shape = _shape_distance(actual, gaps) if similar else 0.0
                if shape > 0.75:
                    continue
                speed = None
                if target_times is not None and profile is not None:
                    timestamps = [
                        tap[2] for tap in notes["taps"][start : start + count]
                    ]
                    seconds = [b - a for a, b in pairwise(timestamps)]
                    if min(seconds) > 0:
                        if not similar and any(
                            abs(a - b) > max(0.002, b * 0.03)
                            for a, b in zip(seconds, target_times)
                        ):
                            continue
                        speed = _time_distance(seconds, target_times)
                        if not math.isfinite(speed):
                            speed = None
                if target_times is not None and speed is None:
                    continue
                distance = round(2 * changes / count + shape + 0.65 * (speed or 0), 6)
                yield (
                    (distance, key, route, start),
                    candidate,
                    warnings,
                    colors,
                    notes,
                    profile is not None,
                    changes,
                    shape,
                    speed,
                )

    selected = heapq.nsmallest(limit, matches(), key=lambda match: match[0])
    result = []
    for (
        distance,
        _,
        route,
        start,
    ), candidate, warnings, colors, notes, reliable, changes, shape, speed in selected:
        result.append(
            {
                **_label(candidate, route, json.loads(warnings)),
                **describe_window(colors, notes, start, count, reliable),
                "distance": distance,
                "colorDifferences": changes,
                "shapeDistance": round(shape, 6),
                "speedDistance": round(speed, 6) if speed is not None else None,
            }
        )
    return {
        "items": result,
        "reference": reference
        or {"pattern": pattern, "gaps": gaps, "gapSeconds": target_times},
        "speedCompared": target_times is not None,
        "method": "ordered_similarity" if similar else "ordered_exact",
    }


def _difficulty(library, rows, args, source):
    _, candidate, (route, _, _, raw_profile, warnings, duplicate) = source
    if raw_profile is None:
        return {
            "status": "unreliable_time",
            "message": "参考路线的时间轴不足以比较难度。",
        }
    profile = json.loads(raw_profile)
    reference_ids = set(candidate["songIds"])
    variant_suffix = r" #(oni|edit) block [0-9]+ \(stars [0-9.]+\)$"
    source_path = re.sub(variant_suffix, "", candidate["variant"])
    def candidates():
        for row in rows:
            other = library._candidate(row[:6])
            if (
                candidate["chartKey"] == other["chartKey"]
                or reference_ids.intersection(other["songIds"])
                or source_path == re.sub(variant_suffix, "", other["variant"])
            ):
                continue
            other_route, _, _, metrics, other_warnings = row[6:]
            if metrics is None:
                continue
            metrics = json.loads(metrics)
            sums, total_weight = 0.0, 0.0
            for field, _, weight in PROFILE_FIELDS:
                a, b = profile[field], metrics[field]
                if a is None or b is None:
                    continue
                if field == "colorSwitchRate":
                    delta = abs(a - b)
                else:
                    smoothing = 0.01
                    delta = abs(math.log2((a + smoothing) / (b + smoothing)))
                sums += weight * delta
                total_weight += weight
            if total_weight <= 0:
                continue
            distance = round(sums / total_weight, 6)
            yield (
                (distance, other["chartKey"], other_route),
                other,
                other_route,
                other_warnings,
                metrics,
            )

    selected = heapq.nsmallest(
        args.get("limit", 5), candidates(), key=lambda item: item[0]
    )
    items = [
        {
            **_label(other, other_route, json.loads(other_warnings)),
            "distance": key_tuple[0],
            "profile": metrics,
        }
        for key_tuple, other, other_route, other_warnings, metrics in selected
    ]
    return {
        "items": items,
        "reference": {
            **_label(candidate, route, json.loads(warnings), duplicate),
            "profile": profile,
        },
        "method": "route_profile_distance",
        "metrics": {key: label for key, label, _ in PROFILE_FIELDS},
        "note": "按公开谱面结构指标的加权距离排序，未使用玩家成绩或实测难度。",
    }


def search(library, actions):
    try:
        with library._lock:
            library._refresh()
            build = library._build_id
            common = {
                "buildId": build,
                "timeOrigin": TIME_ORIGIN,
                "limitations": LIMITATIONS,
            }
            if library._manifest.get("configurationIndexVersion") != INDEX_VERSION:
                return [
                    {
                        **common,
                        "status": "index_required",
                        "message": "当前谱面库缺少有序配置索引。管理员可执行 /rtlink library retry 安装内置谱面库，或离线重建索引。",
                    }
                    for _ in actions
                ]
            # Keep the generation pinned under library._lock so concurrent
            # repairs cannot hit Windows rename PermissionError.
            connection = sqlite3.connect(
                library._db_path.as_uri() + "?mode=ro", uri=True
            )
            with closing(connection) as db:
                return [
                    _search_action(library, db, common, action, args)
                    for action, args in actions
                ]
    except (OSError, KeyError, ValueError, sqlite3.Error, zlib.error):
        return [
            {
                "status": "unavailable",
                "message": "本地谱面分析库不可用，请检查安装状态。",
            }
            for _ in actions
        ]


def _search_action(library, db, common, action, args):
    if args.get("build_id") and args["build_id"] != common["buildId"]:
        return {
            **common,
            "status": "stale_build",
            "message": "谱面库版本已切换，请重新查找参考谱面。",
        }
    source = None
    if args.get("song_name"):
        source, error = _source(library, db, args)
        if error:
            return {**common, **error}
    level = args.get("match_level", 0)
    pattern_fields = "'',NULL" if action == "near_difficulty" else "r.colors,NULL"
    rows = db.execute(
        "SELECT c.key,c.title,c.title_ja,c.level,c.song_ids,c.relative_path,"
        f"r.route,{pattern_fields},r.profile,r.warnings "
        "FROM configuration_routes r JOIN catalog c ON c.key=r.chart_key "
        "WHERE r.duplicate_of IS NULL AND (?=0 OR c.level=?)",
        (level, level),
    )
    if action != "near_difficulty":
        rows = rows.fetchall()
    try:
        if action == "near_difficulty":
            result = _difficulty(library, rows, args, source)
        else:
            result = _patterns(
                library, db, rows, args, source, action == "similar_configuration"
            )
    except ValueError as error:
        return {**common, "status": "invalid_argument", "message": str(error)}
    return {**common, "status": "ok", **result}
