"""Apply the reviewed v2 supplement and refresh V1 references and public metadata.

Run from the plugin root, against an untouched copy of the previous release.
All model and training dependencies are offline maintenance dependencies only.
"""

import argparse
import gzip
import io
import json
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from functools import partial
from pathlib import Path

from rating import CONSTANT_TO_X_DICT
from scripts.backfill_cn_constants import (
    build_library,
    encoded,
    publish,
    sha,
    write_json,
    write_gz,
)
from scripts.build_charts import KEEP_PUBLIC
from scripts.build_score_rank import build_index, match
from scripts.build_song_names import build, read
from score_rank import song_unit
from song_alias import normalize

ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "scripts/data/rating_supplement.json"
NAMES = ROOT / "scripts/data/song_names.json"
RESOURCE = ROOT / "resource"


class Snapshot:
    def __init__(self, root):
        self.root = root

    def read(self, filename):
        return (self.root / filename).read_bytes()


def load_model(root, proof):
    import joblib
    from ml.export_deploy import validate_model

    artifacts = root / "ml/artifacts/rtlink"
    dataset = (artifacts / "profile-dataset.v1.json").read_bytes()
    model = (artifacts / "feature-profile-model.v2.joblib").read_bytes()
    if (
        sha(model) != proof["training"]["modelSha256"]
        or sha(dataset) != proof["training"]["datasetSha256"]
    ):
        raise ValueError("Unreviewed model or training dataset")
    bundle = joblib.load(io.BytesIO(model))
    validate_model(bundle, json.loads(dataset), sha(dataset))
    if bundle["modelVersion"] != "v2" or bundle["parserVersion"] != 4:
        raise ValueError("Unexpected model or parser")
    return bundle


def verified_inputs(baseline, directory, ese, proof, songs):
    from taiko_model.parsers import get_parser

    _, parse4 = get_parser("v4")
    _, parse5 = get_parser("v5")
    library = baseline.read("resource/chart-library-20261014.zip")
    if sha(library) != proof["librarySha256"]:
        raise ValueError("Wrong analysis archive")
    with zipfile.ZipFile(io.BytesIO(library)) as package:
        prefix = (
            "chart_library/versions/"
            + json.loads(package.read("chart_library/current.json"))["buildId"]
        )
        archive = package.read(prefix + "/tja.zip")
    sources = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        for row in proof["charts"]:
            sid, level, course = row["id"], row["level"], row["course"]
            meta = songs[str(sid)]["levels"][str(level)]
            key = (sid, level)
            if (
                key in sources
                or {4: "oni", 5: "edit"}.get(level) != course
                or "双打" in songs[str(sid)]["title"]
                or meta["totalNotes"] != row["totalNotes"]
                or meta["stars"] != row["stars"]
            ):
                raise ValueError(f"Wrong identity: {key}")
            relative = Path(row["path"])
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or relative.suffix.lower() != ".tja"
            ):
                raise ValueError("Unsafe source path")
            if row["source"] == "library":
                raw = files.read(row["path"])
            else:
                raw = (ese / relative.relative_to("ese-20261222")).read_bytes()
            if sha(raw) != row["sha256"]:
                raise ValueError(f"Source changed: {key}")
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            pair = []
            for parse, fingerprint in [
                (parse4, "fingerprintV4"),
                (parse5, "fingerprintV5"),
            ]:
                (item,) = [c for c in parse(path, directory) if c.course == course]
                if (
                    item.fingerprint != row[fingerprint]
                    or item.total_notes != row["totalNotes"]
                    or item.level != row["stars"]
                ):
                    raise ValueError(f"Wrong chart: {key}")
                pair.append(item)
            sources[key] = (row, *pair)
            if not row["bound"]:
                for name in (item.title, item.title_ja):
                    if name and normalize(name) == normalize(
                        songs[str(sid)]["titleJa"]
                    ):
                        songs[str(sid)]["names"].setdefault(name, ["ese:titleJa"])
    return sources


