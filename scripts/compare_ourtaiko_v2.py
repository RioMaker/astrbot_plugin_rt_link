"""Compare the original v0.23.26 AI constants and ratings to OurTaiko Gugu V2.

Offline only. The report includes missing rows, and never converts a V2
constant to an AI label. Ranks refer to the same set on both sides.
"""

import argparse
import csv
import gzip
import hashlib
import json
import math
import statistics
from collections import Counter
from itertools import groupby
from pathlib import Path

from rating import calc_rating_baseline as calc_rating, calc_y, nearest_legal_constant

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "https://cdn.ourtaiko.org/api/gugu_constants"
ALGORITHM = "https://github.com/OurTaiko/OurTaikoWiki/blob/3b2d714aa88d2c93f2731929270a206bd851c2bf/src/utils/rating-v2.ts"
LEVEL = {4: "oni", 5: "edit"}
FIELDS = ("sub_constant_1", "main_constant", "sub_constant_2")
CHECKPOINTS = (85, 90, 95, 98, 99, 100)
ACCURACIES = tuple(i / 400 for i in range(300, 401))
PENDING = {
    "double": "双打待核验",
    "no-notes": "缺有效音符数",
    "unverified": "单人谱未匹配",
    "p1-ambiguous": "单人和 P1 映射未确认",
}


def ourtaiko_y(a):
    # Upstream uses 2.718, whereas RTLink uses exp in this segment.
    if a <= 0.9793:
        return calc_y(a)

    def high(x):
        return 0.2246 * 2.718 ** (120 * (x - 0.972)) + 9.02

    start = high(0.9793)
    return start + (high(a) - start) * (15.5 - start) / (high(1) - start)


def single(x, accuracy):
    y = ourtaiko_y(accuracy)
    p = 150 - math.sqrt(max(0, 150**2 - (x - y) ** 2 / 2))
    w = max(0.5, math.sqrt(max(0, 25 - (x - 15.5) ** 2 / 25 - (y - 23) ** 2 / 69)) - 4)
    if p == 0:
        return x**w * y ** (1 - w)
    return (w * x**p + (1 - w) * y**p) ** (1 / p)


def v2_rating(constants, accuracy):
    """OurTaiko single-song rating only, without player-wide B20 compensation."""
    if not 0.75 <= accuracy <= 1:
        raise ValueError("Outside the common eligibility range")
    low, main, high = constants
    if accuracy <= 0.9:
        return single(low, accuracy)
    if accuracy <= 0.95:
        x, next_x, start, end = low, main, 0.9, 0.95
    else:
        x, next_x, start, end = main, high, 0.95, 1
    first = single(x, start)
    progress = (single(x, accuracy) - first) / (single(x, end) - first)
    return first + (single(next_x, end) - first) * progress


def percentiles(values):
    """Equally weighted charts, ties assigned their midrank, endpoints 0 and 100."""
    if len(values) < 2:
        raise ValueError("Need two or more comparable charts")
    result = [0.0] * len(values)
    first = 0
    for _, indices in groupby(
        sorted(range(len(values)), key=values.__getitem__), key=values.__getitem__
    ):
        group = list(indices)
        value = 50 * (first * 2 + len(group) - 1) / (len(values) - 1)
        for j in group:
            result[j] = value
        first += len(group)
    return result


