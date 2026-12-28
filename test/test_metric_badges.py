"""Aggregate update badges use isolated, persistent and comparable baselines."""

import copy

import pytest
from PIL import Image, ImageDraw

from profile_data import (
    BANDS,
    add_profile_rating_changes,
    profile_metric_snapshot,
    profile_overview_counts,
    profile_rating_baseline,
)
from profile_image import (
    render_configuration_image,
    render_profile_image,
    render_update_image,
)
from rating import FAMILIES, format_total_rt
from report_image import draw_delta_badge
from storage import ScoreDatabase


def analysis():
    return {
        "meta": {"playerId": "p1", "server": "cn"},
        "profileSource": "hiroba",
        "ratingAlgorithmVersion": "r2",
        "profileRating": 9.12345,
        "summary": {"rating": 9.12},
        "records": [
            {
                "id": 1,
                "level": 4,
                "title": "Preview",
                "rating": 8,
                "aiConstant": 10,
                "accuracy": 0.98,
                "highScore": 900000,
            }
        ],
        "profileScoreRows": [
            {
                "id": 1,
                "level": 4,
                "highScore": 900000,
                "bestScoreRank": 7,
                "fullComboCount": 1,
            }
        ],
        "featureAbility": {
            "families": [
                {"key": key, "score": 8 + i * 0.1, "charts": 4, "best": []}
                for i, key in enumerate(FAMILIES)
            ]
        },
        "profileConfigurations": {
            "available": True,
            "version": "v1",
            "resourceHash": "h1",
            "algorithmVersion": "config-r2",
            "bands": BANDS,
            "cells": [
                {
                    "key": "16-3|normal",
                    "score": 4.0,
                    "ceiling": 10,
                    "playerSamples": 4,
                    "catalogSamples": 100,
                },
                {
                    "key": "16-4|normal",
                    "score": None,
                    "ceiling": 10,
                    "playerSamples": 0,
                    "catalogSamples": 100,
                },
            ],
        },
    }


def updated():
    old = analysis()
    new = copy.deepcopy(old)
    new["profileRating"] = 9.22345
    new["summary"]["rating"] = 9.22
    new["records"][0]["rating"] = 8.1
    new["profileScoreRows"][0].update(bestScoreRank=8, dondafulComboCount=1)
    for i, row in enumerate(new["featureAbility"]["families"]):
        row["score"] += 0.12 if i % 2 else -0.08
    new["profileConfigurations"]["cells"][0]["score"] = 4.12
    new["profileConfigurations"]["cells"][1]["score"] = 3
    changes = add_profile_rating_changes({"baseline": True, "items": []}, old, new)
    new["profileSyncChanges"] = changes
    return old, new, changes


def test_update_and_profile_share_rating_and_overview_without_replaying_deltas(
    tmp_path,
):
    _, current, changes = updated()
    current["profileSyncedAt"] = changes["changedAt"] = "2026-12-28T06:30:00+00:00"
    original = copy.deepcopy(current)
    profile = render_profile_image(current, tmp_path / "profile.png")
    update = render_update_image(current, tmp_path / "update.png")
    header = (70, 148, 1371, 489)
    with Image.open(profile) as full, Image.open(update) as compact:
        assert compact.crop(header).tobytes() == full.crop(header).tobytes()
        assert compact.height < 1000 < full.height
    assert current == original

    current["profileSyncedAt"] = "2026-12-28T06:31:00+00:00"
    repeated = render_update_image(current, tmp_path / "repeat.png")
    assert current["profileSyncChanges"] == original["profileSyncChanges"]
    current["profileSyncChanges"] = {"baseline": True, "items": []}
    empty = render_update_image(current, tmp_path / "empty.png")
    with Image.open(repeated) as again, Image.open(empty) as expected:
        assert again.size == expected.size
        assert again.tobytes() == expected.tobytes()


