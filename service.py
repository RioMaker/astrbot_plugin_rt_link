# -*- coding: utf-8 -*-
"""rt_link 核心服务层：绑定管理、菌菌同步/转义落库、玩家 Rating 画像与查询。

与 AstrBot 解耦，可独立测试。依赖 rating.py（算法）与 storage.py（SQLite 存储）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from time import monotonic
from typing import ClassVar
from weakref import WeakKeyDictionary

# 包加载（AstrBot）时用相对导入；本地直接运行 service.py 时回退到绝对导入。
if __package__:
    from . import ai_coach
    from . import query_gateway
    from . import improve_text as improve_text_mod
    from . import rating as rating_mod
    from . import score_query as score_query_mod
    from . import score_rank as score_rank_mod
    from . import song_alias as song_alias_mod
    from .account_identity import unbound_message
    from .api_client import KinokoClient, KinokoAPIError
    from .sakura_client import SakuraMaintenanceError, normalize_sakura
    from .dan_query import evaluate_player_dan_text
    from .help_image import render_help_image
    from .improve_image import render_improve_image
    from .profile_image import render_profile_image, render_configuration_image, render_update_image
    from .profile_data import (load_configuration_catalog, configuration_scores,
                               unique_score_rows, score_sync_changes, add_profile_rating_changes, profile_rating_baseline, configuration_history_payload,
                               archive_configuration_resources, CONFIGURATION_ALGORITHM)
    from .report_image import render_report_image
    from .weakness_image import render_weakness_image
    from .storage import ScoreDatabase
else:
    import ai_coach
    import query_gateway
    import improve_text as improve_text_mod
    import rating as rating_mod
    import score_query as score_query_mod
    import score_rank as score_rank_mod
    import song_alias as song_alias_mod
    from account_identity import unbound_message
    from api_client import KinokoClient, KinokoAPIError
    from sakura_client import SakuraMaintenanceError, normalize_sakura
    from dan_query import evaluate_player_dan_text
    from help_image import render_help_image
    from improve_image import render_improve_image
    from profile_image import render_profile_image, render_configuration_image, render_update_image
    from profile_data import (load_configuration_catalog, configuration_scores,
                              unique_score_rows, score_sync_changes, add_profile_rating_changes, profile_rating_baseline, configuration_history_payload,
                              archive_configuration_resources, CONFIGURATION_ALGORITHM)
    from report_image import render_report_image
    from weakness_image import render_weakness_image
    from storage import ScoreDatabase

DIFFICULTY_NAMES = {
    1: "梅（简单）",
    2: "竹（一般）",
    3: "松（困难）",
    4: "鬼（魔王）",
    5: "里鬼（里魔王）",
}

# 精简画像缓存的数据契约版本。字段新增后提升版本，避免继续读取旧缓存
# 中缺少图片证据字段或节奏配置常见度分组。
RATING_CACHE_SCHEMA = 9
RATING_HISTORY_SCHEMA = 2
RATING_ALGORITHM_VERSION = rating_mod.RATING_ALGORITHM_VERSION
SCORE_STORAGE_SCHEMA = 2
NO_RATED_SCORES_MESSAGE = "当前没有可生成 Rating 的成绩。"


def _catalog_identity() -> tuple[str, int | None]:
    """读取随插件发布的谱面模型标识，失败时保留明确的 unknown。"""
    manifest_path = Path(__file__).resolve().parent / "resource" / "charts.manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return str(manifest.get("catalogVersion") or manifest.get("modelId") or "unknown"), manifest.get("schemaVersion")
    except (OSError, ValueError, TypeError):
        return "unknown", None


CATALOG_VERSION, CATALOG_SCHEMA_VERSION = _catalog_identity()


def difficulty_label(level) -> str:
    name = DIFFICULTY_NAMES.get(level)
    return f"难度{level}·{name}" if name else f"难度{level}"


# 评价等级名称统一取自 score_rank 模块（依据 wiki 配点与極スコア表实测反推），
# 避免同一套档位在两处各写一份而分叉。
SCORE_RANK_NAMES = score_rank_mod.SCORE_RANK_NAMES


def _rank_text(rank) -> str:
    if rank is None:
        return "-"
    number = int(rank)
    name = SCORE_RANK_NAMES.get(number) if score_rank_mod.SCORE_RANK_MIN <= number <= score_rank_mod.SCORE_RANK_MAX else None
    return f"{number}" + (f"（{name}）" if name else "")


# 难度别名（用户输入 / LLM 传参都归一化到这里）
DIFFICULTY_ALIASES = {
    1: {"1", "梅", "简单", "easy", "かんたん"},
    2: {"2", "竹", "一般", "普通", "normal", "ふつう"},
    3: {"3", "松", "困难", "hard", "むずかしい"},
    4: {"4", "鬼", "魔王", "oni", "mania", "おに"},
    5: {"5", "里", "里鬼", "里魔王", "ura", "うら"},
}

# 组合名前缀（长前缀优先）：如「鬼夏祭」「里夏祭」→ (难度, 曲名关键词)
DIFFICULTY_PREFIXES = [
    ("里魔王", 5), ("里鬼", 5), ("魔王", 4),
    ("里", 5), ("鬼", 4),
    ("困难", 3), ("松", 3),
    ("一般", 2), ("普通", 2), ("竹", 2),
    ("简单", 1), ("梅", 1),
]


def parse_difficulty(text) -> int | None:
    """把难度别名/数字解析为 1-5；0/空/全部/不限 → None（表示不筛选）。"""
    if text is None:
        return None
    s = str(text).strip().lower()
    if s in ("", "0", "全部", "不限", "all"):
        return None
    for level, names in DIFFICULTY_ALIASES.items():
        if s in names:
            return level
    if s.isdigit():
        lvl = int(s)
        return lvl if 1 <= lvl <= 5 else None
    return None


def parse_song_query(text) -> tuple[int | None, str]:
    """从「鬼夏祭」「里夏祭」「夏祭」中拆出 (难度, 曲名关键词)。"""
    t = (text or "").strip()
    if not t:
        return None, ""
    for prefix, level in DIFFICULTY_PREFIXES:
        if t.startswith(prefix):
            rest = t[len(prefix):].strip()
            if rest:
                return level, rest
    return None, t


class BindingsStore:
    """绑定存储抽象接口。"""

    async def load(self) -> dict:
        raise NotImplementedError

    async def save(self, data: dict) -> None:
        raise NotImplementedError


class MemoryBindingsStore(BindingsStore):
    def __init__(self, initial: dict | None = None):
        self._data = dict(initial or {})

    async def load(self) -> dict:
        return dict(self._data)

    async def save(self, data: dict) -> None:
        self._data = dict(data)


class JsonFileBindingsStore(BindingsStore):
    def __init__(self, path: str):
        self.path = path

    def _load_sync(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("绑定存储文件格式无效。")
        return data

    def _save_sync(self, data: dict) -> None:
        d = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".bindings-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    async def load(self) -> dict:
        return await asyncio.to_thread(self._load_sync)

    async def save(self, data: dict) -> None:
        await asyncio.to_thread(self._save_sync, data)


class _NullLogger:
    def warning(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


def _slim_song(row: dict) -> dict:
    """从分析结果 record 中提取最简曲目引用。"""
    return {
        "id": row.get("id"),
        "level": row.get("level"),
        "title": row.get("title"),
        "rating": round(row.get("rating") or 0, 2),
        "accuracy": row.get("accuracy"),
        "constant": row.get("constant"),
        "aiConstant": row.get("aiConstant"),
    }


def _slim_result(result: dict) -> dict:
    """把 analyze() 全量结果压缩为可缓存 JSON（去掉 chart/feature 大对象）。"""
    records = []
    for r in result["records"]:
        records.append({
            "id": r.get("id"),
            "level": r.get("level"),
            "title": r.get("title"),
            "titleJa": (r.get("chart") or {}).get("titleJa"),
            "genre": (r.get("chart") or {}).get("genre"),
            "rating": r.get("rating"),
            "accuracy": r.get("accuracy"),
            "constant": r.get("constant"),
            "aiConstant": r.get("aiConstant"),
            "aiConstantRaw": r.get("aiConstantRaw"),
            "highScore": r.get("highScore"),
            "bestScoreRank": r.get("bestScoreRank"),
            "fullComboCount": r.get("fullComboCount"),
            "dondafulComboCount": r.get("dondafulComboCount"),
            "goodCount": r.get("goodCount"),
            "okCount": r.get("okCount"),
            "ngCount": r.get("ngCount"),
            "poundCount": r.get("poundCount"),
            "clearCount": r.get("clearCount"),
            "updatedAt": r.get("updatedAt"),
            "aiV2": r.get("aiV2"),
            "branchProfile": r.get("branchProfile"),
            "branchPaths": r.get("branchPaths"),
            "totalNotes": r.get("totalNotes"),
        })

    def slim_family(f):
        return {
            "key": f["key"],
            "score": round(f["score"], 2),
            "charts": f["charts"],
            "exposure": round(f.get("exposure") or 0, 3),
            "best": [_slim_song(b) for b in f.get("best", [])],
        }

    feature_ability = {
        "families": [slim_family(f) for f in result["featureAbility"]["families"]],
        "strengths": [slim_family(f) for f in result["featureAbility"]["strengths"]],
        "weaknesses": [slim_family(f) for f in result["featureAbility"]["weaknesses"]],
        "matchedCharts": result["featureAbility"]["matchedCharts"],
    }

    def slim_cell(c):
        return {
            "key": c.get("key"), "pattern": c.get("pattern"), "bpmBand": c.get("bpmBand"),
            "score": round(c.get("score") or 0, 2), "charts": c.get("charts"),
            "exposure": round(c.get("exposure") or 0, 3),
            "compoundRatio": round(c.get("compoundRatio") or 0, 3),
            "averageBpm": round(c.get("averageBpm") or 0, 1),
            "catalogCharts": c.get("catalogCharts"),
            "catalogCoverage": round(c.get("catalogCoverage"), 6) if c.get("catalogCoverage") is not None else None,
            "rarity": c.get("rarity") or "common",
            "best": [_slim_song(b) for b in c.get("best", [])],
        }

    rhythm_ability = {
        "cells": [slim_cell(c) for c in result["rhythmAbility"]["cells"]],
        "best": [slim_cell(c) for c in result["rhythmAbility"]["best"]],
        "weakest": [slim_cell(c) for c in result["rhythmAbility"]["weakest"]],
        "rareWeakest": [slim_cell(c) for c in result["rhythmAbility"].get("rareWeakest", [])],
        "catalogCharts": result["rhythmAbility"].get("catalogCharts"),
        "rareCatalogCoverageThreshold": result["rhythmAbility"].get("rareCatalogCoverageThreshold"),
        "visual": {
            k: slim_cell(v) for k, v in result["rhythmAbility"]["visual"].items()
        },
    }

    # analyze() 会丢弃「谱面资料版本不一致」或「精度低于阈值」的成绩。这些曲目玩家其实打过，
    # 必须单独记下来：否则检索时会把它们误报成「未游玩」。
    rated_keys = {(item["id"], item["level"]) for item in records}
    unrated = []
    for diagnostic in result.get("diagnostics") or []:
        song_no, level = diagnostic.get("id"), diagnostic.get("level")
        if song_no is None or level is None or (song_no, level) in rated_keys:
            continue
        unrated.append({
            "id": song_no,
            "level": level,
            "code": diagnostic.get("code") or "",
            "reason": diagnostic.get("message") or "",
        })

    return {
        "_cacheSchema": RATING_CACHE_SCHEMA,
        "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
        "_ts": time.time(),
        "summary": {k: round(v, rating_mod.TOTAL_RT_DIGITS if k == "rating" else 2)
                    for k, v in result["summary"].items()},
        "ourTaikoV1": {
            "summary": {k: round(v, 2) for k, v in result["ourTaikoV1"]["summary"].items()},
            "chartCount": result["ourTaikoV1"]["chartCount"],
        },
        "counts": result["counts"],
        "meta": result["meta"],
        "records": records,
        "unrated": unrated,
        "featureAbility": feature_ability,
        "rhythmAbility": rhythm_ability,
    }


def _history_snapshot(analysis: dict) -> dict:
    """提取可长期保存的成长曲线数据，不重复存储谱面明细。"""
    rhythm = analysis.get("rhythmAbility") or {}
    features = analysis.get("featureAbility") or {}
    return {
        "schema": RATING_HISTORY_SCHEMA,
        "algorithmVersion": RATING_ALGORITHM_VERSION,
        "catalogVersion": CATALOG_VERSION,
        "catalogSchemaVersion": CATALOG_SCHEMA_VERSION,
        "meta": dict(analysis.get("meta") or {}),
        "summary": dict(analysis.get("summary") or {}),
        "counts": dict(analysis.get("counts") or {}),
        "families": [
            {
                "key": item.get("key"),
                "score": item.get("score"),
                "charts": item.get("charts"),
                "exposure": item.get("exposure"),
            }
            for item in features.get("families") or []
        ],
        "rhythmCells": [
            {
                "key": item.get("key"),
                "pattern": item.get("pattern"),
                "bpmBand": item.get("bpmBand"),
                "score": item.get("score"),
                "charts": item.get("charts"),
                "catalogCharts": item.get("catalogCharts"),
                "catalogCoverage": item.get("catalogCoverage"),
                "rarity": item.get("rarity") or "common",
            }
            for item in rhythm.get("cells") or []
        ],
        "rareCatalogCoverageThreshold": rhythm.get("rareCatalogCoverageThreshold"),
    }


class ScoreService:
    """rt_link 核心业务逻辑（绑定 + 同步 + 评级画像）。"""

    def __init__(
        self,
        store: BindingsStore,
        client_factory,
        charts: dict | None = None,
        score_db: ScoreDatabase | None = None,
        score_rank: dict | None = None,
        rolls: dict | None = None,
        aliases: dict | None = None,
        default_server: str = "cn",
        sync_ttl: int = 300,
        quota_mb: int = 256,
        warn_ratio: float = 0.8,
        report_dir: str | None = None,
        logger=None,
        chart_library=None,
        chart_installer=None,
        provider="kinoko",
        alias_db=None,
        configuration_catalog=None,
    ):
        self.store = store
        self._client_factory = client_factory
        self.charts = charts or {}
        self.configuration_catalog = (
            configuration_catalog
            if configuration_catalog is not None
            else load_configuration_catalog(self.charts)
        )
        self.db = score_db
        self.medals = None  # 由多来源路由注入，共用一套用户勋章。
        self.alias_db = alias_db if alias_db is not None else score_db
        self.provider = provider
        self._sakura_resume_at = 0.0
        self.provider_label = "Sakura" if provider == "sakura" else "菌菌"
        self.score_rank = score_rank or score_rank_mod.empty_score_rank()
        # 连打资料（黄色連打秒数 / 風船）：用来把「还差几打连打」换算成秒速。
        self.rolls = rolls or score_rank_mod.empty_rolls()
        # 曲名别名索引（国服名 / 日文名 / 罗马字 / 常用别名）：段位查询与成绩检索共用。
        self.aliases = aliases or song_alias_mod.empty_aliases()
        self._builtin_alias_map = None
        self._song_index_cache = None
        self._song_index_key = None
        self._render_semaphores: WeakKeyDictionary = WeakKeyDictionary()
        self.default_server = default_server
        self.sync_ttl = sync_ttl
        self.quota_mb = quota_mb
        self.warn_ratio = warn_ratio
        self.report_dir = report_dir
        self._logger = logger or _NullLogger()
        self.chart_library = chart_library
        self.chart_installer = chart_installer

    def _render_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._render_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(2)
            self._render_semaphores[loop] = sem
        return sem

    def _resolve_output_dir(self) -> str:
        out_dir = self.report_dir
        if not out_dir and self.db is not None:
            out_dir = os.path.dirname(os.path.abspath(self.db.db_path))
        if not out_dir:
            out_dir = os.path.dirname(os.path.abspath(__file__))
        return out_dir

    @staticmethod
    def _is_nonempty_file(path: str) -> bool:
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    @staticmethod
    def _safe_filename_token(qq) -> str:
        token = re.sub(r"[^A-Za-z0-9_-]", "_", str(qq or "user"))
        return token[:64] or "user"

    def _client(self, apikey: str) -> KinokoClient:
        return self._client_factory(apikey)

    # ------------------------------------------------------------------
    # 绑定管理（沿用原逻辑）
    # ------------------------------------------------------------------
    async def verify_kinoko_bind(self, qq, apikey, player_id, server=""):
        if not qq:
            return False, "无法获取你的 QQ 号。"
        if not apikey.startswith("tk_"):
            return False, "apikey 应以 tk_ 开头，请检查后重试。"
        server = server or self.default_server
        try:
            payload = await asyncio.to_thread(
                self._client(apikey).hiroba_recent,
                player_id=player_id,
                server=server,
            )
            meta = rating_mod.normalize_scores(payload, rated_only=False)["meta"]
            self._verify_score_identity(meta, str(player_id), server)
        except KinokoAPIError as e:
            detail = str(e).replace(apikey, "[redacted]")
            return False, f"绑定失败：无法用该 apikey 查询玩家 {player_id}（{detail}）"
        except rating_mod.RatingError as error:
            return False, f"绑定失败：{error}"
        except (AttributeError, TypeError, ValueError):
            return False, "绑定失败：返回的成绩格式无效。"
        return True, (apikey, player_id, server)

    async def commit_kinoko_bind(self, qq, apikey, player_id, server) -> tuple[bool, str]:
        bindings = await self.store.load()
        bindings[qq] = {"apikey": apikey, "player_id": player_id, "server": server}
        await self.store.save(bindings)
        if self.db is not None:
            await asyncio.to_thread(self.db.reset_current_player, qq)
        return True, (
            f"绑定成功：QQ {qq} ↔ 玩家 {player_id}（{server}）。"
            "请发送 /rtlink 自动同步，或发送 /rtlink update 手动强制同步全部成绩。"
        )

    async def bind(self, qq, apikey, player_id, server="") -> tuple[bool, str]:
        ok, verified = await self.verify_kinoko_bind(qq, apikey, player_id, server)
        if not ok:
            return False, verified
        return await self.commit_kinoko_bind(qq, *verified)

    def sakura_maintenance(self):
        remaining = ceil(self._sakura_resume_at - monotonic())
        return SakuraMaintenanceError(remaining) if remaining > 0 else None

    async def _fetch_sakura(self, client):
        # Binding, manual sync and background jobs share one provider cooldown.
        if maintenance := self.sakura_maintenance():
            raise maintenance
        try:
            return await asyncio.to_thread(client.fetch)
        except SakuraMaintenanceError as error:
            self._sakura_resume_at = max(
                self._sakura_resume_at, monotonic() + error.retry_after
            )
            raise

    async def verify_sakura_bind(self, qq, token):
        if not qq:
            return False, "无法获取你的 QQ 号。"
        try:
            payload = await self._fetch_sakura(self._client(token))
            normalized = normalize_sakura(payload)
        except KinokoAPIError as error:
            detail = str(error).replace(token, "[redacted]")
            return False, f"绑定失败：{detail}"
        played = normalized["data"]["playedRecords"]
        return True, {"apikey": token, "player_id": played["userid"], "server": played["server"]}

    async def commit_sakura_bind(self, qq, binding) -> tuple[bool, str]:
        bindings = await self.store.load()
        previous = bindings.get(qq)
        bindings[qq] = binding
        await self.store.save(bindings)
        if self.db is not None and previous != binding:
            await asyncio.to_thread(self.db.reset_current_player, qq)
        return True, f"Sakura 绑定成功：玩家 {binding['player_id']}。发送 /rtlink 同步成绩。"

    async def bind_sakura(self, qq, token) -> tuple[bool, str]:
        ok, verified = await self.verify_sakura_bind(qq, token)
        if not ok:
            return False, verified
        return await self.commit_sakura_bind(qq, verified)

    async def unbind(self, qq) -> tuple[bool, str]:
        bindings = await self.store.load()
        if qq in bindings:
            del bindings[qq]
            await self.store.save(bindings)
            return True, "已解绑。"
        return False, "你还没有绑定记录。"

    async def list_bindings(self) -> str:
        bindings = await self.store.load()
        if not bindings:
            return "暂无绑定记录。"
        lines = ["当前绑定："]
        for qq, b in bindings.items():
            lines.append(f"  QQ {qq} → 玩家 {b.get('player_id')}（{b.get('server')}）")
        return "\n".join(lines)

    async def _binding(self, qq) -> dict | None:
        return (await self.store.load()).get(qq)

    @staticmethod
    def _sync_required_message(detail: str = "") -> str:
        prefix = (detail.strip() + "\n") if detail else ""
        return prefix + "全难度成绩数据尚未同步。发送 /rtlink 生成个人画像，或发送 /rtlink update 手动同步成绩。"

    async def _score_storage_ready(self, qq, binding: dict | None = None) -> bool:
        if self.db is None:
            return False
        binding = binding or await self._binding(qq)
        if not binding:
            return False
        state = await asyncio.to_thread(
            self.db.kv_get, f"score_storage_schema:{qq}", {}
        )
        if not isinstance(state, dict) or state.get("schema") != SCORE_STORAGE_SCHEMA:
            return False
        if str(state.get("playerId") or "") != str(binding.get("player_id") or ""):
            return False
        stored_server = str(state.get("server") or "")
        return not stored_server or stored_server == str(binding.get("server") or self.default_server)

    async def score_sync_reminder_text(self, qq) -> str:
        binding = await self._binding(qq)
        if not binding or await self._score_storage_ready(qq, binding):
            return ""
        return self._sync_required_message()

    # ------------------------------------------------------------------
    # 同步 / 分析
    # ------------------------------------------------------------------
    async def _sync(
        self, qq, *, attempt=None, include_unrated_overview=False
    ) -> tuple[bool, str, dict | None]:
        b = await self._binding(qq)
        if not b:
            return False, unbound_message(qq), None
        apikey = b["apikey"]
        player_id = str(b.get("player_id") or "")
        server = b.get("server") or self.default_server
        if attempt is not None:
            attempt.stage = "凭据或接口配置无效"
        client = self._client(apikey)
        if attempt is not None:
            attempt.stage = ""

        if self.provider == "sakura":
            try:
                raw = await self._fetch_sakura(client)
                payload = normalize_sakura(raw, player_id)
                actual_server = payload["data"]["playedRecords"]["server"]
                if actual_server != server:
                    if attempt is not None:
                        attempt.stage = "Sakura 服务器已变更，请重新绑定"
                    return False, "Sakura 数据服务器发生变化，请重新绑定。", None
                fetched = {"sakura": payload}
            except KinokoAPIError as error:
                if attempt is not None:
                    attempt.request_failed("sakura", error)
                detail = str(error).replace(apikey, "[redacted]")
                return False, f"查询失败：{detail}", None
        elif attempt is not None:
            # Scheduled reads are serial. A throttled first request must not
            # immediately be followed by a second request to the same provider.
            fetched = {}
            for feed, fetch in (("kinoko", client.kinoko), ("hiroba", client.hiroba)):
                try:
                    fetched[feed] = await asyncio.to_thread(fetch, player_id, server)
                except (KinokoAPIError, OSError) as error:
                    fetched[feed] = error
                    attempt.request_failed(feed, error)
                    if attempt.cooldown or (
                        isinstance(error, KinokoAPIError) and error.status in (401, 403)
                    ):
                        break
        else:
            results = await asyncio.gather(
                asyncio.to_thread(client.kinoko, player_id, server),
                asyncio.to_thread(client.hiroba, player_id, server),
                return_exceptions=True,
            )
            fetched = dict(zip(("kinoko", "hiroba"), results))

        if await self._binding(qq) != b:
            return False, "绑定在同步期间发生变化，请重新发送 /rtlink。", None
        errors, stored, previous_scores, normalized_by_source = {}, {}, {}, {}

        def _row_high_score(row):
            try:
                raw = json.loads(row["raw_json"])
                if isinstance(raw, dict):
                    return raw.get("high_score")
            except (ValueError, TypeError):
                pass
            return row.get("high_score")

        for source_name, payload in fetched.items():
            if isinstance(payload, BaseException):
                errors[source_name] = str(payload).replace(apikey, "[redacted]")
                continue
            try:
                previous = (
                    await asyncio.to_thread(self.db.get_scores, qq, source_name)
                    if self.db is not None
                    else []
                )
                previous_scores[source_name] = [
                    {**row, "high_score": _row_high_score(row)}
                    for row in previous
                    if str(row.get("game_player_id") or "") == player_id
                    and str(row.get("server") or "") == server
                ]
                normalized = await asyncio.to_thread(
                    rating_mod.normalize_scores, payload, False
                )
                await asyncio.to_thread(
                    self._store_payload,
                    qq,
                    source_name,
                    payload,
                    player_id,
                    server,
                    normalized=normalized,
                )
                stored[source_name] = payload
                normalized_by_source[source_name] = normalized
            except rating_mod.RatingError as error:
                if attempt is not None:
                    attempt.issues[source_name] = "成绩或账号校验失败"
                errors[source_name] = str(error).replace(apikey, "[redacted]")
            except Exception:  # noqa: BLE001 -- preserve the other feed on malformed data or I/O errors
                if attempt is not None:
                    attempt.issues[source_name] = "成绩解析或存储失败"
                errors[source_name] = "成绩解析或存储失败"
        if not stored:
            detail = "；".join(f"{k}: {v}" for k, v in errors.items()) or "未知错误"
            return False, f"查询失败：{detail}", None
        if attempt is not None:
            # Do not replay a committed score, rating history or medal.
            attempt.retryable = False
            attempt.stage = "评级计算或保存失败"
        try:
            for source, payload_for_rating in stored.items():
                result = await asyncio.to_thread(rating_mod.analyze, payload_for_rating, self.charts)
                if result["records"]:
                    break
        except rating_mod.RatingError as e:
            return False, f"评级计算失败：{e}", None

        def _score_overview():
            # 评级与皇冠按鬼、里鬼的最佳成绩统计，未参与 Rating 的谱面也计入。
            fields = (
                "id",
                "level",
                "title",
                "bestScoreRank",
                "clearCount",
                "fullComboCount",
                "dondafulComboCount",
            )
            rows = unique_score_rows(
                [
                    {
                        **{key: row.get(key) for key in fields},
                        "highScore": row["raw"].get("high_score"),
                    }
                    for row in normalized_by_source[source]["rows"]
                ]
            )
            for row in rows:
                row["title"] = (
                    self.charts.get((row["id"], row["level"]), {}).get("title")
                    or row["title"]
                )
            changes = score_sync_changes(previous_scores[source], rows)
            changes["source"] = source
            return {"profileScoreRows": rows, "profileSyncChanges": changes}

        rating_version = (RATING_ALGORITHM_VERSION, CATALOG_VERSION, CATALOG_SCHEMA_VERSION)
        if not result["records"]:
            if await self._binding(qq) != b:
                return False, "绑定在同步期间发生变化，请重新发送 /rtlink。", None
            synced_at = datetime.now(timezone.utc).isoformat()
            if self.db is not None:
                cache = {
                    "_cacheSchema": RATING_CACHE_SCHEMA,
                    "_ts": time.time(),
                    "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
                    "ratingUnavailable": True,
                    "meta": {"playerId": player_id, "server": server},
                    "profileSyncedAt": synced_at,
                    "profileConfigurations": {
                        "resourceHash": self.configuration_catalog.get("hash"),
                        "algorithmVersion": CONFIGURATION_ALGORITHM,
                    },
                }
                try:
                    await asyncio.to_thread(self.db.save_rating_sync, qq, source, cache, rating_version)
                except sqlite3.Error:
                    self._logger.error("记录 Rating 同步历史失败。")
                    return False, "Rating 同步记录保存失败，请重试。", None
            if self.medals is not None:
                await self.medals.after_sync(qq, None)
            overview = None
            if include_unrated_overview:
                overview = await asyncio.to_thread(_score_overview)
                overview.update(
                    meta={
                        "playerId": player_id,
                        "server": server,
                        "provider": self.provider_label,
                    },
                    profileSyncedAt=synced_at,
                    ratingUnavailable=True,
                )
            return True, f"同步完成。{NO_RATED_SCORES_MESSAGE}", overview

        def _build_slim():
            if self.provider == "sakura":
                # Sakura 不返回曲名，先补全共享的分析记录，供能力证据与推荐一并引用。
                for row in result["records"]:
                    row["title"] = self.charts.get((row["id"], row["level"]), {}).get("title") or row["title"]
            slim_obj = _slim_result(result)
            # Freeze identity from the binding used by this sync, not optional API metadata.
            slim_obj['meta'] = {**slim_obj['meta'], 'playerId': player_id, 'server': server, 'provider': self.provider_label}
            slim_obj.update(_score_overview())
            for row in slim_obj["records"]:
                row["title"] = (
                    self.charts.get((row["id"], row["level"]), {}).get("title")
                    or row["title"]
                )
            slim_obj["profileConfigurations"] = configuration_scores(
                result["records"], self.configuration_catalog
            )
            target = self._default_target_rank(result["records"])
            improvement = score_rank_mod.analyze_rank_improvements(
                result["records"],
                self.charts,
                self.score_rank,
                target,
                per_genre=3,
                rolls_data=self.rolls,
            )
            improvement['items'] = improvement['items'][:8]
            for item in improvement['items']:
                item['title'] = self.charts.get((item['id'], item['level']), {}).get('title') or item.get('title')
            slim_obj['profileImprovement'] = improvement
            slim_obj['profileSyncedAt'] = datetime.now(timezone.utc).isoformat()
            slim_obj['profileRating'] = result['summary']['rating']
            slim_obj["profileSource"] = source
            return slim_obj

        slim = await asyncio.to_thread(_build_slim)
        if self.db is not None:
            previous_profile = await asyncio.to_thread(
                self.db.kv_get, f"profile_values:{qq}:{source}", None
            )
            # Older per-source baselines kept the last visible changes only in the image cache.
            if not previous_profile or not {"profileSummary", "profileSyncChanges"}.issubset(
                previous_profile
            ):
                cached_profile = await asyncio.to_thread(self.db.get_rating_cache, qq)
                if (
                    cached_profile is not None
                    and cached_profile.get('profileSource') == source
                    and cached_profile.get('ratingAlgorithmVersion') == RATING_ALGORITHM_VERSION
                    and str((cached_profile.get('meta') or {}).get('playerId') or '') == player_id
                    and str((cached_profile.get('meta') or {}).get('server') or '') == server
                ):
                    previous_profile = cached_profile
            slim["profileSyncChanges"] = add_profile_rating_changes(
                slim["profileSyncChanges"], previous_profile, slim,
                previous_scores.get(source, []),
            )
        if await self._binding(qq) != b:
            return False, "绑定在同步期间发生变化，请重新发送 /rtlink。", None
        if self.db is not None:
            try:
                await asyncio.to_thread(
                    self.db.save_rating_sync, qq, source, slim, rating_version,
                    profile_baseline=profile_rating_baseline(slim),
                )
            except sqlite3.Error:
                self._logger.error("记录 Rating 同步历史失败。")
                return False, "Rating 同步记录保存失败，请重试。", None
            slim['_historySaved'] = await self._record_rating_snapshot(qq, slim, 'sync')
        if self.db is not None and slim['profileConfigurations']['available']:
            try:
                await asyncio.to_thread(archive_configuration_resources, Path(self.db.db_path).parent, slim['profileConfigurations'])
                await asyncio.to_thread(self.db.add_configuration_snapshot, qq, configuration_history_payload(slim), slim['profileSyncedAt'])
            except Exception as error:
                self._logger.error(f"记录配置历史失败：{error}")
                slim['_historySaved'] = False

        if self.medals is not None:
            await self.medals.after_sync(qq, slim["profileRating"])

        # 空间告警检查（同步后触发）
        warning = await self.check_storage_warning()
        if warning:
            self._logger.warning(warning)
        return True, "", slim

    @staticmethod
    def _verify_score_identity(meta, expected_player, expected_server):
        game_player_id = meta.get("playerId")
        server = meta.get("server")
        if (
            (expected_player and game_player_id and game_player_id != expected_player)
            or (expected_server and server and server != expected_server)
        ):
            raise rating_mod.RatingError("返回的成绩账号与指定的玩家 ID 或服务器不一致。")

    def _store_payload(
        self, player_id: str, source: str, payload: dict,
        expected_game_player_id: str | None = None, expected_server: str | None = None,
        *, normalized: dict | None = None,
    ) -> int:
        if normalized is None:
            normalized = rating_mod.normalize_scores(payload, rated_only=False)
        rows = []
        for r in normalized["rows"]:
            rows.append({
                "id": r["id"],
                "level": r["level"],
                "good_cnt": r["goodCount"],
                "ok_cnt": r["okCount"],
                "ng_cnt": r["ngCount"],
                "dondaful_cnt": r["dondafulComboCount"],
                "pound_cnt": r.get("poundCount"),
                "combo_cnt": r.get("comboCount"),
                "stage_cnt": r.get("stageCount"),
                "clear_cnt": r.get("clearCount"),
                "full_combo_cnt": r.get("fullComboCount"),
                "high_score": r["highScore"],
                "best_score_rank": r["bestScoreRank"],
                "highscore_datetime": (r.get("raw") or {}).get("highscore_datetime"),
                "update_datetime": r.get("updatedAt"),
                "raw": r.get("raw") or {},
            })
        meta = normalized["meta"]
        self._verify_score_identity(meta, expected_game_player_id, expected_server)
        if not rows and normalized["diagnostics"]:
            raise rating_mod.RatingError("返回的成绩记录均无法解析。")
        if self.db is None:
            return len(rows)
        game_player_id = meta.get("playerId") or expected_game_player_id
        server = meta.get("server") or expected_server
        metadata = {
            f"score_storage_schema:{player_id}": {
                "schema": SCORE_STORAGE_SCHEMA,
                "playerId": str(game_player_id or ""),
                "server": str(server or ""),
            }
        }
        if source == "sakura":
            metadata[f"source_payload:{player_id}"] = payload["sakura_userdata"]
        return self.db.replace_scores(
            player_id,
            source,
            rows,
            game_player_id=game_player_id or None,
            server=server or None,
            sync_metadata=metadata,
        )

    async def get_player_dan_capability_text(
        self, qq, catalog: dict, year: int, region: str, rank: str
    ) -> str:
        """同步后将玩家最佳单曲记录与指定段位的可计算条件对照。"""
        binding = await self._binding(qq)
        if not binding:
            return unbound_message(qq)
        if self.db is None:
            return "本地成绩存储未启用，无法评估段位课题曲。"

        _, error = await self._get_analysis(qq)
        if not await self._score_storage_ready(qq, binding):
            return error or self._sync_required_message()

        binding_server = binding.get("server") or self.default_server
        effective_region = region or ("cn" if binding_server == "cn" else "jp")
        rows = await asyncio.to_thread(self.db.get_scores, str(qq))
        rows = [
            row for row in rows
            if str(row.get("game_player_id") or "") == str(binding.get("player_id") or "")
            and (not row.get("server") or row.get("server") == binding_server)
        ]
        if not rows:
            return error or "同步完成，但没有可用于段位评估的成绩。"
        return evaluate_player_dan_text(
            catalog, rows, year=year, region=effective_region, rank=rank,
            alias_data=self.aliases,
        )

    async def get_readonly_queries_text(self, qq, queries, catalog) -> dict:
        """组合只读查询；路由层在整个批次持有当前用户锁。"""
        return await query_gateway.run_queries(
            self,
            qq,
            queries,
            catalog,
            parse_difficulty,
            score_rank_mod.parse_score_rank,
        )

    async def _get_analysis(self, qq) -> tuple[dict | None, str]:
        scope = query_gateway.ANALYSIS_SCOPE.get()
        if scope is None:
            return await self._load_analysis(qq)
        key = (id(self), str(qq))
        if key not in scope:
            scope[key] = await self._load_analysis(qq)
        return scope[key]

    async def _load_analysis(self, qq, *, refresh=False) -> tuple[dict | None, str]:
        if not qq:
            return None, "无法识别你的 QQ 号。"
        binding = await self._binding(qq)
        if not binding:
            return None, unbound_message(qq)
        if self.db is not None and not refresh:
            cache = await asyncio.to_thread(self.db.get_rating_cache, qq)
            if cache and self._rating_cache_matches(cache, binding) and await self._score_storage_ready(qq, binding):
                if cache.get("ratingUnavailable"):
                    return None, NO_RATED_SCORES_MESSAGE
                cache["meta"] = {**cache.get("meta", {}), "provider": self.provider_label}
                return cache, ""
        ok, msg, slim = await self._sync(qq)
        if not ok:
            if self.db is not None and not await self._score_storage_ready(qq, binding):
                msg = self._sync_required_message(msg)
            return None, msg
        if slim is None:
            return None, msg if refresh else NO_RATED_SCORES_MESSAGE
        return slim, ""

    def _rating_cache_matches(self, cache, binding):
        meta = cache.get("meta")
        configurations = cache.get("profileConfigurations") or {}
        cached_at = cache.get("_ts")
        return (
            cache.get("_cacheSchema") == RATING_CACHE_SCHEMA
            and cache.get("ratingAlgorithmVersion") == RATING_ALGORITHM_VERSION
            and isinstance(meta, dict)
            and meta.get("playerId") == str(binding.get("player_id") or "")
            and meta.get("server") == (binding.get("server") or self.default_server)
            and isinstance(configurations, dict)
            and configurations.get("resourceHash") == self.configuration_catalog.get("hash")
            and (
                not self.configuration_catalog.get("available")
                or configurations.get("algorithmVersion") == CONFIGURATION_ALGORITHM
            )
            and isinstance(cached_at, (int, float))
            and time.time() - cached_at < self.sync_ttl
        )

    async def _record_rating_snapshot(self, qq, analysis: dict, trigger: str) -> bool:
        if self.db is None:
            return False
        try:
            snapshot = _history_snapshot(analysis)
            evidence = {**snapshot, 'source':analysis.get('profileSource'),
                        'inputs':[{k:r.get(k) for k in ('id','level','rating','goodCount','okCount','ngCount','dondafulComboCount')} for r in analysis.get('records') or []]}
            digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            key = f'rating_history_last:{qq}'
            if await asyncio.to_thread(self.db.kv_get, key) == digest:
                return True
            snapshot["scoreSource"] = analysis.get("profileSource")
            await asyncio.to_thread(self.db.add_rating_snapshot, qq, trigger, snapshot)
            await asyncio.to_thread(self.db.kv_set, key, digest)
            return True
        except Exception as error:
            self._logger.error(f"记录 Rating 历史快照失败：{error}")
            return False

    async def force_update(self, qq, *, attempt=None) -> tuple[bool, str]:
        """跳过缓存同步当前来源的成绩，有可评级成绩时更新 Rating。"""
        ok, message, analysis = (
            await self._sync(qq) if attempt is None else await self._sync(qq, attempt=attempt)
        )
        if not ok:
            return False, await self._update_error(qq, message)
        return True, self._update_text(analysis) if analysis is not None else message

    async def _update_error(self, qq, message):
        binding = await self._binding(qq)
        if (
            self.db is not None
            and binding
            and not await self._score_storage_ready(qq, binding)
        ):
            return self._sync_required_message(message)
        return message

    def _update_text(self, analysis):
        recorded = analysis.get("_historySaved", False)
        rating = float((analysis.get("summary") or {}).get("rating") or 0)
        chart_count = len(analysis.get("records") or [])
        suffix = "同步历史已保存。" if self.db is not None else ""
        if not recorded and self.db is not None:
            suffix += "详细历史快照未保存，请检查日志。"
        slots = rating_mod.best20_count_label(
            (analysis.get("meta") or {}).get("best20Count")
        )
        return f"同步完成。{self.provider_label}有 {chart_count} 张可评级成绩，综合 Rating {rating_mod.format_total_rt(rating)}{slots}。{suffix}"

    def _records(self, analysis: dict) -> list:
        return [{**row, "title": song_alias_mod.display_name(
            self.aliases, row.get("id"), row.get("level"), row.get("title") or "")}
            for row in analysis.get("records") or []]

    @staticmethod
    def _norm_level(level):
        """0 或 None 表示「全部鬼/里」，其余返回原值（由调用方决定是否合法）。"""
        return None if level in (0, None) else level

    # ------------------------------------------------------------------
    # 空间监管
    # ------------------------------------------------------------------
    async def check_storage_warning(self) -> str | None:
        if self.db is None:
            return None
        db_bytes = await asyncio.to_thread(self.db.db_file_bytes)
        quota_bytes = self.quota_mb * 1024 * 1024
        ratio = db_bytes / quota_bytes if quota_bytes else 0.0
        if ratio >= self.warn_ratio:
            return f"rt_link 存储将满：已用 {db_bytes/1048576:.1f}MiB / 配额 {self.quota_mb}MiB（{ratio*100:.0f}%），请管理员清理。"
        return None

    async def storage_status_text(self) -> str:
        if self.db is None:
            return "本地存储未启用。"
        stats = await asyncio.to_thread(self.db.storage_stats)
        quota_bytes = self.quota_mb * 1024 * 1024
        remaining = max(0, quota_bytes - stats["db_bytes"])
        ratio = stats["db_bytes"] / quota_bytes if quota_bytes else 0.0
        by_source = "，".join(f"{k} {v} 条" for k, v in stats["by_source"].items()) or "无"
        by_player = "，".join(f"{k} {v} 条" for k, v in stats["by_player"].items()) or "无"
        warn = "⚠️ 存储将满，建议清理！\n" if ratio >= self.warn_ratio else ""
        lines = [
            warn + f"用量 {stats['db_bytes']/1048576:.1f}MiB / 配额 {self.quota_mb}MiB（剩余 {remaining/1048576:.1f}MiB，{ratio*100:.0f}%）",
            f"成绩记录：{stats['scores_count']} 条（{by_source}）",
            f"成绩历史：{stats['score_history_count']} 个变化状态 ｜ 同步批次：{stats['score_sync_count']} 次",
            f"评级缓存：{stats['cache_count']} 个玩家",
            f"Rating 历史：{stats['snapshot_count']} 份快照",
            f"配置历史：{stats['configuration_snapshot_count']} 份，压缩内容 {stats['configuration_content_bytes'] / 1024:.1f} KiB",
            f"内容字节：{stats['content_bytes']/1048576:.1f}MiB ｜ 可回收空页：{stats['reclaimable_bytes']/1024:.0f}KiB",
            f"按玩家：{by_player}",
            "清理：/rtlink cleanup 释放数据库空页（VACUUM）。",
        ]
        if self.chart_library:
            library = await asyncio.to_thread(self.chart_library.status)
            if library["available"]:
                lines.append(
                    f"公共 TJA 分析库：{library['tjaFiles']} 份原谱、{library['analyses']} 张分析，"
                    f"当前版本 {library['bytes']/1048576:.1f} MiB（独立于成绩数据库配额；旧版本另计）。"
                )
            else:
                lines.append("公共 TJA 分析库：尚未安装或不可用。")
        return "\n".join(lines)

    async def low_space_warning_text(self) -> str:
        """只读检查：接近配额时返回提示文本，否则返回空串。"""
        if self.db is None:
            return ""
        db_bytes = await asyncio.to_thread(self.db.db_file_bytes)
        quota_bytes = self.quota_mb * 1024 * 1024
        ratio = db_bytes / quota_bytes if quota_bytes else 0.0
        if ratio >= self.warn_ratio:
            return f"⚠️ rt_link 存储将满（{ratio*100:.0f}%），请管理员及时清理。\n"
        return ""

    async def cleanup(self) -> str:
        if self.db is None:
            return "本地存储未启用。"
        result = await asyncio.to_thread(self.db.vacuum)
        return f"已执行 VACUUM：{result['before_bytes']/1048576:.2f}MiB → {result['after_bytes']/1048576:.2f}MiB"

    # ------------------------------------------------------------------
    # 查询：单曲（沿用 /rtlink score 语义）
    # ------------------------------------------------------------------
    async def _get_alias_map(self) -> dict:
        """{别名(小写): song_no}：内置别名打底，用户提交并通过审核的别名优先。"""
        if self._builtin_alias_map is None:
            candidates = defaultdict(set)
            for song_no, names in (self.aliases.get("song_index") or {}).items():
                for name in names:
                    key = str(name).strip().lower()
                    if key:
                        candidates[key].add(int(song_no))
            self._builtin_alias_map = {key: next(iter(ids)) for key, ids in candidates.items() if len(ids) == 1}
        index = dict(self._builtin_alias_map)
        if self.alias_db is not None:
            approved = await asyncio.to_thread(self.alias_db.get_approved_aliases)
            for alias, song_no in (approved or {}).items():
                key = str(alias or "").strip().lower()
                if key:
                    index[key] = int(song_no)
        return index

    def _song_index(self) -> dict:
        """{song_no: {title, titleJa, genre}}，来自谱面数据。"""
        cache_key = (id(self.charts), len(self.charts), id(self.aliases))
        if self._song_index_cache is not None and self._song_index_key == cache_key:
            return self._song_index_cache
        idx = {}
        for (song_no, _level), chart in self.charts.items():
            if song_no not in idx:
                idx[song_no] = {
                    "title": chart.get("title"),
                    "titleJa": chart.get("titleJa"),
                    "genre": chart.get("genre"),
                }
        for key, item in (self.aliases.get("songs") or {}).items():
            names = item.get("names") or []
            if names:
                song_no = int(key.partition("|")[0])
                idx[song_no] = {"title": names[0], "titleJa": names[1] if len(names) > 1 else names[0],
                                "genre": item.get("metadata", {}).get("genre") or idx.get(song_no, {}).get("genre")}
        self._song_index_cache = idx
        self._song_index_key = cache_key
        return idx

    def _alias_names(self, song_no) -> list:
        """该曲目的所有写法（国服名 / 日文名 / 罗马字 / 别名）。"""
        return list((self.aliases.get("song_index") or {}).get(str(song_no)) or [])

    def _song_summary(self, song_no: int) -> dict:
        info = self._song_index().get(song_no) or {}
        return {
            "id": song_no,
            "title": info.get("title") or f"Song {song_no}",
            "titleJa": info.get("titleJa"),
        }

    def _resolve_song(self, target: str) -> tuple[dict | None, str | None]:
        """按精准 ID、曲名或别名解析歌曲；返回 (song, 提示)。song 为 None 时提示非空。"""
        idx = self._song_index()
        text = (target or "").strip()
        id_text = unicodedata.normalize("NFKC", text)
        if id_text.isdecimal():
            if len(id_text) > 20:
                return None, "曲目 ID 超出支持范围。"
            song_no = int(id_text)
            info = idx.get(song_no)
            if info is None:
                return None, f"歌曲 ID {song_no} 不在谱面库中。"
            return self._song_summary(song_no), None

        # 1) 精确别名优先（含罗马字/日文名/常用简称），避免「北埼玉」这类查询被拆成多首。
        exact = song_alias_mod.match_names(self.aliases, text)
        if len(exact) == 1:
            return self._song_summary(next(iter(exact))), None
        if len(exact) > 1:
            options = "、".join(
                f"《{self._song_summary(value)['title']}》(ID {value})" for value in sorted(exact)[:8]
            )
            return None, f"「{target}」匹配到多首歌曲：{options}。请用更精确的名称或 ID 重新提交。"

        # 2) 前缀 / 包含匹配（别名索引里带派生写法）
        hits = song_alias_mod.resolve(self.aliases, text, limit=8)
        if len(hits) == 1:
            return self._song_summary(hits[0]["song_no"]), None
        if len(hits) > 1:
            options = "、".join(
                f"《{self._song_summary(hit['song_no'])['title']}》(ID {hit['song_no']})"
                for hit in hits[:8]
            )
            return None, f"「{target}」匹配到多首歌曲：{options}。请用更精确的名称或 ID 重新提交。"

        # 3) 退回谱面库原本的曲名匹配
        query = text.lower()
        matches = []
        for song_no, info in idx.items():
            hay = " | ".join(str(x or "") for x in (info.get("title"), info.get("titleJa"))).lower()
            if query in hay:
                matches.append(self._song_summary(song_no))
        if not matches:
            return None, f"未找到与「{target}」匹配的歌曲，请用更精确的名称或歌曲 ID。"
        if len(matches) == 1:
            return matches[0], None
        options = "、".join(f"《{m['title']}》(ID {m['id']})" for m in matches[:8])
        return None, f"「{target}」匹配到多首歌曲：{options}。请用更精确的名称或 ID 重新提交。"

    async def _resolve_query_to_records(self, records: list, query: str) -> list:
        """别名（内置 + 已审核）优先，其次按 title/titleJa/罗马字模糊匹配。"""
        q = (query or "").strip()
        if not q:
            return []
        id_text = unicodedata.normalize("NFKC", q)
        if id_text.isdecimal():
            if len(id_text) > 20:
                return []
            song_no = int(id_text)
            return [r for r in records if r.get("id") == song_no]
        alias_map = await self._get_alias_map()
        approved_song_no = alias_map.get(q.lower())
        if approved_song_no is not None:
            return [r for r in records if r.get("id") == int(approved_song_no)]
        normalized = song_alias_mod.normalize(q)
        matched_ids = set()
        for song_no, names in (self.aliases.get("song_index") or {}).items():
            if any(song_alias_mod.normalize(name) == normalized for name in names):
                matched_ids.add(int(song_no))
        if matched_ids:
            return [r for r in records if r.get("id") in matched_ids]
        hits = song_alias_mod.resolve(self.aliases, q, limit=12)
        if hits:
            found = [r for r in records if r.get("id") in {hit["song_no"] for hit in hits}]
            if found:
                return found
        return self._match_records(records, q)

    async def query_score_text(self, qq, song_name, level=None) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        prefix_level, clean = parse_song_query(song_name)
        lvl = level if level is not None else prefix_level
        if lvl is not None and lvl not in (4, 5):
            return f"{difficulty_label(lvl)} 不在评级范围内（本系统仅评估鬼/里）。"

        records = self._records(analysis)
        scores = {(row["id"], row["level"]): row for row in records}
        for row in analysis.get("profileScoreRows") or ():
            if row["level"] in (4, 5):
                scores.setdefault((row["id"], row["level"]), dict(row))
        for row in analysis.get("unrated") or ():
            key = row["id"], row["level"]
            if key[1] not in (4, 5):
                continue
            score = scores.setdefault(key, {"id": key[0], "level": key[1]})
            if score.get("rating") is None:
                score["unratedReason"] = row.get("reason")
        matched = await self._resolve_query_to_records(list(scores.values()), clean)
        if lvl is not None:
            matched = [r for r in matched if r.get("level") == lvl]
        if not matched:
            return self._no_score_message(clean or song_name, lvl)
        for row in matched:
            if not row.get("title"):
                row.update(self._song_summary(row["id"]))
        return self._format_song_rows(matched)

    def _no_score_message(self, query: str, level) -> str:
        """没查到成绩时区分「没这首歌」和「有这首歌但你还没打」。"""
        id_text = unicodedata.normalize("NFKC", query.strip())
        if id_text.isdecimal():
            requested = int(id_text) if len(id_text) <= 20 else None
            song_ids = [requested] if requested in self._song_index() else []
        else:
            song_ids = [
                hit["song_no"]
                for hit in song_alias_mod.resolve(self.aliases, query, level=level, limit=3)
            ]
        if song_ids:
            names = "、".join(
                f"《{self._song_summary(song_no)['title']}》(ID {song_no})" for song_no in song_ids
            )
            return (
                f"{names} 当前同步数据暂无该难度的成绩。"
                "发送 /rtlink update 可重新同步。"
            )
        hint = "，试试更精确的曲名或别名" if not query else ""
        return f"未找到与「{query}」匹配的曲目{hint}。可用 /rtlink alias 提交常用别名。"

    @staticmethod
    def _match_records(records: list, query: str) -> list:
        q = (query or "").strip().lower()
        matched = []
        for r in records:
            hay = " | ".join(str(x or "") for x in (r.get("title"), r.get("titleJa"))).lower()
            if q and q in hay:
                matched.append(r)
        return matched

    def _format_song_rows(self, records: list) -> str:
        by_song = defaultdict(list)
        for r in records:
            by_song[r.get("id")].append(r)
        lines = []
        for recs in by_song.values():
            recs.sort(key=lambda x: x.get("level", 0))
            title = recs[0].get("title") or str(recs[0].get("id"))
            title_ja = recs[0].get("titleJa")
            head = f"《{title}》"
            if title_ja and title_ja != title:
                head += f"（{title_ja}）"
            lines.append(head)
            for r in recs:
                if r.get("rating") is None:
                    lines.append(
                        f"  {difficulty_label(r.get('level'))}：已游玩，未参与评级"
                        f"｜评价 {_rank_text(r.get('bestScoreRank'))}"
                        f"｜最高分 {r.get('highScore') if r.get('highScore') is not None else '—'}"
                    )
                    if r.get("unratedReason"):
                        lines.append(f"      {r['unratedReason']}")
                    continue
                lines.append(
                    "  {}：Rating {}｜精度 {:.1f}%｜定数 {}｜评价 {}｜最高分 {}｜全连 {}｜咚大福 {}".format(
                        difficulty_label(r.get("level")),
                        rating_mod.format_total_rt(r["rating"]),
                        (r.get("accuracy") or 0) * 100,
                        r.get("constant") or r.get("aiConstant"),
                        _rank_text(r.get("bestScoreRank")),
                        r.get("highScore"),
                        r.get("fullComboCount") or 0,
                        r.get("dondafulComboCount") or 0,
                    )
                )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 查询：评级画像（LLM 工具）
    # ------------------------------------------------------------------
    def _dimension_lines(self, summary: dict, names: dict) -> str:
        parts = []
        for key, name in names.items():
            if key in summary:
                parts.append(f"{name} {rating_mod.format_total_rt(summary[key])}")
        return "｜".join(parts)

    async def get_rating_text(self, qq) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        summary = analysis["summary"]
        meta = analysis.get("meta") or {}
        records = self._records(analysis)
        oni = sum(1 for r in records if r.get("level") == 4)
        ura = sum(1 for r in records if r.get("level") == 5)
        lines = [
            f"综合 Rating {rating_mod.format_total_rt(summary.get('rating', 0))}{rating_mod.best20_count_label(meta.get('best20Count'))}",
            "七维能力：" + self._dimension_lines(summary, rating_mod.AI_DIMENSION_NAMES),
            f"覆盖谱面：{len(records)} 张（魔王 {oni} / 里魔王 {ura}）｜玩家 {meta.get('playerId')}（{meta.get('server')}）",
            "说明：本 Rating 仅评估鬼/里（魔王/里魔王）谱面，1–3 难度不参与评级。",
        ]
        return "\n".join(lines)

    async def generate_report_image(self, qq) -> tuple[bool, str]:
        """生成鼓点画像图片，返回 (成功, 图片路径 或 错误信息)。"""
        return await self._generate_analysis_image(
            qq, "report", render_report_image, "报告"
        )

    @staticmethod
    def _help_cache_key() -> str:
        plugin_dir = Path(__file__).resolve().parent
        parts = []
        for name in ("help_image.py", "command_catalog.py"):
            try:
                st = (plugin_dir / name).stat()
                parts.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(name)
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]

    async def generate_help_image(self, qq) -> tuple[bool, str]:
        """生成包含绑定实图和完整说明的帮助长图（按内容签名全局缓存）。"""
        out_dir = self._resolve_output_dir()
        sig = await asyncio.to_thread(self._help_cache_key)
        path = os.path.join(out_dir, f"help_cache_{sig}.png")
        try:
            if await asyncio.to_thread(self._is_nonempty_file, path):
                return True, path
            async with self._render_semaphore():
                if not await asyncio.to_thread(self._is_nonempty_file, path):
                    await asyncio.to_thread(render_help_image, path)
                    await asyncio.to_thread(
                        self._prune_analysis_images, out_dir, "help", "cache", path, 1
                    )
        except Exception as error:
            self._logger.error(f"生成帮助图片失败：{error}")
            return False, "生成帮助图片失败，请稍后重试。"
        return True, path

    async def _generate_analysis_image(
        self, qq, prefix, renderer, label, *, refresh=False
    ) -> tuple[bool, str]:
        """使用新文件名渲染分析图片，避免 AstrBot/QQ 复用旧图缓存。"""
        if refresh:
            analysis, err = await self._load_analysis(qq, refresh=True)
        else:
            analysis, err = await self._get_analysis(qq)
        if err:
            return False, err
        if prefix == 'progress' and self.db is not None and (analysis.get('profileConfigurations') or {}).get('available'):
            history = await asyncio.to_thread(self.db.get_configuration_snapshots, qq, configuration_history_payload(analysis))
            analysis = {**analysis, 'configurationHistory':history}
        return await self._render_analysis_image(qq, prefix, renderer, label, analysis)

    async def _render_analysis_image(self, qq, prefix, renderer, label, analysis) -> tuple[bool, str]:
        out_dir = self._resolve_output_dir()
        safe_qq = self._safe_filename_token(qq)
        path = os.path.join(out_dir, f"{prefix}_{safe_qq}_{time.time_ns()}.png")
        try:
            async with self._render_semaphore():
                await asyncio.to_thread(renderer, analysis, path)
            await asyncio.to_thread(self._prune_analysis_images, out_dir, prefix, safe_qq, path)
        except Exception as e:
            self._logger.error(f"生成{label}图片失败：{e}")
            return False, f"生成{label}图片失败，请稍后重试。"
        return True, path

    def _prune_analysis_images(self, out_dir, prefix, qq, keep_path, retain=3) -> None:
        """仅回收同用户同类型的旧临时图片，保留最近若干张供消息发送。"""
        directory = Path(out_dir).resolve()
        keep = Path(keep_path).resolve()
        if keep.parent != directory or not directory.is_dir():
            return
        name_prefix = f"{prefix}_{qq}_"
        try:
            candidates = sorted(
                (
                    path for path in directory.iterdir()
                    if path.is_file() and path.resolve() != keep
                    and path.name.startswith(name_prefix) and path.suffix.lower() == ".png"
                ),
                key=lambda path: path.stat().st_mtime_ns,
                reverse=True,
            )
        except OSError as error:
            self._logger.warning(f"扫描旧{prefix}图片失败：{error}")
            return
        for old_path in candidates[max(int(retain) - 1, 0):]:
            try:
                old_path.unlink()
            except OSError as error:
                self._logger.warning(f"回收旧{prefix}图片失败：{error}")

    async def generate_profile_image(self, qq, *, refresh=False) -> tuple[bool, str]:
        """生成玩家 profile 图片；可先强制同步，失败时不输出旧画像。"""
        return await self._generate_analysis_image(
            qq, "profile", render_profile_image, "玩家画像", refresh=refresh
        )

    async def generate_update_image(self, qq) -> tuple[bool, str]:
        """只同步一次，用刚获取的成绩出图，出图失败时仍告知同步结果。"""
        ok, message, analysis = await self._sync(qq, include_unrated_overview=True)
        if not ok:
            return False, await self._update_error(qq, message)
        if analysis is None:
            return False, message
        rendered, result = await self._render_analysis_image(
            qq, "update", render_update_image, "更新汇总", analysis
        )
        if not rendered:
            return False, (
                message or self._update_text(analysis)
            ) + "更新汇总图生成失败。"
        return True, result

    async def generate_configuration_image(self, qq) -> tuple[bool, str]:
        return await self._generate_analysis_image(qq, 'progress', render_configuration_image, '配置评分')

    async def generate_weakness_image(self, qq) -> tuple[bool, str]:
        """生成节奏弱项图片，冷门配置在图中独立展示。"""
        return await self._generate_analysis_image(qq, "weakness", render_weakness_image, "节奏弱项")

    async def get_ai_overview_text(self, qq) -> str:
        analysis, error = await self._get_analysis(qq)
        if error:
            return error
        return ai_coach.overview(analysis)

    async def recommend_practice_text(self, qq, goal="general", level="", target_rank="", scope="") -> str:
        difficulty = parse_difficulty(level) if level else None
        if level and difficulty not in (4, 5):
            return "难度仅支持鬼/里（4/5），省略表示鬼/里都看。"
        rank = score_rank_mod.parse_score_rank(target_rank) if target_rank else None
        if target_rank and rank not in range(2, 9):
            return "目标评价无效：请填写白粹、铜粹、银粹、金雅、粉雅、紫雅、极或 2–8。"
        # Validate before fetching player data, so invalid tool arguments never sync.
        if goal not in ai_coach.GOALS or scope not in ("", "played", "unplayed", "all"):
            return "目标或范围无效，请按工具参数提供目标及 played/unplayed/all 范围。"
        if ((goal in ("accuracy", "full_combo", "score_rank") and scope not in ("", "played"))
                or (goal == "explore" and scope not in ("", "unplayed"))
                or (target_rank and goal != "score_rank")):
            return "参数冲突：精度/全连/评价提升仅支持已有成绩，探索仅支持未玩，目标评价仅用于 score_rank。"
        analysis, error = await self._get_analysis(qq)
        if error:
            return error
        records = [r for r in self._records(analysis) if difficulty is None or r.get("level") == difficulty]
        return await asyncio.to_thread(
            ai_coach.recommendations, analysis, self.charts, self.score_rank, self.rolls,
            goal, difficulty, rank, scope, self._default_target_rank(records),
        )

    async def get_song_brief_text(self, qq, song_name, level="") -> str:
        prefix, query = parse_song_query(song_name)
        difficulty = parse_difficulty(level) if level else prefix
        if (level or prefix is not None) and difficulty not in (4, 5):
            return "难度仅支持鬼/里（4/5）。"
        if level and prefix is not None and prefix != difficulty:
            return "曲名前缀与 level 难度冲突。"
        if not query.strip():
            return "请提供单首歌曲的曲名、别名或歌曲 ID。"
        alias_id = (await self._get_alias_map()).get(query.strip().lower())
        song, error = self._resolve_song(str(alias_id) if alias_id is not None else query)
        if error:
            return error
        analysis, player_error = await self._get_analysis(qq)
        return ai_coach.song_brief(self.charts, song["id"], difficulty, analysis, player_error)

    async def get_profile_text(self, qq) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        summary = analysis["summary"]
        fa = analysis["featureAbility"]
        strengths = "、".join(
            f"{rating_mod.AI_DIMENSION_NAMES.get(f['key'], f['key'])} {rating_mod.format_total_rt(f['score'])}" for f in fa["strengths"]
        ) or "样本不足"
        weaknesses = "、".join(
            f"{rating_mod.AI_DIMENSION_NAMES.get(f['key'], f['key'])} {rating_mod.format_total_rt(f['score'])}" for f in fa["weaknesses"]
        ) or "样本不足"
        records = self._records(analysis)
        full_combo = sum(1 for r in records if (r.get("fullComboCount") or 0) > 0)
        dondaful = sum(1 for r in records if (r.get("dondafulComboCount") or 0) > 0)
        lines = [
            f"综合 Rating {rating_mod.format_total_rt(summary.get('rating', 0))}{rating_mod.best20_count_label((analysis.get('meta') or {}).get('best20Count'))} ｜ 谱面 {len(records)} 张 ｜ 全连 {full_combo} ｜ 咚大福（全良）{dondaful}",
            "七维能力：" + self._dimension_lines(summary, rating_mod.AI_DIMENSION_NAMES),
            f"强项：{strengths}",
            f"弱项：{weaknesses}",
        ]
        return "\n".join(lines)

    async def get_rhythm_weakness_text(self, qq) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        ra = analysis["rhythmAbility"]
        weakest = ra.get("weakest") or []
        rare = ra.get("rareWeakest") or []
        if not weakest and not rare:
            return "节奏画像样本不足（至少 3 张同节奏型谱面才会形成结论）。"
        lines = ["常见节奏型弱项（按处理 Rating 从低到高，前几项最该练）："]
        for c in weakest[:5]:
            pattern = c.get("pattern")
            bpm = c.get("bpmBand")
            compound = "含复合" if (c.get("compoundRatio") or 0) > 0.5 else ""
            refs = "、".join(f"《{b['title']}》" for b in c.get("best", [])[:3])
            lines.append(
                f"  {pattern} @{bpm}BPM{compound}：处理 Rating {rating_mod.format_total_rt(c['score'])}（{c['charts']} 张）"
                + (f"｜参考曲目：{refs}" if refs else "")
            )
        if rare:
            threshold = float(ra.get("rareCatalogCoverageThreshold") or 0.03) * 100
            lines.append(f"冷门配置观察（全库覆盖低于 {threshold:.0f}%，不计入核心弱项排行）：")
            for c in rare[:5]:
                coverage = float(c.get("catalogCoverage") or 0) * 100
                lines.append(
                    f"  {c.get('pattern')} @{c.get('bpmBand')}BPM：处理 Rating {rating_mod.format_total_rt(c.get('score'))}"
                    f"（个人 {c.get('charts')} 张｜全库 {coverage:.2f}%）"
                )
        return "\n".join(lines)

    def _filter_records(self, records, level=None, query=None, constant_min=None, constant_max=None, rank_min=None):
        result = records
        if level is not None:
            if level not in (4, 5):
                return None  # 仅鬼/里参与评级
            result = [r for r in result if r.get("level") == level]
        if query:
            result = self._match_records(result, query)
        if constant_min is not None:
            result = [r for r in result if (r.get("constant") or 0) >= constant_min]
        if constant_max is not None:
            result = [r for r in result if (r.get("constant") or 0) <= constant_max]
        if rank_min is not None:
            result = [r for r in result if (r.get("bestScoreRank") or 0) >= rank_min]
        return result

    async def get_difficulty_stats_text(self, qq, level=None) -> str:
        level = self._norm_level(level)
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if level is not None and level not in (4, 5):
            return f"{difficulty_label(level)} 不在评级范围内（本系统仅评估鬼/里）。"
        filtered = self._filter_records(records, level=level)
        if not filtered:
            return "该难度暂无成绩。"
        total = len(filtered)
        full_combo = sum(1 for r in filtered if (r.get("fullComboCount") or 0) > 0)
        dondaful = sum(1 for r in filtered if (r.get("dondafulComboCount") or 0) > 0)
        avg_rating = sum(r.get("rating") or 0 for r in filtered) / total
        max_constant = max((r.get("constant") or 0 for r in filtered), default=0)
        avg_acc = sum(r.get("accuracy") or 0 for r in filtered) / total
        return (
            f"{difficulty_label(level) if level else '鬼/里'}：{total} 张｜"
            f"全连 {full_combo}（{full_combo/total*100:.0f}%）｜咚大福 {dondaful}｜"
            f"平均 Rating {avg_rating:.2f}｜平均精度 {avg_acc*100:.1f}%｜最高定数 {max_constant}"
        )

    async def get_rank_distribution_text(self, qq, level=None) -> str:
        level = self._norm_level(level)
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if level is not None and level not in (4, 5):
            return f"{difficulty_label(level)} 不在评级范围内（本系统仅评估鬼/里）。"
        filtered = self._filter_records(records, level=level)
        if not filtered:
            return "该难度暂无成绩。"
        dist = defaultdict(list)
        for r in filtered:
            dist[r.get("bestScoreRank") or 0].append(r)
        lines = ["评价等级分布："]
        for rank in sorted(dist.keys(), reverse=True):
            items = dist[rank]
            rep = "、".join(f"《{r['title']}》" for r in sorted(items, key=lambda x: -(x.get("rating") or 0))[:3])
            lines.append(f"  评价 {_rank_text(rank)}：{len(items)} 张" + (f"（如 {rep}）" if rep else ""))
        return "\n".join(lines)

    async def get_genre_strength_text(self, qq) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        by_genre = defaultdict(list)
        for r in records:
            by_genre[r.get("genre") or "未知"].append(r)
        lines = ["分区强弱（按平均 Rating）："]
        rows = []
        for genre, items in by_genre.items():
            avg = sum(r.get("rating") or 0 for r in items) / len(items)
            fc = sum(1 for r in items if (r.get("fullComboCount") or 0) > 0)
            rows.append((avg, genre, len(items), fc))
        rows.sort(reverse=True)
        for avg, genre, count, fc in rows:
            lines.append(f"  {genre}：平均 Rating {avg:.2f} ｜ {count} 张 ｜ 全连 {fc}")
        return "\n".join(lines)

    async def get_accuracy_summary_text(self, qq, level=None) -> str:
        level = self._norm_level(level)
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if level is not None and level not in (4, 5):
            return f"{difficulty_label(level)} 不在评级范围内（本系统仅评估鬼/里）。"
        filtered = self._filter_records(records, level=level)
        if not filtered:
            return "该难度暂无成绩。"
        accs = sorted(r.get("accuracy") or 0 for r in filtered)
        n = len(accs)
        avg = sum(accs) / n
        low = accs[min(int(n * 0.25), n - 1)]
        high = accs[min(int(n * 0.75), n - 1)]
        best = sorted(filtered, key=lambda r: -(r.get("accuracy") or 0))[:3]
        worst = sorted(filtered, key=lambda r: (r.get("accuracy") or 0))[:3]
        lines = [
            f"精度概况：平均 {avg*100:.1f}% ｜ 中位段 {low*100:.1f}%~{high*100:.1f}%",
            "精度最高：" + "、".join(f"《{r['title']}》{(r.get('accuracy') or 0)*100:.1f}%" for r in best),
            "精度最低：" + "、".join(f"《{r['title']}》{(r.get('accuracy') or 0)*100:.1f}%" for r in worst),
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 自定义条件检索（成绩 / 谱面库）
    # ------------------------------------------------------------------
    SORT_LABELS: ClassVar[dict[str, str]] = {
        "rating": "Rating", "score": "分数", "accuracy": "精度", "constant": "定数",
        "notes": "音符数", "gap": "距目标缺口", "rank": "评价", "updated": "更新时间",
        "title": "曲名", "id": "曲目 ID",
    }

    async def _alias_index(self) -> dict:
        """{song_no: [别名, ...]}，供检索时按别名匹配（内置别名 + 已审核别名）。"""
        approved = {}
        if self.alias_db is not None:
            approved = await asyncio.to_thread(self.alias_db.get_approved_aliases)
        return song_alias_mod.build_alias_index(self.aliases, approved)

    async def query_scores(self, qq, **filters) -> tuple[dict | None, str]:
        """按自定义条件检索成绩／谱面库，返回 (结构化结果, 错误信息)。"""
        analysis, error = await self._get_analysis(qq)
        if error:
            return None, error
        unrated = {
            (row.get("id"), row.get("level")): row
            for row in analysis.get("unrated") or []
        }
        rated_keys = {
            (row.get("id"), row.get("level")) for row in analysis.get("records") or []
        }
        for row in analysis.get("profileScoreRows") or []:
            key = (row.get("id"), row.get("level"))
            if key not in rated_keys:
                unrated.setdefault(
                    key,
                    {
                        "id": key[0],
                        "level": key[1],
                        "reason": "有同步成绩，但当前无可用评级",
                    },
                )
        alias_index = await self._alias_index()
        result = await asyncio.to_thread(
            score_query_mod.select,
            self._records(analysis),
            self.charts,
            self.score_rank,
            alias_index=alias_index,
            unrated=list(unrated.values()),
            rolls_data=self.rolls,
            **filters,
        )
        return result, ""

    def _format_query_row(self, row: dict, detail: str = "brief") -> str:
        title = row.get("title") or f"曲目 {row.get('id')}"
        title_ja = row.get("titleJa")
        head = f"《{title}》"
        if title_ja and title_ja != title:
            head += f"（{title_ja}）"
        head += f"{difficulty_label(row.get('level'))}"

        if not row.get("played"):
            bits = [head, f"定数 {row.get('constant') if row.get('constant') is not None else '-'}"]
            if row.get("totalNotes"):
                bits.append(f"音符 {row['totalNotes']}")
            bits.append(f"分区 {row.get('genre')}")
            bits.append("未游玩")
            return "  " + "｜".join(bits)

        if not row.get("rated"):
            # 有成绩但没进评级：谱面资料版本不一致，或精度低于评级阈值。
            bits = [
                head,
                f"定数 {row.get('constant') if row.get('constant') is not None else '-'}",
                f"音符 {row.get('totalNotes')}",
                f"分区 {row.get('genre')}",
                "有成绩但未参与评级",
            ]
            if row.get("unratedReason"):
                bits.append(row["unratedReason"])
            return "  " + "｜".join(bits)

        bits = [
            head,
            f"Rating {rating_mod.format_total_rt(row.get('rating') or 0)}",
            f"分数 {row.get('highScore')}",
            f"评价 {_rank_text(row.get('bestScoreRank'))}",
            f"精度 {(row.get('accuracy') or 0) * 100:.2f}%",
            f"定数 {row.get('constant') if row.get('constant') is not None else '-'}",
        ]
        if detail == "full":
            bits.append(f"分区 {row.get('genre')}")
            bits.append(
                f"良 {row.get('goodCount')}／可 {row.get('okCount')}／不可 {row.get('ngCount')}／连打 {row.get('poundCount')}"
            )
            bits.append(f"全连 {row.get('fullComboCount') or 0}／全良 {row.get('dondafulComboCount') or 0}")
            if row.get("updatedAt"):
                bits.append(f"更新 {row['updatedAt']}")
        lines = ["  " + "｜".join(bits)]
        if row.get("targetRank") and row.get("targetScore"):
            if row.get("reached"):
                lines.append(f"      已达成「{row['targetName']}」")
            else:
                gap_text = f"距「{row['targetName']}」门槛 {row['targetScore']} 还差 {row['gap']}"
                if not row.get("targetExact"):
                    gap_text += "（门槛为估算值）"
                lines.append(f"      {gap_text}")
                lines.extend(f"      {text}" for text in improve_text_mod.gap_route_lines(row))
        return "\n".join(lines)

    def format_query_result(self, result: dict, detail: str = "brief") -> str:
        spec = result["filters"]
        lines = []
        if result["filterText"]:
            lines.append("筛选条件：" + "；".join(result["filterText"]))
        sort_label = self.SORT_LABELS.get(result["sort"], result["sort"])
        order_label = "降序" if result["order"] == "desc" else "升序"
        if result["shown"]:
            span = f"第 {result['offset'] + 1}-{result['offset'] + result['shown']} 条"
            lines.append(f"命中 {result['total']} 条，显示{span}（按 {sort_label} {order_label}）")
        else:
            lines.append(f"命中 {result['total']} 条")
        for note in result["notes"]:
            lines.append(f"提示：{note}")
        if not result["rows"]:
            lines.append("没有符合条件的结果，可放宽条件或换用 match_mode=any/all。")
            return "\n".join(lines)
        for row in result["rows"]:
            lines.append(self._format_query_row(row, detail))
        remaining = result["total"] - result["offset"] - result["shown"]
        if remaining > 0:
            lines.append(f"（还有 {remaining} 条：可调大 limit、用 offset 翻页，或收紧条件）")
        if spec["scope"] == "unplayed":
            lines.append("说明：这些曲目当前没有你的成绩记录，只列出谱面信息。")
        return "\n".join(lines)

    async def query_scores_text(self, qq, detail: str = "brief", **filters) -> str:
        result, error = await self.query_scores(qq, **filters)
        if error:
            return error
        return self.format_query_result(result, detail)

    async def search_scores_text(self, qq, query=None, level=None, constant_min=None,
                                 constant_max=None, rank_min=None, **extra) -> str:
        """兼容旧签名：把位置参数翻译成新筛选条件。"""
        filters = dict(extra)
        if query:
            filters["query"] = query
        if level is not None:
            filters["levels"] = (level,)
        if constant_min:
            filters["constant_min"] = constant_min
        if constant_max:
            filters["constant_max"] = constant_max
        if rank_min:
            filters["rank_min"] = rank_min
        return await self.query_scores_text(qq, **filters)

    async def chart_library_status_text(self) -> str:
        if self.chart_installer:
            await self.chart_installer.ensure(wait_seconds=0.05)
            state = self.chart_installer.status()
        else:
            state = {"message": "未配置自动安装。"}
        local = await asyncio.to_thread(self.chart_library.status) if self.chart_library else {"available": False}
        return json.dumps({"installation": state, "library": local}, ensure_ascii=False)

    async def get_chart_analysis_text(self, song_name, level="", **filters) -> str:
        """Public reference lookup: no binding, sync, API, or player DB access."""
        if self.chart_library is None:
            return json.dumps({"status": "unavailable", "message": "谱面分析库尚未安装。"}, ensure_ascii=False)
        prefix_level, clean = parse_song_query(song_name)
        selected = parse_difficulty(level) if level else prefix_level
        if (level or prefix_level is not None) and selected not in (4, 5):
            return json.dumps({"status": "invalid_argument", "message": "难度仅支持鬼/里（4/5）。"}, ensure_ascii=False)
        if level and prefix_level and selected != prefix_level:
            return json.dumps({"status": "invalid_argument", "message": "曲名前缀与 level 难度冲突。"}, ensure_ascii=False)
        if self.chart_installer and not await self.chart_installer.ensure():
            return json.dumps({"status": "unavailable", "installation": self.chart_installer.status()}, ensure_ascii=False)
        result = await asyncio.to_thread(self.chart_library.query, clean, selected or 0, **filters)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    async def get_song_full_text(self, qq, song_name) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        prefix_level, clean = parse_song_query(song_name)
        matched = await self._resolve_query_to_records(self._records(analysis), clean)
        if prefix_level is not None:
            matched = [r for r in matched if r.get("level") == prefix_level]
        if not matched:
            return f"未找到与「{clean or song_name}」匹配的曲目。"
        # 取匹配到的全部难度（鬼/里）
        by_id = defaultdict(list)
        for r in matched:
            by_id[r.get("id")].append(r)
        lines = []
        for recs in by_id.values():
            recs.sort(key=lambda x: x.get("level"))
            title = recs[0].get("title")
            title_ja = recs[0].get("titleJa")
            head = f"《{title}》" + (f"（{title_ja}）" if title_ja and title_ja != title else "")
            lines.append(head)
            for r in recs:
                ai = r.get("aiV2") or {}
                dims = "｜".join(
                    f"{rating_mod.AI_DIMENSION_NAMES[k]} {rating_mod.format_total_rt(v)}"
                    for k, v in ai.items() if k in rating_mod.AI_DIMENSION_NAMES
                )
                lines.append(
                    f"  {difficulty_label(r.get('level'))}：Rating {rating_mod.format_total_rt(r.get('rating') or 0)}｜精度 {(r.get('accuracy') or 0)*100:.1f}%｜定数 {r.get('constant')}"
                )
                lines.append(f"      七维：{dims}")
        return "\n".join(lines)

    @staticmethod
    def _updated_ts(record: dict) -> float:
        s = str(record.get("updatedAt") or "").strip().replace(" ", "T")
        if not s:
            return 0.0
        try:
            iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            pass
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
        except ValueError:
            return 0.0

    async def get_recent_scores_text(self, qq, days=1) -> str:
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if not records:
            return "暂无成绩记录。"
        cutoff = time.time() - int(days or 1) * 86400
        recent = [r for r in records if self._updated_ts(r) >= cutoff]
        if not recent:
            return f"最近 {int(days or 1)} 天没有更新的最佳成绩。"
        recent = sorted(recent, key=self._updated_ts, reverse=True)[:10]
        return self._format_song_rows(recent)

    async def get_growth_trend_text(self, qq, song_name=None) -> str:
        if self.db is None:
            return "本地存储未启用，无法查询成长趋势。"
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if song_name:
            prefix_level, clean = parse_song_query(song_name)
            matched = await self._resolve_query_to_records(records, clean)
            if prefix_level is not None:
                matched = [r for r in matched if r.get("level") == prefix_level]
        else:
            matched = None
        if song_name and not matched:
            return f"未找到与「{song_name}」匹配的曲目。"
        targets = matched[:1] if matched else sorted(records, key=lambda r: -(r.get("rating") or 0))[:1]
        if not targets:
            return "暂无成绩记录。"
        target = targets[0]
        meta = analysis.get("meta") or {}
        identity = {
            "game_player_id": str(meta.get("playerId") or ""),
            "server": str(meta.get("server") or ""),
        }
        # 成长趋势优先用 kinoko 全历史；无 kinoko 时回退 hiroba 最新快照。
        history = await asyncio.to_thread(
            self.db.get_player_history, qq, target["id"], target["level"],
            "sakura" if self.provider == "sakura" else "kinoko", **identity,
        )
        if not history and self.provider == "kinoko":
            history = await asyncio.to_thread(
                self.db.get_player_history, qq, target["id"], target["level"], "hiroba", **identity,
            )
        if len(history) < 2:
            return f"《{target['title']}》只有 {len(history)} 条历史记录，不足以判断趋势。"
        lines = [f"《{target['title']}》成长趋势（共 {len(history)} 条）："]
        for h in history:
            good, ok, ng = (int(h.get(field) or 0) for field in ("good_cnt", "ok_cnt", "ng_cnt"))
            total = good + ok + ng
            acc_pct = (good + 0.5 * ok) / total * 100 if total else 0
            lines.append(
                f"  {h.get('update_datetime') or h.get('highscore_datetime') or h.get('fetched_at')}："
                f"分 {h.get('high_score')}｜精度 {acc_pct:.1f}%｜评价 {_rank_text(h.get('best_score_rank'))}"
            )
        return "\n".join(lines)

    async def get_improvement_candidates_text(self, qq, level=None) -> str:
        level = self._norm_level(level)
        analysis, err = await self._get_analysis(qq)
        if err:
            return err
        records = self._records(analysis)
        if level is not None and level not in (4, 5):
            return f"{difficulty_label(level)} 不在评级范围内（本系统仅评估鬼/里）。"
        filtered = self._filter_records(records, level=level)
        if not filtered:
            return "该难度暂无成绩。"
        # 「差一点全良」：精度 >= 0.99 但尚无咚大福；「差一点全连」：良/可/不可里不可=0 且无全连
        near_dondaful = [r for r in filtered if (r.get("accuracy") or 0) >= 0.99 and not (r.get("dondafulComboCount") or 0)]
        near_fc = [r for r in filtered if (r.get("ngCount") or 0) == 0 and not (r.get("fullComboCount") or 0)]
        lines = []
        if near_dondaful:
            lines.append("差一点咚大福（精度≥99% 但未全良）：")
            lines.append("  " + "、".join(f"《{r['title']}》" for r in sorted(near_dondaful, key=lambda x: -(x.get('rating') or 0))[:8]))
        if near_fc:
            lines.append("差一点全连（无不可但未达成全连）：")
            lines.append("  " + "、".join(f"《{r['title']}》" for r in sorted(near_fc, key=lambda x: -(x.get('rating') or 0))[:8]))
        if not lines:
            return "当前没有明显「差一点」的谱面，继续保持。"
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # スコアランク（成绩评价）提升候选
    # ------------------------------------------------------------------
    def _default_target_rank(self, records) -> int:
        """默认目标 = 玩家最常拿到的评价的上一档（「提升一档」）。"""
        counts = defaultdict(int)
        for record in records:
            rank = int(record.get("bestScoreRank") or 0)
            if score_rank_mod.SCORE_RANK_MIN <= rank <= score_rank_mod.SCORE_RANK_MAX:
                counts[rank] += 1
        if not counts:
            return 4
        mode = max(counts.items(), key=lambda item: (item[1], item[0]))[0]
        return min(mode + 1, score_rank_mod.SCORE_RANK_MAX)

    async def get_rank_improvement(
        self, qq, target_rank=None, level=None, per_genre: int = 4, gap_limit_ratio: float = 0.0
    ) -> tuple[dict | None, str, str]:
        """返回 (分析结果, 错误信息, 默认目标说明)。"""
        analysis, error = await self._get_analysis(qq)
        if error:
            return None, error, ""
        records = self._records(analysis)
        if not records:
            return None, "暂无鬼/里成绩，无法分析评价提升空间。", ""

        note = ""
        if target_rank is None:
            target_rank = self._default_target_rank(records)
            counts = defaultdict(int)
            for record in records:
                rank = int(record.get("bestScoreRank") or 0)
                if score_rank_mod.SCORE_RANK_MIN <= rank <= score_rank_mod.SCORE_RANK_MAX:
                    counts[rank] += 1
            if counts:
                mode = max(counts.items(), key=lambda item: (item[1], item[0]))[0]
                mode_name = score_rank_mod.score_rank_name(mode)
                if mode >= score_rank_mod.SCORE_RANK_MAX:
                    note = f"（未指定目标评价：你最常拿到的已是最高档「{mode_name}」）"
                else:
                    note = f"（未指定目标评价：取你最常拿到的「{mode_name}」的上一档）"

        levels = (level,) if level in (4, 5) else (4, 5)
        result = await asyncio.to_thread(
            score_rank_mod.analyze_rank_improvements,
            records,
            self.charts,
            self.score_rank,
            target_rank,
            levels=levels,
            per_genre=per_genre,
            gap_limit_ratio=gap_limit_ratio,
            rolls_data=self.rolls,
        )
        result["meta"] = analysis.get("meta") or {}
        return result, "", note

    @staticmethod
    def _improve_item_text(item: dict) -> str:
        title = item.get("titleJa") or item.get("title")
        head = (
            f"《{title}》{difficulty_label(item['level'])}｜"
            f"{item['currentScore']}（{item['currentRankName']}）→ {item['targetScore']}｜"
            f"差 {item['gap']}"
        )
        # 判定提升与连打补足是两条并行的路；没有黄条 / 打不满时如实说明。
        lines = [head]
        lines.extend(f"      {text}" for text in improve_text_mod.gap_route_lines(item))
        return "\n".join(lines)

    def format_rank_improvement_text(self, result: dict, note: str = "") -> str:
        label = score_rank_mod.score_rank_label(result["targetRank"])
        if not result["scanned"]:
            return "没有可用于评价提升分析的成绩。"
        lines = [f"目标评价：{label}{note}"]
        if not result["candidateCount"]:
            lines.append(
                f"已扫描 {result['scanned']} 张已有成绩的谱面，全部达到该评价，暂时没有可提升的曲目。"
            )
            return "\n".join(lines)

        lines.append(
            f"已扫描 {result['scanned']} 张成绩：{result['alreadyAtTarget']} 张已达该评价，"
            f"{result['candidateCount']} 张可提升"
            f"（{result['exactCount']} 张使用 wiki 实测天井スコア，其余为估算门槛）。"
        )
        hints = []
        if result.get("noRollCount"):
            hints.append(f"{result['noRollCount']} 张没有黄条（只能靠判定）")
        if result.get("allGoodRequiredCount"):
            hints.append(f"{result['allGoodRequiredCount']} 张必须全良")
        if result.get("unreachableCount"):
            hints.append(f"{result['unreachableCount']} 张即使全良也达不到")
        if result.get("rollUnknownCount"):
            hints.append(f"{result['rollUnknownCount']} 张缺少连打秒数资料")
        if hints:
            lines.append("其中：" + "；".join(hints) + "。")
        lines.append("下列按分区列出「离目标最近」的谱面，差距越小越容易达成：")
        for row in result["genres"]:
            lines.append("")
            lines.append(f"■ {row['genre']}（{row['count']} 张待提升，中位差距 {row['gapMedian']}）")
            for item in row["closest"]:
                lines.append("  " + self._improve_item_text(item))
        lines.append("")
        lines.append(
            "算法：スコア = 良×基本点 + 可×⌊基本点/2⌋ + 黄色連打×100，"
            "基本点 = 天井スコア ÷ 总音符数；"
            "评价门槛 = 该谱極スコア × 50/60/70/80/90/95/100%"
            "（白粹 50% / 铜粹 60% / 银粹 70% / 金雅 80% / 粉雅 90% / 紫雅 95% / 极 100%）。"
            "「极」只看分数，不要求全良 —— 黄条每打固定 100 分，判定留下的「可」可以用连打补。"
        )
        lines.append(
            "连打：秒速 = 黄色連打打数 ÷ 合计黄色連打秒数（60 ÷ BPM起点 × (拍数 − 1/12)，风船不计入）；"
            "上限为该谱連打理論値 Σ⌈(秒数+0.001)×60⌉。"
        )
        lines.append(
            "提示：可加目标评价与难度，例如 /rtlink improve 金雅、/rtlink improve 紫雅 鬼。"
        )
        return "\n".join(lines)

    async def get_rank_improvement_text(self, qq, target_rank=None, level=None) -> str:
        result, error, note = await self.get_rank_improvement(qq, target_rank, level)
        if error:
            return error
        return self.format_rank_improvement_text(result, note)

    async def generate_rank_improve_image(
        self, qq, target_rank=None, level=None, per_genre: int = 4
    ) -> tuple[bool, str]:
        """生成「提升评价」候选曲目图片。"""
        result, error, note = await self.get_rank_improvement(
            qq, target_rank, level, per_genre=per_genre
        )
        if error:
            return False, error
        result["note"] = note

        out_dir = self._resolve_output_dir()
        safe_qq = self._safe_filename_token(qq)
        path = os.path.join(out_dir, f"improve_{safe_qq}_{time.time_ns()}.png")
        try:
            async with self._render_semaphore():
                await asyncio.to_thread(render_improve_image, result, path)
            await asyncio.to_thread(self._prune_analysis_images, out_dir, "improve", safe_qq, path)
        except Exception as error:  # noqa: BLE001 - 渲染失败直接回报用户
            self._logger.error(f"生成评价提升图片失败：{error}")
            return False, "生成评价提升图片失败，请稍后重试。"
        return True, path

    # ------------------------------------------------------------------
    # 歌曲别名（两步确认 + 管理员审批）
    # ------------------------------------------------------------------
    async def request_alias(self, qq, target, alias) -> str:
        if not qq:
            return "无法识别你的 QQ 号。"
        if not await self._binding(qq):
            return unbound_message(qq)
        if self.alias_db is None:
            return "本地存储未启用，无法设置别名。"
        target = (target or "").strip()
        alias = (alias or "").strip()
        if not target or not alias:
            return "用法：/rtlink alias <精准ID或曲名> <别名>"

        song, hint = self._resolve_song(target)
        if song is None:
            return hint or "未找到歌曲。"

        rid = await asyncio.to_thread(
            self.alias_db.add_alias_request,
            song["id"], alias, song["title"], song.get("titleJa"), qq,
        )
        if rid is None:
            return f"别名「{alias}」已被使用（待审或已通过），请换一个。"
        head = f"《{song['title']}》" + (f"（{song['titleJa']}）" if song.get("titleJa") else "")
        return (
            "已收到别名设置请求，待管理员审核：\n"
            f"歌曲：{head}｜ID {song['id']}\n"
            f"别名：{alias}\n"
            "审核通过后即可用该别名查询。"
        )

    async def list_pending_aliases_text(self) -> str:
        if self.alias_db is None:
            return "本地存储未启用。"
        pending = await asyncio.to_thread(self.alias_db.list_pending_aliases)
        if not pending:
            return "当前没有待审批的别名。"
        lines = [f"待审批别名（{len(pending)} 条）："]
        for a in pending:
            head = f"《{a['song_title']}》" + (f"（{a['song_title_ja']}）" if a.get("song_title_ja") else "")
            lines.append(f"  #{a['id']} {head}（ID {a['song_no']}）→ 别名「{a['alias']}」由 {a['created_by']} 提出")
        lines.append("批量通过：/rtlink aliasapprove all  或  /rtlink aliasapprove 1 2 3")
        return "\n".join(lines)

    async def approve_aliases_text(self, args) -> str:
        if self.alias_db is None:
            return "本地存储未启用。"
        arg = (args or "").strip()
        if not arg:
            return "用法：/rtlink aliasapprove all  或  /rtlink aliasapprove <编号> [编号...]"
        if unicodedata.normalize("NFKC", arg).casefold() == "all":
            pending = await asyncio.to_thread(self.alias_db.list_pending_aliases)
            ids = [a["id"] for a in pending]
        else:
            ids = []
            for tok in arg.split():
                try:
                    number = int(tok) if tok.isdecimal() else 0
                except ValueError:
                    number = 0
                if not 1 <= number < 2**63:
                    return "审批编号无效，请填写待审批列表中的正整数编号。"
                ids.append(number)
        if not ids:
            return "没有可审批的编号。"
        approved = await asyncio.to_thread(self.alias_db.approve_aliases, ids)
        if not approved:
            return "没有成功通过的条目（可能已处理或编号不存在）。"
        return f"已通过 {len(approved)} 条别名审批（编号：{'、'.join(str(i) for i in approved)}）。现在可用别名查询。"

