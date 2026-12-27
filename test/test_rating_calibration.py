"""Release checks for the independent 9-star holdout and the high-accuracy R2 curve."""

import csv
import gzip
import itertools
import json
import math
import shutil
from collections import Counter, defaultdict

import pytest

import rating
from profile_data import CONFIGURATION_ALGORITHM, load_configuration_catalog
from rating_calibration import FILENAME, RESOURCE, calibration
from scripts.compare_calibration import OUTPUT, build, export, original_snapshot
from storage import load_charts

MASTER = RESOURCE / "charts.v1.json.gz"


@pytest.fixture(scope="module")
def catalogs():
    return load_charts(MASTER, calibrated=False), load_charts(MASTER)


def test_only_single_player_nine_star_master_constants_changed(catalogs):
    before, after = catalogs
    assert before.keys() == after.keys()
    records = {(r["id"], r["level"]): r for r in calibration()["charts"]}
    expected = {
        (r["id"], r["level"])
        for r in original_snapshot()["rows"]
        if r["stars"] == 9 and r["raw"] is not None and "双打" not in r["title"]
    }
    assert records.keys() == expected
    assert len(expected) == 378
    levels = Counter()
    for key, chart in before.items():
        if key not in expected:
            assert chart == after[key]
            continue
        record = records[key]
        old, new = record["base"], record["calibrated"]
        assert chart["feature"]["aiConstant"] == old
        assert 0 < abs(old - new) <= 0.350001
        # This covers the V1 parameters, specializations, branches and note counts.
        assert after[key] == {
            **chart,
            "feature": {**chart["feature"], "aiConstant": new},
        }
        a, b = map(rating.nearest_legal_constant, (old, new))
        levels[(b > a) - (b < a)] += 1
    assert levels == {1: 143, -1: 124, 0: 111}
    for group in rating.DUPLICATE_GROUPS:
        assert len({after[key]["feature"]["aiConstant"] for key in group}) == 1


def test_holdout_separates_song_ids_duplicates_and_fingerprints():
    model = calibration()
    validation = {tuple(key) for key in model["validation"]}
    matched = {
        (r["id"], r["level"])
        for r in original_snapshot()["rows"]
        if not r["reason"] and "双打" not in r["title"]
    }
    assert validation < matched
    assert len(validation) == 314 and len(matched - validation) == 1333
    nine = {(r["id"], r["level"]): r["fold"] for r in model["charts"]}
    assert {
        key for key, fold in nine.items() if key in matched and fold == 0
    } == validation & nine.keys()
    assert len(validation & nine.keys()) == 77
    assert len(matched & nine.keys()) == 360
    assert len(nine.keys() - matched) == 18
    groups = defaultdict(set)
    for key in matched:
        groups["song", key[0]].add(key)
    for i, group in enumerate(rating.DUPLICATE_GROUPS):
        groups["copy", i].update(group)
    path = RESOURCE / "profile_configurations.provenance.json.gz"
    for record in json.loads(gzip.decompress(path.read_bytes())):
        groups["tja", record["fingerprint"]].add((record["id"], record["level"]))
    for keys in groups.values():
        assert not (keys & validation and (keys & matched) - validation)
        assert len({nine[k] for k in keys & nine.keys()}) <= 1


def test_tampered_or_missing_calibration_is_rejected(tmp_path):
    copied = tmp_path / MASTER.name
    shutil.copyfile(MASTER, copied)
    shutil.copyfile(
        RESOURCE / "charts.manifest.json", tmp_path / "charts.manifest.json"
    )
    with pytest.raises(ValueError, match="校准表缺失"):
        load_charts(copied)
    (tmp_path / FILENAME).write_text("{}", "utf-8")
    with pytest.raises(ValueError, match="校准表校验失败"):
        load_charts(copied)
    shutil.copyfile(RESOURCE / FILENAME, tmp_path / FILENAME)
    assert load_charts(copied)[221, 5]["feature"]["aiConstant"] == 9.7635
    copied.write_bytes(gzip.compress(b"[]"))
    with pytest.raises(ValueError, match="绑定的曲库"):
        load_charts(copied)