def test_metric_deltas_have_correct_sign_and_ignore_new_samples():
    old, _new, changes = updated()
    delta = changes["metricDeltas"]
    assert delta["rating"] == 0.1
    assert len(delta["abilities"]) == 7
    assert delta["abilities"][FAMILIES[0]] == -0.08
    assert delta["abilities"][FAMILIES[1]] == 0.12
    assert delta["configurations"] == {"16-3|normal": 0.12}
    assert delta["overview"] == {
        "rank:7": -1,
        "rank:8": 1,
        "crown:fc": -1,
        "crown:ap": 1,
    }
    same = add_profile_rating_changes({"baseline": True, "items": []}, old, old)[
        "metricDeltas"
    ]
    assert same == {
        "rating": None,
        "abilities": {},
        "configurations": {},
        "overview": {},
    }


def test_repeat_preserves_one_batch_until_an_overview_only_change():
    _, new, changes = updated()
    new["profileSyncedAt"] = "2026-12-08T01:00:00+00:00"
    query = {"baseline": True, "items": []}
    repeat = add_profile_rating_changes(query, new, new)
    assert repeat["items"] == changes["items"]
    assert repeat["metricDeltas"] == changes["metricDeltas"]
    assert repeat["changedAt"] == new["profileSyncedAt"]
    new["profileSyncChanges"] = repeat
    baseline = profile_rating_baseline(new)
    current = copy.deepcopy(new)
    current["profileSyncedAt"] = "2026-12-08T02:00:00+00:00"
    current["profileScoreRows"][0]["bestScoreRank"] = 7
    latest = add_profile_rating_changes(query, baseline, current)
    assert latest["items"] == []
    assert latest["changedAt"] == current["profileSyncedAt"]
    assert latest["metricDeltas"] == {
        "overview": {"rank:8": -1, "rank:7": 1},
        "rating": None, "abilities": {}, "configurations": {},
    }
    current["profileSyncChanges"] = latest
    assert add_profile_rating_changes(query, profile_rating_baseline(current), current) == latest


def test_retained_changes_respect_identity_version_and_sample_limits():
    _, new, changes = updated()
    baseline = profile_rating_baseline(new)
    query = {"baseline": True, "items": []}
    for field in ("profileSource", "ratingAlgorithmVersion"):
        isolated = add_profile_rating_changes(query, baseline, {**new, field: "other"})
        assert isolated["items"] == [] and "metricDeltas" not in isolated
    new["profileConfigurations"]["resourceHash"] = "other"
    new["featureAbility"]["families"][0]["charts"] = 2
    repeat = add_profile_rating_changes(query, baseline, new)
    assert repeat["metricDeltas"]["configurations"] == {}
    assert FAMILIES[0] not in repeat["metricDeltas"]["abilities"]
    assert repeat["items"] == changes["items"]
    assert changes["metricDeltas"]["configurations"]


def test_overview_counts_deduplicate_difficulties_and_keep_exclusive_crowns():
    rows = [
        {"id": 1, "level": 4, "highScore": 100, "bestScoreRank": 5, "clearCount": 1},
        {"id": 1, "level": 4, "highScore": 90, "bestScoreRank": 7, "fullComboCount": 1},
        {
            "id": 1,
            "level": 5,
            "bestScoreRank": 8,
            "fullComboCount": 1,
            "dondafulComboCount": 1,
        },
        {"id": 2, "level": 4},
        {"id": 2, "level": 3, "bestScoreRank": 8, "dondafulComboCount": 1},
    ]
    counts = profile_overview_counts(rows)
    assert {key: value for key, value in counts.items() if value} == {
        "rank:1": 1,
        "rank:7": 1,
        "rank:8": 1,
        "crown:none": 1,
        "crown:fc": 1,
        "crown:ap": 1,
    }


