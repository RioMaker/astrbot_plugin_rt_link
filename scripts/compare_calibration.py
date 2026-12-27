"""Build offline before/after curves against the exact V2 snapshot of v0.23.26."""

import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path

from rating import calc_rating, calc_rating_baseline, nearest_legal_constant
from rating_calibration import calibration
from scripts.compare_ourtaiko_v2 import ALGORITHM, ROOT, SOURCE, percentiles, v2_rating
from storage import load_charts

BASE = ROOT / "docs/ourtaiko-v2-2026-12-27.html"
BASE_SHA = "98b80774fa8612dc947c07e830b4fe50c00b8191cd8547eca0df629ba5153fc3"
OUTPUT = ROOT / "docs/rating-calibration-2026-12-27"
ACCURACIES = tuple(n / 1000 for n in range(950, 1001))
CHECKS = (0, 25, 30, 40, 45, 49, 50)


def ranks(values, reference):
    x, y = percentiles(values), percentiles(reference)
    delta = [a - b for a, b in zip(x, y)]
    distances = list(map(abs, delta))
    return delta, {
        "rho": round(statistics.correlation(x, y), 6),
        "mae": round(statistics.fmean(distances), 5),
        "median": round(statistics.median(distances), 5),
        "over10": sum(v > 10 + 1e-8 for v in distances),
        "over20": sum(v > 20 + 1e-8 for v in distances),
    }


def progress(series):
    lo, hi = series[0], series[-1]
    if hi <= lo:
        raise ValueError("Non-increasing high-precision segment")
    return [(v - lo) * 100 / (hi - lo) for v in series]


def distances(curves):
    ref = curves[-1]
    return [[abs(a - b) for a, b in zip(line, ref)] for line in curves[:-1]]


def mean_series(matrices):
    return [
        [round(statistics.fmean(point), 5) for point in zip(*lines)]
        for lines in zip(*matrices)
    ]


def scope(rows, name):
    reference = [r["constants"][1] for r in rows]
    stats = []
    for field in ("raw", "new"):
        diff, summary = ranks([r[field] for r in rows], reference)
        stats.append(summary)
        for row, d in zip(rows, diff):
            row.setdefault("rank", {}).setdefault(name, []).append(round(d, 6))
    scores = list(zip(*(r["curves"] for r in rows)))
    values = [list(zip(*version)) for version in scores]
    series = {
        "progress": mean_series(r["progressErrors"] for r in rows),
        "fraction": mean_series(r["fractionErrors"] for r in rows),
    }
    # Report rating ranks separately from the shape of the scoring function.
    for i in (0, 2):
        gaps, points = zip(
            *(ranks(value, ref) for value, ref in zip(values[i], values[-1]))
        )
        for row, line in zip(rows, zip(*gaps)):
            # Twice the rank difference is an integer, even for midrank ties.
            # The browser can recover exact percentiles without re-sorting
            # rounded V2 or RT values, which would introduce artificial ties.
            row.setdefault("scoreRanks", {}).setdefault(name, []).append(
                [round(value * (len(rows) - 1) / 50) for value in line]
            )
        for metric in ("mae", "rho", "over10", "over20"):
            series.setdefault(metric, []).append([p[metric] for p in points])
    return {
        "n": len(rows),
        "songs": len({r["id"] for r in rows}),
        "constants": stats,
        "means": {
            k: [round(statistics.fmean(line[1:-1]), 5) for line in series[k]]
            for k in ("progress", "fraction")
        },
        "series": series,
    }


def original_snapshot():
    """Use the exact, unrounded input constants from the frozen v0.23.26 report."""
    raw = BASE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != BASE_SHA:
        raise ValueError("The original v0.23.26 report has changed")
    return json.loads(raw.split(b'id="payload">', 1)[1].split(b"</script>", 1)[0])


