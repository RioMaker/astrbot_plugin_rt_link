# -*- coding: utf-8 -*-
"""Rating 历史快照与手动更新回归测试。"""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

import service as service_mod  # noqa: E402
from service import (  # noqa: E402
    CATALOG_SCHEMA_VERSION,
    CATALOG_VERSION,
    RATING_ALGORITHM_VERSION,
    RATING_HISTORY_SCHEMA,
    MemoryBindingsStore,
    ScoreService,
    _history_snapshot,
)
from storage import ScoreDatabase  # noqa: E402


def _analysis():
    return {
        "summary": {
            "rating": 8.75,
            "fundamental": 8.4,
            "stamina": 8.2,
            "speed": 8.1,
            "accuracy": 9.0,
            "pattern": 7.9,
            "rhythm": 8.3,
            "reading": 8.6,
        },
        "meta": {"playerId": "30053354", "server": "cn"},
        "counts": {"rated": 2},
        "records": [{"id": 1}, {"id": 2}],
        "featureAbility": {
            "families": [
                {"key": "stream", "score": 8.1, "charts": 9, "exposure": 0.7, "best": []}
            ]
        },
        "rhythmAbility": {
            "cells": [
                {
                    "key": "triplet|180-209",
                    "pattern": "triplet",
                    "bpmBand": "180-209",
                    "score": 7.8,
                    "charts": 8,
                    "catalogCharts": 70,
                    "catalogCoverage": 0.05,
                    "rarity": "common",
                },
                {
                    "key": "compound|240+",
                    "pattern": "compound",
                    "bpmBand": "240+",
                    "score": 7.2,
                    "charts": 3,
                    "catalogCharts": 12,
                    "catalogCoverage": 0.008,
                    "rarity": "rare",
                },
            ],
            "rareCatalogCoverageThreshold": 0.03,
        },
    }


def test_snapshot_persists_all_common_and_rare_cells(tmp_path):
    db_path = tmp_path / "rt_link.db"
    snapshot = _history_snapshot(_analysis())
    db = ScoreDatabase(db_path)
    db.add_rating_snapshot("10001", "rating_image", snapshot, "2026-09-01T00:00:00+00:00")
    db.close()

    reopened = ScoreDatabase(db_path)
    rows = reopened.get_rating_snapshots("10001")
    stats = reopened.storage_stats()
    reopened.close()

    assert len(rows) == 1
    assert rows[0]["game_player_id"] == "30053354"
    assert rows[0]["trigger"] == "rating_image"
    assert [cell["rarity"] for cell in rows[0]["payload"]["rhythmCells"]] == [
        "common",
        "rare",
    ]
    assert rows[0]["payload"]["summary"]["pattern"] == 7.9
    assert rows[0]["payload"]["algorithmVersion"] == RATING_ALGORITHM_VERSION
    assert rows[0]["payload"]["schema"] == RATING_HISTORY_SCHEMA == 2
    assert rows[0]["payload"]["catalogVersion"] == CATALOG_VERSION
    assert rows[0]["payload"]["catalogSchemaVersion"] == CATALOG_SCHEMA_VERSION
    assert stats["snapshot_count"] == 1


def test_recent_snapshot_limit_keeps_chronological_order(tmp_path):
    db = ScoreDatabase(tmp_path / "rt_link.db")
    for day in range(1, 5):
        payload = _history_snapshot(_analysis())
        payload["summary"]["rating"] = 8 + day / 10
        db.add_rating_snapshot(
            "10001", "update", payload, f"2026-09-0{day}T00:00:00+00:00"
        )
    rows = db.get_rating_snapshots("10001", limit=2)
    db.close()
    assert [row["payload"]["summary"]["rating"] for row in rows] == [8.3, 8.4]


def test_rating_reads_do_not_append_sync_history(tmp_path):
    async def run():
        db = ScoreDatabase(tmp_path / "rt_link.db")
        svc = ScoreService(
            MemoryBindingsStore({"10001": {"apikey": "tk_test", "player_id": "30053354"}}),
            client_factory=lambda _key: None,
            score_db=db,
            report_dir=str(tmp_path),
        )

        async def fake_sync(_qq):
            analysis = _analysis()
            analysis['_historySaved'] = await svc._record_rating_snapshot(_qq, analysis, 'sync')
            return True, "", analysis

        async def fake_get_analysis(_qq):
            return _analysis(), ""

        svc._sync = fake_sync
        svc._get_analysis = fake_get_analysis
        original_renderer = service_mod.render_report_image
        service_mod.render_report_image = (
            lambda _analysis_data, path: Path(path).write_bytes(b"PNG")
        )
        try:
            ok, message = await svc.force_update("10001")
            await svc.force_update("10001")
            image_ok, _path = await svc.generate_report_image("10001")
            await svc.get_rating_text('10001')
            rows = db.get_rating_snapshots("10001")
        finally:
            service_mod.render_report_image = original_renderer
            db.close()
        assert ok and image_ok
        assert "历史已保存" in message
        assert [row["trigger"] for row in rows] == ["sync"]

    asyncio.run(run())


