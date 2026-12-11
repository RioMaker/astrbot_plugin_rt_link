"""针对核心逻辑、安全边界、并发锁、存储与出图优化的回归测试。"""

import asyncio
import json
import math
import threading
import time
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

import ai_coach
import api_client
import chart_library_installer
import configuration_search
import dan_query
import improve_text
import leaderboard_image
import leaderboards
import medal_art
import profile_image
import query_drafts
import query_gateway
import rating
import report_image
import score_query
import score_rank
import song_alias
from service import (
    RATING_ALGORITHM_VERSION,
    RATING_CACHE_SCHEMA,
    JsonFileBindingsStore,
    MemoryBindingsStore,
    ScoreService,
)
from source_service import MultiSourceService
from storage import ScoreDatabase


def test_api_client_blocks_redirects_oversize_and_timeout(monkeypatch):
    client = api_client.KinokoClient("tk_secret_key", base_url="https://example.test/api/v1")

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def read(self, n=-1):
            return self._body[:n] if n >= 0 else self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class OversizeOpener:
        def open(self, req, timeout=None):
            return FakeResp(b"x" * (api_client.MAX_RESPONSE_BYTES + 1))

    monkeypatch.setattr(client, "_opener", OversizeOpener())
    with pytest.raises(api_client.KinokoAPIError, match="响应体积超出上限"):
        client._get("test")

    class TimeoutOpener:
        def open(self, req, timeout=None):
            raise TimeoutError("timed out")

    monkeypatch.setattr(client, "_opener", TimeoutOpener())
    with pytest.raises(api_client.KinokoAPIError, match="超时"):
        client._get("test")

    no_redirect = api_client._NoRedirect()
    assert no_redirect.redirect_request(None, None, 302, "Found", {}, "https://evil.test") is None


def test_score_query_sort_keys_titleja_redos_and_target_gap():
    charts = {
        (1, 4): {
            "id": 1, "level": 4, "title": "曲一", "titleJa": "初音ミクの消失",
            "genre": "ボーカロイド", "totalNotes": 900, "public": {"constant": 10.0},
        },
        (2, 4): {
            "id": 2, "level": 4, "title": "曲二", "titleJa": "夏祭り",
            "genre": "J-POP", "totalNotes": 500, "public": {"constant": 8.0},
        },
    }
    records = [
        {
            "id": 1, "level": 4, "title": "曲一", "rating": 9.8, "accuracy": 0.99,
            "constant": 10.0, "highScore": 950000, "bestScoreRank": 6,
            "goodCount": 890, "okCount": 10, "ngCount": 0, "poundCount": 0,
            "updatedAt": "2026-10-02 10:00:00",
        },
        {
            "id": 2, "level": 4, "title": "曲二", "rating": 7.9, "accuracy": 0.98,
            "constant": 8.0, "highScore": 990000, "bestScoreRank": 8,
            "goodCount": 490, "okCount": 10, "ngCount": 0, "poundCount": 0,
            "updatedAt": "2026-10-05 10:00:00",
        },
    ]
    rank_data = score_rank.empty_score_rank()

    # score / notes / rank / updated 排序均使用正确字段名
    assert [r["id"] for r in score_query.select(records, charts, rank_data, sort="score", order="desc")["rows"]] == [2, 1]
    assert [r["id"] for r in score_query.select(records, charts, rank_data, sort="notes", order="desc")["rows"]] == [1, 2]
    assert [r["id"] for r in score_query.select(records, charts, rank_data, sort="rank", order="desc")["rows"]] == [2, 1]
    assert [r["id"] for r in score_query.select(records, charts, rank_data, sort="updated", order="desc")["rows"]] == [2, 1]

    # match_fields="titleJa" 大小写兼容
    ja = score_query.select(records, charts, rank_data, query="ミク", match_fields="titleJa")
    assert [r["id"] for r in ja["rows"]] == [1]

    # ReDoS 正则安全降级为 contains
    redos = score_query.select(records, charts, rank_data, query="(a+)+$", match_mode="regex")
    assert any("复杂度受限" in note for note in redos["notes"])

    # 已达标时 gap 为 0 且不返回负数
    reached = score_query.select(records, charts, rank_data, target_rank=5)
    assert all(r["gap"] == 0 for r in reached["rows"] if r["reached"])