def summarize(rows, kind="raw", annotate=False):
    if kind in ("raw", "legal"):
        ai = [r[kind] for r in rows]
        v2 = [r["constants"][1] for r in rows]
    else:
        ai = [calc_rating(r["legal"], kind / 100) for r in rows]
        v2 = [v2_rating(r["constants"], kind / 100) for r in rows]
    x, y = percentiles(ai), percentiles(v2)
    differences = [a - b for a, b in zip(x, y)]
    distance = list(map(abs, differences))
    if annotate:
        for r, a, b, d in zip(rows, x, y, differences):
            r.update(rankAI=round(a, 6), rankV2=round(b, 6), delta=round(d, 6))
    return {
        "charts": len(rows),
        "songs": len({r["id"] for r in rows}),
        "spearman": round(statistics.correlation(x, y), 6),
        "mae": round(statistics.fmean(distance), 4),
        "median": round(statistics.median(distance), 4),
        "p90": round(statistics.quantiles(distance, n=10, method="inclusive")[8], 4),
        "over10": sum(d > 10 + 1e-10 for d in distance),
        "over20": sum(d > 20 + 1e-10 for d in distance),
    }


def compare(data):
    charts = {
        (r["id"], r["level"]): r
        for r in json.loads(
            gzip.decompress((ROOT / "resource/charts.v1.json.gz").read_bytes())
        )
    }
    review = json.loads((ROOT / "scripts/data/rating_supplement.json").read_bytes())
    new = {(r["id"], r["level"]) for r in review["charts"]}
    pending = {(r["id"], r["level"]): r["reason"] for r in review["pending"]}
    songs = json.loads((ROOT / "scripts/data/song_names.json").read_bytes())["songs"]
    result = []
    for sid, song in songs.items():
        for level, course in LEVEL.items():
            meta = song["levels"].get(str(level))
            if meta is None:
                continue
            key = (int(sid), level)
            chart = charts.get(key, {})
            raw = (chart.get("feature") or {}).get("aiConstant")
            notes = chart.get("totalNotes", meta["totalNotes"])
            item = data.get(sid, {}).get(course)
            constants = [item[k] for k in FIELDS] if item else None
            if constants and not all(
                math.isfinite(v) and 0 <= v <= 15.5 for v in constants
            ):
                raise ValueError(f"Invalid V2 constants for {key}")
            problems = []
            if raw is None:
                problems.append(
                    "单人谱未匹配（目录 723 音符，候选谱 728 音符）"
                    if key == (1500, 4) and notes == 723
                    else PENDING[pending[key]]
                )
            if not item or not item["totalNotes"]:
                problems.append("V2 缺有效谱面")
            elif not notes or notes != item["totalNotes"]:
                problems.append("音符数不符")
            if key[0] == 900:
                problems.append("V2 排除曲")
            result.append(
                dict(
                    id=key[0],
                    level=level,
                    title=song["title"],
                    jp=song["titleJa"],
                    cn=meta["cnAvailable"],
                    stars=meta["stars"],
                    notes=notes,
                    vNotes=item["totalNotes"] if item else None,
                    raw=raw,
                    legal=nearest_legal_constant(raw) if raw is not None else None,
                    added=key in new,
                    constants=constants,
                    reason=" · ".join(problems),
                )
            )
    ids = {(r["id"], r["level"]) for r in result}
    if (
        not set(charts) <= ids
        or not {
            (int(s), l) for s, d in data.items() for l, t in LEVEL.items() if t in d
        }
        <= ids
    ):
        raise ValueError("Chart missing from the identity catalog")
    matched = [r for r in result if not r["reason"]]
    # The two top-100 cutoffs in this release both fall between distinct values.
    order_ai = sorted(matched, key=lambda r: -r["raw"])
    order_v2 = sorted(matched, key=lambda r: -r["constants"][1])

    def keys(rows):
        return {(r["id"], r["level"]) for r in rows}

    summary = {
        "total": len(result),
        "songs": len(songs),
        "ai": sum(r["raw"] is not None for r in result),
        "v2": sum(bool(r["constants"]) for r in result),
        "all": summarize(matched, annotate=True),
        "previous": summarize([r for r in matched if not r["added"]]),
        "added": summarize([r for r in matched if r["added"]]),
        "cn": summarize([r for r in matched if r["cn"]]),
        "single": summarize([r for r in matched if "双打" not in r["title"]]),
        "stars": {
            str(star): summarize([r for r in matched if r["stars"] == star])
            for star in (8, 9, 10)
        },
        "top100Overlap": len(keys(order_ai[:100]) & keys(order_v2[:100])),
        "legal": summarize(matched, "legal"),
        "samples": {str(a): summarize(matched, a) for a in CHECKPOINTS},
        "missing": dict(Counter(r["reason"] for r in result if r["reason"])),
    }
    return result, summary


