"""Credential-free account projections and authenticated Dashboard management."""

import asyncio
import base64
import json
import math
import re
from datetime import datetime, timezone
from functools import wraps

if __package__:
    from .account_identity import BOT_NAME, BOT_OWNER_ID, QQFriendNicknames
    from .auto_sync import AUTO_SYNC_DEFAULTS, BEIJING, WEEKDAYS, SyncSchedule
    from .leaderboards import (
        LEADERBOARD_ENABLED_DEFAULT,
        LEADERBOARD_PLAN_DEFAULTS,
        PROGRESS_PERIODS,
        default_progress_period,
        leaderboard_groups,
        normalize_leaderboard_plans,
    )
    from .medal_art import animation_choices, art_choices
    from .medals import MEDAL_USER_ACTIONS, MedalError
    from .registered_queries import ACTIONS, EXAMPLES, PARAMETERS, QueryError
    from .service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA
    from .source_service import SOURCE_NAMES
else:
    from account_identity import BOT_NAME, BOT_OWNER_ID, QQFriendNicknames
    from auto_sync import AUTO_SYNC_DEFAULTS, BEIJING, WEEKDAYS, SyncSchedule
    from leaderboards import (
        LEADERBOARD_ENABLED_DEFAULT,
        LEADERBOARD_PLAN_DEFAULTS,
        PROGRESS_PERIODS,
        default_progress_period,
        leaderboard_groups,
        normalize_leaderboard_plans,
    )
    from medal_art import animation_choices, art_choices
    from medals import MEDAL_USER_ACTIONS, MedalError
    from registered_queries import ACTIONS, EXAMPLES, PARAMETERS, QueryError
    from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA
    from source_service import SOURCE_NAMES


class AdminError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _last_sync_at(*timestamps):
    latest = None
    value = None
    for timestamp in timestamps:
        if not isinstance(timestamp, str):
            continue
        try:
            parsed = datetime.fromisoformat(
                timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
            )
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017 -- Python 3.10
            timestamp = parsed.isoformat()
        if latest is None or parsed > latest:
            latest, value = parsed, timestamp
    return value


