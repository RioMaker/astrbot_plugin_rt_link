# -*- coding: utf-8 -*-
"""rt_link 本地存储层：谱面数据加载 + SQLite 成绩/缓存存储 + 空间计量。

设计目标：
- 关键信息不缺失：每条同步记录 `raw_json` 全量保真落库，同时拆结构化列便于查询。
- 查询高效：SQLite 复合索引 + 聚合结果缓存。
- 空间可监管：单文件数据库可直接计量占用，`dbstat` 出明细与可回收空页。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_charts(path) -> dict:
    """加载谱面数据（支持 .gz 与纯 .json），返回 {(song_no, level): chart}。"""
    raw = Path(path).read_bytes()
    if str(path).endswith(".gz"):
        raw = gzip.decompress(raw)
    data = json.loads(raw.decode("utf-8"))
    charts = {}
    for chart in data:
        if not isinstance(chart, dict):
            continue
        charts[(chart.get("id"), chart.get("level"))] = chart
    # Branch supplements are bound to the exact master catalog; never load a
    # stale supplement against a different TJA/model generation.
    branch_path = Path(path).with_name("branch_profiles.v1.json.gz")
    if branch_path.is_file():
        branch_raw = branch_path.read_bytes()
        manifest = json.loads(branch_path.with_name("branch_profiles.manifest.json").read_bytes())
        branches = json.loads(gzip.decompress(branch_raw))
        catalog_hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if (branches.get("schemaVersion") != 1
                or manifest.get("sha256") != hashlib.sha256(branch_raw).hexdigest()
                or manifest.get("chartsSha256") != catalog_hash
                or branches.get("chartsSha256") != catalog_hash):
            raise ValueError("分支画像与谱面库版本不匹配")
        for item in branches["charts"]:
            chart = charts[item["id"], item["level"]]
            chart["branchProfiles"] = item["profiles"]
            chart["branchAmbiguities"] = item["ambiguous"]
    return charts


DAN_COURSE_SCHEMA_VERSION = 1


class DanCourseDataError(ValueError):
    """段位道场静态资源格式错误。"""


def load_dan_courses(path, charts: dict | None = None) -> dict:
    """加载并校验段位数据，同时建立课程与玩家曲目反查索引。"""
    raw = Path(path).read_bytes()
    if str(path).endswith(".gz"):
        raw = gzip.decompress(raw)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise DanCourseDataError("段位资源根节点必须是对象")
    if payload.get("schema_version") != DAN_COURSE_SCHEMA_VERSION:
        raise DanCourseDataError(
            f"不支持的段位资源版本：{payload.get('schema_version')}"
        )

    sources = payload.get("sources")
    courses = payload.get("courses")
    if not isinstance(sources, dict) or not isinstance(courses, list):
        raise DanCourseDataError("段位资源缺少 sources 或 courses")

    by_key = {}
    by_song = {}
    valid_regions = {"jp_worldwide", "cn"}
    valid_statuses = {
        "verified", "song_verified_level_unrated", "verified_aliases",
        "not_in_chart_resource",
        "catalog_verified_unrated",
    }
    for course in courses:
        if not isinstance(course, dict):
            raise DanCourseDataError("课程记录必须是对象")
        key = (course.get("year"), course.get("region"), course.get("rank"))
        if not isinstance(key[0], int) or key[1] not in valid_regions or not key[2]:
            raise DanCourseDataError(f"课程键无效：{key}")
        if key in by_key:
            raise DanCourseDataError(f"课程键重复：{key}")
        if any(source_id not in sources for source_id in course.get("source_ids", [])):
            raise DanCourseDataError(f"课程引用了未知来源：{key}")

        songs = course.get("songs")
        if not isinstance(songs, list) or len(songs) != 3:
            raise DanCourseDataError(f"课程必须包含三首曲目：{key}")
        if {song.get("order") for song in songs if isinstance(song, dict)} != {1, 2, 3}:
            raise DanCourseDataError(f"课程曲序无效：{key}")
        if not isinstance(course.get("conditions"), list) or not course["conditions"]:
            raise DanCourseDataError(f"课程缺少合格条件：{key}")

        for song in songs:
            level = song.get("level")
            status = song.get("mapping_status")
            candidates = song.get("song_no_candidates")
            if level not in (1, 2, 3, 4, 5) or status not in valid_statuses:
                raise DanCourseDataError(f"曲目难度或映射状态无效：{key}")
            if not isinstance(candidates, list) or any(
                not isinstance(song_no, int) or song_no <= 0 for song_no in candidates
            ):
                raise DanCourseDataError(f"曲目候选 ID 无效：{key}")
            if status == "not_in_chart_resource":
                if candidates or song.get("song_no") is not None:
                    raise DanCourseDataError(f"缺失曲目不应包含 ID：{key}")
                continue
            if not candidates or song.get("song_no") not in candidates:
                raise DanCourseDataError(f"已映射曲目缺少主 ID：{key}")
            if status == "catalog_verified_unrated" and (
                not song.get("catalog_title")
                or not song.get("mapping_evidence", "").startswith("title+level")
            ):
                raise DanCourseDataError(f"未评级曲目缺少曲库核对证据：{key}")
            if charts is not None and status != "catalog_verified_unrated" and level in (4, 5) and not any(
                (song_no, level) in charts for song_no in candidates
            ):
                raise DanCourseDataError(f"段位曲目未对应到评级谱面：{key} / {song.get('title')}")
            for song_no in candidates:
                by_song.setdefault(song_no, []).append({"course": course, "song": song})
        by_key[key] = course

    return {**payload, "by_key": by_key, "by_song": by_song}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id TEXT NOT NULL,
    song_no INTEGER NOT NULL,
    level INTEGER NOT NULL,
    source TEXT NOT NULL,
    good_cnt INTEGER,
    ok_cnt INTEGER,
    ng_cnt INTEGER,
    dondaful_cnt INTEGER,
    pound_cnt INTEGER,
    combo_cnt INTEGER,
    stage_cnt INTEGER,
    clear_cnt INTEGER,
    full_combo_cnt INTEGER,
    game_player_id TEXT,
    server TEXT,
    high_score INTEGER,
    best_score_rank INTEGER,
    highscore_datetime TEXT,
    update_datetime TEXT,
    raw_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_lookup ON scores(player_id, song_no, level);
CREATE INDEX IF NOT EXISTS idx_scores_player ON scores(player_id);

CREATE TABLE IF NOT EXISTS score_syncs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    game_player_id TEXT,
    server TEXT,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    received_count INTEGER NOT NULL,
    current_count INTEGER NOT NULL,
    changed_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_score_syncs_owner_time
ON score_syncs(owner_id, fetched_at, id);

CREATE TABLE IF NOT EXISTS score_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_id INTEGER NOT NULL,
    owner_id TEXT NOT NULL,
    game_player_id TEXT,
    server TEXT,
    song_no INTEGER NOT NULL,
    level INTEGER NOT NULL,
    source TEXT NOT NULL,
    good_cnt INTEGER,
    ok_cnt INTEGER,
    ng_cnt INTEGER,
    pound_cnt INTEGER,
    combo_cnt INTEGER,
    stage_cnt INTEGER,
    clear_cnt INTEGER,
    full_combo_cnt INTEGER,
    dondaful_cnt INTEGER,
    high_score INTEGER,
    best_score_rank INTEGER,
    highscore_datetime TEXT,
    update_datetime TEXT,
    raw_json TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE(owner_id, source, song_no, level, state_hash)
);
CREATE INDEX IF NOT EXISTS idx_score_history_lookup
ON score_history(owner_id, song_no, level, fetched_at, id);

CREATE TABLE IF NOT EXISTS rating_cache (
    player_id TEXT PRIMARY KEY,
    computed_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rating_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    game_player_id TEXT,
    server TEXT,
    captured_at TEXT NOT NULL,
    trigger TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rating_snapshots_owner_time
ON rating_snapshots(owner_id, captured_at, id);

CREATE TABLE IF NOT EXISTS rating_sync_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    game_player_id TEXT NOT NULL,
    server TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    version_key TEXT NOT NULL,
    rating REAL,
    delta REAL,
    legacy INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rating_sync_history_identity
ON rating_sync_history(owner_id, game_player_id, server, id);

CREATE TABLE IF NOT EXISTS configuration_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    game_player_id TEXT NOT NULL,
    server TEXT NOT NULL,
    source TEXT NOT NULL,
    version_key TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    payload_zlib BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_configuration_history
ON configuration_snapshots(owner_id, game_player_id, server, source, version_key, id);

CREATE TABLE IF NOT EXISTS sync_state (
    player_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    last_sync_at TEXT NOT NULL,
    last_sync_ok INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value_json TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS song_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    song_no INTEGER NOT NULL,
    alias TEXT NOT NULL,
    song_title TEXT NOT NULL,
    song_title_ja TEXT,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_alias_name ON song_aliases(alias COLLATE NOCASE);
"""


