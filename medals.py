"""QQ 维度的勋章簿。主库按勋章独立分配发放编号。"""

import asyncio
import logging
import re
import sqlite3
import threading
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

if __package__:
    from . import medal_art
    from .account_identity import BOT_OWNER_ID
    from .service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA
    from .storage import now_iso
else:
    import medal_art
    from account_identity import BOT_OWNER_ID
    from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA
    from storage import now_iso

_KINDS = ("bound", "rating", "sync", "event")
MEDAL_USER_ACTIONS = ("grant_user", "revoke_user")
_FIELDS = {"name", "description", "kind", "threshold", "icon", "enabled"}
_LEGACY_FLIP = "gold_flip"
_OWNERSHIP_REQUIRED = "你还没有获得这枚勋章，无法播放动画。"
_LOG = logging.getLogger(__name__)


class MedalError(ValueError):
    """可向管理页面展示的勋章操作错误。"""


def _validate_medal_id(medal_id):
    if not isinstance(medal_id, str) or not 1 <= len(medal_id) <= 64:
        raise MedalError("无效的勋章编号。")


def _validate(data):
    if not isinstance(data, dict):
        raise MedalError("无效的勋章操作。")
    action = data.get("action")
    if action not in (
        "create",
        "update",
        "grant",
        "revoke",
        "delete",
        "animation",
        *MEDAL_USER_ACTIONS,
    ):
        raise MedalError("未知勋章操作。")
    keys = {"action"}
    if action != "create":
        keys.add("id")
        _validate_medal_id(data.get("id"))
    if action in ("create", "update"):
        keys.update(_FIELDS)
    if action == "animation":
        keys.add("template")
    if action in MEDAL_USER_ACTIONS:
        keys.add("owner_id")
        owner = data.get("owner_id")
        if (
            not isinstance(owner, str)
            or not 1 <= len(owner) <= 200
            or owner == BOT_OWNER_ID
        ):
            raise MedalError("用户 ID 无效。")
    if set(data) != keys:
        raise MedalError("勋章操作字段不完整或包含多余字段。")
    if action == "animation":
        template = _animation_template(data["template"])
        if not isinstance(template, str) or (
            template and template not in medal_art.ANIMATION_TEMPLATES
        ):
            raise MedalError("请选择有效的勋章动画模板。")
        return {**data, "template": template}
    if action not in ("create", "update"):
        return data

    name, description = data["name"], data["description"]
    if (
        not isinstance(name, str)
        or not 1 <= len(name.strip()) <= 32
        or not name.strip().isprintable()
    ):
        raise MedalError("勋章名称应为 1 到 32 个可显示字符。")
    if not isinstance(description, str) or len(description.strip()) > 160:
        raise MedalError("勋章说明最多 160 个字符。")
    kind, threshold = data["kind"], data["threshold"]
    if kind not in _KINDS or data["icon"] not in _KINDS:
        raise MedalError("无效的勋章规则或图案。")
    if type(data["enabled"]) is not bool:
        raise MedalError("启用状态必须是布尔值。")
    if type(threshold) not in (int, float) or not 0 <= threshold <= 100000:
        raise MedalError("勋章门槛须为 0 至 100000 的数字。")
    if kind == "rating":
        if not threshold or round(threshold, 2) != threshold:
            raise MedalError("RT 门槛必须大于 0，最多两位小数。")
    elif kind == "sync":
        if not threshold or int(threshold) != threshold:
            raise MedalError("同步次数须为正整数。")
    elif threshold:
        raise MedalError("绑定和活动勋章的门槛应为 0。")
    return {**data, "name": name.strip(), "description": description.strip()}