class AccountAdmin:
    def __init__(self, router, friend_nicknames=None):
        self.router = router
        self.friend_nicknames = friend_nicknames

    async def nicknames(self, owners, known):
        names = {owner: known.get(owner, {}).get("nickname") for owner in owners}
        if self.friend_nicknames is not None and any(
            not name and re.fullmatch(r"[0-9]+", owner) for owner, name in names.items()
        ):
            friends = await self.friend_nicknames()
            names = {owner: name or friends.get(owner) for owner, name in names.items()}
        return names

    async def identities(self):
        async with self.router._bindings_lock:
            bindings = {
                source: dict(await service.store.load())
                for source, service in self.router.services.items()
            }
            known = (
                dict(await self.router.known_store.load())
                if self.router.known_store is not None
                else {}
            )
        history = {}
        for source, service in self.router.services.items():
            history[source] = set(
                await asyncio.to_thread(service.db.list_known_owners)
                if service.db is not None
                else []
            )
        owners = set(known)
        for source, values in bindings.items():
            owners.update(values)
            owners.update(history[source])
        return bindings, known, history, owners

    def _project_account(
        self,
        owner,
        name,
        selected,
        source_bindings,
        latest_by_source,
        cache_by_source,
        attempts,
        known,
        history,
    ):
        sources = []
        for source, service in self.router.services.items():
            binding = source_bindings.get(source)
            saved = known.get(owner, {}).get(source) or {}
            identity = binding or saved
            server = identity.get("server") or (
                service.default_server if binding else ""
            )
            latest = latest_by_source.get(source)
            cache = cache_by_source.get(source)
            if not identity and latest:
                identity = {
                    "player_id": latest.get("game_player_id"),
                }
                server = latest.get("server") or ""
            cache = cache if isinstance(cache, dict) else {}
            meta = cache.get("meta")
            matches = bool(binding and isinstance(meta, dict)) and (
                str(meta.get("playerId") or "")
                == str(binding.get("player_id") or "")
                and str(meta.get("server") or "") == str(server)
            )
            current = matches and (
                cache.get("ratingAlgorithmVersion") == RATING_ALGORITHM_VERSION
                and cache.get("_cacheSchema") == RATING_CACHE_SCHEMA
            )
            summary = cache.get("summary")
            rating = (
                summary.get("rating")
                if current and isinstance(summary, dict)
                else None
            )
            if (
                isinstance(rating, bool)
                or not isinstance(rating, (float, int))
                or not math.isfinite(rating)
            ):
                rating = None
            synced_at = _last_sync_at(latest.get("fetched_at")) if latest else None
            rating_at = (
                _last_sync_at(cache.get("profileSyncedAt")) if matches else None
            )
            attempt = attempts.get(source)
            last_auto = None
            if (
                binding and attempt
                and str(binding.get("player_id") or "") == attempt["game_player_id"]
                and str(server) == attempt["server"]
            ):
                last_auto = {
                    key: attempt[key] for key in ("attempted_at", "attempt", "result", "detail")
                }
            rating_state = "unbound"
            if binding:
                if current and cache.get("ratingUnavailable") is True:
                    rating, rating_state = None, "no_ratable_scores"
                else:
                    rating_state = "available" if rating is not None else "needs_sync"
            sources.append(
                {
                    "source": source,
                    "label": SOURCE_NAMES[source],
                    "bound": bool(binding),
                    "ever_bound": bool(
                        binding or saved or owner in history[source]
                    ),
                    "player_id": str(identity.get("player_id") or ""),
                    "server": str(server),
                    "binding_origin": saved.get("binding_origin"),
                    "last_sync_at": synced_at or rating_at,
                    "last_success_at": rating_at,
                    "auto_sync": last_auto,
                    "rating_at": rating_at if rating is not None else None,
                    "rating": rating,
                    "rating_state": rating_state,
                    "score_count": latest.get("current_count") if latest else None,
                }
            )
        active = next(row for row in sources if row["source"] == selected)
        dates = [row["last_sync_at"] for row in sources if row["last_sync_at"]]
        return {
            "owner_id": owner,
            "name": name,
            "is_bot": owner == BOT_OWNER_ID,
            "current_source": selected,
            "bound_sources": [row["source"] for row in sources if row["bound"]],
            "last_sync_at": _last_sync_at(*dates),
            "rating": active["rating"],
            "rating_at": active["rating_at"],
            "rating_state": active["rating_state"],
            "sources": sources,
        }

    async def account(self, owner, identities=None, nicknames=None):
        identities = identities or await self.identities()
        _, known, history, owners = identities
        if owner != BOT_OWNER_ID and owner not in owners:
            raise AdminError("用户不存在。", 404)
        if owner == BOT_OWNER_ID:
            name = BOT_NAME
        else:
            if nicknames is None:
                nicknames = await self.nicknames((owner,), known)
            name = nicknames.get(owner) or owner
        async with self.router._users[owner]:
            selected = await self.router.current_source(owner)
            source_bindings = {}
            latest_by_source = {}
            cache_by_source = {}
            attempts = {}
            for source, service in self.router.services.items():
                binding = await service._binding(owner)
                source_bindings[source] = binding
                saved = known.get(owner, {}).get(source) or {}
                identity = binding or saved
                server = identity.get("server") or (
                    service.default_server if binding else ""
                )
                if service.db is not None:
                    latest_by_source[source] = await asyncio.to_thread(
                        service.db.get_latest_score_sync,
                        owner,
                        identity.get("player_id") if identity else None,
                        server,
                    )
                    if binding:
                        cache_by_source[source] = await asyncio.to_thread(
                            service.db.get_rating_cache, owner
                        )
                        attempts[source] = (
                            await asyncio.to_thread(service.db.get_auto_sync_attempts, [owner])
                        ).get(owner)
            return self._project_account(
                owner,
                name,
                selected,
                source_bindings,
                latest_by_source,
                cache_by_source,
                attempts,
                known,
                history,
            )

    async def users(self, query, *, details=True):
        search = str(query.get("q", "")).strip().lower()
        source, status = query.get("source", ""), query.get("status", "all")
        try:
            page, size = int(query.get("page", 1)), int(query.get("page_size", 20))
        except (TypeError, ValueError) as error:
            raise AdminError("分页参数必须为整数。") from error
        if not 1 <= page <= 100000 or not 1 <= size <= 100 or len(search) > 100:
            raise AdminError("分页或搜索范围无效。")
        if source not in ("", *self.router.services) or status not in {
            "all",
            "bound",
            "unbound",
        }:
            raise AdminError("筛选条件无效。")
        identities = await self.identities()
        bindings, known, history, owners = identities
        owners.discard(BOT_OWNER_ID)
        nicknames = await self.nicknames(owners, known)
        active = {
            owner
            for owner in owners
            if any(owner in values for values in bindings.values())
        }
        historical = {}
        if search:
            for key, service in self.router.services.items():
                if service.db is not None:
                    historical[key] = await asyncio.to_thread(
                        service.db.list_latest_score_sync_identities
                    )
        filtered = []
        for owner in sorted(owners):
            if source and owner not in bindings[source]:
                continue
            if (status == "bound" and owner not in active) or (
                status == "unbound" and owner in active
            ):
                continue
            public_ids = [owner, nicknames.get(owner) or ""]
            for key, values in bindings.items():
                identity = (
                    values.get(owner)
                    or known.get(owner, {}).get(key)
                    or historical.get(key, {}).get(owner)
                    or {}
                )
                public_ids.append(str(identity.get("player_id") or ""))
            if search and not any(search in value.lower() for value in public_ids):
                continue
            filtered.append(owner)
        page = min(page, max(1, math.ceil(len(filtered) / size)))
        page_owners = filtered[(page - 1) * size : page * size]
        if details:
            selections = await self.router.selection_store.load()
            latest_map = {key: {} for key in self.router.services}
            cache_map = {key: {} for key in self.router.services}
            attempt_map = {key: {} for key in self.router.services}
            for key, service in self.router.services.items():
                if service.db is None or not page_owners:
                    continue
                specs = []
                bound_owners = []
                for owner in page_owners:
                    binding = bindings[key].get(owner)
                    saved = known.get(owner, {}).get(key) or {}
                    identity = binding or saved
                    server = identity.get("server") or (
                        service.default_server if binding else ""
                    )
                    specs.append(
                        (owner, identity.get("player_id") if identity else None, server)
                    )
                    if binding:
                        bound_owners.append(owner)
                latest_map[key] = await asyncio.to_thread(
                    service.db.get_latest_score_syncs, specs
                )
                if bound_owners:
                    cache_map[key] = await asyncio.to_thread(
                        service.db.get_rating_caches, bound_owners
                    )
                    attempt_map[key] = await asyncio.to_thread(
                        service.db.get_auto_sync_attempts, bound_owners
                    )
            rows = []
            for owner in page_owners:
                selected = selections.get(owner, "kinoko")
                if selected not in self.router.services:
                    selected = "kinoko"
                rows.append(
                    self._project_account(
                        owner,
                        nicknames.get(owner) or owner,
                        selected,
                        {key: bindings[key].get(owner) for key in self.router.services},
                        {key: latest_map[key].get(owner) for key in self.router.services},
                        {key: cache_map[key].get(owner) for key in self.router.services},
                        {key: attempt_map[key].get(owner) for key in self.router.services},
                        known,
                        history,
                    )
                )
        else:
            rows = [
                {"owner_id": owner, "name": nicknames.get(owner) or owner}
                for owner in page_owners
            ]
        return {
            "items": rows,
            "total": len(filtered),
            "page": page,
            "page_size": size,
            "stats": {
                "total": len(owners),
                "bound": len(active),
                "unbound": len(owners - active),
            },
        }

    async def rating_history(self, query):
        owner = query.get("owner_id", "")
        if not 1 <= len(owner) <= 200:
            raise AdminError("用户 ID 无效。")
        requested = (query.get("source", ""), query.get("player_id", ""), query.get("server", ""))
        if any(requested) and (
            requested[0] not in self.router.services
            or not 1 <= len(requested[1]) <= 200 or not 1 <= len(requested[2]) <= 100
        ):
            raise AdminError("成绩来源或玩家身份无效。")
        before = query.get("before")
        if before is not None:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", before) or int(before) > 2**63 - 1:
                raise AdminError("历史分页位置无效。")
            before = int(before)

        account = await self.account(owner, nicknames={})
        series = {}
        preferred = None
        for row in account["sources"]:
            source, player, server = row["source"], row["player_id"], row["server"]
            if player and server:
                identity = (source, player, server)
                series[identity] = {"source": source, "player_id": player, "server": server}
                if source == account["current_source"]:
                    preferred = identity
            db = self.router.services[source].db
            if db is not None:
                for identity in await asyncio.to_thread(db.list_rating_sync_identities, owner):
                    key = (source, identity["player_id"], identity["server"])
                    series[key] = {"source": source, **identity}
        if any(requested):
            selected = series.get(requested)
            if selected is None:
                raise AdminError("没有找到该玩家的成绩来源。", 404)
        else:
            selected = series.get(preferred) or next(iter(series.values()), None)

        history = {"items": [], "next_before": None}
        if selected:
            db = self.router.services[selected["source"]].db
            if db is not None:
                history = await asyncio.to_thread(
                    db.get_rating_sync_history, owner, selected["player_id"], selected["server"],
                    before=before,
                )
        return {"series": list(series.values()), "selected": selected, **history}

    async def perform(self, data):
        owner, source, action = (
            data.get("owner_id"),
            data.get("source"),
            data.get("action"),
        )
        if not isinstance(owner, str) or not 1 <= len(owner) <= 200:
            raise AdminError("用户 ID 无效。")
        if not isinstance(source, str) or source not in self.router.services:
            raise AdminError("来源仅支持 kinoko 或 sakura。")
        if not isinstance(action, str) or action not in {
            "bind",
            "select",
            "sync",
            "unbind",
        }:
            raise AdminError("操作无效。")
        await self.account(owner, nicknames={})  # Only the bot or a known user can be managed.
        if action == "bind":
            token = data.get("token")
            if not isinstance(token, str) or not 1 <= len(token.strip()) <= 512:
                raise AdminError("请输入有效 Token。")
            token = token.strip()
            origin = {"kind": "dashboard"}
            if source == "sakura":
                if not re.fullmatch(r"[A-Za-z0-9]{48}", token):
                    raise AdminError("Sakura Token 应为 48 位字母或数字。")
                ok, _ = await self.router.bind_sakura(owner, token, origin=origin)
            else:
                player, server = data.get("player_id"), data.get("server", "cn")
                if not token.startswith("tk_"):
                    raise AdminError("菌菌 API Key 应以 tk_ 开头。")
                if not isinstance(player, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{1,64}", player
                ):
                    raise AdminError("请输入有效的菌菌玩家 ID。")
                if not isinstance(server, str) or server not in {"cn", "jp", "custom"}:
                    raise AdminError("菌菌服务器仅支持 cn、jp、custom。")
                ok, _ = await self.router.bind(owner, token, player, server, origin=origin)
            if not ok:
                # Provider failures can contain request URLs/credentials; never echo them.
                self._check_maintenance(source)
                raise AdminError(
                    "绑定验证失败，请检查凭据、玩家信息和来源服务状态。",
                    422,
                )
            message = (
                "绑定已保存并设为当前来源。点击「同步成绩」获取最新成绩与 Rating。"
            )
        else:
            ok, detail = await self.router.manage_source(owner, source, action)
            if not ok:
                if action == "sync":
                    self._check_maintenance(source)
                raise AdminError(
                    "同步失败，请检查该来源的绑定和服务状态。"
                    if action == "sync"
                    else "操作未完成，请检查该来源是否已绑定。",
                    422,
                )
            message = {
                "sync": detail,
                "select": "当前来源已切换。",
                "unbind": "该来源已解绑，历史成绩保留。",
            }[action]
        return {"message": message, "account": await self.account(owner)}

    def _check_maintenance(self, source):
        if source == "sakura":
            maintenance = self.router.services[source].sakura_maintenance()
            if maintenance:
                raise AdminError(str(maintenance), 503)