def references(rows, stats, charts, identities):
    seen = set()
    for row in rows:
        sid = row["id"]
        if sid in seen:
            raise ValueError("Duplicate V1 song")
        seen.add(sid)
        for level, name in [(4, "oni"), (5, "ura")]:
            chart = charts.get((sid, level))
            public = row["constants"].get(name)
            if not chart or not public or not chart.get("feature"):
                continue
            if chart["totalNotes"] != public["totalNotes"]:
                stats["differentNotes"] += 1
                continue
            if normalize(row["title"]) not in {
                normalize(n) for n in identities[str(sid)]["names"]
            }:
                # Copies with different vocalists must not be reconciled on base title alone.
                stats["differentTitle"] += 1
                continue
            if (
                public["constant"] not in CONSTANT_TO_X_DICT
                or min(public["avgDensity"], public["instDensity"]) <= 0
            ):
                raise ValueError(f"Invalid reference: {sid}/{level}")
            if chart["public"] is None:
                stats["added"] += 1
            elif public["constant"] != chart["public"]["constant"]:
                stats["changed"] += 1
            else:
                stats["same"] += 1
            chart["public"] = {k: public[k] for k in KEEP_PUBLIC}
    for (sid, _), chart in charts.items():
        song = identities[str(sid)]
        if song["cnStatus"] == "current":
            chart["title"] = song["title"]


def update_thresholds(baseline, snapshot, charts, identities):
    """Merge reviewed numeric wiki rows. Keep old thresholds on partial coverage."""
    payload = json.loads(
        gzip.decompress(baseline.read("resource/score_rank.v1.json.gz"))
    )
    songs = payload["songs"]
    old = len(songs)
    entries = [json.loads(line) for line in snapshot.read_bytes().splitlines()]
    index = build_index(
        [
            dict(
                id=int(sid),
                level=int(level),
                title=row["title"],
                titleJa=row["titleJa"],
            )
            for sid, row in identities["songs"].items()
            for level in row["levels"]
            if level in ("4", "5")
        ]
    )
    candidates, stats = match(entries, index)
    rolls = read(RESOURCE / "rolls.v1.json.gz")["songs"]
    counts = Counter()
    for key, rank in sorted(candidates.items()):
        chart = charts.get(tuple(map(int, key.split("|"))))
        if not chart:
            continue
        if rank["top"] != rank["ceiling"] + 100 * rank["rolls"]:
            raise ValueError(f"Unreviewed threshold: {key}")
        if key in songs:
            prior = songs[key]
            if prior["ceiling"] != rank["ceiling"] or prior["top"] not in (
                prior["ceiling"],
                rank["top"],
            ):
                raise ValueError(f"Conflicting threshold: {key}")
            counts["confirmed" if prior == rank else "updated"] += 1
        else:
            notes = chart["totalNotes"]
            roll = rolls.get(key)
            if (
                "双打" in chart["title"]
                or not song_unit(rank, notes)[2]
                or (roll and bool(rank["rolls"]) != bool(roll["rolls"]))
                or (
                    roll
                    and (rank["ceiling"] - 100 * roll["balloonHits"]) % (notes * 10)
                )
            ):
                counts["unverified"] += 1
                continue
            counts["added"] += 1
        songs[key] = rank

    # Some previous max values were wiki footnotes. Preserve the published minimum.
    for rank in songs.values():
        if "topMax" not in rank and "rollsMax" not in rank:
            continue
        if (
            rank.get("rollsMax", 0) <= (rank["rolls"] or 0)
            or rank.get("topMax") != rank["ceiling"] + 100 * rank["rollsMax"]
        ):
            rank.pop("topMax", None)
            rank.pop("rollsMax", None)
            counts["invalidLegacyRangesRemoved"] += 1
    if not set(songs) <= {f"{s}|{l}" for s, l in charts}:
        raise ValueError("Threshold without a chart")
    payload["data_version"] = identities["dataVersion"]
    meta = write_gz(RESOURCE / "score_rank.v1.json.gz", payload)
    info = json.loads(baseline.read("resource/score_rank.manifest.json"))
    info.update(
        dataVersion=identities["dataVersion"],
        catalogCharts=len(charts),
        matchedSongs=len(songs),
        coverageRatio=round(len(songs) / len(charts), 4),
        wikiEntries=len(entries),
        unmatchedWikiEntries=stats["missing"],
        ambiguousEntries=stats["ambiguous"],
        songsWithSpeed=sum(bool(r.get("speed")) for r in songs.values()),
        **meta,
    )
    info["refresh"] = {
        "baseline": old,
        **counts,
        "unconfirmedLegacy": old - counts["updated"] - counts["confirmed"],
        "tables": dict(Counter(e["page"] for e in entries)),
    }
    write_json(RESOURCE / "score_rank.manifest.json", info)
    return info["refresh"]


