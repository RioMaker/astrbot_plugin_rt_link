"""Check the shipped release, including the offline chart payload and source identities."""

import csv
import gzip
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

import rating
from profile_data import load_configuration_catalog
from scripts.build_score_rank import build_index, match
from scripts.compare_ourtaiko_v2 import (
    CHECKPOINTS,
    FIELDS,
    LEVEL,
    compare,
    percentiles,
    v2_rating,
)
from storage import load_charts

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "resource"
REVIEW = json.loads((ROOT / "scripts/data/rating_supplement.json").read_bytes())
DOC = ROOT / "docs/ourtaiko-v2-2026-12-27"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_previous_ai_features_unchanged_and_pending_unrated():
    charts = load_charts(RES / "charts.v1.json.gz", calibrated=False)
    added = {(r["id"], r["level"]) for r in REVIEW["charts"]}
    preserved = [
        [s, l, r["feature"]]
        for (s, l), r in sorted(charts.items())
        if r.get("feature") and (s, l) not in added
    ]
    assert len(preserved) == 1413
    raw = json.dumps(preserved, ensure_ascii=False, separators=(",", ":")).encode()
    assert (
        digest(raw)
        == REVIEW["baselineFeaturesSha256"]
        == "96b4f4504c32fd6034c94a8d17a6f42faaa4b703e4cf6ef01d5e8d0498798689"
    )
    pending = {(r["id"], r["level"]) for r in REVIEW["pending"]}
    assert len(pending) == 114
    for key in pending:
        assert not charts.get(key, {}).get("feature")
    names = json.loads((ROOT / "scripts/data/song_names.json").read_bytes())["songs"]
    live = {
        (int(sid), int(level))
        for sid, song in names.items()
        for level, meta in song["levels"].items()
        if level in ("4", "5") and meta["cnAvailable"]
    }
    assert len(live) == 1396 and len(live & pending) == 11 and len(live & added) == 26
    assert names["1545"]["titleJa"] == "君はドコ？"
    assert names["23"]["titleJa"] == "さよならクロール"


def test_verified_additions_are_bound_to_packaged_sources_and_rate():
    charts = load_charts(RES / "charts.v1.json.gz")
    config = load_configuration_catalog(charts)
    assert config["available"]
    release = json.loads((RES / "chart_library.release.json").read_bytes())
    prefix = "chart_library/versions/" + release["buildId"] + "/"
    with zipfile.ZipFile(RES / release["archiveFile"]) as archive:
        manifest = json.loads(archive.read(prefix + "manifest.json"))
        assert manifest["supplementalReviewSha256"] == digest(
            (ROOT / "scripts/data/rating_supplement.json").read_bytes()
        )
        assert manifest["supplementalEseRevision"] == REVIEW["eseRevision"]
        assert (manifest["analyses"], manifest["configurationRoutes"]) == (3373, 3709)
        tjas = archive.read(prefix + "tja.zip")
    records = []
    with zipfile.ZipFile(io.BytesIO(tjas)) as sources:
        for row in REVIEW["charts"]:
            key = row["id"], row["level"]
            assert key in config["catalog"]
            assert digest(sources.read(row["path"])) == row["sha256"]
            assert charts[key]["totalNotes"] == row["totalNotes"]
            assert 1 <= charts[key]["feature"]["aiConstant"] <= 11.6
            records.append(
                dict(
                    song_no=key[0],
                    level=key[1],
                    good_cnt=row["totalNotes"],
                    ok_cnt=0,
                    ng_cnt=0,
                )
            )
    result = rating.analyze({"data": {"playedRecords": {"scoreInfo": records}}}, charts)
    assert result["counts"]["featureMatched"] == len(records) == 346
    assert result["counts"]["invalid"] == 0


def test_resources_and_ranges_are_consistent():
    manifest = json.loads((RES / "data_refresh.manifest.json").read_bytes())
    for path, expected in manifest["resourcesSha256"].items():
        assert digest((RES / path).read_bytes()) == expected
    scores = json.loads(gzip.decompress((RES / "score_rank.v1.json.gz").read_bytes()))
    assert scores["data_version"] == manifest["dataVersion"]
    assert len(scores["songs"]) == 1661
    for score in scores["songs"].values():
        assert ("rollsMax" in score) == ("topMax" in score)
        if "rollsMax" in score:
            assert score["rollsMax"] > score["rolls"]
            assert score["topMax"] == score["ceiling"] + 100 * score["rollsMax"]
    row = dict(
        raw_title="abc",
        level=4,
        ceiling=990000,
        top_lo=1000000,
        rolls_lo=100,
        top_hi=27,
        rolls_hi=28,
        kind="",
    )
    index = build_index([dict(id=99, level=4, title="abc")])
    assert "rollsMax" not in match([row], index)[0]["99|4"]
    row.update(top_hi=1000500, rolls_hi=105)
    assert match([row], index)[0]["99|4"]["rollsMax"] == 105


def test_ourtaiko_original_calculate_values_and_rank_ties():
    # OurTaikoWiki 3b2d714, calculateValues for 1.oni, badPer=0.
    x = [9.005480358641423, 10.03512208538686, 11.451863498627796]
    expected = [
        0.05350225817373916,
        1.6527345231512107,
        6.773086187796306,
        7.9273237439324316,
        8.967348157157186,
        10.11929050934067,
        11.983169046731891,
    ]
    assert [
        v2_rating(x, a) for a in (0.75, 0.80, 0.9, 0.925, 0.95, 0.975, 1)
    ] == pytest.approx(expected, abs=1e-10)
    assert percentiles([30, 5, 30, 12, 50]) == [62.5, 0, 62.5, 25, 100]
    with pytest.raises(ValueError):
        v2_rating(x, 0.74)


def test_report_replays_from_embedded_snapshot_without_remote_data():
    html = DOC.with_suffix(".html").read_text("utf-8")
    data = json.loads(html.split('id="payload">')[1].split("</script>")[0])
    assert data["chartsSha256"] == digest((RES / "charts.v1.json.gz").read_bytes())
    summary = data["summary"]
    with DOC.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))[1:]
    assert len(data["rows"]) == len(rows) == summary["total"] == 1873
    assert summary["all"]["charts"] == 1654 and summary["all"]["songs"] == 1356
    assert summary["all"]["over10"] == 309 and summary["previous"]["charts"] == 1409
    src = {}
    for row, csv_row in zip(data["rows"], rows):
        assert csv_row[0] == str(row["id"]) and csv_row[17] == row["reason"]
        if row["constants"]:
            src.setdefault(str(row["id"]), {})[LEVEL[row["level"]]] = {
                **dict(zip(FIELDS, row["constants"])),
                "totalNotes": row["vNotes"],
            }
        if row["reason"]:
            assert "delta" not in row and "gap" not in row and not csv_row[16]
            continue
        assert row["vNotes"] == row["notes"] > 0 and row["id"] != 900
        assert len(row["gap"]) == len(row["v2"]) == 101
        assert row["delta"] == pytest.approx(
            row["rankAI"] - row["rankV2"], abs=0.000002
        )
        for j, acc in enumerate(CHECKPOINTS):
            i = (acc - 75) * 4
            assert row["v2"][i] == pytest.approx(
                float(csv_row[19 + 2 * j]), abs=0.000006
            )
            assert data["ratings"][str(float(row["legal"]))][i] == pytest.approx(
                float(csv_row[18 + 2 * j]), abs=0.000006
            )
    rebuilt, stats = compare(src)
    assert stats == summary
    assert [r.get("delta") for r in rebuilt] == [r.get("delta") for r in data["rows"]]