def test_old_baseline_uses_saved_overview_rows_without_guessing_missing_counts():
    old, new, expected = updated()
    baseline = profile_rating_baseline(old)
    baseline["profileSummary"].pop("overview")
    before = copy.deepcopy(baseline)
    actual = add_profile_rating_changes({"baseline": True, "items": []}, baseline, new)
    assert actual["metricDeltas"]["overview"] == expected["metricDeltas"]["overview"]
    assert baseline == before
    baseline.pop("profileScoreRows")
    assert profile_metric_snapshot(baseline)["overview"] is None
    actual = add_profile_rating_changes({"baseline": True, "items": []}, baseline, new)
    assert actual["metricDeltas"]["overview"] == {}


def test_compact_baseline_survives_database_reopen(tmp_path):
    old, new, expected = updated()
    path = tmp_path / "scores.db"
    with_db = ScoreDatabase(path)
    with_db.kv_set("baseline", profile_rating_baseline(old))
    with_db.close()
    reopened = ScoreDatabase(path)
    try:
        baseline = reopened.kv_get("baseline")
        actual = add_profile_rating_changes(
            {"baseline": True, "items": []}, baseline, new
        )
        assert actual["metricDeltas"] == expected["metricDeltas"]
        assert "featureAbility" not in baseline
        assert len(baseline["profileSummary"]["abilities"]) == 7
    finally:
        reopened.close()


@pytest.mark.parametrize("field", ["version", "resourceHash", "algorithmVersion"])
def test_configuration_version_changes_suppress_config_badges(field):
    old, new, _ = updated()
    new["profileConfigurations"][field] = "different"
    delta = add_profile_rating_changes({"baseline": True, "items": []}, old, new)[
        "metricDeltas"
    ]
    assert delta["configurations"] == {}
    assert delta["rating"] == 0.1 and len(delta["abilities"]) == 7


def test_identity_model_and_insufficient_samples_do_not_show_false_growth():
    old, new, _ = updated()
    new["meta"]["playerId"] = "other"
    assert "metricDeltas" not in add_profile_rating_changes(
        {"baseline": True, "items": []}, old, new
    )
    new["meta"]["playerId"] = "p1"
    new["ratingAlgorithmVersion"] = "new-model"
    assert "metricDeltas" not in add_profile_rating_changes(
        {"baseline": True, "items": []}, old, new
    )
    new["ratingAlgorithmVersion"] = "r2"
    old["featureAbility"]["families"][0]["charts"] = 2
    old["profileRating"] = None
    delta = add_profile_rating_changes({"baseline": True, "items": []}, old, new)[
        "metricDeltas"
    ]
    assert delta["rating"] is None and FAMILIES[0] not in delta["abilities"]


def test_badge_geometry_and_zero_hiding():
    draw = ImageDraw.Draw(Image.new("RGB", (600, 100), "white"))
    for value in (None, 0, 0.004, float("nan")):
        assert draw_delta_badge(draw, value, 20, 20) is None
    for value in (0.01, -0.01, 13.41, -13.41):
        bounds = draw_delta_badge(draw, value, 180, 10, size=11, align="right")
        assert 120 <= bounds[0] < bounds[2] == 180
        assert bounds[1] == 10 and bounds[3] == 29


def test_rt_display_rounds_to_hundredths_and_keeps_trailing_zeros():
    assert format_total_rt(9.12345) == "9.12"
    assert format_total_rt(9.125) == "9.13"
    assert format_total_rt(10) == "10.00"
    assert format_total_rt(0.00625, signed=True) == "+0.01"
    assert format_total_rt(-0.005, signed=True) == "-0.01"
    assert format_total_rt(0.00025, signed=True) == "+0.00"
    assert format_total_rt(-0.00025) == "0.00"