def chart_data(rows):
    """Store only the shared precision grid and rounded display values.

    Rank using full-precision scores before rounding. At every precision,
    use exactly the same charts and ties as in the aggregate comparison.
    """
    matched = [r for r in rows if not r["reason"]]
    by_constant = {
        c: [calc_rating(c, a) for a in ACCURACIES]
        for c in sorted({r["legal"] for r in rows if r["legal"] is not None})
    }
    for r in matched:
        r["gap"] = []
        r["v2"] = []
    for i, a in enumerate(ACCURACIES):
        ai = percentiles([by_constant[r["legal"]][i] for r in matched])
        scores = [v2_rating(r["constants"], a) for r in matched]
        for r, x, y, score in zip(matched, ai, percentiles(scores), scores):
            r["gap"].append(round(x - y, 3))
            r["v2"].append(round(score, 5))
    return {
        str(float(c)): [round(v, 5) for v in scores]
        for c, scores in by_constant.items()
    }


def export(raw, output):
    rows, summary = compare(json.loads(raw))
    meta = {
        "source": SOURCE,
        "sourceSha256": hashlib.sha256(raw).hexdigest(),
        "algorithm": ALGORITHM,
        "chartsSha256": hashlib.sha256(
            (ROOT / "resource/charts.v1.json.gz").read_bytes()
        ).hexdigest(),
        "summary": summary,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            [
                "ID",
                "谱面",
                "曲名",
                "日文名",
                "国服当前开放",
                "星级",
                "本地音符",
                "V2音符",
                "AI来源",
                "AI连续定数",
                "AI落档",
                "V2子1",
                "V2主定数",
                "V2子2",
                "AI百分位",
                "V2百分位",
                "AI减V2百分位",
                "缺项原因",
            ]
            + [f"{a}% {m}" for a in CHECKPOINTS for m in ("AI R2", "OurTaiko V2")]
        )
        for r in rows:

            def title(t):
                return (
                    "'" + t if t and t.lstrip().startswith(("=", "+", "-", "@")) else t
                )

            kind = ("新增" if r["added"] else "原有") if r["raw"] is not None else None
            values = []
            for a in CHECKPOINTS:
                values.extend(
                    [
                        round(calc_rating(r["legal"], a / 100), 6) if kind else None,
                        round(v2_rating(r["constants"], a / 100), 6)
                        if r["constants"] and r["vNotes"] and r["id"] != 900
                        else None,
                    ]
                )
            writer.writerow(
                [
                    r["id"],
                    "鬼" if r["level"] == 4 else "里",
                    title(r["title"]),
                    title(r["jp"]),
                    "是" if r["cn"] else "否",
                    r["stars"],
                    r["notes"],
                    r["vNotes"],
                    kind,
                    r["raw"],
                    r["legal"],
                    *(r["constants"] or [None] * 3),
                    r.get("rankAI"),
                    r.get("rankV2"),
                    r.get("delta"),
                    r["reason"],
                    *values,
                ]
            )
    template = Path(__file__).with_name("ourtaiko_report.html")
    ratings = chart_data(rows)
    data = json.dumps(
        dict(**meta, rows=rows, ratings=ratings),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    output.with_suffix(".html").write_text(
        template.read_text("utf-8").replace("__REPORT__", data.replace("<", "\\u003c")),
        "utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gugu", type=Path)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "docs/ourtaiko-v2-2026-12-27"
    )
    args = parser.parse_args()
    export(args.gugu.read_bytes(), args.output)