def test_imports_legacy_rating_points_once_and_compares_only_compatible_syncs(tmp_path):
    path = tmp_path / "rt_link.db"
    with sqlite3.connect(path) as legacy:
        legacy.execute(
            """
            CREATE TABLE rating_snapshots (
                id INTEGER PRIMARY KEY, owner_id TEXT, game_player_id TEXT, server TEXT,
                captured_at TEXT, trigger TEXT, payload_json TEXT
            )
            """
        )
        for day, player, score in ((1, "30053354", 8.50), (2, "30053354", 8.70), (3, None, 8.90)):
            payload = {**_history_snapshot(_analysis()), "scoreSource": "kinoko", "summary": {"rating": score}}
            legacy.execute(
                "INSERT INTO rating_snapshots VALUES (?, '10001', ?, 'cn', ?, 'sync', ?)",
                (day, player, f"2026-09-0{day}T00:00:00+00:00", json.dumps(payload)),
            )
    legacy.close()

    version = (RATING_ALGORITHM_VERSION, CATALOG_VERSION, CATALOG_SCHEMA_VERSION)
    db = ScoreDatabase(path)
    try:
        for day, source, rating in [
            (4, "kinoko", 8.60), (5, "kinoko", 8.60), (6, "hiroba", 9.20),
            (7, "hiroba", None), (8, "hiroba", 9.30),
        ]:
            db.save_rating_sync("10001", source, {
                "profileSyncedAt": f"2026-09-0{day}T00:00:00+00:00",
                "meta": {"playerId": "30053354", "server": "cn"},
                "summary": {"rating": rating},
            }, version)
        assert db.list_rating_sync_identities("10001") == [{"player_id": "30053354", "server": "cn"}]
        assert len(db.get_rating_snapshots("10001")) == 3
    finally:
        db.close()

    reopened = ScoreDatabase(path)
    try:
        first = reopened.get_rating_sync_history("10001", "30053354", "cn", limit=4)
        second = reopened.get_rating_sync_history(
            "10001", "30053354", "cn", before=int(first["next_before"]), limit=4,
        )
        assert [(point["rating"], point["delta"], point["legacy"])
                for point in first["items"] + second["items"]] == [
            (9.30, None, False), (None, None, False), (9.20, None, False), (8.60, 0.0, False),
            (8.60, -0.10, False), (8.70, 0.20, True), (8.50, None, True),
        ]
        assert second["next_before"] is None
    finally:
        reopened.close()


def test_failed_rating_history_write_rolls_back_cache_and_sync_state(tmp_path):
    db = ScoreDatabase(tmp_path / "rt_link.db")
    version = (RATING_ALGORITHM_VERSION, CATALOG_VERSION, CATALOG_SCHEMA_VERSION)
    cache = {
        "profileSyncedAt": "2026-09-01T00:00:00+00:00",
        "meta": {"playerId": "1234", "server": "cn"},
        "summary": {"rating": 8.20},
    }
    updated = {**cache, "profileSyncedAt": "2026-09-02T00:00:00+00:00", "summary": {"rating": 8.60}}
    try:
        db.save_rating_sync("10001", "kinoko", cache, version, profile_baseline={"rating": 8.20})
        with db.transaction() as connection:
            connection.execute("""
                CREATE TRIGGER fail_history BEFORE INSERT ON rating_sync_history
                BEGIN SELECT RAISE(ABORT, 'injected write failure'); END
            """)
        with pytest.raises(sqlite3.IntegrityError):
            db.save_rating_sync("10001", "kinoko", updated, version, profile_baseline={"rating": 8.60})
        assert db.get_rating_cache("10001") == cache
        assert db.get_sync_state("10001")["last_sync_at"] == cache["profileSyncedAt"]
        assert db.kv_get("profile_values:10001:kinoko") == {"rating": 8.20}
        with db.transaction() as connection:
            connection.execute("DROP TRIGGER fail_history")
        db.save_rating_sync("10001", "kinoko", updated, version, profile_baseline={"rating": 8.60})
        history = db.get_rating_sync_history("10001", "1234", "cn")
        assert [(row["rating"], row["delta"]) for row in history["items"]] == [(8.60, 0.40), (8.20, None)]
    finally:
        db.close()
