"""Build a separate v2 training set from bundled single-player charts and V1 labels.

Use the original trainer in a local Taiko Trace checkout. Never replace the August
weights or use OurTaiko V2, player scores or old AI predictions as supervision.
"""

import argparse
import gzip
import io
import json
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from scripts.backfill_cn_constants import encoded, sha


def inputs(chart, stars):
    return {
        **chart.features,
        "star_level": float(stars),
        "course_is_edit": float(chart.course == "edit"),
    }


def training_set(resource):
    from ml.build_dataset import LABELS
    from taiko_model.parsers import get_parser

    spec, parse = get_parser("v4")
    raw = (resource / "charts.v1.json.gz").read_bytes()
    charts = {(c["id"], c["level"]): c for c in json.loads(gzip.decompress(raw))}
    release = json.loads((resource / "chart_library.release.json").read_bytes())
    package = resource / release["archiveFile"]
    if (
        sha(raw) != release["chartsSha256"]
        or sha(package.read_bytes()) != release["archiveSha256"]
    ):
        raise ValueError("Mismatched baseline library")
    prefix = f"chart_library/versions/{release['buildId']}/"
    rows = []
    with zipfile.ZipFile(package) as library, tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        db = directory / "analysis.sqlite3"
        db.write_bytes(library.read(prefix + db.name))
        manifest = json.loads(library.read(prefix + "manifest.json"))
        hashes = json.loads(library.read(prefix + "sources.json"))
        with (
            closing(sqlite3.connect(db)) as conn,
            zipfile.ZipFile(io.BytesIO(library.read(prefix + "tja.zip"))) as archive,
        ):
            bindings = conn.execute(
                "SELECT song_id,b.level,relative_path FROM bindings b JOIN catalog USING(key) ORDER BY song_id,b.level"
            )
            path = directory / "source.tja"
            for sid, level, relative in bindings:
                chart = charts.get((sid, level))
                if (
                    not chart
                    or not chart["public"]
                    or not chart["feature"]
                    or "双打" in chart["title"]
                ):
                    continue
                source = archive.read(relative)
                if sha(source) != hashes[relative]:
                    raise ValueError(relative)
                path.write_bytes(source)
                course = "oni" if level == 4 else "edit"
                candidates = [c for c in parse(path, directory) if c.course == course]
                if (
                    len(candidates) != 1
                    or candidates[0].total_notes != chart["totalNotes"]
                ):
                    raise ValueError(
                        f"Ambiguous source or note count mismatch: {sid}/{level}"
                    )
                item = candidates[0]
                if not item.level or "双打" in item.title_ja or "Souuchi" in relative:
                    continue
                rows.append(
                    {
                        "songNo": sid,
                        "level": level,
                        "group": item.fingerprint,
                        "features": inputs(item, item.level),
                        "labels": {
                            name: float(chart["public"][name]) for name in LABELS
                        },
                    }
                )
    names = sorted(rows[0]["features"])
    if not all(sorted(row["features"]) == names for row in rows):
        raise ValueError("Mixed feature contracts")
    return {
        "schemaVersion": 1,
        "parserId": spec.id,
        "parserVersion": spec.version,
        "featureContract": spec.feature_contract,
        "featureNames": names,
        "eseRevision": manifest["eseRevision"],
        "librarySha256": release["archiveSha256"],
        "ratingSourceSha256": sha(raw),
        "labelNames": list(LABELS),
        "rows": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--model-root", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.model_root.resolve()))
    dataset = training_set(args.baseline / "resource")
    output = args.model_root / "ml/artifacts/rtlink"
    output.mkdir(parents=True, exist_ok=True)
    (output / "profile-dataset.v1.json").write_bytes(encoded(dataset))
    print(len(dataset["rows"]), "verified labeled charts")
