"""Offline calibration for RTLink v0.23.27. No player records or runtime ML.

Rebuild with the pinned v4 parser and bundled, checksum-verified chart library.
Fold 0 never participates in fitting either the constants or the high-end curve.
The other four groups receive out-of-fold predictions for their own songs.
"""

import argparse
import gzip
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

import numpy as np
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.preprocessing import StandardScaler

from rating import (
    CONSTANT_TO_X,
    DUPLICATE_GROUPS,
    calc_rating_baseline,
    nearest_legal_constant,
)
from rating_calibration import VERSION
from scripts.compare_calibration import original_snapshot
from scripts.compare_ourtaiko_v2 import LEVEL, ROOT, compare, v2_rating
from scripts.train_rating_supplement import inputs

RES = ROOT / "resource"
GRID = np.arange(951, 1001) / 1000
CONSTANTS = np.array([float(k) for k, _ in CONSTANT_TO_X])
SOURCE_SHA = "8ecc94561186227ebf8c1b762a63e0ebde204ba8dad1ef05deaca234866259b4"
DESIGN_SHA = "6374588ee4e425e3df24c2a98044df520e65a5646601990e67b81b81819c24ee"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def key(r):
    return r["id"], r["level"]


def read_gz(name):
    return json.loads(gzip.decompress((RES / name).read_bytes()))


def group_folds(rows):
    """Merge all difficulties of a song, duplicate IDs and identical fingerprints."""
    groups = {r["id"]: r["id"] for r in rows}

    def union(a, b):
        low, high = sorted((groups[a], groups[b]))
        if low != high:
            for sid, group in groups.items():
                if group == high:
                    groups[sid] = low

    for pairs in DUPLICATE_GROUPS:
        for sid, _ in pairs[1:]:
            union(pairs[0][0], sid)
    fingerprints = {}
    for r in read_gz("profile_configurations.provenance.json.gz"):
        union(r["id"], fingerprints.setdefault(r["fingerprint"], r["id"]))
    return np.array(
        [
            int(digest(f"rtlink-calibration-v1/{groups[r['id']]}".encode()), 16) % 5
            for r in rows
        ]
    )


def extract_inputs(rows, model_root):
    sys.path.insert(0, str(model_root.resolve()))
    from taiko_model.parsers import get_parser

    _, parse = get_parser("v4")
    release = json.loads((RES / "chart_library.release.json").read_bytes())
    archive = (RES / release["archiveFile"]).read_bytes()
    if digest(archive) != release["archiveSha256"]:
        raise ValueError("Chart library digest mismatch")
    prefix = f"chart_library/versions/{release['buildId']}/"
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(z.read(prefix + "analysis.sqlite3"))
            paths = {
                (sid, level): path
                for sid, level, path in db.execute(
                    "SELECT song_id,b.level,relative_path FROM bindings b JOIN catalog USING(key)"
                )
            }
        payload = z.read(prefix + "tja.zip")
    result = {}
    with (
        zipfile.ZipFile(io.BytesIO(payload)) as tja,
        tempfile.TemporaryDirectory() as tmp,
    ):
        path = Path(tmp) / "sample.tja"
        for r in rows:
            if r["stars"] != 9 or "双打" in r["title"]:
                continue
            path.write_bytes(tja.read(paths[key(r)]))
            (chart,) = [
                c
                for c in parse(path, path.parent)
                if c.course == LEVEL[r["level"]] and c.total_notes == r["notes"]
            ]
            result[f"{r['id']}|{r['level']}"] = inputs(chart, 9)
    return result


def design(rows, extracted):
    charts = {key(r): r for r in read_gz("charts.v1.json.gz")}
    names = sorted(next(iter(extracted.values())))
    if len(names) != 439:
        raise ValueError("Unexpected v4 input schema")
    matrix = []
    for r in rows:
        f = charts[key(r)]["feature"]
        vector = [r["raw"], r["notes"], int(r["level"] == 5)]
        for group in (f["specializations"], f["proportions"]):
            vector.extend(group[k] for k in sorted(group))
        if r["stars"] == 9 and "双打" not in r["title"]:
            chart = extracted[f"{r['id']}|{r['level']}"]
            if sorted(chart) != names:
                raise ValueError(f"Feature schema mismatch for {key(r)}")
            vector.extend(chart[k] for k in names)
        else:
            vector.extend([0.0] * len(names))
        matrix.append(vector)
    return np.asarray(matrix, dtype=float)


def fit_constants(rows, features, development, folds):
    raw = np.array([r["raw"] for r in rows])
    eligible = np.array([r["stars"] == 9 and "双打" not in r["title"] for r in rows])
    dev = development & eligible
    output = raw.copy()
    for fold in (1, 2, 3, 4, None):
        fit = dev if fold is None else dev & (folds != fold)
        predict = eligible & ~dev if fold is None else dev & (folds == fold)
        x = np.clip(StandardScaler().fit(features[fit]).transform(features), -3, 3)
        # Predict V2's two anchors separately and restore the prior AI scale.
        estimates = []
        for target in (1, 2):
            y = np.array([r["constants"][target] for r, used in zip(rows, fit) if used])
            regressor = HistGradientBoostingRegressor(
                l2_regularization=10,
                max_leaf_nodes=8,
                min_samples_leaf=15,
                max_iter=80,
                random_state=27,
                early_stopping=False,
            )
            result = regressor.fit(x[fit], y).predict(x)
            z = (result - result[fit].mean()) / result[fit].std()
            mapped = raw[fit].mean() + raw[fit].std() * z
            estimates.append(raw + np.clip(mapped - raw, -0.35, 0.35))
        output[predict] = np.round(
            (0.6 * estimates[0] + 0.4 * estimates[1])[predict], 4
        )
    return output