def test_dan_hit_count_excludes_ng_and_missing_penalties_rank_worse():
    good_row = {"good_cnt": 500, "ok_cnt": 5, "ng_cnt": 10, "pound_cnt": 20, "high_score": 900000}
    assert dan_query._score_metric(good_row, "hit_count") == 525
    row_missing = {"good_cnt": 500, "ok_cnt": None, "ng_cnt": None, "high_score": 900000}
    row_zero = {"good_cnt": 500, "ok_cnt": 0, "ng_cnt": 0, "high_score": 900000}
    best = dan_query._best_score([row_missing, row_zero])
    assert best is row_zero


def test_song_alias_preserves_vu_and_names_of_song_index():
    assert "ゔ" in song_alias.normalize("ヴァーナス")
    alias_data = {
        "songs": {},
        "song_index": {"100": ["曲A", "别名A"]},
        "index": {},
        "data_version": "test",
    }
    assert song_alias.names_of(alias_data, 100) == ["曲A", "别名A"]


def test_score_rank_ignores_rejected_wiki_and_bool():
    assert score_rank.parse_score_rank(True) is None
    assert score_rank.parse_score_rank(False) is None
    # wiki 天井 1_500_000 与 500 音符估算 1_000_000 偏差超 3%，应判 exact=False 并忽略 wiki 的 top/rolls
    wiki_song = {"ceiling": 1_500_000, "top": 1_510_000, "rolls": 12}
    info = score_rank.rank_threshold(wiki_song, 500, 8)
    assert info["exact"] is False
    assert info["score"] == 1_000_000
    assert info["rolls"] == 0


def test_improve_text_handles_none_roll_speed():
    item = {
        "judgmentCovers": False,
        "judgmentRequiresAllGood": False,
        "unreachable": False,
        "okCount": 5,
        "ngCount": 0,
        "judgmentShortfall": 500,
        "rollKnown": True,
        "hasRolls": True,
        "rollFeasible": True,
        "rollsNeeded": 5,
        "totalRollsRequired": 5,
        "rollSpeed": None,
    }
    lines = improve_text.gap_route_lines(item)
    assert any(line.startswith("连打：") for line in lines)


def test_configuration_search_handles_zero_gap():
    assert math.isinf(configuration_search._shape_distance(("0",), ("1/4",)))
    assert math.isinf(configuration_search._beat_log("0"))


def test_chart_installer_rejects_bool_size_and_sets_closed_state(tmp_path):
    spec_path = tmp_path / "release.json"
    spec_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "buildId": "b1",
                "archiveSha256": "a" * 64,
                "chartsSha256": "b" * 64,
                "archiveBytes": True,
                "unpackedBytes": 100,
                "url": "https://example.test/a.zip",
            }
        ),
        encoding="utf-8",
    )
    lib = SimpleNamespace(root=tmp_path / "lib", charts_hash="b" * 64)
    installer = chart_library_installer.ChartLibraryInstaller(lib, spec_path)
    assert installer.status()["status"] == "invalid"
    asyncio.run(installer.close())
    assert installer.status()["status"] == "closed"


