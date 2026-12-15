"""Versioned public query definitions and one executor for chat and Dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

if __package__:
    from . import query_gateway as gateway
else:
    import query_gateway as gateway

ACTIONS = gateway.CONFIGURATION_ACTIONS
PARAMETERS = gateway.CONFIGURATION_PARAMETERS
EXAMPLES = {
    "find_configuration": {"pattern": "11121211", "bpm": 180},
    "similar_configuration": {"pattern": "11121211", "bpm": 180},
    "near_difficulty": {"song_name": "天竺2000", "level": "鬼"},
}
BUILTINS = [
    {
        "id": action,
        "name": title,
        "description": description,
        "steps": [{"action": action, "inputs": list(parameters), "fixed": {}}],
        "example": EXAMPLES[action],
    }
    for (action, (title, parameters)), description in zip(
        ACTIONS.items(),
        (
            "按有序配色和拍间距定位配置，可指定击速或从参考小节取样。",
            "按配色、拍间距与真实击速查找相似配置。",
            "按同一路线的密度、连续击打与换色等指标查找参考曲。",
        ),
    )
]


class QueryError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def query_text(value, maximum, label):
    if (
        not isinstance(value, str)
        or not 1 <= len(value.strip()) <= maximum
        or any(ord(char) < 32 for char in value)
    ):
        raise QueryError(f"{label}须为 1–{maximum} 字符的单行文本。")
    return value.strip()


def query_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{2,39}", value):
        raise QueryError("查询 ID 须为 3–40 个小写字母、数字或下划线，并以字母开头。")
    return value


def _plan(steps, args):
    declared = set().union(*(set(step["inputs"]) for step in steps))
    if not isinstance(args, dict) or set(args) - declared:
        raise QueryError("查询参数未声明或越权，可用：" + "、".join(sorted(declared)))
    try:
        clean = gateway.configuration_parameters(args)
        return [
            (
                step["action"],
                gateway.configuration_arguments(
                    step["action"],
                    {
                        **step["fixed"],
                        **{key: clean[key] for key in step["inputs"] if key in clean},
                    },
                ),
            )
            for step in steps
        ]
    except ValueError as error:
        raise QueryError(str(error)) from error


def validate_definition(value):
    fields = {"id", "name", "description", "steps", "example"}
    if not isinstance(value, dict) or set(value) != fields:
        raise QueryError("定义需要 id、name、description、steps、example。")
    name = query_text(value["name"], 32, "名称")
    description = query_text(value["description"], 160, "说明")
    if not isinstance(value["steps"], list) or not 1 <= len(value["steps"]) <= 3:
        raise QueryError("每个定义需有 1–3 个白名单动作。")
    steps = []
    signatures = set()
    for spec in value["steps"]:
        if not isinstance(spec, dict) or set(spec) != {"action", "inputs", "fixed"}:
            raise QueryError("每步须声明 action、inputs、fixed。")
        action, inputs, fixed = spec["action"], spec["inputs"], spec["fixed"]
        if not isinstance(action, str) or action not in ACTIONS:
            raise QueryError("动作不在公共谱面白名单内。")
        allowed = set(ACTIONS[action][1])
        if (
            not isinstance(inputs, list)
            or any(not isinstance(i, str) for i in inputs)
            or len(inputs) != len(set(inputs))
            or set(inputs) - allowed
            or not isinstance(fixed, dict)
            or set(fixed) - allowed
            or set(inputs).intersection(fixed)
        ):
            raise QueryError("输入与预设参数必须属于该动作，且不能重复或重叠。")
        try:
            fixed = gateway.configuration_parameters(fixed)
        except ValueError as error:
            raise QueryError(str(error)) from error
        step = {"action": action, "inputs": sorted(inputs), "fixed": fixed}
        signature = gateway.dumps(step)
        if signature in signatures:
            raise QueryError("同一定义包含重复动作，请合并后保存。")
        signatures.add(signature)
        steps.append(step)
    _plan(steps, value["example"])
    return {
        "id": query_id(value["id"]),
        "name": name,
        "description": description,
        "steps": steps,
        "example": value["example"],
    }


def _fingerprint(definition):
    return hashlib.sha256(gateway.dumps(definition["steps"]).encode()).hexdigest()


class QueryRegistry:
    def __init__(self, path):
        self.path = path
        self._cache_lock = threading.Lock()
        self._enabled_cache = None
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS definitions (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL,
                    state TEXT NOT NULL, fingerprint TEXT NOT NULL, request_hash TEXT
                );
                CREATE TABLE IF NOT EXISTS revisions (
                    id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(id, version)
                );
                CREATE TABLE IF NOT EXISTS draft_attempts (
                    request_hash TEXT PRIMARY KEY, requested_at INTEGER NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS query_draft_request
                    ON definitions(request_hash) WHERE request_hash IS NOT NULL;
            """)
            db.execute("BEGIN IMMEDIATE")
            for builtin in BUILTINS:
                if self._current(db, builtin["id"]) is None:
                    self._write(
                        db,
                        validate_definition(builtin),
                        "enabled",
                        {"kind": "builtin"},
                        None,
                    )

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _current(db, ident):
        row = db.execute(
            "SELECT r.payload FROM definitions d JOIN revisions r "
            "ON r.id=d.id AND r.version=d.version WHERE d.id=?",
            (ident,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _write(db, definition, state, revision, previous):
        version = previous["version"] + 1 if previous else 1
        origin = previous["origin"] if previous else revision
        updated = {
            "definition": definition,
            "version": version,
            "state": state,
            "origin": origin,
            "revision": {**revision, "at": datetime.now(timezone.utc).isoformat()},
        }
        ident = definition["id"]
        db.execute(
            "INSERT INTO revisions VALUES (?,?,?)",
            (ident, version, gateway.dumps(updated)),
        )
        db.execute(
            "INSERT INTO definitions VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE "
            "SET version=excluded.version,state=excluded.state,fingerprint=excluded.fingerprint",
            (
                ident,
                version,
                state,
                _fingerprint(definition),
                origin.get("request_hash"),
            ),
        )
        return updated

    def list(self, enabled_only=False):
        if enabled_only:
            with self._cache_lock:
                if self._enabled_cache is not None:
                    return [dict(item) for item in self._enabled_cache]
        with closing(self._connect()) as db:
            rows = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT r.payload FROM definitions d JOIN revisions r "
                    "ON r.id=d.id AND r.version=d.version WHERE (?=0 OR d.state='enabled') "
                    "ORDER BY d.id",
                    (enabled_only,),
                )
            ]
        if enabled_only:
            with self._cache_lock:
                self._enabled_cache = rows
            return [dict(item) for item in rows]
        return rows

    def get(self, ident):
        with closing(self._connect()) as db:
            result = self._current(db, query_id(ident))
        if result is None:
            raise QueryError("找不到此查询定义。", 404)
        return result

    def history(self, ident):
        self.get(ident)
        with closing(self._connect()) as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT payload FROM revisions WHERE id=? ORDER BY version DESC",
                    (ident,),
                )
            ]

    def change(self, data, actor):
        if not isinstance(data, dict):
            raise QueryError("操作需要 JSON 对象。")
        operation = data.get("operation")
        fields = {
            "create": {"operation", "definition"},
            "update": {"operation", "definition", "version"},
            "enable": {"operation", "id", "version"},
            "disable": {"operation", "id", "version"},
            "delete": {"operation", "id", "version"},
            "restore": {"operation", "id", "version"},
        }
        if (
            not isinstance(operation, str)
            or operation not in fields
            or set(data) != fields[operation]
        ):
            raise QueryError("管理操作或参数无效。")
        if operation in ("create", "update"):
            definition = validate_definition(data["definition"])
            ident = definition["id"]
        else:
            definition = None
            ident = query_id(data["id"])
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._current(db, ident)
            if operation == "create":
                if current:
                    raise QueryError("查询 ID 已存在，可编辑或恢复原定义。", 409)
                state = "draft"
            else:
                if current is None:
                    raise QueryError("找不到此查询定义。", 404)
                if (
                    type(data["version"]) is not int
                    or data["version"] != current["version"]
                ):
                    raise QueryError("定义版本已更新，请重新载入。", 409)
                before = current["state"]
                transitions = {
                    "update": {
                        "draft": "draft",
                        "disabled": "disabled",
                        "enabled": "enabled",
                    },
                    "enable": {"draft": "enabled", "disabled": "enabled"},
                    "disable": {"enabled": "disabled"},
                    "delete": {
                        "draft": "deleted",
                        "disabled": "deleted",
                        "enabled": "deleted",
                    },
                    "restore": {"deleted": "disabled"},
                }
                state = transitions[operation].get(before)
                if state is None:
                    raise QueryError("当前状态不支持该操作。", 409)
                if (
                    operation == "enable"
                    and db.execute(
                        "SELECT COUNT(*) FROM definitions WHERE state='enabled'"
                    ).fetchone()[0]
                    >= 32
                ):
                    raise QueryError("最多可同时启用 32 项查询。", 409)
                definition = definition or current["definition"]
            updated = self._write(
                db,
                definition,
                state,
                {"kind": "human", "actor": actor, "operation": operation},
                current,
            )
            with self._cache_lock:
                self._enabled_cache = None
            return updated

    def reserve_draft_request(self, request_hash):
        # Count provider attempts even when the provider fails or the plugin reloads.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            db.execute(
                "DELETE FROM draft_attempts WHERE requested_at<=?", (now - 3600,)
            )
            if db.execute(
                "SELECT 1 FROM definitions WHERE request_hash=? UNION ALL "
                "SELECT 1 FROM draft_attempts WHERE request_hash=? LIMIT 1",
                (request_hash, request_hash),
            ).fetchone():
                raise QueryError("该能力缺口已有草稿或本小时已申请。", 409)
            if db.execute("SELECT COUNT(*) FROM draft_attempts").fetchone()[0] >= 6:
                raise QueryError("每小时最多申请 6 份草稿。", 429)
            if (
                db.execute(
                    "SELECT COUNT(*) FROM definitions WHERE request_hash IS NOT NULL AND state='draft'"
                ).fetchone()[0]
                >= 20
            ):
                raise QueryError("待审 AI 草稿已达 20 项。", 429)
            db.execute("INSERT INTO draft_attempts VALUES (?,?)", (request_hash, now))

    def create_draft(self, definition, *, provider, request_hash):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            duplicate = db.execute(
                "SELECT 1 FROM definitions WHERE id=? OR fingerprint=? OR request_hash=?",
                (definition["id"], _fingerprint(definition), request_hash),
            ).fetchone()
            if duplicate:
                raise QueryError("已有相同 ID 或查询结构的定义。", 409)
            count = db.execute(
                "SELECT COUNT(*) FROM definitions WHERE request_hash IS NOT NULL AND state='draft'"
            ).fetchone()[0]
            if count >= 20:
                raise QueryError("待审 AI 草稿已达 20 项。", 429)
            created = self._write(
                db,
                definition,
                "draft",
                {"kind": "ai", "provider": provider, "request_hash": request_hash},
                None,
            )
            with self._cache_lock:
                self._enabled_cache = None
            return created