def fit_curve(rows, new, development):
    """Robust fixed-constant curve fit. No per-chart correction at runtime."""
    c = np.array([nearest_legal_constant(value) for value in new[development]])
    v2 = [r["constants"] for r, used in zip(rows, development) if used]
    v95 = np.array([v2_rating(v, 0.95) for v in v2])
    target = np.array([[v2_rating(v, a) for v in v2] for a in GRID])
    if np.any(target[-1] <= v95):
        raise ValueError("Non-increasing reference curve")
    a95 = np.array([calc_rating_baseline(k, 0.95) for k in c])
    p = (np.array([[calc_rating_baseline(k, a) for k in c] for a in GRID]) - a95) / (
        c - a95
    )
    q = (target - v95) / (target[-1] - v95)
    relative = (c * target / target[-1] - a95) / (c - a95)
    # Minimize absolute deviation from interval progress (75%) and fraction
    # of each algorithm's full-good score (25%), on the same progress scale.
    basis = p * (1 - p)
    residual = (np.c_[q, relative] - np.tile(p, (1, 2))) / np.maximum(
        1e-8, np.tile(basis, (1, 2))
    )
    weight = np.c_[0.75 * basis, 0.25 * basis]
    result = []
    for constant in CONSTANTS:
        kernel = np.tile(np.maximum(1 - abs(c - constant) / 0.21, 0.0), 2)
        mask = kernel > 0
        if not mask.any():
            result.append(0.0)
            continue
        weights = (weight * kernel)[:, mask].ravel()
        values = residual[:, mask].ravel()
        indices = np.argsort(values)
        cumulative = np.cumsum(weights[indices])
        median = values[indices[np.searchsorted(cumulative, cumulative[-1] / 2)]]
        coefficient = median * cumulative[-1] / (cumulative[-1] + 45)
        # p*(1-p) <= 1/4, and |coefficient| < 1 keeps the derivative positive.
        limit = min(0.55, 0.8 / (constant - calc_rating_baseline(constant, 0.95)))
        limit = np.floor(limit * 100000) / 100000
        result.append(float(np.round(np.clip(coefficient, -limit, limit), 5)))
    return result


def fit(source, model_root, feature_file=None):
    snapshot = original_snapshot()
    if snapshot["chartsSha256"] != digest((RES / "charts.v1.json.gz").read_bytes()):
        raise ValueError("Use the v0.23.26 base catalog")
    if snapshot["sourceSha256"] != SOURCE_SHA:
        raise ValueError("Use the same V2 snapshot as the original report")
    if source is None:
        records = snapshot["rows"]
    else:
        if digest(source) != SOURCE_SHA:
            raise ValueError("Use the same V2 snapshot as the original report")
        records, _ = compare(json.loads(source))
    rows = [r for r in records if r["raw"] is not None]
    folds = group_folds(rows)
    development = (folds != 0) & np.array(
        [not r["reason"] and "双打" not in r["title"] for r in rows]
    )
    if feature_file and feature_file.exists():
        extracted = json.loads(feature_file.read_bytes())
    else:
        extracted = extract_inputs(rows, model_root)
        if feature_file:
            feature_file.write_text(
                json.dumps(extracted, allow_nan=False), encoding="utf-8"
            )
    matrix = design(rows, extracted)
    design_sha = digest(matrix.astype("<f8").tobytes())
    if design_sha != DESIGN_SHA:
        raise ValueError(
            "Feature matrix mismatch. Check the parser revision and feature cache."
        )
    new = fit_constants(rows, matrix, development, folds)
    slopes = fit_curve(rows, new, development)
    return {
        "schemaVersion": 1,
        "version": VERSION,
        "baseline": "v0.23.26",
        "chartsSha256": digest((RES / "charts.v1.json.gz").read_bytes()),
        "v2Sha256": SOURCE_SHA,
        "parserRevision": json.loads(
            (ROOT / "scripts/data/rating_supplement.json").read_bytes()
        )["modelRevision"],
        "designSha256": design_sha,
        "numpy": np.__version__,
        "scikitLearn": sklearn.__version__,
        "coefficients": dict(zip([str(float(c)) for c in CONSTANTS], slopes)),
        "charts": [
            {
                "id": r["id"],
                "level": r["level"],
                "notes": r["notes"],
                "base": r["raw"],
                "calibrated": float(value),
                "fold": int(f),
            }
            for r, value, f in zip(rows, new, folds)
            if r["stars"] == 9 and "双打" not in r["title"]
        ],
        "validation": [
            list(key(r))
            for r, f in zip(rows, folds)
            if f == 0 and not r["reason"] and "双打" not in r["title"]
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "snapshot",
        type=Path,
        nargs="?",
        help="Raw V2 snapshot, defaults to the archived report",
    )
    parser.add_argument("--model-root", type=Path, required=True)
    parser.add_argument("--feature-cache", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = fit(
        args.snapshot.read_bytes() if args.snapshot else None,
        args.model_root,
        args.feature_cache,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", "utf8"
    )
    print(len(result["charts"]), "calibrated", len(result["validation"]), "held out")