def sync_log_hint(logs):
    """The host exposes schema metadata separately from our administrator-only API."""
    link = "在「RTLink → 配置」可点击「立即同步所有玩家」，在「同步日志」查看完整账号和原因，在「RTLink 同步历史」查看个人曲线。"
    if not logs["runs"]:
        return f"按计划同步菌菌和 Sakura 账号，包括可可子。暂无全员同步日志。{link}"
    latest = logs["runs"][0]
    started = datetime.fromisoformat(latest["started_at"]).astimezone(BEIJING)
    trigger = "手动" if latest.get("trigger") == "manual" else "定时"
    text = (
        f"最近一轮（{trigger}，北京时间 {started:%Y-%m-%d %H:%M}）"
        f"成功 {latest['success']}，失败 {latest['failed']}，"
        f"部分成功 {latest['partial']}，未执行 {latest['skipped']}。"
    )
    if latest["interrupted"]:
        text += "本轮提前中断。"
    for source, stats in latest["sources"].items():
        if stats["error"]:
            text += f"{SOURCE_NAMES[source]} 未完整执行。"
    failed = [item for item in logs["items"] if item["result"] == "failed"]
    if failed:
        by_source = {}
        for item in failed[:30]:
            player = item["player_id"]
            suffix = player[-4:] if re.fullmatch(r"[0-9]{5,}", player) else "****"
            label = BOT_NAME if item["owner_id"] == BOT_OWNER_ID else suffix
            by_source.setdefault(item["source"], []).append(label)
        text += "失败玩家 ID 尾号按来源列出。"
        for source, labels in by_source.items():
            text += f"{SOURCE_NAMES[source]} {'、'.join(labels)}。"
        if len(failed) > 30:
            text += "此处只列前 30 个账号。"
    return text + link