class QueryExecutor:
    def __init__(self, registry, library, installer=None):
        self.registry, self.library = registry, library
        self.installer = installer
        self._slots = asyncio.Semaphore(2)

    async def run(self, body, *, group=False):
        started = time.perf_counter()
        if not isinstance(body, dict) or set(body) not in (
            {"id", "args"},
            {"definition", "args"},
        ):
            raise QueryError("运行参数需要 id 或 definition，以及 args 对象。")
        async with self._slots:
            if "definition" in body:
                if group:
                    raise QueryError("群查询仅支持已启用的定义。", 403)
                definition = validate_definition(body["definition"])
                version, state = None, "unsaved"
            else:
                current = await asyncio.to_thread(self.registry.get, body["id"])
                definition, version, state = (
                    current["definition"],
                    current["version"],
                    current["state"],
                )
                if group and state != "enabled":
                    raise QueryError("此查询当前未启用。", 403)
                if state == "deleted":
                    raise QueryError("请先恢复已删除的定义。", 409)
            plan = _plan(definition["steps"], body["args"])
            if self.installer:
                await self.installer.wait_pending()
            results = await asyncio.to_thread(
                gateway.run_configuration_actions, self.library, plan
            )
            installation = self.installer.status() if self.installer else None
            if installation and installation["status"] != "ready":
                for result in results:
                    if result["status"] in {"index_required", "unavailable"}:
                        result["message"] = installation["message"]
        return {
            "id": definition["id"],
            "name": definition["name"],
            "version": version,
            "state": state,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            "results": [
                {"action": action, **result}
                for (action, _), result in zip(plan, results)
            ],
        }