def manifest(proof, identities, charts, stats, thresholds):
    added = {(row["id"], row["level"]) for row in proof["charts"]}
    previous = [
        [sid, l, r["feature"]]
        for (sid, l), r in sorted(charts.items())
        if r.get("feature") and (sid, l) not in added
    ]
    if sha(encoded(previous)) != proof["baselineFeaturesSha256"]:
        raise ValueError("Existing AI features changed")
    songs = identities["songs"]
    cn = {
        (int(s), int(l))
        for s, r in songs.items()
        for l, meta in r["levels"].items()
        if l in ("4", "5") and meta["cnAvailable"]
    }
    current = {h for h, r in charts.items() if r.get("feature")}
    paths = sorted([*RESOURCE.glob("*.json.gz"), *RESOURCE.glob("*.zip")])
    write_json(
        RESOURCE / "data_refresh.manifest.json",
        {
            "schemaVersion": 1,
            "dataVersion": proof["version"],
            "runId": proof["buildId"],
            "baselineCommit": proof["baselineCommit"],
            "baselineChartsSha256": proof["baselineChartsSha256"],
            "primaryRating": {
                "modelId": read(RESOURCE / "charts.manifest.json")["modelId"],
                "retrained": False,
                "existingFeaturesPreserved": len(previous),
                "addedFeatures": len(proof["charts"]),
                "supplementModelId": proof["supplementModelId"],
                "supplementModelSha256": proof["training"]["modelSha256"],
            },
            "summary": {
                "songs": len(songs),
                "cnSongs": sum(r["cnStatus"] == "current" for r in songs.values()),
                "cnCharts": len(cn),
                "cnMissingAI": len(cn - current),
                "ratedCharts": len(current),
                "pending": dict(Counter(r["reason"] for r in proof["pending"])),
                "v1": dict(stats),
                "scoreRank": thresholds,
            },
            "reviews": [
                "scripts/data/rating_supplement.json",
                "scripts/data/cn_constant_backfill.json",
                "scripts/data/cn_catalog_overrides.json",
                "docs/ourtaiko-v2-2026-12-27.md",
            ],
            "resourcesSha256": {p.name: sha(p.read_bytes()) for p in paths},
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in (
        "baseline",
        "model-root",
        "ese",
        "sakura",
        "kinoko",
        "references",
        "score-entries",
    ):
        parser.add_argument("--" + arg, required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.model_root.resolve()))
    baseline = Snapshot(args.baseline)
    proof = read(REVIEW)
    for name, path in {
        "sakura.json": args.sakura,
        "kinoko.json": args.kinoko,
        "scores.ndjson": args.score_entries,
        "baseline/resource/score_rank.v1.json.gz": args.baseline
        / "resource/score_rank.v1.json.gz",
        "baseline/scripts/data/song_names.json": args.baseline
        / "scripts/data/song_names.json",
    }.items():
        if sha(path.read_bytes()) != proof["snapshotSha256"][name]:
            raise ValueError(f"Wrong snapshot: {name}")
    raw = baseline.read("resource/charts.v1.json.gz")
    if (
        sha(raw) != proof["baselineChartsSha256"]
        or sha(args.references.read_bytes()) != proof["references"]["sha256"]
    ):
        raise ValueError("Wrong baseline or V1 references")
    before = {(r["id"], r["level"]): r for r in json.loads(gzip.decompress(raw))}
    bundle = load_model(args.model_root, proof)
    identities = build(
        args.sakura,
        args.kinoko,
        previous=args.baseline / "scripts/data/song_names.json",
        resource=args.baseline / "resource",
    )
    stats = Counter()
    with tempfile.TemporaryDirectory(prefix="rtlink-refresh-") as temp:
        directory = Path(temp)
        sources = verified_inputs(
            baseline, directory, args.ese, proof, identities["songs"]
        )
        print(f"Verified {len(sources)} additional charts", flush=True)
        write_json(NAMES, identities)
        charts, audit = publish(
            baseline,
            sources,
            directory,
            bundle,
            before,
            proof,
            REVIEW,
            partial(references, read(args.references), stats),
        )
        print(f"Rated {len(audit)} additions. V1: {dict(stats)}", flush=True)
        identities["sources"]["rating"]["sha256"] = sha(
            (RESOURCE / "charts.v1.json.gz").read_bytes()
        )
        identities["sources"]["supplement"] = {
            "url": "scripts/data/rating_supplement.json",
            "sha256": sha(REVIEW.read_bytes()),
            "revision": proof["eseRevision"],
        }
        write_json(NAMES, identities)
        for script in ("build_dan_courses", "build_aliases"):
            subprocess.run(
                [sys.executable, "-m", "scripts." + script], cwd=ROOT, check=True
            )
        build_library(baseline, proof, sources, directory, REVIEW)
        thresholds = update_thresholds(baseline, args.score_entries, charts, identities)
        manifest(proof, identities, charts, stats, thresholds)
    print(f"{len(charts)} charts in library")


if __name__ == "__main__":
    main()