def test_stale_configuration_is_unavailable(catalogs, tmp_path):
    before, after = catalogs
    assert not load_configuration_catalog(before)["available"]
    assert load_configuration_catalog(after)["available"]
    assert rating.RATING_ALGORITHM_VERSION.endswith("+20261227.2")
    assert CONFIGURATION_ALGORITHM.endswith("+20261227.2")
    path = RESOURCE / "profile_configurations.v1.json.gz"
    payload = json.loads(gzip.decompress(path.read_bytes()))
    assert payload.pop("ratingCalibration") == calibration()
    bad = tmp_path / path.name
    bad.write_bytes(gzip.compress(json.dumps(payload).encode()))
    result = load_configuration_catalog(after, bad)
    assert not result["available"] and "校准" in result["error"]


def test_ai_curve_is_bounded_and_ordered_through_the_precision_join():
    constants = tuple(c for c, _ in rating.CONSTANT_TO_X)
    old, new = rating.calc_rating_baseline, rating.calc_rating
    for c in constants:
        for a in (0.75, 0.8278, 0.90, 0.94999, 0.95, 1.0):
            assert old(c, a) == new(c, a)
        assert new(c, 1.0) == c
    assert new(8.8, 0.99) > old(8.8, 0.99)
    assert old(9.0, 0.979301) < old(9.0, 0.9793)
    assert new(9.0, 0.979301) > new(9.0, 0.9793)
    grid = {n / 10000 for n in range(9500, 10000)}
    grid.update(n / 1000000 for n in range(979299, 979402))
    grid.add(math.nextafter(1.0, 0.0))
    previous = [0.0] * len(constants)
    for a in sorted(grid):
        scores = [new(c, a) for c in constants]
        assert all(a1 < a2 for a1, a2 in itertools.pairwise(scores))
        for i, (c, score) in enumerate(zip(constants, scores)):
            assert previous[i] <= score < c
            assert abs(score - old(c, a)) <= 0.2
        previous = scores


def test_player_path_uses_current_ai_and_original_v1(catalogs):
    before, after = catalogs
    old, new = before[221, 5], after[221, 5]
    score = {"goodCount": 792, "okCount": 0, "ngCount": 8}
    result = rating.calculate_ai_values(new, score)
    assert (result["constantRaw"], result["constant"]) == (9.7635, 9.8)
    assert result["accuracy"] == 0.99
    assert result["rating"] == pytest.approx(9.20870172)
    assert rating.calculate_values(old, score) == rating.calculate_values(new, score)
    full = {**score, "goodCount": 800, "ngCount": 0}
    assert rating.calculate_ai_values(new, full)["rating"] == 9.8


def test_report_matches_bundled_runtime_and_unrounded_v2(tmp_path):
    data = build()
    scopes = data["scopes"]
    assert {k: g["n"] for k, g in scopes.items()} == {
        "nine": 362,
        "all": 1654,
        "holdNine": 77,
        "hold": 314,
    }
    assert len(data["rows"]) == 1873
    for row in data["rows"]:
        if row["reason"]:
            assert "rank" not in row and "v2" not in row
        else:
            assert len(row["v2"]) == 51
    for name, group in scopes.items():
        n = group["n"]
        ranks = [
            r["scoreRanks"][name] for r in data["rows"] if name in r.get("rank", {})
        ]
        assert len(ranks) == n
        for i, errors in enumerate(group["series"]["mae"]):
            assert len(errors) == 51
            for j, mae in enumerate(errors):
                gap = sum(abs(pair[i][j]) for pair in ranks) * 50 / (n * (n - 1))
                assert gap == pytest.approx(mae, abs=0.0000051)
        a, b = group["constants"]
        assert a["rho"] < b["rho"] and a["mae"] > b["mae"]
        old, control, new = group["means"]["progress"]
        assert old > control > new
        for series in group["series"]["progress"]:
            assert len(series) == 51 and series[0] == series[-1] == 0
    assert scopes["nine"]["means"]["progress"] == [3.08503, 2.51443, 2.38322]
    assert [s[40] for s in scopes["nine"]["series"]["rho"]] == [0.644709, 0.812482]
    assert [s[50] for s in scopes["all"]["series"]["over10"]] == [589, 582]
    output = tmp_path / "replay"
    export(data, output)
    for suffix in (".csv", ".html"):
        assert (
            output.with_suffix(suffix).read_bytes()
            == OUTPUT.with_suffix(suffix).read_bytes()
        )
    with output.with_suffix(".csv").open(encoding="utf-8-sig") as f:
        records = list(csv.DictReader(f))
    assert len(records) == 1873 and all(None not in r for r in records)
    assert sum(bool(r["未配对原因"]) for r in records) == 219
    assert sum(r["独立留出"] == "是" for r in records) == 314