def build():
    base = original_snapshot()
    model = calibration()
    if (
        base["sourceSha256"] != model["v2Sha256"]
        or base["chartsSha256"] != model["chartsSha256"]
    ):
        raise ValueError("Different chart or V2 snapshots")
    path = ROOT / "resource/charts.v1.json.gz"
    current = load_charts(path)
    validation = {tuple(k) for k in model["validation"]}
    updated = {(r["id"], r["level"]) for r in model["charts"]}
    rows = []
    lookup = {}
    for original in base["rows"]:
        r = {
            k: original[k]
            for k in (
                "id",
                "level",
                "title",
                "jp",
                "stars",
                "cn",
                "notes",
                "raw",
                "legal",
                "constants",
                "reason",
            )
        }
        key = r["id"], r["level"]
        value = (current.get(key, {}).get("feature") or {}).get("aiConstant")
        r.update(
            new=value,
            after=nearest_legal_constant(value) if value is not None else None,
            held=key in validation,
            adjusted=key in updated,
        )
        rows.append(r)
        if r["reason"]:
            continue
        for c in (r["legal"], r["after"]):
            if c not in lookup:
                lookup[c] = [
                    [fn(c, a) for a in ACCURACIES]
                    for fn in (calc_rating_baseline, calc_rating)
                ]
        v2 = [v2_rating(r["constants"], a) for a in ACCURACIES]
        # Before, constants only, full update, V2. Never round before ranking.
        curves = [
            lookup[r["legal"]][0],
            lookup[r["after"]][0],
            lookup[r["after"]][1],
            v2,
        ]
        r["curves"] = curves
        r["progressErrors"] = distances([progress(line) for line in curves])
        r["fractionErrors"] = distances(
            [[v * 100 / line[-1] for v in line] for line in curves]
        )
        r["v2"] = [round(v, 8) for v in v2]
    paired = [r for r in rows if not r["reason"]]
    groups = {
        "nine": [r for r in paired if r["stars"] == 9],
        "all": paired,
        "holdNine": [r for r in paired if r["stars"] == 9 and r["held"]],
        "hold": [r for r in paired if r["held"]],
    }
    summaries = {name: scope(items, name) for name, items in groups.items()}
    for r in paired:
        r["shape"] = [
            round(statistics.fmean(line[1:-1]), 5) for line in r.pop("progressErrors")
        ]
        del r["fractionErrors"], r["curves"]
    return {
        "scopes": summaries,
        "rows": rows,
        "ai": {
            str(float(c)): [[round(x, 8) for x in line] for line in pair]
            for c, pair in lookup.items()
        },
        "algorithm": ALGORITHM,
        "source": SOURCE,
        "sourceSha256": model["v2Sha256"],
        "calibrationSha256": hashlib.sha256(
            (ROOT / "resource/rating_calibration.v1.json").read_bytes()
        ).hexdigest(),
    }


def export_csv(data, path):
    def text(s):
        return "'" + s if s and s.lstrip().startswith(("=", "+", "-", "@")) else s

    def yn(flag):
        return "是" if flag else "否"

    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            [
                "ID",
                "曲名",
                "日文名",
                "谱面",
                "星级",
                "国服在架",
                "音符数",
                "校准定数",
                "独立留出",
                "原AI",
                "新AI",
                "原落档",
                "新落档",
                "V2子1",
                "V2主定数",
                "V2子2",
                "全库偏差前",
                "全库偏差后",
                "九星内偏差前",
                "九星内偏差后",
                "区间曲线平均绝对偏差前",
                "只改定数",
                "区间曲线平均绝对偏差后",
                "未配对原因",
            ]
            + [
                f"{ACCURACIES[i] * 100:g}% {m}"
                for i in CHECKS
                for m in ("原RT", "只改定数RT", "新RT", "V2")
            ]
        )
        for r in data["rows"]:
            scores = []
            for i in CHECKS:
                a = ACCURACIES[i]
                scores.extend(
                    [
                        round(fn(c, a), 6) if c is not None else None
                        for fn, c in (
                            (calc_rating_baseline, r["legal"]),
                            (calc_rating_baseline, r["after"]),
                            (calc_rating, r["after"]),
                        )
                    ]
                )
                scores.append(round(r["v2"][i], 6) if not r["reason"] else None)
            rank = r.get("rank", {})
            writer.writerow(
                [
                    r["id"],
                    text(r["title"]),
                    text(r["jp"]),
                    "鬼" if r["level"] == 4 else "里",
                    r["stars"],
                    yn(r["cn"]),
                    r["notes"],
                    yn(r["adjusted"]),
                    yn(r["held"]),
                    r["raw"],
                    r["new"],
                    r["legal"],
                    r["after"],
                    *(r["constants"] or [None] * 3),
                    *rank.get("all", [None] * 2),
                    *rank.get("nine", [None] * 2),
                    *r.get("shape", [None] * 3),
                    r["reason"],
                    *scores,
                ]
            )


def export(data, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).with_name("calibration_report.html").read_text("utf-8")
    encoded = json.dumps(
        data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    output.with_suffix(".html").write_text(
        template.replace("__DATA__", encoded.replace("<", "\\u003c")), "utf-8"
    )
    export_csv(data, output.with_suffix(".csv"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    export(build(), args.output)