def _round_rt(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _local_rating(service, owner, binding):
    """批量发放时只认当前绑定对应的有效版本缓存，不触发外部同步。"""
    if service.db is None or not isinstance(binding, dict):
        return None
    cache = service.db.get_rating_cache(owner)
    if not isinstance(cache, dict):
        return None
    meta, summary = cache.get("meta"), cache.get("summary")
    if (
        cache.get("ratingUnavailable")
        or cache.get("ratingAlgorithmVersion") != RATING_ALGORITHM_VERSION
        or cache.get("_cacheSchema") != RATING_CACHE_SCHEMA
        or not isinstance(meta, dict)
        or not isinstance(summary, dict)
        or str(meta.get("playerId") or "") != str(binding.get("player_id") or "")
        or str(meta.get("server") or "")
        != str(binding.get("server") or service.default_server)
    ):
        return None
    rating = summary.get("rating")
    if type(rating) in (int, float) and 0 <= rating <= 100000:
        return _round_rt(rating)
    return None


_AWARDS_TABLE = """
    CREATE TABLE IF NOT EXISTS medal_awards (
        owner_id TEXT NOT NULL, medal_id TEXT NOT NULL, awarded_at TEXT NOT NULL,
        serial INTEGER NOT NULL CHECK(serial > 0),
        PRIMARY KEY (owner_id, medal_id), UNIQUE (medal_id, serial)
    )
"""

# 同一事务中分配下一个编号，只有真正插入的记录才触发计数器递增。
_ISSUE = (
    "INSERT INTO medal_awards (owner_id, medal_id, awarded_at, serial) "
    "SELECT :owner, id, :now, last_serial + 1 FROM medals WHERE NOT EXISTS ("
    "SELECT 1 FROM medal_revocations WHERE owner_id=:owner AND medal_id=medals.id) AND "
)
_SKIP_OWNED = " ON CONFLICT(owner_id, medal_id) DO NOTHING"


def _ensure_serials(conn):
    if "serial" not in {
        r["name"] for r in conn.execute("PRAGMA table_info(medal_awards)")
    }:
        # 旧版只有发放时间，同秒发放的记录按原写入顺序补号。
        conn.execute(
            "ALTER TABLE medals ADD COLUMN last_serial INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("ALTER TABLE medal_awards RENAME TO old_medal_awards")
        conn.execute(_AWARDS_TABLE)
        conn.execute("""
            INSERT INTO medal_awards (rowid, owner_id, medal_id, awarded_at, serial)
            SELECT rowid, owner_id, medal_id, awarded_at,
                   ROW_NUMBER() OVER (PARTITION BY medal_id ORDER BY awarded_at, rowid)
            FROM old_medal_awards
        """)
        conn.execute("""
            UPDATE medals SET last_serial = (
                SELECT COUNT(*) FROM medal_awards WHERE medal_id = medals.id
            )
        """)
        conn.execute("DROP TABLE old_medal_awards")
    # 收回只清除持有记录，不回退该勋章的计数器。
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS medal_serial_issued
        AFTER INSERT ON medal_awards BEGIN
            UPDATE medals SET last_serial = NEW.serial WHERE id = NEW.medal_id;
        END
    """)


def _initialize(db):
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS medals (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                kind TEXT NOT NULL, threshold NUMERIC NOT NULL, icon TEXT NOT NULL,
                enabled INTEGER NOT NULL, last_serial INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute(_AWARDS_TABLE)
        _ensure_serials(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS medal_revocations (
                medal_id TEXT NOT NULL, owner_id TEXT NOT NULL,
                PRIMARY KEY (medal_id, owner_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS medal_progress (
                owner_id TEXT PRIMARY KEY, sync_count INTEGER NOT NULL
            );
        """)
        # 首次初始化标记独立于勋章定义，重启时不会恢复已删除的默认章。
        first = conn.execute(
            "INSERT OR IGNORE INTO kv(key, value_json, updated_at) VALUES('medals_seeded_v1', 'true', ?)",
            (now_iso(),),
        )
        if first.rowcount:
            conn.execute(
                "INSERT INTO medals (id,name,description,kind,threshold,icon,enabled) "
                "VALUES ('bound', '初次连结', '首次成功绑定 RTLink 账号。', 'bound', 0, 'bound', 1)"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS medal_animations (
                number INTEGER PRIMARY KEY AUTOINCREMENT,
                medal_id TEXT NOT NULL UNIQUE,
                template TEXT NOT NULL DEFAULT '', gif BLOB,
                CHECK ((template = '') = (gif IS NULL))
            )
        """)
        # 旧勋章按定义创建顺序分配播放编号，删除后不会复用已分配的编号。
        conn.execute("""
            INSERT INTO medal_animations (medal_id)
            SELECT m.id FROM medals m WHERE NOT EXISTS (
                SELECT 1 FROM medal_animations a WHERE a.medal_id = m.id
            ) ORDER BY m.rowid
        """)
        _upgrade_legacy_animations(conn)


def _animation_template(template):
    return medal_art.TOSS_TEMPLATE if template == _LEGACY_FLIP else template


def _upgrade_legacy_animations(conn):
    icons = conn.execute(
        "SELECT DISTINCT m.icon FROM medals m JOIN medal_animations a ON m.id=a.medal_id "
        "WHERE a.template=?",
        (_LEGACY_FLIP,),
    ).fetchall()
    for (icon,) in icons:
        try:
            gif = medal_art.render_animation(icon, medal_art.TOSS_TEMPLATE)
        except (OSError, ValueError):
            _LOG.warning("RTLink 暂时无法将已保存的勋章动画更新为三维抛落。")
            continue
        conn.execute(
            "UPDATE medal_animations SET template=?, gif=? WHERE template=? "
            "AND medal_id IN (SELECT id FROM medals WHERE icon=?)",
            (medal_art.TOSS_TEMPLATE, gif, _LEGACY_FLIP, icon),
        )


def _cache_animation(conn, medal_id, icon, template, *, gif=None):
    template = _animation_template(template)
    if template and gif is None:
        gif = medal_art.render_animation(icon, template)
    elif not template:
        gif = None
    conn.execute(
        "UPDATE medal_animations SET template=?, gif=? WHERE medal_id=?",
        (template, gif, medal_id),
    )


class MedalService:
    def __init__(self, router):
        self.router = router
        self.db = router.services["kinoko"].db
        self._animation_cache: dict[int, bytes | None] = {}
        self._change_lock = threading.Lock()
        if self.db is not None:
            _initialize(self.db)

    async def _bindings(self):
        # 调用方持有路由绑定锁，避免获取跨来源不一致的名单。
        owners = {}
        for service in self.router.services.values():
            for owner, binding in (await service.store.load()).items():
                if (
                    owner
                    and owner != BOT_OWNER_ID
                    and isinstance(binding, dict)
                    and binding.get("player_id")
                ):
                    owners.setdefault(owner, []).append((service, binding))
        return owners

    def _award_bound(self, owners):
        with self.db.transaction() as conn:
            now = now_iso()
            return conn.executemany(
                _ISSUE + "kind='bound' AND enabled=1" + _SKIP_OWNED,
                ({"owner": owner, "now": now} for owner in owners),
            ).rowcount

    async def backfill(self):
        if self.db is None:
            return 0
        async with self.router._bindings_lock:
            return await asyncio.to_thread(self._award_bound, await self._bindings())

    async def after_binding(self, owner, result):
        if self.db is None or owner == BOT_OWNER_ID:
            return result
        try:
            if await asyncio.to_thread(self._award_bound, [owner]):
                return True, result[1] + "\n获得新勋章！发送 /勋章 查看。"
        except (sqlite3.Error, OSError):  # 已成功保存的绑定不应因勋章异常而报错。
            _LOG.warning("RTLink 绑定勋章暂未发放，将在后续查询时补发。")
        return result

    def _sync(self, owner, rating):
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO medal_progress VALUES (?, 1) ON CONFLICT(owner_id) "
                "DO UPDATE SET sync_count=sync_count+1",
                (owner,),
            )
            conn.execute(
                _ISSUE + "enabled=1 AND ("
                "(kind='rating' AND threshold<=:rating) OR (kind='sync' AND threshold<="
                "(SELECT sync_count FROM medal_progress WHERE owner_id=:owner)))"
                + _SKIP_OWNED,
                {
                    "owner": owner,
                    "now": now_iso(),
                    "rating": _round_rt(rating) if rating is not None else None,
                },
            )

    async def after_sync(self, owner, rating):
        if self.db is not None and owner != BOT_OWNER_ID:
            try:
                await asyncio.to_thread(self._sync, owner, rating)
            except (sqlite3.Error, OSError):
                _LOG.warning("RTLink 已同步成绩，本次勋章进度记录失败。")

    def _read(self, owner=None):
        with self.db.transaction() as conn:
            if owner is None:
                rows = conn.execute(
                    "SELECT m.*, CAST(b.number AS TEXT) AS number, b.template AS animation_template, "
                    "COUNT(a.owner_id) AS holder_count FROM medals m "
                    "JOIN medal_animations b ON m.id=b.medal_id "
                    "LEFT JOIN medal_awards a ON m.id=a.medal_id GROUP BY m.id ORDER BY m.rowid"
                )
            else:
                rows = conn.execute(
                    "SELECT m.id, m.name, m.description, m.kind, m.threshold, m.icon, m.enabled, "
                    "a.awarded_at, a.serial, CAST(b.number AS TEXT) AS number, b.template AS animation_template "
                    "FROM medal_awards a JOIN medals m ON m.id=a.medal_id "
                    "JOIN medal_animations b ON m.id=b.medal_id "
                    "WHERE a.owner_id=? ORDER BY a.awarded_at, a.rowid",
                    (owner,),
                )
            return [{**row, "enabled": bool(row["enabled"])} for row in rows]

    async def catalog(self):
        return await asyncio.to_thread(self._read) if self.db is not None else []

    def _holders(self, medal_id, owners):
        placeholders = ",".join("?" for _ in owners) or "NULL"
        with self.db.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT a.owner_id FROM medals m
                LEFT JOIN medal_awards a ON a.medal_id=m.id AND a.owner_id IN ({placeholders})
                WHERE m.id=?
                """,
                (*owners, medal_id),
            ).fetchall()
        if not rows:
            raise MedalError("勋章不存在或已删除。")
        return {row["owner_id"] for row in rows if row["owner_id"] is not None}

    async def holders(self, medal_id, owners):
        _validate_medal_id(medal_id)
        if self.db is None:
            raise MedalError("勋章数据库暂不可用。")
        return await asyncio.to_thread(self._holders, medal_id, tuple(owners))

    def _read_animation(self, number, owner):
        cached_hit = number in self._animation_cache
        with self.db.transaction() as conn:
            if cached_hit:
                row = conn.execute(
                    """
                    SELECT m.name, award.owner_id IS NOT NULL AS owned
                    FROM medal_animations a
                    JOIN medals m ON a.medal_id=m.id
                    LEFT JOIN medal_awards award
                        ON award.medal_id=m.id AND award.owner_id=:owner
                    WHERE a.number=:number
                    """,
                    {"number": number, "owner": owner},
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT m.name, award.owner_id IS NOT NULL AS owned, a.gif AS gif
                    FROM medal_animations a
                    JOIN medals m ON a.medal_id=m.id
                    LEFT JOIN medal_awards award
                        ON award.medal_id=m.id AND award.owner_id=:owner
                    WHERE a.number=:number
                    """,
                    {"number": number, "owner": owner},
                ).fetchone()
                if row is not None:
                    if len(self._animation_cache) >= 64:
                        self._animation_cache.clear()
                    self._animation_cache[number] = row["gif"]
        if row is None:
            self._animation_cache.pop(number, None)
            raise MedalError(f"没有编号为 #{number} 的勋章。")
        if owner is not None and not row["owned"]:
            raise MedalError(_OWNERSHIP_REQUIRED)
        gif = self._animation_cache.get(number) if cached_hit else row["gif"]
        if gif is None:
            raise MedalError(f"「{row['name']}」尚未配置动画。")
        return gif

    async def cached_animation(self, number, *, owner=None):
        if (
            not isinstance(number, str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", number)
            or int(number) > 2**63 - 1
        ):
            raise MedalError("播放编号无效。请使用 /勋章 #1 这样的格式。")
        if self.db is None:
            raise MedalError("勋章数据库暂不可用。")
        return await asyncio.to_thread(self._read_animation, int(number), owner)

    async def player_animation(self, number, owner):
        if not owner or owner == BOT_OWNER_ID:
            raise MedalError(_OWNERSHIP_REQUIRED)
        return await self.cached_animation(number, owner=owner)

    def _needs_bound_backfill(self, owner):
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM medals m WHERE m.kind='bound' AND m.enabled=1 "
                "AND NOT EXISTS (SELECT 1 FROM medal_awards a WHERE a.medal_id=m.id AND a.owner_id=?) "
                "AND NOT EXISTS (SELECT 1 FROM medal_revocations r WHERE r.medal_id=m.id AND r.owner_id=?) "
                "LIMIT 1",
                (owner, owner),
            ).fetchone()
        return row is not None

    async def owned(self, owner):
        if self.db is None or not owner or owner == BOT_OWNER_ID:
            return []
        if await asyncio.to_thread(self._needs_bound_backfill, owner):
            async with self.router._bindings_lock:
                for service in self.router.services.values():
                    binding = await service._binding(owner)
                    if isinstance(binding, dict) and binding.get("player_id"):
                        await asyncio.to_thread(self._award_bound, [owner])
                        break
        return await asyncio.to_thread(self._read, owner)

    async def manage(self, data):
        data = _validate(data)
        if self.db is None:
            raise MedalError("勋章数据库暂不可用。")
        if data["action"] == "grant":
            async with self.router._bindings_lock:
                owners = await self._bindings()
                return await asyncio.to_thread(self._change, data, owners)
        return await asyncio.to_thread(self._change, data, None)

    def _change(self, data, owners):
        with self._change_lock:
            return self._change_locked(data, owners)

    def _change_locked(self, data, owners):
        action = data["action"]
        medal_id = data.get("id") or uuid4().hex
        prerendered = None
        if action in ("update", "animation"):
            # Pre-load animation bytes outside SQLite write lock to avoid blocking DB.
            with self.db.transaction() as conn:
                snap = conn.execute(
                    "SELECT m.icon, a.template FROM medals m "
                    "JOIN medal_animations a ON m.id=a.medal_id WHERE m.id=?",
                    (medal_id,),
                ).fetchone()
            if snap is not None:
                if action == "update" and snap["template"] and snap["icon"] != data["icon"]:
                    tmpl = _animation_template(snap["template"])
                    prerendered = (data["icon"], tmpl, medal_art.render_animation(data["icon"], tmpl))
                elif action == "animation" and snap["template"] != data["template"] and data["template"]:
                    tmpl = _animation_template(data["template"])
                    prerendered = (snap["icon"], tmpl, medal_art.render_animation(snap["icon"], tmpl))
        if action == "grant":
            # 在主库锁外查询各来源，避免再次进入同一 SQLite 锁。
            with self.db.transaction() as conn:
                rule = conn.execute(
                    "SELECT kind, threshold FROM medals WHERE id=?", (medal_id,)
                ).fetchone()
            if rule and rule["kind"] == "rating":
                owners = [
                    owner
                    for owner, sources in owners.items()
                    if any(
                        (rating := _local_rating(service, owner, binding)) is not None
                        and rating >= rule["threshold"]
                        for service, binding in sources
                    )
                ]
        with self.db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if action != "create":
                medal = conn.execute(
                    "SELECT m.icon, a.template, a.number FROM medals m "
                    "JOIN medal_animations a ON m.id=a.medal_id WHERE m.id=?",
                    (medal_id,),
                ).fetchone()
                if medal is None:
                    raise MedalError("勋章不存在或已删除。")
            if action == "create":
                conn.execute(
                    "INSERT INTO medals (id,name,description,kind,threshold,icon,enabled) "
                    "VALUES (:id,:name,:description,:kind,:threshold,:icon,:enabled)",
                    {**data, "id": medal_id},
                )
                conn.execute(
                    "INSERT INTO medal_animations (medal_id) VALUES (?)", (medal_id,)
                )
                affected = 1
            elif action == "update":
                if medal["template"] and medal["icon"] != data["icon"]:
                    tmpl = _animation_template(medal["template"])
                    gif = (
                        prerendered[2]
                        if prerendered and prerendered[:2] == (data["icon"], tmpl)
                        else None
                    )
                    _cache_animation(conn, medal_id, data["icon"], tmpl, gif=gif)
                    self._animation_cache.pop(medal["number"], None)
                conn.execute(
                    "UPDATE medals SET name=:name, description=:description, kind=:kind, "
                    "threshold=:threshold, icon=:icon, enabled=:enabled WHERE id=:id",
                    data,
                )
                affected = 1
            elif action == "animation":
                if medal["template"] != data["template"]:
                    tmpl = _animation_template(data["template"])
                    gif = (
                        prerendered[2]
                        if prerendered and prerendered[:2] == (medal["icon"], tmpl)
                        else None
                    )
                    _cache_animation(conn, medal_id, medal["icon"], tmpl, gif=gif)
                    self._animation_cache.pop(medal["number"], None)
                affected = 1
            elif action == "grant":
                conn.execute("UPDATE medals SET enabled=1 WHERE id=?", (medal_id,))
                now = now_iso()
                affected = conn.executemany(
                    _ISSUE + "id=:id AND (kind!='sync' OR threshold<="
                    "(SELECT sync_count FROM medal_progress WHERE owner_id=:owner))"
                    + _SKIP_OWNED,
                    ({"owner": owner, "now": now, "id": medal_id} for owner in owners),
                ).rowcount
            elif action == "grant_user":
                owner = data["owner_id"]
                conn.execute(
                    "DELETE FROM medal_revocations WHERE medal_id=? AND owner_id=?",
                    (medal_id, owner),
                )
                affected = conn.execute(
                    _ISSUE + "id=:id" + _SKIP_OWNED,
                    {"owner": owner, "now": now_iso(), "id": medal_id},
                ).rowcount
            elif action == "revoke_user":
                owner = data["owner_id"]
                affected = conn.execute(
                    "DELETE FROM medal_awards WHERE medal_id=? AND owner_id=?",
                    (medal_id, owner),
                ).rowcount
                if affected:
                    conn.execute(
                        "INSERT OR IGNORE INTO medal_revocations (medal_id, owner_id) "
                        "VALUES (?, ?)",
                        (medal_id, owner),
                    )
            else:
                affected = conn.execute(
                    "DELETE FROM medal_awards WHERE medal_id=?", (medal_id,)
                ).rowcount
                if action == "delete":
                    self._animation_cache.pop(medal["number"], None)
                    conn.execute(
                        "DELETE FROM medal_revocations WHERE medal_id=?", (medal_id,)
                    )
                    conn.execute(
                        "DELETE FROM medal_animations WHERE medal_id=?", (medal_id,)
                    )
                    conn.execute("DELETE FROM medals WHERE id=?", (medal_id,))
                else:
                    conn.execute("UPDATE medals SET enabled=0 WHERE id=?", (medal_id,))
        return {"id": medal_id, "affected": affected}