class AdminAPI:
    def __init__(self, plugin, web):
        self.plugin, self.web = plugin, web
        self.accounts = AccountAdmin(plugin.service, QQFriendNicknames(plugin.context))
        self.handlers = []
        self.closed = False
        self._settings_lock = asyncio.Lock()

    def register(self):
        for endpoint, handler, method in (
            ("users", self.users, "GET"),
            ("account", self.account, "GET"),
            ("action", self.action, "POST"),
            ("settings", self.settings, "GET"),
            ("settings/save", self.save_settings, "POST"),
            ("groups", self.groups, "GET"),
            ("queries", self.queries, "GET"),
            ("queries/history", self.query_history, "GET"),
            ("queries/change", self.change_query, "POST"),
            ("queries/run", self.run_query, "POST"),
            ("medals", self.medals, "GET"),
            ("medals/users", self.medal_users, "GET"),
            ("medals/change", self.change_medal, "POST"),
            ("medals/animation", self.medal_animation, "GET"),
            ("rating-history", self.rating_history, "GET"),
            ("rating-history/users", self.rating_history_users, "GET"),
            ("sync-logs", self.sync_logs, "GET"),
            ("sync-all", self.sync_all, "POST"),
        ):
            section = endpoint.partition("/")[0]
            wrapped = self.guard(
                handler,
                administrator=True,
                query_keys={
                    "users": {"q", "source", "status", "page", "page_size"},
                    "account": {"owner_id"},
                    "queries/history": {"id"},
                    "medals/users": {"id", "q", "page"},
                    "medals/animation": {"number"},
                    "rating-history": {"owner_id", "source", "player_id", "server", "before"},
                    "rating-history/users": {"q", "page"},
                    "sync-logs": {"run_id", "status_only"},
                }.get(endpoint, ()),
            )
            title = {
                "queries": "RTLink 查询管理",
                "medals": "RTLink 勋章管理",
                "rating-history": "RTLink 同步历史",
                "sync-logs": "RTLink 全员同步日志",
                "sync-all": "RTLink 立即同步所有玩家",
            }.get(section, "RTLink 账号管理")
            self.plugin.context.register_web_api(
                f"/rt_link/admin/{endpoint}", wrapped, [method], title
            )
            self.handlers.append(wrapped)

    def close(self):
        self.closed = True
        routes = getattr(self.plugin.context, "registered_web_apis", None)
        if isinstance(routes, list):
            routes[:] = [route for route in routes if route[1] not in self.handlers]

    def guard(self, handler, *, administrator=False, query_keys=()):
        @wraps(handler)
        async def guarded():
            if self.closed:
                return self.web.error_response(
                    "插件已停用，请刷新页面。", status_code=503
                )
            request = self.web.request
            if not request.username:
                return self.web.error_response(
                    "请先登录 AstrBot 管理面板。", status_code=401
                )
            if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
                return self.web.error_response(
                    "请通过 AstrBot 管理面板访问。", status_code=403
                )
            try:
                if administrator:
                    # The host also accepts scoped API keys and issues synthetic
                    # usernames for them. Require the configured Dashboard login.
                    dashboard = self.plugin.context.get_config().get("dashboard") or {}
                    actual = request.username
                    if (not isinstance(actual, str) or actual.startswith("api_key:")
                            or not actual.strip() or actual != dashboard.get("username")):
                        raise AdminError("此页面仅限 AstrBot 管理员。", 403)
                    if set(request.query.keys()) - set(query_keys):
                        raise AdminError("查询包含未授权的范围或参数。", 400)
                data = await handler()
                return self.web.json_response(
                    data, headers={"Cache-Control": "no-store"}
                )
            except (AdminError, QueryError) as error:
                return self.web.error_response(str(error), status_code=error.status)
            except Exception as error:  # noqa: BLE001 -- HTTP boundary must not echo credentials
                from astrbot.api import logger

                logger.error(
                    "rt_link 账号管理操作失败：%s（%s）",
                    handler.__name__,
                    type(error).__name__,
                )
                return self.web.error_response(
                    "操作失败，请检查服务状态后重试。", status_code=500
                )

        return guarded

    async def users(self):
        return await self.accounts.users(self.web.request.query)

    async def account(self):
        account = await self.accounts.account(
            self.web.request.query.get("owner_id", BOT_OWNER_ID)
        )
        return await self._with_medals(account)

    async def rating_history(self):
        return await self.accounts.rating_history(self.web.request.query)

    async def rating_history_users(self):
        return await self.accounts.users(self.web.request.query, details=False)

    async def sync_all(self):
        if await self._json_body():
            raise AdminError("全员同步不接受额外参数。")
        async with self._settings_lock:
            if self.closed or self.plugin._terminating:
                raise AdminError("插件正在停用。", 503)
            runner = self.plugin.sync_runner
            try:
                schedule = SyncSchedule.for_manual_run(self.plugin.cfg)
            except ValueError as error:
                raise AdminError(str(error)) from error
            task = runner.start(schedule)
            return {"started": task is not None, **runner.status()}

    async def sync_logs(self):
        query = self.web.request.query
        status = self.plugin.sync_runner.status()
        if "status_only" in query:
            if query["status_only"] != "1" or "run_id" in query:
                raise AdminError("同步状态查询参数无效。")
            return status
        raw_id = query.get("run_id")
        if raw_id is not None and not re.fullmatch(r"[1-9][0-9]{0,17}", str(raw_id)):
            raise AdminError("同步轮次无效。")
        data = await asyncio.to_thread(
            self.plugin.db.get_auto_sync_logs, int(raw_id) if raw_id is not None else None
        )
        if raw_id is not None and data["selected_id"] is None:
            raise AdminError("该轮日志已过期，请刷新日志。", 404)
        data.update(status)
        for item in data["items"]:
            item["account"] = BOT_NAME if item["owner_id"] == BOT_OWNER_ID else item["owner_id"]
        return data

    async def action(self):
        result = await self.accounts.perform(await self._json_body())
        result["account"] = await self._with_medals(result["account"])
        return result

    async def _with_medals(self, account):
        # Keep the user list lightweight and release account locks before reading awards.
        try:
            owned = await self.plugin.service.medals.owned(account["owner_id"])
            icons = {item["icon"] for item in owned}
            arts = await asyncio.to_thread(art_choices) if icons else []
        except Exception:  # noqa: BLE001 -- an account change may already be committed
            from astrbot.api import logger

            logger.warning("rt_link 个人档案暂时无法读取勋章。")
            return {
                **account,
                "medals": [],
                "arts": [],
                "medals_error": "勋章暂时无法加载，请稍后重试。",
            }
        return {
            **account,
            "medals": owned,
            "arts": [art for art in arts if art["id"] in icons],
        }

    async def medals(self):
        items = await self.plugin.service.medals.catalog()
        return {
            "items": items,
            "arts": await asyncio.to_thread(art_choices),
            "animation_templates": animation_choices(),
        }

    async def medal_animation(self):
        try:
            gif = await self.plugin.service.medals.cached_animation(
                self.web.request.query.get("number")
            )
        except MedalError as error:
            raise AdminError(str(error)) from error
        return {"image": "data:image/gif;base64," + base64.b64encode(gif).decode("ascii")}

    async def medal_users(self):
        query = self.web.request.query
        users = await self.accounts.users(
            {"q": query.get("q", ""), "page": query.get("page", 1), "page_size": 10},
            details=False,
        )
        try:
            holders = await self.plugin.service.medals.holders(
                query.get("id"), [row["owner_id"] for row in users["items"]]
            )
        except MedalError as error:
            raise AdminError(str(error)) from error
        for row in users["items"]:
            row["owns_medal"] = row["owner_id"] in holders
        return users

    async def change_medal(self):
        data = await self._json_body()
        if data.get("action") in MEDAL_USER_ACTIONS:
            owner = data.get("owner_id")
            if (
                not isinstance(owner, str)
                or not 1 <= len(owner) <= 200
                or owner == BOT_OWNER_ID
            ):
                raise AdminError("用户 ID 无效。")
            _, _, _, owners = await self.accounts.identities()
            if owner not in owners:
                raise AdminError("用户不存在。", 404)
        try:
            result = await self.plugin.service.medals.manage(data)
        except MedalError as error:
            raise AdminError(str(error)) from error
        affected = result["affected"]
        message = {
            "create": "勋章已创建。",
            "update": "勋章已修改。",
            "grant": f"本次新增 {affected} 位持有者。",
            "revoke": f"已收回 {affected} 枚勋章。",
            "grant_user": "已向该用户发放勋章。"
            if affected
            else "该用户已持有这枚勋章。",
            "revoke_user": "已收回该用户的勋章。"
            if affected
            else "该用户当前未持有这枚勋章。",
            "delete": f"勋章已删除，已清除 {affected} 条持有记录。",
            "animation": "勋章动画已保存。"
            if data.get("template")
            else "勋章动画已关闭。",
        }[data["action"]]
        return {**result, "message": message}

    async def groups(self):
        return await leaderboard_groups(self.plugin.context)

    async def settings(self):
        config = self.plugin.cfg
        plans = config.get("leaderboard_schedules")
        if not isinstance(plans, list):
            plans = []
        return {
            "ai_query_limit_per_message": self.plugin.ai_query_limit_per_message,
            "leaderboard_enabled": (
                config.get("leaderboard_enabled", LEADERBOARD_ENABLED_DEFAULT) is True
            ),
            "leaderboard_progress_period": default_progress_period(config),
            "leaderboard_schedules": [
                {
                    key: plan.get(key, default)
                    for key, default in LEADERBOARD_PLAN_DEFAULTS.items()
                }
                for plan in plans
                if isinstance(plan, dict)
            ],
            **{
                key: config.get(key, default)
                for key, default in AUTO_SYNC_DEFAULTS.items()
            },
        }

    async def save_settings(self):
        data = await self._json_body(max_size=64 * 1024)
        key = "ai_query_limit_per_message"
        # Pages open during an upgrade may omit newer fields. Preserve their saved values.
        update_schedule = data.keys() in (
            AUTO_SYNC_DEFAULTS.keys(),
            AUTO_SYNC_DEFAULTS.keys() - {"auto_sync_max_retries"},
            AUTO_SYNC_DEFAULTS.keys() - {"auto_sync_max_retries", "auto_sync_interval_seconds"},
        )
        update_leaderboard = data.keys() in (
            {"leaderboard_enabled"},
            {"leaderboard_enabled", "leaderboard_schedules"},
            {"leaderboard_enabled", "leaderboard_progress_period", "leaderboard_schedules"},
        )
        if update_schedule:
            if type(data["auto_sync_enabled"]) is not bool:
                raise AdminError("自动同步开关须为布尔值。")
            try:
                schedule = SyncSchedule.from_config(data)
            except ValueError as error:
                raise AdminError(str(error)) from error
            if data["auto_sync_weekday"] not in WEEKDAYS:
                raise AdminError("每周自动同步须选择周一至周日。")
            day = data["auto_sync_month_day"]
            if type(day) is not int or not 1 <= day <= 31:
                raise AdminError("每月自动同步日期须为 1 到 31 的整数。")
            data["auto_sync_time"] = schedule.at.strftime("%H:%M")
        elif update_leaderboard:
            if type(data["leaderboard_enabled"]) is not bool:
                raise AdminError("定时榜单开关须为布尔值。")
            if (
                "leaderboard_progress_period" in data
                and data["leaderboard_progress_period"] not in PROGRESS_PERIODS
            ):
                raise AdminError("进步榜默认榜单须为日榜、周榜或月榜。")
            if "leaderboard_schedules" in data:
                try:
                    data["leaderboard_schedules"] = normalize_leaderboard_plans(
                        data["leaderboard_schedules"]
                    )
                except (TypeError, ValueError) as error:
                    raise AdminError(str(error)) from error
        elif data.keys() == {key}:
            limit = data[key]
            if type(limit) is not int or not 0 <= limit <= 100:
                raise AdminError("AI 每条消息的查询次数须为 0 到 100 的整数。")
        else:
            raise AdminError("配置字段不完整或无效。")
        config = self.plugin.cfg
        save_config = getattr(config, "save_config", None)
        if not callable(save_config):
            raise AdminError("插件配置当前无法保存。", 503)
        async with self._settings_lock:
            missing = object()
            previous = {field: config.get(field, missing) for field in data}
            for field, value in data.items():
                config[field] = value
            try:
                await asyncio.to_thread(save_config)
            except Exception:
                for field, value in previous.items():
                    if value is missing:
                        config.pop(field, None)
                    else:
                        config[field] = value
                raise
            if update_schedule:
                # Apply a saved change even if the browser leaves while a sync drains.
                await asyncio.shield(self.plugin.apply_auto_sync_config())
            elif update_leaderboard:
                await asyncio.shield(self.plugin.leaderboards.apply_config(config))
            if update_schedule or update_leaderboard:
                return {field: config[field] for field in data}
            return data

    async def queries(self):
        items = await asyncio.to_thread(self.plugin.query_registry.list)
        return {
            "items": items,
            "actions": {
                key: {"label": label, "inputs": inputs, "example": EXAMPLES[key]}
                for key, (label, inputs) in ACTIONS.items()
            },
            "parameters": PARAMETERS,
            "drafts_enabled": self.plugin.cfg.get("registered_query_drafts_enabled") is True,
            "draft_provider_configured": bool(self.plugin.query_drafts.provider),
        }

    async def query_history(self):
        return {"items": await asyncio.to_thread(
            self.plugin.query_registry.history, self.web.request.query.get("id")
        )}

    async def change_query(self):
        data = await self._json_body(max_size=8192)
        return await asyncio.to_thread(self.plugin.query_registry.change, data, self.web.request.username)

    async def run_query(self):
        return await self.plugin.query_executor.run(await self._json_body(max_size=8192))

    async def _json_body(self, *, max_size=4096):
        request = self.web.request
        if (request.content_type or "").split(";", 1)[0].strip().lower() != "application/json":
            raise AdminError("请使用 JSON 请求。", 415)
        raw = await request.body()
        if len(raw) > max_size:
            raise AdminError("请求内容过大。", 413)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError) as error:
            raise AdminError("请求须为有效 JSON。") from error
        if not isinstance(data, dict):
            raise AdminError("请求须为 JSON 对象。")
        return data


def register_admin_api(plugin):
    if not callable(getattr(plugin.context, "register_web_api", None)):
        return None
    try:
        from astrbot.api import web
    except ImportError:
        from astrbot.api import logger

        logger.warning(
            "rt_link 账号管理页需要支持 Plugin Pages 和 astrbot.api.web 的新版 AstrBot。"
        )
        return None
    api = AdminAPI(plugin, web)
    api.register()
    return api