def render_group_result(result):
    lines = [f"RTLink｜{result['name']} · v{result['version']}"]
    for response in result["results"]:
        lines.append(
            f"\n{ACTIONS[response['action']][0]} · {response.get('buildId', '—')}"
        )
        if response["status"] != "ok":
            lines.append(response["message"])
            for row in response.get("candidates", [])[:5]:
                lines.append(
                    f"• {row['title'][:56]}｜{'鬼' if row['level'] == 4 else '里'}｜{row['chartKey']}"
                )
            continue
        if response.get("method") != "route_profile_distance":
            criteria = (
                "配色、拍间距与真实击速"
                if response["speedCompared"]
                else "配色与拍间距"
            )
            lines.append(f"匹配依据：{criteria}")
        if response.get("reference", {}).get("title"):
            reference = response["reference"]
            lines.append(
                f"参考：{reference['title'][:56]}｜{reference['route']}｜{reference['chartKey']}"
            )
        for index, row in enumerate(response["items"], 1):
            label = f"{index}. {row['title'][:56]}｜{'鬼' if row['level'] == 4 else '里'}｜{row['route']}｜{row['chartKey']}"
            if row["mapping"] != "verified":
                label += "｜未核对实装"
            if row.get("warnings") and any(
                "fallback" in warning for warning in row["warnings"]
            ):
                label += "｜含路线回退"
            if "pattern" in row:
                label += f"｜第 {row['startMeasure']}–{row['endMeasure']} 小节 · 起始第 {row['startTapInMeasure']} 击｜{row['pattern']}"
                if row.get("hitsPerSecond") is not None:
                    label += f"｜{row['hitsPerSecond']} 击/秒"
            else:
                label += f"｜距离 {row['distance']:.3f}"
            lines.append(label)
        if not response["items"]:
            lines.append("没有找到符合本次条件的条目。")
    lines.append("\n公共 TJA 谱面参考 · 时间从 #START 起算")
    return "\n".join(lines)