class ScoreDatabase:
    """SQLite 存储。所有方法为同步实现，由调用方用 asyncio.to_thread 包裹。"""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)
            self._ensure_score_columns()
            self._import_rating_snapshots()

    @contextmanager
    def transaction(self):
        """共享表操作与成绩写入使用同一锁，异常时整体回滚。"""
        with self._lock, self._conn:
            yield self._conn

    def _ensure_score_columns(self) -> None:
        """为旧数据库补充当前成绩表的新字段，不破坏已有数据。"""
        existing = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(scores)").fetchall()
        }
        columns = {
            "pound_cnt": "INTEGER", "combo_cnt": "INTEGER", "stage_cnt": "INTEGER",
            "clear_cnt": "INTEGER", "full_combo_cnt": "INTEGER",
            "game_player_id": "TEXT", "server": "TEXT",
        }
        for name, sql_type in columns.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE scores ADD COLUMN {name} {sql_type}")

    def _import_rating_snapshots(self) -> None:
        # The marker and the import commit together, including when two opens race.
        marker = self._conn.execute(
            "INSERT OR IGNORE INTO kv(key, value_json, updated_at) VALUES (?, ?, ?)",
            ("rating_sync_history_imported", "true", now_iso()),
        )
        if not marker.rowcount:
            return
        self._conn.execute(
            """
            WITH snapshots AS (
                SELECT id, owner_id, game_player_id, server, captured_at,
                    ROUND(json_extract(payload_json, '$.summary.rating'), 2) AS rating,
                    json_array(
                        json_extract(payload_json, '$.scoreSource'),
                        json_extract(payload_json, '$.algorithmVersion'),
                        json_extract(payload_json, '$.catalogVersion'),
                        json_extract(payload_json, '$.catalogSchemaVersion')
                    ) AS version_key
                FROM rating_snapshots
                WHERE game_player_id != '' AND server != ''
                    AND CASE WHEN json_valid(payload_json)
                        THEN json_type(payload_json, '$.summary.rating') IN ('real', 'integer')
                    END
            ), ordered AS (
                SELECT *, LAG(rating) OVER series AS previous_rating,
                    LAG(version_key) OVER series AS previous_version
                FROM snapshots
                WINDOW series AS (
                    PARTITION BY owner_id, game_player_id, server ORDER BY captured_at, id
                )
            )
            INSERT INTO rating_sync_history
                (owner_id, game_player_id, server, captured_at, version_key, rating, delta, legacy)
            SELECT owner_id, game_player_id, server, captured_at, version_key, rating,
                CASE WHEN version_key = previous_version THEN ROUND(rating - previous_rating, 2) END,
                1
            FROM ordered ORDER BY captured_at, id
            """
        )

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.commit()
            finally:
                self._conn.close()

    # -- 成绩写入 / 读取 ----------------------------------------------------
    def replace_scores(
        self,
        player_id: str,
        source: str,
        rows: list,
        fetched_at: str | None = None,
        game_player_id: str | None = None,
        server: str | None = None,
        *,
        sync_metadata: dict | None = None,
    ) -> int:
        """更新当前最佳成绩，并把每次同步及变化状态写入历史表。"""
        fetched_at = fetched_at or now_iso()
        player_id = str(player_id)
        current = {}
        for row in rows:
            key = (row["id"], row["level"])
            rank_key = (
                int(row.get("high_score") or 0), int(row.get("best_score_rank") or 0),
                str(row.get("update_datetime") or row.get("highscore_datetime") or ""),
            )
            previous = current.get(key)
            if previous is None or rank_key > previous[0]:
                current[key] = (rank_key, row)
        current_rows = [item[1] for item in current.values()]

        with self._lock, self._conn:
            sync_cur = self._conn.execute(
                "INSERT INTO score_syncs "
                "(owner_id, game_player_id, server, source, fetched_at, received_count, current_count) "
                "VALUES (?,?,?,?,?,?,?)",
                (player_id, game_player_id, server, source, fetched_at, len(rows), len(current_rows)),
            )
            sync_id = int(sync_cur.lastrowid)
            changed_count = 0
            for r in rows:
                raw_json = json.dumps(r.get("raw") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                state = {
                    key: r.get(key) for key in (
                        "good_cnt", "ok_cnt", "ng_cnt", "pound_cnt", "combo_cnt",
                        "stage_cnt", "clear_cnt", "full_combo_cnt", "dondaful_cnt",
                        "high_score", "best_score_rank", "highscore_datetime", "update_datetime",
                    )
                }
                state["raw"] = raw_json
                legacy_hash = hashlib.sha256(
                    json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                # 旧哈希只包含成绩内容。将游戏身份纳入哈希，避免换绑后相同成绩被旧账号吞掉。
                identity_key = json.dumps((game_player_id, server, legacy_hash), separators=(",", ":"))
                state_hash = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
                history_cur = self._conn.execute(
                    """
                    INSERT INTO score_history
                    (sync_id, owner_id, game_player_id, server, song_no, level, source,
                     good_cnt, ok_cnt, ng_cnt, pound_cnt, combo_cnt, stage_cnt, clear_cnt,
                     full_combo_cnt, dondaful_cnt, high_score, best_score_rank,
                     highscore_datetime, update_datetime, raw_json, state_hash, fetched_at)
                    SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM score_history
                        WHERE owner_id=? AND source=? AND song_no=? AND level=? AND state_hash=?
                        AND game_player_id IS ? AND server IS ?
                    )
                    ON CONFLICT(owner_id, source, song_no, level, state_hash) DO NOTHING
                    """,
                    (
                        sync_id, player_id, game_player_id, server, r["id"], r["level"], source,
                        r.get("good_cnt"), r.get("ok_cnt"), r.get("ng_cnt"), r.get("pound_cnt"),
                        r.get("combo_cnt"), r.get("stage_cnt"), r.get("clear_cnt"),
                        r.get("full_combo_cnt"), r.get("dondaful_cnt"), r.get("high_score"),
                        r.get("best_score_rank"), r.get("highscore_datetime"),
                        r.get("update_datetime"), raw_json, state_hash, fetched_at,
                        player_id, source, r["id"], r["level"], legacy_hash, game_player_id, server,
                    ),
                )
                changed_count += history_cur.rowcount

            self._conn.execute("DELETE FROM scores WHERE player_id=? AND source=?", (player_id, source))
            self._conn.executemany(
                """
                INSERT INTO scores
                (player_id, song_no, level, source, good_cnt, ok_cnt, ng_cnt, dondaful_cnt,
                 pound_cnt, combo_cnt, stage_cnt, clear_cnt, full_combo_cnt, game_player_id,
                 server, high_score, best_score_rank, highscore_datetime, update_datetime,
                 raw_json, fetched_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        player_id, r["id"], r["level"], source,
                        r.get("good_cnt"), r.get("ok_cnt"), r.get("ng_cnt"), r.get("dondaful_cnt"),
                        r.get("pound_cnt"), r.get("combo_cnt"), r.get("stage_cnt"),
                        r.get("clear_cnt"), r.get("full_combo_cnt"), game_player_id, server,
                        r.get("high_score"), r.get("best_score_rank"),
                        r.get("highscore_datetime"), r.get("update_datetime"),
                        json.dumps(r.get("raw") or {}, ensure_ascii=False), fetched_at,
                    )
                    for r in current_rows
                ],
            )
            self._conn.execute(
                "UPDATE score_syncs SET changed_count=? WHERE id=?", (changed_count, sync_id)
            )
            for key, value in (sync_metadata or {}).items():
                self._write_kv(key, value, fetched_at)
            return len(current_rows)

    def get_scores(self, player_id: str, source: str | None = None) -> list:
        with self._lock:
            if source:
                cur = self._conn.execute(
                    "SELECT * FROM scores WHERE player_id=? AND source=? ORDER BY song_no, level",
                    (player_id, source),
                )
            else:
                cur = self._conn.execute(
                    "SELECT * FROM scores WHERE player_id=? ORDER BY song_no, level", (player_id,)
                )
            return [dict(r) for r in cur.fetchall()]

    def get_player_history(
        self,
        player_id: str,
        song_no: int,
        level: int,
        source: str | None = None,
        *,
        game_player_id: str | None = None,
        server: str | None = None,
    ) -> list:
        """指定谱面的历史记录（按时间升序），用于成长趋势。"""
        sql = "SELECT * FROM score_history WHERE owner_id=? AND song_no=? AND level=?"
        args = [str(player_id), song_no, level]
        if source:
            sql += " AND source=?"
            args.append(source)
        if game_player_id is not None:
            sql += " AND game_player_id=?"
            args.append(str(game_player_id))
        if server is not None:
            sql += " AND server=?"
            args.append(server)
        sql += " ORDER BY COALESCE(NULLIF(update_datetime, ''), NULLIF(highscore_datetime, ''), fetched_at), id"
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, args)]

    def reset_current_player(self, player_id: str) -> None:
        """重新绑定时清除当前态与缓存，保留带游戏账号标识的历史记录。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM scores WHERE player_id=?", (str(player_id),))
            self._conn.execute("DELETE FROM rating_cache WHERE player_id=?", (str(player_id),))
            self._conn.execute("DELETE FROM sync_state WHERE player_id=?", (str(player_id),))
            self._conn.execute(
                "DELETE FROM kv WHERE key=?", (f"score_storage_schema:{player_id}",)
            )

    def get_score_syncs(self, player_id: str, limit: int = 20) -> list:
        """读取最近同步批次，便于确认每次同步与新增历史状态数量。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM score_syncs WHERE owner_id=? ORDER BY id DESC LIMIT ?",
                (str(player_id), max(int(limit), 0)),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_known_owners(self) -> list[str]:
        """Include legacy users whose credentials have already been removed."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT player_id AS owner FROM scores "
                "UNION SELECT owner_id FROM score_syncs "
                "UNION SELECT owner_id FROM rating_snapshots "
                "UNION SELECT player_id FROM rating_cache"
            ).fetchall()
        return [str(row["owner"]) for row in rows if row["owner"]]

    def get_latest_score_sync(self, owner, player_id=None, server=None) -> dict | None:
        sql = "SELECT * FROM score_syncs WHERE owner_id=?"
        args = [str(owner)]
        if player_id is not None:
            sql += " AND game_player_id=? AND server=?"
            args.extend([str(player_id), str(server)])
        with self._lock:
            row = self._conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None

    def list_latest_score_sync_identities(self) -> dict[str, dict[str, str]]:
        """读取每个所有者最后一批同步中留存的游戏身份。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT owner_id, game_player_id, server FROM score_syncs "
                "WHERE id IN (SELECT MAX(id) FROM score_syncs GROUP BY owner_id) "
                "AND game_player_id IS NOT NULL AND game_player_id != ''"
            ).fetchall()
        return {
            row["owner_id"]: {"player_id": row["game_player_id"], "server": row["server"] or ""}
            for row in rows
        }

    # -- 聚合缓存 ----------------------------------------------------------
    def put_rating_cache(self, player_id: str, payload: dict) -> None:
        with self._lock, self._conn:
            self._write_rating_cache(player_id, payload, now_iso())

    def _write_rating_cache(self, player_id, payload, timestamp) -> None:
        self._conn.execute(
            "INSERT INTO rating_cache (player_id, computed_at, payload_json) VALUES (?,?,?) "
            "ON CONFLICT(player_id) DO UPDATE SET computed_at=excluded.computed_at, "
            "payload_json=excluded.payload_json",
            (player_id, timestamp, json.dumps(payload, ensure_ascii=False)),
        )

    def get_rating_cache(self, player_id: str) -> dict | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT payload_json FROM rating_cache WHERE player_id=?", (player_id,)
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            value = json.loads(row["payload_json"])
            return value if isinstance(value, dict) else None
        except (ValueError, TypeError):
            return None

    # -- 每次同步的综合 Rating ----------------------------------------------
    def save_rating_sync(self, owner_id, source, cache, version, *, profile_baseline=None) -> None:
        """同步成功时原子保存评级、变化值、缓存和同步状态。"""
        owner_id = str(owner_id)
        meta = cache["meta"]
        identity = (owner_id, str(meta["playerId"]), str(meta["server"]))
        captured_at = cache["profileSyncedAt"]
        version_key = json.dumps((source, *version), ensure_ascii=False, separators=(",", ":"))
        rating = (cache.get("summary") or {}).get("rating")
        with self._lock, self._conn:
            self._write_rating_cache(owner_id, cache, captured_at)
            previous = self._conn.execute(
                """
                SELECT rating, version_key FROM rating_sync_history
                WHERE owner_id=? AND game_player_id=? AND server=? ORDER BY id DESC LIMIT 1
                """,
                identity,
            ).fetchone()
            delta = None
            if (
                rating is not None and previous and previous["rating"] is not None
                and previous["version_key"] == version_key
            ):
                delta = round(rating - previous["rating"], 2)
            self._conn.execute(
                """
                INSERT INTO rating_sync_history
                    (owner_id, game_player_id, server, captured_at, version_key, rating, delta)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (*identity, captured_at, version_key, rating, delta),
            )
            if profile_baseline is not None:
                self._write_kv(f"profile_values:{owner_id}:{source}", profile_baseline, captured_at)
            self._write_sync_state(owner_id, source, True, captured_at)

    def list_rating_sync_identities(self, owner_id) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT game_player_id AS player_id, server FROM rating_sync_history
                WHERE owner_id=? GROUP BY game_player_id, server ORDER BY MAX(id) DESC
                """,
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_rating_sync_history(self, owner_id, player_id, server, *, before=None, limit=30) -> dict:
        sql = """
            SELECT id, captured_at, rating, delta, legacy FROM rating_sync_history
            WHERE owner_id=? AND game_player_id=? AND server=?
        """
        params = [owner_id, player_id, server]
        if before is not None:
            sql += " AND id<?"
            params.append(before)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit + 1)).fetchall()
        items = [
            {
                "captured_at": row["captured_at"], "rating": row["rating"],
                "delta": row["delta"], "legacy": bool(row["legacy"]),
            }
            for row in rows[:limit]
        ]
        return {"items": items, "next_before": str(rows[limit - 1]["id"]) if len(rows) > limit else None}

    # -- Rating 历史快照 ---------------------------------------------------
    def add_rating_snapshot(
        self,
        owner_id: str,
        trigger: str,
        payload: dict,
        captured_at: str | None = None,
    ) -> int:
        """追加一份不可变分析快照，供后续生成玩家成长曲线。"""
        meta = payload.get("meta") or {}
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO rating_snapshots "
                "(owner_id, game_player_id, server, captured_at, trigger, payload_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    str(owner_id),
                    str(meta.get("playerId") or "") or None,
                    str(meta.get("server") or "") or None,
                    captured_at or now_iso(),
                    str(trigger),
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_rating_snapshots(
        self,
        owner_id: str,
        limit: int | None = None,
        since: str | None = None,
    ) -> list[dict]:
        """按时间升序读取快照；limit 取最近 N 条后仍按升序返回。"""
        sql = "SELECT * FROM rating_snapshots WHERE owner_id=?"
        params: list = [str(owner_id)]
        if since:
            sql += " AND captured_at>=?"
            params.append(since)
        sql += " ORDER BY captured_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(int(limit), 0))
        with self._lock:
            rows = [dict(row) for row in self._conn.execute(sql, params).fetchall()]
        result = []
        for row in reversed(rows):
            try:
                row["payload"] = json.loads(row.pop("payload_json"))
            except (ValueError, TypeError):
                row["payload"] = {}
                row.pop("payload_json", None)
            result.append(row)
        return result

    def get_rating_progress_snapshots(self, owner, player_id, server, start, end):
        """Read the last baseline before start and observations in [start, end)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT captured_at,
                    json_extract(payload_json, '$.summary.rating') AS rating,
                    json_extract(payload_json, '$.algorithmVersion') AS algorithm,
                    json_extract(payload_json, '$.catalogVersion') AS catalog,
                    json_extract(payload_json, '$.catalogSchemaVersion') AS catalog_schema,
                    json_extract(payload_json, '$.scoreSource') AS score_source
                FROM rating_snapshots
                WHERE owner_id=? AND game_player_id=? AND server=? AND captured_at<?
                    AND json_valid(payload_json)
                    AND (captured_at>=? OR id=(
                        SELECT id FROM rating_snapshots
                        WHERE owner_id=? AND game_player_id=? AND server=? AND captured_at<?
                            AND json_valid(payload_json)
                        ORDER BY captured_at DESC, id DESC LIMIT 1
                    ))
                ORDER BY captured_at, id
                """,
                (owner, player_id, server, end, start, owner, player_id, server, start),
            ).fetchall()
            snapshots = [dict(row) for row in rows]
            if len(snapshots) == 1 and snapshots[0]["captured_at"] >= start:
                # Identical scores produce no new Rating point. Count only the
                # selected feed: one sync can fetch both Kinoko and Hiroba.
                point = snapshots[0]
                point["repeated_sync"] = self._conn.execute(
                    """
                    SELECT 1 FROM score_syncs
                    WHERE owner_id=? AND game_player_id=? AND server=? AND source=?
                        AND fetched_at>=? AND fetched_at<? AND current_count>0
                    LIMIT 1 OFFSET 1
                    """,
                    (owner, player_id, server, point["score_source"], start, end),
                ).fetchone() is not None
        return snapshots

    def add_configuration_snapshot(self, owner_id, payload, captured_at=None) -> bool:
        """Append only if scoring inputs changed since the last compatible sync."""
        key = self._configuration_identity(owner_id, payload)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode('utf-8')
        # meta may include fetch timestamps; only scoring evidence decides change.
        evidence = json.dumps(payload['inputs'], sort_keys=True, separators=(",", ":"), allow_nan=False).encode('utf-8')
        digest = hashlib.sha256(evidence).hexdigest()
        with self._lock, self._conn:
            last = self._conn.execute(
                'SELECT input_hash FROM configuration_snapshots WHERE owner_id=? AND game_player_id=? AND server=? AND source=? AND version_key=? ORDER BY id DESC LIMIT 1', key
            ).fetchone()
            if last and last['input_hash'] == digest:
                return False
            self._conn.execute(
                'INSERT INTO configuration_snapshots (owner_id,game_player_id,server,source,version_key,captured_at,input_hash,payload_zlib) VALUES (?,?,?,?,?,?,?,?)',
                (*key, captured_at or now_iso(), digest, zlib.compress(encoded, 6))
            )
        return True

    @staticmethod
    def _configuration_identity(owner_id, payload):
        config = payload['configurations']
        version = '|'.join((payload['algorithmVersion'], config['version'], config['resourceHash'], config['chartsHash']))
        return (str(owner_id), str(payload['meta']['playerId']), str(payload['meta']['server']), payload['source'], version)

    def get_configuration_snapshots(self, owner_id, payload, limit=90):
        key = self._configuration_identity(owner_id, payload)
        with self._lock:
            rows = self._conn.execute(
                'SELECT captured_at,payload_zlib FROM configuration_snapshots WHERE owner_id=? AND game_player_id=? AND server=? AND source=? AND version_key=? ORDER BY id DESC LIMIT ?',
                (*key, min(max(int(limit), 1), 365))
            ).fetchall()
        return [{'captured_at':row['captured_at'], 'payload':json.loads(zlib.decompress(row['payload_zlib']))} for row in reversed(rows)]

    # -- 同步状态 ----------------------------------------------------------
    def set_sync_state(self, player_id: str, source: str, ok: bool) -> None:
        with self._lock, self._conn:
            self._write_sync_state(player_id, source, ok, now_iso())

    def _write_sync_state(self, player_id, source, ok, timestamp) -> None:
        self._conn.execute(
            "INSERT INTO sync_state (player_id, source, last_sync_at, last_sync_ok) VALUES (?,?,?,?) "
            "ON CONFLICT(player_id) DO UPDATE SET source=excluded.source, "
            "last_sync_at=excluded.last_sync_at, last_sync_ok=excluded.last_sync_ok",
            (player_id, source, timestamp, 1 if ok else 0),
        )

    def get_sync_state(self, player_id: str) -> dict | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM sync_state WHERE player_id=?", (player_id,)
            )
            row = cur.fetchone()
        return dict(row) if row else None

    # -- 通用 KV（低空间告警标记等） --------------------------------------
    def kv_get(self, key: str, default=None):
        with self._lock:
            cur = self._conn.execute("SELECT value_json FROM kv WHERE key=?", (key,))
            row = cur.fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except (ValueError, TypeError):
            return default

    def _write_kv(self, key: str, value, updated_at: str) -> None:
        self._conn.execute(
            "INSERT INTO kv (key, value_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), updated_at),
        )

    def kv_set(self, key: str, value) -> None:
        with self._lock, self._conn:
            self._write_kv(key, value, now_iso())

    # -- 歌曲别名（两步确认 + 管理员审批） ---------------------------------
    def add_alias_request(self, song_no: int, alias: str, song_title: str, song_title_ja: str | None, created_by: str) -> int | None:
        """插入待审批别名；别名已存在（pending/approved，大小写不敏感）时返回 None。"""
        alias = (alias or "").strip()
        with self._lock:
            exists = self._conn.execute(
                "SELECT id FROM song_aliases WHERE alias=? COLLATE NOCASE", (alias,)
            ).fetchone()
            if exists:
                return None
            try:
                cur = self._conn.execute(
                    "INSERT INTO song_aliases "
                    "(song_no, alias, song_title, song_title_ja, created_by, status, created_at) "
                    "VALUES (?,?,?,?,?, 'pending', ?)",
                    (song_no, alias, song_title, song_title_ja, created_by, now_iso()),
                )
                self._conn.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError:
                return None

    def list_pending_aliases(self) -> list:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM song_aliases WHERE status='pending' ORDER BY id"
            )
            return [dict(r) for r in cur.fetchall()]

    def approve_aliases(self, ids: list[int]) -> list[int]:
        """批量通过审批，返回实际通过的 id 列表。"""
        approved = []
        with self._lock:
            for i in ids:
                cur = self._conn.execute(
                    "UPDATE song_aliases SET status='approved', reviewed_at=? "
                    "WHERE id=? AND status='pending'",
                    (now_iso(), i),
                )
                if cur.rowcount:
                    approved.append(i)
            self._conn.commit()
        return approved

    def get_approved_aliases(self) -> dict:
        """返回 {alias_lower: song_no}，用于查询时别名解析。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT alias, song_no FROM song_aliases WHERE status='approved'"
            )
            return {r["alias"].strip().lower(): r["song_no"] for r in cur.fetchall()}

    # -- 空间计量 ----------------------------------------------------------
    def storage_stats(self) -> dict:
        with self._lock:
            page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
            page_count = self._conn.execute("PRAGMA page_count").fetchone()[0]
            freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
            scores_count = self._conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
            score_history_count = self._conn.execute("SELECT COUNT(*) FROM score_history").fetchone()[0]
            score_sync_count = self._conn.execute("SELECT COUNT(*) FROM score_syncs").fetchone()[0]
            cache_count = self._conn.execute("SELECT COUNT(*) FROM rating_cache").fetchone()[0]
            snapshot_count = self._conn.execute("SELECT COUNT(*) FROM rating_snapshots").fetchone()[0]
            configuration_count, configuration_bytes = self._conn.execute(
                'SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_zlib)),0) FROM configuration_snapshots'
            ).fetchone()
            kv_count = self._conn.execute("SELECT COUNT(*) FROM kv").fetchone()[0]
            current_content_bytes = self._conn.execute(
                "SELECT COALESCE(SUM(LENGTH(raw_json)),0) FROM scores"
            ).fetchone()[0]
            history_content_bytes = self._conn.execute(
                "SELECT COALESCE(SUM(LENGTH(raw_json)),0) FROM score_history"
            ).fetchone()[0]
            by_source = {
                r["source"]: r["n"]
                for r in self._conn.execute(
                    "SELECT source, COUNT(*) AS n FROM scores GROUP BY source"
                ).fetchall()
            }
            by_player = {
                r["player_id"]: r["n"]
                for r in self._conn.execute(
                    "SELECT player_id, COUNT(*) AS n FROM scores GROUP BY player_id"
                ).fetchall()
            }
        db_bytes = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        return {
            "db_bytes": db_bytes,
            "page_size": page_size,
            "page_count": page_count,
            "reclaimable_bytes": freelist * page_size,
            "scores_count": scores_count,
            "score_history_count": score_history_count,
            "score_sync_count": score_sync_count,
            "cache_count": cache_count,
            "snapshot_count": snapshot_count,
            "configuration_snapshot_count": configuration_count,
            "configuration_content_bytes": configuration_bytes,
            "kv_count": kv_count,
            "content_bytes": current_content_bytes + history_content_bytes,
            "current_content_bytes": current_content_bytes,
            "history_content_bytes": history_content_bytes,
            "by_source": by_source,
            "by_player": by_player,
        }

    def vacuum(self) -> dict:
        """回收空页，返回回收前后文件大小。"""
        before = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        with self._lock:
            self._conn.execute("VACUUM")
        after = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        return {"before_bytes": before, "after_bytes": after}