def test_last_best20_gain_survives_snapshot_but_has_no_zero_badge(monkeypatch):
    import report_image

    old = analysis()
    new = copy.deepcopy(old)
    new["profileRating"] += 0.00025
    changes = add_profile_rating_changes({"baseline": True, "items": []}, old, new)
    delta = changes["metricDeltas"]["rating"]
    assert delta == 0.00025
    labels = []
    monkeypatch.setattr(report_image, "_text", lambda draw, text, *args: labels.append(text))
    draw = ImageDraw.Draw(Image.new("RGB", (200, 40)))
    assert draw_delta_badge(draw, delta, 20, 5) is None
    draw_delta_badge(draw, 0.015, 20, 5)
    assert labels == ["+0.02"]


def test_delta_colors_follow_value_and_negative_is_muted_red(monkeypatch):
    import report_image

    drawn = []
    monkeypatch.setattr(report_image, "_text", lambda *args: drawn.append(args))
    draw = ImageDraw.Draw(Image.new("RGB", (600, 100), "white"))
    draw_delta_badge(draw, 2, 100, 10, dark=True, base_color="#81b8dc", digits=0)
    assert drawn[-1][1] == "+2"
    red, green, blue = drawn[-1][5]
    assert red < green < blue < 220
    draw_delta_badge(draw, 0.12, 100, 10, dark=True, base_color="#ffffff")
    assert all(190 < c < 220 for c in drawn[-1][5])
    draw_delta_badge(draw, -0.12, 100, 10, dark=True, base_color="#81b8dc")
    red, green, blue = drawn[-1][5]
    assert red > green >= blue and red < 233


def test_all_requested_profile_regions_render_update_badges(tmp_path, monkeypatch):
    import profile_image
    import report_image

    _, new, _ = updated()
    original = draw_delta_badge
    calls = []
    placements = []
    pairs = []
    labels = []

    def capture(draw, delta, x, y, size=14, dark=False, align="left", **kwargs):
        result = original(draw, delta, x, y, size, dark, align, **kwargs)
        if result:
            calls.append((delta, x, y, size))
            placements.append((delta, result, kwargs))
        return result

    original_pair = profile_image.score_pair

    def pair_capture(im, current, full, cx, y, *args, **kwargs):
        right = original_pair(im, current, full, cx, y, *args, **kwargs)
        pairs.append((right, y))
        return right

    original_text = profile_image.txt

    def text_capture(d, value, *args, **kwargs):
        labels.append(str(value))
        return original_text(d, value, *args, **kwargs)

    monkeypatch.setattr(profile_image, "draw_delta_badge", capture)
    monkeypatch.setattr(report_image, "draw_delta_badge", capture)
    monkeypatch.setattr(profile_image, "txt", text_capture)
    monkeypatch.setattr(profile_image, "score_pair", pair_capture)
    before = copy.deepcopy(new)
    render_profile_image(new, tmp_path / "profile.png")
    assert new == before
    assert "9.22" in labels and "9.22345" not in labels
    assert any(v == 0.1 and x == 265 and y == 252 for v, x, y, size in calls)
    ring_badge = next(bounds for v, bounds, kwargs in placements if bounds[1] == 252)
    assert (ring_badge[0] + ring_badge[2]) / 2 == 265
    assert all(
        (x - 265) ** 2 + (y - 321) ** 2 < 78**2
        for x in ring_badge[::2]
        for y in ring_badge[1::2]
    )
    assert any(v == 0.1 and x == 414 and y == 883 for v, x, y, size in calls)
    assert len([c for c in calls if c[1] == 1167]) == 7
    config_badges = [
        (x, y) for v, x, y, size in calls if size == 11 and 1390 < y < 1892
    ]
    assert config_badges and all((x + 4, y + 22) in pairs for x, y in config_badges)
    assert sum(kwargs.get("digits") == 0 for v, bounds, kwargs in placements) == 4
    assert not any("全良上限" in label for label in labels)
    calls.clear()
    pairs.clear()
    render_configuration_image(new, tmp_path / "progress.png")
    assert any(v == 0.12 and size == 12 for v, x, y, size in calls)
    assert all((x + 4, y + 16) in pairs for v, x, y, size in calls if size == 12)