def test_service_accuracy_quartiles_timezone_and_corrupt_json_store(tmp_path):
    store = JsonFileBindingsStore(str(tmp_path / "bindings.json"))
    (tmp_path / "bindings.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError):
        asyncio.run(store.load())

    db = ScoreDatabase(tmp_path / "scores.db")
    try:
        mem = MemoryBindingsStore({"qq1": {"apikey": "tk_1", "player_id": "100", "server": "cn"}})
        svc = ScoreService(mem, lambda _k: None, charts={}, score_db=db)
        db.kv_set("score_storage_schema:qq1", {"schema": 2, "playerId": "100", "server": "cn"})
        db.put_rating_cache(
            "qq1",
            {
                "_cacheSchema": RATING_CACHE_SCHEMA,
                "_ts": time.time(),
                "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
                "meta": {"playerId": "100", "server": "cn"},
                "profileConfigurations": {"resourceHash": svc.configuration_catalog.get("hash"), "algorithmVersion": svc.configuration_catalog.get("version") and "rhythm-v2-r2-constant-cap-bpm7-branches-v1"},
                "records": [
                    {"id": 1, "level": 4, "title": "A", "accuracy": 0.80},
                    {"id": 2, "level": 4, "title": "B", "accuracy": 0.90},
                    {"id": 3, "level": 4, "title": "C", "accuracy": 0.95},
                    {"id": 4, "level": 4, "title": "D", "accuracy": 0.99},
                ],
            },
        )
        # 确保中位段是低~高（90.0%~99.0%），不再倒置
        summary = asyncio.run(svc.get_accuracy_summary_text("qq1"))
        assert "90.0%~99.0%" in summary

        # 时区解析一致
        ts_utc = ScoreService._updated_ts({"updatedAt": "2026-10-01T00:00:00Z"})
        ts_bj = ScoreService._updated_ts({"updatedAt": "2026-10-01T08:00:00+08:00"})
        assert abs(ts_utc - ts_bj) < 1e-6

        # get_chart_analysis_text 拒绝 1-3 难度
        svc.chart_library = SimpleNamespace(query=lambda *a, **k: {"status": "ok"})
        res = json.loads(asyncio.run(svc.get_chart_analysis_text("夏祭", level="梅")))
        assert res["status"] == "invalid_argument"
    finally:
        db.close()


def test_bind_does_not_hold_global_bindings_lock_during_http(tmp_path):
    started = threading.Event()
    release = threading.Event()

    class SlowClient:
        def hiroba_recent(self, player_id, server):
            started.set()
            release.wait(timeout=5)
            return {"data": {"playedRecords": {"player_id": player_id, "server": server, "scoreInfo": []}}}

    async def run():
        db = ScoreDatabase(tmp_path / "lock.db")
        try:
            kinoko = ScoreService(MemoryBindingsStore(), lambda _k: SlowClient(), charts={}, score_db=db)
            sakura = ScoreService(MemoryBindingsStore(), lambda _k: None, charts={}, score_db=None, provider="sakura")
            router = MultiSourceService({"kinoko": kinoko, "sakura": sakura}, MemoryBindingsStore(), MemoryBindingsStore())
            bind_task = asyncio.create_task(router.bind("u1", "tk_abc", "123", "cn"))
            await asyncio.to_thread(started.wait, 5)
            # 在 u1 阻塞于远端 HTTP 验证期间，全局 _bindings_lock 不应被占用
            assert not router._bindings_lock.locked()
            await asyncio.wait_for(router.remember_nickname("u2", "其他用户"), timeout=1.0)
            release.set()
            ok, _ = await bind_task
            assert ok is True
        finally:
            db.close()

    asyncio.run(run())


def test_storage_skips_redundant_scores_rewrite_and_cleans_source_payload(tmp_path):
    db = ScoreDatabase(tmp_path / "opt.db")
    try:
        row = {
            "id": 10, "level": 4, "good_cnt": 100, "ok_cnt": 5, "ng_cnt": 0,
            "high_score": 950000, "best_score_rank": 6, "raw": {"high_score": 950000},
        }
        db.replace_scores("u1", "kinoko", [row], fetched_at="2026-01-01T00:00:00+00:00", game_player_id="p1", server="cn")
        first_id = db.get_scores("u1", "kinoko")[0]["id"]
        # 相同成绩再次同步，scores 行不应被删除重建
        db.replace_scores("u1", "kinoko", [row], fetched_at="2026-01-02T00:00:00+00:00", game_player_id="p1", server="cn")
        assert db.get_scores("u1", "kinoko")[0]["id"] == first_id
        assert db.get_score_syncs("u1")[0]["changed_count"] == 0

        # limit <= 0 钳位为 1
        assert db.get_rating_sync_history("u1", "p1", "cn", limit=0) == {"items": [], "next_before": None}

        # reset_current_player 清除 source_payload
        db.kv_set("source_payload:u1", {"raw": 1})
        db.reset_current_player("u1")
        assert db.kv_get("source_payload:u1") is None
        assert db.db_file_bytes() > 0
    finally:
        db.close()


def test_rating_zero_notes_and_malformed_counts():
    with pytest.raises(rating.RatingError):
        rating.calc_accuracy(0, 0, 0, 0)
    payload = {
        "data": {
            "playedRecords": {
                "scoreInfo": [
                    {"song_no": 1, "level": 4, "good_cnt": "not-an-int", "ok_cnt": 0, "ng_cnt": 0},
                ]
            }
        }
    }
    res = rating.normalize_scores(payload)
    assert res["rows"] == []
    assert res["diagnostics"][0]["code"] == "invalid-score"


def test_ai_coach_pack_stays_within_max_chars():
    header = "H" * 200
    blocks = ["B" * 400 for _ in range(10)]
    packed = ai_coach.pack(header, blocks)
    assert len(packed) <= ai_coach.MAX_CHARS
    assert "次要材料已省略" in packed


def test_query_gateway_dynamic_years_and_draft_fences():
    catalog = {"courses": [{"year": 2027, "region": "cn", "rank": "十段"}]}
    assert query_gateway._valid_dan_years(catalog) == {0, 2027}

    with pytest.raises(query_drafts.QueryError, match="混用"):
        query_drafts._request("preset", ["find_configuration"], {"pattern": "1112", "start_measure": 1})


def test_renderers_edge_cases_and_leaderboard_date_clamp(tmp_path):
    # progress_query_window 在月末（3月31日）查 2026-02 不再抛 ValueError，但显式 2025-02-29 仍拒绝
    mar31 = datetime(2026, 3, 31, 12, 0, tzinfo=leaderboards.BEIJING)
    start, end = leaderboards.progress_query_window("day", "2026-02", mar31)
    assert start.month == 2 and start.day == 28 and end.month == 3
    with pytest.raises(leaderboards.ProgressDateError):
        leaderboards.progress_query_window("day", "2025-02-29", mar31)

    # leaderboard_image 空 ID 与超长 ID 不崩溃
    entry_empty = leaderboards.ProgressEntry("1", "", "空ID", Decimal("9.0"), Decimal("9.1"))
    entry_long = leaderboards.ProgressEntry("2", "A" * 64, "超长ID", Decimal("9.0"), Decimal("9.0"))
    buf = BytesIO()
    leaderboard_image.render_progress_leaderboard(
        [entry_empty, entry_long],
        {},
        datetime(2026, 12, 1, tzinfo=leaderboards.BEIJING),
        datetime(2026, 12, 8, tzinfo=leaderboards.BEIJING),
        buf,
        period="week",
        as_of=datetime(2026, 12, 5, tzinfo=leaderboards.BEIJING),
    )
    assert buf.getvalue().startswith(b"\x89PNG")

    # report_image _planet_glow 局部裁剪不越界
    canvas = Image.new("RGBA", (200, 200), (0, 0, 0, 255))
    report_image._planet_glow(canvas, 5, 5, 20, "#ff6b4a")
    assert canvas.getpixel((5, 5))[0] > 0

    # profile_image 超过 24 条同步变化时限制画布高度
    many = [
        {"id": i, "level": 4, "title": f"曲{i}", "previousScore": 900000, "highScore": 910000, "delta": 10000}
        for i in range(1, 60)
    ]
    h_many = profile_image.sync_changes_height({"baseline": True, "items": many})
    h_cap = profile_image.sync_changes_height({"baseline": True, "items": many[: profile_image.MAX_SYNC_CHANGE_ITEMS]})
    assert h_many == h_cap + 56

    # medal_art 未知模板报 ValueError 而非 KeyError；空页报 ValueError
    with pytest.raises(ValueError):
        medal_art.render_animation("bound", "nonexistent")
    with pytest.raises(ValueError):
        medal_art.medal_page([], page=1)
