"""按用户选择路由到独立成绩服务，凭据和成绩历史按来源隔离，勋章归属 QQ。"""

import asyncio
import sqlite3
from collections import Counter, defaultdict

if __package__:
    from .auto_sync import DEFAULT_INTERVAL, RETRY_DELAYS, SyncAttempt
    from .medals import MedalService
else:
    from auto_sync import DEFAULT_INTERVAL, RETRY_DELAYS, SyncAttempt
    from medals import MedalService

SOURCE_NAMES = {"kinoko": "菌菌", "sakura": "Sakura"}


async def _wait_for_stop(stop, seconds):
    """Inter-account waits must not hold a user lock or delay a plugin reload."""
    if seconds and not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:  # noqa: UP041 -- Python 3.10 uses a distinct exception
            pass
    return stop.is_set()


class MultiSourceService:
    # 只有明确声明的玩家操作可以被自动分发，公共谱面/别名走共享服务。
    PLAYER_METHODS = frozenset(
        {
            "request_alias",
            "score_sync_reminder_text",
            "force_update",
            "generate_profile_image",
            "generate_report_image",
            "generate_configuration_image",
            "generate_weakness_image",
            "generate_rank_improve_image",
            "query_score_text",
            "query_scores_text",
            "get_accuracy_summary_text",
            "get_difficulty_stats_text",
            "get_genre_strength_text",
            "get_growth_trend_text",
            "get_improvement_candidates_text",
            "get_player_dan_capability_text",
            "get_profile_text",
            "get_rank_distribution_text",
            "get_rank_improvement_text",
            "get_rating_text",
            "get_recent_scores_text",
            "get_rhythm_weakness_text",
            "get_song_full_text",
            "get_ai_overview_text",
            "recommend_practice_text",
            "get_song_brief_text",
            "get_readonly_queries_text",
        }
    )
    SHARED_METHODS = frozenset(
        {
            "generate_help_image",
            "list_pending_aliases_text",
            "approve_aliases_text",
            "chart_library_status_text",
            "get_chart_analysis_text",
        }
    )

    def __init__(self, services, selection_store, known_store=None):
        self.services = dict(services)
        self.selection_store = selection_store
        self.known_store = known_store
        self._users = defaultdict(asyncio.Lock)
        self._bindings_lock = asyncio.Lock()
        self.medals = MedalService(self)
        for service in self.services.values():
            service.medals = self.medals

    @staticmethod
    def _owner_key(qq):
        return str(qq) if qq is not None else ""

    async def current_source(self, qq):
        qq = self._owner_key(qq)
        selected = (await self.selection_store.load()).get(qq, "kinoko")
        return selected if selected in self.services else "kinoko"

    async def _select(self, qq, source):
        qq = self._owner_key(qq)
        selections = await self.selection_store.load()
        selections[qq] = source
        await self.selection_store.save(selections)

    async def _remember(self, qq, source, *, nickname="", origin=None):
        """Retain only public identity, including users unbound before first sync."""
        qq = self._owner_key(qq)
        if self.known_store is None:
            return
        binding = await self.services[source]._binding(qq)
        if binding:
            known = await self.known_store.load()
            account = dict(known.get(qq, {}))
            record = {
                "player_id": str(binding.get("player_id") or ""),
                "server": str(binding.get("server") or ""),
            }
            if origin is None:
                origin = (account.get(source) or {}).get("binding_origin")
            if origin:
                record["binding_origin"] = origin
            if nickname:
                account["nickname"] = nickname
            account[source] = record
            known[qq] = account
            await self.known_store.save(known)

    async def remember_nickname(self, qq, nickname):
        qq = self._owner_key(qq)
        if self.known_store is None or not nickname or not qq:
            return
        async with self._bindings_lock:
            known = await self.known_store.load()
            account = known.get(qq)
            if account is not None and account.get("nickname") == nickname:
                return
            if account is None:
                for service in self.services.values():
                    if await service._binding(qq):
                        account = {}
                        break
            if account is not None and account.get("nickname") != nickname:
                known[qq] = {**account, "nickname": nickname}
                await self.known_store.save(known)

    async def has_current_binding(self, qq):
        qq = self._owner_key(qq)
        return bool(await self.services[await self.current_source(qq)]._binding(qq))

    async def source_text(self, qq, source=""):
        qq = self._owner_key(qq)
        async with self._users[qq]:
            if source:
                source = source.lower()
                if source not in self.services:
                    return "未知数据源。可用：kinoko（菌菌）、sakura（Sakura）。"
                if not await self.services[source]._binding(qq):
                    return (
                        f"{SOURCE_NAMES[source]} 尚未绑定，请先在私聊中绑定该数据源。"
                    )
                async with self._bindings_lock:
                    await self._select(qq, source)
            selected = await self.current_source(qq)
            lines = [f"当前数据源：{SOURCE_NAMES[selected]}（{selected}）"]
            for key, service in self.services.items():
                binding = await service._binding(qq)
                status = (
                    f"玩家 {binding['player_id']} / {binding['server']}"
                    if binding
                    else "未绑定"
                )
                lines.append(f"{key}：{status}")
            lines.append(
                "切换：/rtlink source kinoko 或 /rtlink source sakura；各源成绩与历史独立保存。"
            )
            return "\n".join(lines)

    async def bind(
        self, qq, apikey, player_id, server="", *, nickname="", origin=None
    ):
        qq = self._owner_key(qq)
        async with self._users[qq]:
            service = self.services["kinoko"]
            if hasattr(service, "verify_kinoko_bind") and hasattr(service, "commit_kinoko_bind"):
                ok, verified = await service.verify_kinoko_bind(qq, apikey, player_id, server)
                if not ok:
                    return False, verified
                async with self._bindings_lock:
                    result = await service.commit_kinoko_bind(qq, *verified)
                    if result[0]:
                        await self._remember(qq, "kinoko", nickname=nickname, origin=origin or {})
                        await self._select(qq, "kinoko")
                        result = await self.medals.after_binding(qq, result)
                return result
            async with self._bindings_lock:
                result = await service.bind(qq, apikey, player_id, server)
                if result[0]:
                    await self._remember(qq, "kinoko", nickname=nickname, origin=origin or {})
                    await self._select(qq, "kinoko")
                    result = await self.medals.after_binding(qq, result)
                return result

    async def bind_sakura(self, qq, token, *, nickname="", origin=None):
        qq = self._owner_key(qq)
        async with self._users[qq]:
            service = self.services["sakura"]
            if hasattr(service, "verify_sakura_bind") and hasattr(service, "commit_sakura_bind"):
                ok, verified = await service.verify_sakura_bind(qq, token)
                if not ok:
                    return False, verified
                async with self._bindings_lock:
                    result = await service.commit_sakura_bind(qq, verified)
                    if result[0]:
                        await self._remember(qq, "sakura", nickname=nickname, origin=origin or {})
                        await self._select(qq, "sakura")
                        result = await self.medals.after_binding(qq, result)
                return result
            async with self._bindings_lock:
                result = await service.bind_sakura(qq, token)
                if result[0]:
                    await self._remember(qq, "sakura", nickname=nickname, origin=origin or {})
                    await self._select(qq, "sakura")
                    result = await self.medals.after_binding(qq, result)
                return result

    async def unbind(self, qq):
        qq = self._owner_key(qq)
        async with self._users[qq], self._bindings_lock:
            source = await self.current_source(qq)
            await self._remember(qq, source)
            ok, text = await self.services[source].unbind(qq)
            return (
                ok,
                f"[{SOURCE_NAMES[source]}] {text} 该来源的历史保留；其他来源绑定不变。",
            )

    async def manage_source(self, qq, source, action):
        """Dashboard operations share the same user lock as commands and AI reads."""
        qq = self._owner_key(qq)
        if source not in self.services or action not in {"sync", "select", "unbind"}:
            return False, "未知来源或操作。"
        async with self._users[qq]:
            service = self.services[source]
            if not await service._binding(qq):
                return False, "该来源尚未绑定。"
            if action == "sync":
                return await service.force_update(qq)
            async with self._bindings_lock:
                if action == "select":
                    await self._select(qq, source)
                    return True, f"当前来源已切换为 {SOURCE_NAMES[source]}。"
                await self._remember(qq, source)
                ok, _ = await service.unbind(qq)
                return ok, f"已解绑 {SOURCE_NAMES[source]}，历史成绩保留。"

    async def sync_bound_scores(self, stop, logger, *, interval_seconds=DEFAULT_INTERVAL, rotation=0):
        """Throttle each provider independently. Always drain both before closing the databases."""
        if stop.is_set():
            return
        jobs = (
            self._sync_source(source, stop, logger, interval_seconds, rotation)
            for source in self.services
        )
        results = await asyncio.gather(*jobs, return_exceptions=True)
        for source, result in zip(self.services, results):
            if isinstance(result, BaseException):
                logger.warning(f"rt_link：{SOURCE_NAMES[source]} 自动同步任务异常，已停止该来源。")

    async def _sync_source(self, source, stop, logger, interval, rotation):
        service = self.services[source]
        label = SOURCE_NAMES[source]
        try:
            bindings = dict(await service.store.load())
        except Exception:  # noqa: BLE001 -- the AstrBot binding store is an external boundary
            logger.warning(f"rt_link：{label} 自动同步无法读取绑定列表。")
            return
        owners = list(bindings)
        pivot = rotation % len(owners) if owners else 0
        pending = owners[pivot:] + owners[:pivot]
        outcomes = {}
        delay = 0
        for number, backoff in enumerate((0, *RETRY_DELAYS), start=1):
            if not pending or stop.is_set():
                break
            # Finish the first pass before retrying transient failures. A long
            # Retry-After applies to the next account too, even after partial success.
            delay = max(delay, backoff)
            retry = []
            for owner in pending:
                if await _wait_for_stop(stop, delay):
                    break
                delay = 0
                async with self._users[owner]:
                    if stop.is_set():
                        break
                    attempt = SyncAttempt()
                    binding = bindings[owner]
                    try:
                        current = await service._binding(owner)
                        if stop.is_set():
                            break
                        if not current or current != binding:
                            outcomes.pop(owner, None)
                            continue
                        ok, _ = await service.force_update(owner, attempt=attempt)
                    except Exception:  # noqa: BLE001 -- isolate accounts without leaking credentials
                        ok = False
                    delay = max(interval, attempt.cooldown)
                    if not ok and attempt.retryable and number <= len(RETRY_DELAYS):
                        retry.append(owner)
                    outcomes[owner] = await self._record_attempt(
                        source, owner, binding, number, attempt, ok, logger
                    )
            pending = retry

        totals = Counter(outcomes.values())
        log = logger.warning if totals["failed"] or totals["partial"] else logger.info
        log(
            f"rt_link：{label} 自动同步成绩，成功 {totals['success']}，"
            f"部分成功 {totals['partial']}，失败 {totals['failed']}，"
            f"未执行 {len(owners) - len(outcomes)}。"
        )

    async def _record_attempt(self, source, owner, binding, number, attempt, ok, logger):
        service = self.services[source]
        status = "success" if ok else "failed"
        if ok and attempt.issues:
            status = "partial"
        detail = attempt.detail(ok)
        if not isinstance(binding, dict):
            binding = {}
        player = str(binding.get("player_id") or "")
        server = binding.get("server") or service.default_server
        tail = player[-4:] if player.isdigit() and len(player) > 4 else "****"
        prefix = f"rt_link：{SOURCE_NAMES[source]} 玩家尾号 {tail} 自动同步"
        if service.db is not None:
            try:
                await asyncio.to_thread(
                    service.db.record_auto_sync, owner, player, server, source,
                    number, status, detail,
                )
            except (sqlite3.Error, OSError):
                logger.warning(f"{prefix}状态保存失败。")
        result = {"success": "成功", "partial": "部分成功", "failed": "失败"}[status]
        log = logger.info if status == "success" else logger.warning
        cooldown = f" 冷却至少 {attempt.cooldown} 秒" if attempt.cooldown else ""
        log(f"{prefix}第 {number} 次{result} {detail}{cooldown}".rstrip())
        return status

    async def _all(self, method):
        sections = []
        for key, service in self.services.items():
            text = await getattr(service, method)()
            if text:
                sections.append(f"[{SOURCE_NAMES[key]}]\n{text}")
        return "\n\n".join(sections)

    async def list_bindings(self):
        return await self._all("list_bindings")

    async def storage_status_text(self):
        return await self._all("storage_status_text")

    async def low_space_warning_text(self):
        return await self._all("low_space_warning_text")

    async def cleanup(self):
        return await self._all("cleanup")

    def __getattr__(self, name):
        if name in self.SHARED_METHODS:
            return getattr(self.services["kinoko"], name)
        if name not in self.PLAYER_METHODS:
            raise AttributeError(name)

        async def routed(qq, *args, **kwargs):
            # 一次操作只使用开始时选定的服务；切换/解绑/同用户同步排队。
            # 等待中的并发查询会复用前一次同步写入的 TTL 缓存。
            qq = self._owner_key(qq)
            async with self._users[qq]:
                source = await self.current_source(qq)
                return await getattr(self.services[source], name)(qq, *args, **kwargs)

        return routed
