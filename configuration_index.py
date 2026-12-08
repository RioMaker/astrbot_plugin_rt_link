"""Storage format for ordered taps in an immutable chart library generation."""

import hashlib
import json
import statistics
import zlib
from bisect import bisect_left
from itertools import pairwise

INDEX_VERSION = 1
COLORS = {"don": "d", "ka": "k", "dual": "b"}
PROFILE_FIELDS = (
    ("durationSeconds", "谱面时长", 0.5),
    ("tapCount", "击打数", 0.8),
    ("notesPerSecond", "平均每秒击打", 1.4),
    ("peak2sNotesPerSecond", "两秒峰值每秒击打", 1.5),
    ("typicalGapSeconds", "相邻击打间隔中位数", 1.2),
    ("longestRunSeconds", "最长连续击打时长", 1.0),
    ("colorSwitchRate", "相邻换色占比", 1.0),
)


def create_tables(db):
    db.executescript("""
        CREATE TABLE configuration_routes (
            chart_key TEXT NOT NULL REFERENCES catalog(key),
            route TEXT NOT NULL,
            colors TEXT NOT NULL,
            notes BLOB NOT NULL,
            profile TEXT,
            warnings TEXT NOT NULL,
            duplicate_of TEXT,
            PRIMARY KEY(chart_key, route)
        );
    """)


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _profile(colors, times, duration):
    gaps = [right - left for left, right in pairwise(times)]
    left = 0
    peak, longest, run_start = 0, 0.0, times[0]
    for right, time in enumerate(times):
        while time - times[left] >= 2:
            left += 1
        peak = max(peak, right - left + 1)
        if right and gaps[right - 1] > 0.25:
            run_start = time
        longest = max(longest, time - run_start)
    return {
        "durationSeconds": duration,
        "tapCount": len(times),
        "notesPerSecond": len(times) / duration,
        "peak2sNotesPerSecond": peak / 2,
        "typicalGapSeconds": statistics.median(gaps) if gaps else None,
        "longestRunSeconds": longest,
        "colorSwitchRate": (
            sum(a != b for a, b in pairwise(colors)) / len(gaps) if gaps else 0.0
        ),
    }


def index_routes(db, chart_key, routes):
    """Capture parser order, exact beat intervals and #START timing before summarization."""
    rows = []
    for route, timeline in routes.items():
        taps = timeline["taps"]
        colors = "".join(COLORS[tap["color"]] for tap in taps)
        times = [tap["time"] for tap in taps]
        warnings = timeline["warnings"]
        reliable = "negative-delay" not in warnings and all(
            round(a, 6) < round(b, 6) for a, b in pairwise(times)
        )
        notes = {
            "gaps": [str(b["quarter"] - a["quarter"]) for a, b in pairwise(taps)],
            "taps": [
                [
                    tap["measure"] + 1,
                    str(tap["measurePosition"]),
                    round(tap["time"], 6),
                    round(tap["bpm"], 6),
                    round(tap["visualSpeed"], 6),
                    tap["note"],
                    tap["phraseEpoch"],
                ]
                for tap in taps
            ],
            "duration": round(timeline["duration"], 6),
        }
        payload = encode(notes).encode()
        identity = hashlib.sha256(colors.encode() + payload).digest()
        fallback = any("branch-fallback-" in warning for warning in warnings)
        profile = (
            encode(_profile(colors, times, timeline["duration"]))
            if taps and reliable and timeline["duration"] > 0
            else None
        )
        rows.append((fallback, route, identity, colors, payload, profile, warnings))

    canonical = {}
    for fallback, route, identity, colors, payload, profile, warnings in sorted(rows):
        original = canonical.setdefault(identity, route)
        db.execute(
            "INSERT INTO configuration_routes VALUES (?,?,?,?,?,?,?)",
            (
                chart_key,
                route,
                colors,
                zlib.compress(payload, 6),
                profile,
                encode(warnings),
                original if fallback and original != route else None,
            ),
        )


def load_notes(blob):
    return json.loads(zlib.decompress(blob))


def describe_window(colors, notes, start, count, reliable):
    taps = notes["taps"]
    selected = taps[start : start + count]
    result = {
        "pattern": colors[start : start + count],
        "gaps": notes["gaps"][start : start + count - 1],
        "startMeasure": selected[0][0],
        "endMeasure": selected[-1][0],
        "startTapInMeasure": start
        - bisect_left(taps, selected[0][0], key=lambda tap: tap[0])
        + 1,
        "taps": [
            {
                "measure": measure,
                "position": position,
                "timeSeconds": time if reliable else None,
                "bpm": bpm,
                "visualSpeed": speed,
                "tjaNote": note,
                "phraseEpoch": epoch,
            }
            for measure, position, time, bpm, speed, note, epoch in selected
        ],
        "timeReliable": reliable,
    }
    if reliable:
        seconds = [tap[2] for tap in selected]
        duration = seconds[-1] - seconds[0]
        result.update(
            startSeconds=seconds[0],
            endSeconds=seconds[-1],
            gapSeconds=[round(b - a, 6) for a, b in pairwise(seconds)],
            hitsPerSecond=round((count - 1) / duration, 3) if duration > 0 else None,
            preceding10sNotes=start
            - bisect_left(taps, seconds[0] - 10, key=lambda tap: tap[2]),
        )
    return result
