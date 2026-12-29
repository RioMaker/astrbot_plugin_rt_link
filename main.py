# -*- coding: utf-8 -*-
"""
RTLink 插件入口，注册 QQ 指令、只读 AI 查询和 AstrBot 账号管理页。

菌菌与 Sakura 分别保存绑定、成绩和历史。实力评估采用 AI v2 Rating。
"""

import asyncio
import hashlib
import re
import time
import unicodedata
import uuid
from copy import copy
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

# AstrBot 以包形式加载插件（如 data.plugins.<name>.main），此时需用相对导入；
# 本地直接运行/测试 main.py 时（__package__ 为空），回退到同目录绝对导入。
if __package__:
    from . import medal_art, query_gateway
    from .account_admin import register_admin_api, sync_log_hint
    from .account_identity import BOT_NAME, BindingChat, query_owner, sender_nickname
    from .api_client import KinokoClient
    from .auto_sync import AutoScoreSync, ScoreSyncRunner, SyncSchedule
    from .chart_library import ChartLibrary
    from .chart_library_installer import ChartLibraryInstaller
    from .command_catalog import (
        BIND_SAKURA_USAGE,
        COMMAND_BY_NAME,
        COMMAND_NAME,
        IMPROVE_SHORT_USAGE,
        LIBRARY_RETRY_USAGE,
        MEDAL_ARGS,
        PROGRESS_COMMANDS,
    )
    from .dan_query import match_rank, match_region, query_dan_courses_text
    from .leaderboards import LeaderboardPublisher, ProgressDateError, default_progress_period
    from .medals import MedalError
    from .query_drafts import DraftGenerator, TOOL_DESCRIPTION, TOOL_NAME, TOOL_PARAMETERS
    from .registered_queries import QueryError, QueryExecutor, QueryRegistry, render_group_result
    from .sakura_client import SakuraClient
    from .score_rank import (
        empty_rolls,
        empty_score_rank,
        load_rolls,
        load_score_rank,
        parse_score_rank,
    )
    from .service import BindingsStore, ScoreService, parse_difficulty
    from .profile_data import load_configuration_catalog
    from .song_alias import empty_aliases, load_aliases
    from .source_service import MultiSourceService
    from .storage import ScoreDatabase, load_charts, load_dan_courses
else:
    import medal_art
    import query_gateway
    from account_admin import register_admin_api, sync_log_hint
    from account_identity import BOT_NAME, BindingChat, query_owner, sender_nickname
    from api_client import KinokoClient
    from auto_sync import AutoScoreSync, ScoreSyncRunner, SyncSchedule
    from chart_library import ChartLibrary
    from chart_library_installer import ChartLibraryInstaller
    from command_catalog import (
        BIND_SAKURA_USAGE,
        COMMAND_BY_NAME,
        COMMAND_NAME,
        IMPROVE_SHORT_USAGE,
        LIBRARY_RETRY_USAGE,
        MEDAL_ARGS,
        PROGRESS_COMMANDS,
    )
    from dan_query import match_rank, match_region, query_dan_courses_text
    from leaderboards import LeaderboardPublisher, ProgressDateError, default_progress_period
    from medals import MedalError
    from query_drafts import DraftGenerator, TOOL_DESCRIPTION, TOOL_NAME, TOOL_PARAMETERS
    from registered_queries import QueryError, QueryExecutor, QueryRegistry, render_group_result
    from sakura_client import SakuraClient
    from score_rank import (
        empty_rolls,
        empty_score_rank,
        load_rolls,
        load_score_rank,
        parse_score_rank,
    )
    from service import BindingsStore, ScoreService, parse_difficulty
    from profile_data import load_configuration_catalog
    from song_alias import empty_aliases, load_aliases
    from source_service import MultiSourceService
    from storage import ScoreDatabase, load_charts, load_dan_courses

PLUGIN_NAME = "rt_link"
PLUGIN_AUTHOR = "Rio"
PLUGIN_DESC = "太鼓达人成绩查询、AI v2 Rating 与菌菌 / Sakura 账号管理"
PLUGIN_VERSION = "v0.23.29"

DEFAULT_AI_QUERY_LIMIT = 2
REGISTERED_QUERY_TOOL = "query_rtlink_registered"
LEADERBOARD_TOOL = "show_rtlink_leaderboard"
BINDINGS_KEY = "bindings"
BIND_PRIVATE_MESSAGE = "请在私聊中发送绑定指令，避免在群聊公开凭据。"

# 本评分系统只评估鬼/里（魔王/里魔王）；1–3 难度无谱面定数，不参与评级。
RATED_LEVELS = (4, 5)


class KvBindingsStore(BindingsStore):
    """基于 AstrBot PluginKVStore 的绑定存储。"""

    def __init__(self, star: "RTLinkPlugin", key=BINDINGS_KEY):
        self._star = star
        self._key = key

    async def load(self) -> dict:
        data = await self._star.get_kv_data(self._key, {})
        return data if isinstance(data, dict) else {}

    async def save(self, data: dict) -> None:
        await self._star.put_kv_data(self._key, data)


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESC, PLUGIN_VERSION)
class RTLinkPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        # Prefer AstrBot-injected plugin config; retain the local mock fallback.
        self.cfg = config if config is not None else (self.context.get_config() or {})
        self.plugin_dir = Path(__file__).resolve().parent

        # 数据目录：优先 AstrBot 提供的持久化目录，本地测试回退到插件目录下 data/。
        try:
            self.data_dir = Path(StarTools.get_data_dir("astrbot_plugin_rt_link"))
        except Exception:
            self.data_dir = self.plugin_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 谱面元数据（静态，打包在 resource/charts.v1.json.gz）
        try:
            self.charts = load_charts(self.plugin_dir / "resource" / "charts.v1.json.gz")
            logger.info(f"rt_link：已加载谱面数据 {len(self.charts)} 张")
        except Exception as e:
            self.charts = {}
            logger.warning(f"rt_link：谱面数据加载失败，评级功能不可用：{e}")

        # 段位道场参考数据（静态资源；暂不参与 Rating 计算）。
        try:
            self.dan_courses = load_dan_courses(
                self.plugin_dir / "resource" / "dan_courses.v1.json.gz",
                self.charts,
            )
            logger.info(
                f"rt_link：已加载段位数据 {len(self.dan_courses['courses'])} 个课程，"
                f"关联 {len(self.dan_courses['by_song'])} 个曲目 ID"
            )
        except Exception as e:
            self.dan_courses = {"courses": [], "by_key": {}, "by_song": {}}
            logger.warning(f"rt_link：段位数据加载失败，段位参考功能不可用：{e}")

        self.db = ScoreDatabase(self.data_dir / "rt_link.db")

        # スコアランク（成绩评价）门槛：wiki 实测天井スコア / 極スコア；缺失曲目运行时按音符数估算。
        try:
            self.score_rank = load_score_rank(
                self.plugin_dir / "resource" / "score_rank.v1.json.gz",
                self.charts,
            )
            logger.info(
                f"rt_link：已加载评价门槛数据 {len(self.score_rank['songs'])} 个谱面"
                f"（版本 {self.score_rank['data_version']}）"
            )
        except Exception as e:
            self.score_rank = empty_score_rank()
            logger.warning(f"rt_link：评价门槛数据加载失败，评价提升分析将使用估算门槛：{e}")

        # 连打资料（黄色連打秒数 / 風船）：把「还差几打连打」换算成秒速与可行性。
        try:
            self.rolls = load_rolls(
                self.plugin_dir / "resource" / "rolls.v1.json.gz",
                self.charts,
            )
            with_rolls = sum(1 for item in self.rolls["songs"].values() if item["rolls"] > 0)
            logger.info(
                f"rt_link：已加载连打资料 {len(self.rolls['songs'])} 个谱面"
                f"（其中有黄条 {with_rolls} 张，版本 {self.rolls['data_version']}）"
            )
        except Exception as e:
            self.rolls = empty_rolls()
            logger.warning(f"rt_link：连打资料加载失败，连打路线只报「资料未知」：{e}")

        # 曲名别名索引（国服名 / 日文名 / 罗马字 / 常用别名）：段位查询与成绩检索共用。
        try:
            self.aliases = load_aliases(
                self.plugin_dir / "resource" / "aliases.v1.json.gz",
                self.charts,
            )
            logger.info(
                f"rt_link：已加载曲名别名 {len(self.aliases['songs'])} 个谱面"
                f"（{len(self.aliases['index'])} 种写法，版本 {self.aliases['data_version']}）"
            )
        except Exception as e:
            self.aliases = empty_aliases()
            logger.warning(f"rt_link：曲名别名加载失败，只按谱面库曲名匹配：{e}")

        library = ChartLibrary(
            self.data_dir / "chart_library",
            charts_hash=hashlib.sha256(
                (self.plugin_dir / "resource/charts.v1.json.gz").read_bytes()
            ).hexdigest() if self.charts else None,
        )
        self.chart_installer = ChartLibraryInstaller(
            library, self.plugin_dir / "resource/chart_library.release.json",
            enabled=bool(self.cfg.get("chart_library_auto_install", True)),
            url=self.cfg.get("chart_library_download_url", ""),
            quota_mb=int(self.cfg.get("chart_library_quota_mb", 512) or 512),
            logger=logger,
        )
        self.chart_installer.start()
        self.configuration_catalog = load_configuration_catalog(self.charts)
        kinoko_service = ScoreService(
            store=KvBindingsStore(self),
            client_factory=self._make_client,
            charts=self.charts,
            score_db=self.db,
            score_rank=self.score_rank,
            rolls=self.rolls,
            aliases=self.aliases,
            default_server=self.cfg.get("default_server") or "cn",
            sync_ttl=int(self.cfg.get("sync_ttl", 300) or 300),
            quota_mb=int(self.cfg.get("storage_quota_mb", 256) or 256),
            warn_ratio=float(self.cfg.get("storage_warn_ratio", 0.8) or 0.8),
            report_dir=str(self.data_dir),
            logger=logger,
            chart_library=library,
            chart_installer=self.chart_installer,
            configuration_catalog=self.configuration_catalog,
        )

        sakura_dir = self.data_dir / "sources" / "sakura"
        self.sakura_db = ScoreDatabase(sakura_dir / "rt_link.db")
        sakura_service = ScoreService(
            store=KvBindingsStore(self, "bindings_sakura"),
            client_factory=lambda token: SakuraClient(token, timeout=int(self.cfg.get("request_timeout", 30) or 30)),
            charts=self.charts, score_db=self.sakura_db, score_rank=self.score_rank,
            rolls=self.rolls, aliases=self.aliases, alias_db=self.db,
            provider="sakura", default_server="unknown",
            sync_ttl=int(self.cfg.get("sync_ttl", 300) or 300),
            quota_mb=int(self.cfg.get("storage_quota_mb", 256) or 256),
            warn_ratio=float(self.cfg.get("storage_warn_ratio", 0.8) or 0.8),
            report_dir=str(sakura_dir), logger=logger,
            chart_library=library, chart_installer=self.chart_installer,
            configuration_catalog=self.configuration_catalog,
        )
        self.service = MultiSourceService(
            {"kinoko": kinoko_service, "sakura": sakura_service},
            KvBindingsStore(self, "active_sources"),
            KvBindingsStore(self, "known_accounts"),
        )
        self.leaderboards = LeaderboardPublisher(self.context, kinoko_service, self.data_dir, logger)
        self.binding_chat = BindingChat()
        self.query_registry = QueryRegistry(self.data_dir / "registered_queries.sqlite3")
        self.query_executor = QueryExecutor(self.query_registry, library, self.chart_installer)
        self.query_drafts = DraftGenerator(self.query_registry, self.context, self.cfg)
        self.sync_runner = ScoreSyncRunner(self.service, logger, self._refresh_sync_hint)
        self.auto_sync = None
        self._auto_sync_lock = asyncio.Lock()
        self._terminating = False
        self.admin_api = register_admin_api(self)

    async def initialize(self):
        self.chart_installer.start()
        try:
            await self.service.medals.backfill()
        except Exception as error:  # noqa: BLE001 -- 补发失败不能阻止插件启动
            logger.warning(f"rt_link：暂未补发绑定勋章（{type(error).__name__}）。")
        await self.leaderboards.apply_config(self.cfg)
        await self._refresh_sync_hint()
        await self.apply_auto_sync_config()

    async def _refresh_sync_hint(self):
        # AstrBot's gear dialog reads this in-memory schema. Never write logs to config.
        schema = getattr(self.cfg, "schema", None)
        if not isinstance(schema, dict) or not isinstance(schema.get("auto_sync_enabled"), dict):
            return
        try:
            logs = await asyncio.to_thread(self.db.get_auto_sync_logs)
            schema["auto_sync_enabled"]["hint"] = sync_log_hint(logs)
        except Exception as error:  # noqa: BLE001 -- display errors must not disable the scheduler
            logger.warning(f"rt_link：同步日志摘要读取失败（{type(error).__name__}）。")

    async def apply_auto_sync_config(self):
        async with self._auto_sync_lock:
            while not self._terminating:
                schedule = None
                if self.cfg.get("auto_sync_enabled") is True:
                    try:
                        schedule = SyncSchedule.from_config(self.cfg)
                    except ValueError as error:
                        logger.warning(f"rt_link：自动同步未启动。{error}")
                if self.auto_sync is not None:
                    if self.auto_sync.schedule == schedule:
                        return
                    await self.auto_sync.close()
                    self.auto_sync = None
                    # Another save may have arrived while the old batch finished.
                    continue
                if schedule is not None:
                    self.auto_sync = AutoScoreSync(schedule, self.sync_runner, logger)
                    self.auto_sync.start()
                return

    def _make_client(self, apikey: str) -> KinokoClient:
        return KinokoClient(
            apikey,
            base_url=self.cfg.get("base_url") or None,
            timeout=int(self.cfg.get("request_timeout", 30) or 30),
        )

    async def terminate(self):
        self._terminating = True
        if getattr(self, "admin_api", None):
            self.admin_api.close()
        await self.leaderboards.close()
        async with self._auto_sync_lock:
            if self.auto_sync is not None:
                await self.auto_sync.close()
            await self.sync_runner.close()
        await self.chart_installer.close()
        for label, db in (("kinoko", self.db), ("sakura", self.sakura_db)):
            try:
                db.close()
            except Exception as error:  # noqa: BLE001
                logger.warning(f"rt_link：关闭 {label} 数据库失败（{type(error).__name__}）")
        logger.info("rt_link 插件已卸载")

    # ------------------------------------------------------------------
    # 命令入口
    #
    # AstrBot 的普通指令名不能包含空格；/rtlink score ... 中的 score
    # 会被解析成根指令的第一个参数。/勋章 另外注册为快捷入口。
    # ------------------------------------------------------------------
    @filter.command(COMMAND_NAME)
    async def rtlink(self, event: AstrMessageEvent, subcommand: str = ""):
        """太鼓成绩、Rating 画像与绑定管理；不带子指令时同步并生成个人画像。"""
        rest = self._bare_rest(event.get_message_str()) or (subcommand or "").strip()
        nickname = sender_nickname(event)
        if nickname and self._split_command(rest)[0] != "bind":
            try:
                await self.service.remember_nickname(event.get_sender_id(), nickname)
            except Exception:  # noqa: BLE001 -- optional metadata must not block commands
                logger.debug("rt_link：无法更新 QQ 昵称")
        if rest:
            async for result in self._dispatch_command(event, rest):
                yield result
            return
        outcome = await self.service.generate_profile_image(
            event.get_sender_id(), refresh=True
        )
        yield self._image_reply(event, outcome)

    async def _dispatch_command(self, event: AstrMessageEvent, rest: str):
        name, args = self._split_command(rest)
        if name == "rt":
            nested, remaining = self._split_command(args)
            if nested == "进步榜":
                name, args = nested, remaining
        command = COMMAND_BY_NAME.get(name)
        if command is None:
            if self._parse_improve_args(name) is not None:
                async for result in self.improve_cmd(event, args=rest):
                    yield result
            else:
                yield event.plain_result("未知子指令。发送 /rtlink help 查看可用指令。")
            return
        if command.admin_only and not event.is_admin():
            yield event.plain_result(f"无权限：仅管理员可{command.description}。")
            return
        if args and not command.accepts_args:
            yield event.plain_result(f"用法：{command.usage}")
            return
        handler = getattr(self, command.handler)
        if command.name in PROGRESS_COMMANDS:
            replies = handler(event, period=PROGRESS_COMMANDS[command.name], args=args)
        else:
            replies = handler(event, args=args) if command.accepts_args else handler(event)
        async for result in replies:
            yield result

    @filter.command("勋章")
    async def medals_cmd(self, event: AstrMessageEvent, args: str = ""):
        """查看勋章墙、按名称查询详情，或用 #编号 播放动画。"""
        args = self._keyword((self._command_args(event, "勋章") or args).strip())
        if args.isdecimal() and not re.fullmatch(r"[1-9][0-9]{0,5}", args):
            yield event.plain_result(f"用法：/勋章 {MEDAL_ARGS} 或 /rtlink 勋章 {MEDAL_ARGS}")
            return
        try:
            if args.startswith("#") and args[1:].isdecimal():
                gif = await self.service.medals.player_animation(
                    args[1:], event.get_sender_id()
                )
                from astrbot.api.message_components import Image

                yield event.chain_result([Image.fromBytes(gif)])
                return
            items = await self.service.medals.owned(event.get_sender_id())
        except MedalError as error:
            yield event.plain_result(str(error))
            return
        except Exception as error:  # noqa: BLE001 -- 不向群聊泄露存储异常
            logger.warning(f"rt_link：勋章查询失败（{type(error).__name__}）。")
            yield event.plain_result("勋章暂时无法加载，请稍后重试。")
            return
        if not items:
            yield event.plain_result("你还没有获得勋章。发送 /rtlink help 查看绑定方法。")
            return
        if args and not args.isdecimal():
            exact = [m for m in items if self._keyword(m["name"]) == args]
            matches = exact or [m for m in items if args in self._keyword(m["name"])]
            if not matches:
                yield event.plain_result(f"未找到这枚勋章。用法：/勋章 {MEDAL_ARGS}")
            elif len(matches) == 1:
                yield event.plain_result(medal_art.medal_detail(matches[0]))
            else:
                recent = matches[-medal_art.PAGE_SIZE:][::-1]
                lines = [f"匹配 {len(matches)} 枚，显示最近 {len(recent)} 枚。请用完整名称查询。"]
                lines.extend(f"{m['name']} · {medal_art.serial_label(m)}" for m in recent)
                yield event.plain_result("\n".join(lines))
            return
        page = int(args or 1)
        start = (page - 1) * medal_art.PAGE_SIZE
        if start >= len(items):
            pages = (len(items) - 1) // medal_art.PAGE_SIZE + 1
            yield event.plain_result(f"你的勋章册共 {pages} 页，请发送 /勋章 1 查看首页。")
            return
        try:
            from astrbot.api.message_components import Image

            png = await asyncio.to_thread(medal_art.medal_page, items, page)
            result = event.chain_result([Image.fromBytes(png)])
        except Exception as error:  # noqa: BLE001 -- 图像组件或字体不可用时回退文字
            logger.warning(f"rt_link：勋章册转为文字显示（{type(error).__name__}）。")
            result = event.plain_result(medal_art.medal_text(items, page))
        yield result

    async def leaderboard_cmd(self, event: AstrMessageEvent, *, period=None, args=""):
        group = str(event.get_group_id() or "")
        if event.is_private_chat() or event.get_platform_name() != "aiocqhttp" or not group:
            yield event.plain_result("请在要查看榜单的 QQ 群内发送 /rtlink 进步榜。")
            return
        try:
            from astrbot.api.message_components import Image

            pages = await self.leaderboards.preview(
                self.cfg, event.get_platform_id(), group, period, self._keyword(args)
            )
            result = event.chain_result([Image.fromBytes(png) for png in pages])
        except ProgressDateError as error:
            result = event.plain_result(str(error))
        except Exception as error:  # noqa: BLE001 -- don't expose OneBot details in chat
            logger.warning(f"rt_link：进步榜生成失败（{type(error).__name__}）。")
            result = event.plain_result("进步榜生成失败，请检查机器人能否读取本群成员后重试。")
        yield result

    async def help(self, event: AstrMessageEvent):
        reminder = await self.service.score_sync_reminder_text(event.get_sender_id())
        if reminder:
            yield event.plain_result(reminder)
        outcome = await self.service.generate_help_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def bind_cmd(self, event: AstrMessageEvent, *, args: str):
        if not event.is_private_chat():
            self.binding_chat.note_group(event)
            yield event.plain_result(BIND_PRIVATE_MESSAGE)
            return
        provider, payload = self._split_command(args)
        if provider == "sakura":
            tokens = payload.split()
            if len(tokens) != 1:
                yield event.plain_result(f"用法：{BIND_SAKURA_USAGE}")
                return
            message = await self._bind_from_chat(event, self.service.bind_sakura, tokens[0])
            yield event.plain_result(message)
            return
        parts = args.split()
        if len(parts) not in (2, 3):
            yield event.plain_result(
                f"用法：{COMMAND_BY_NAME['bind'].usage}\nSakura：{BIND_SAKURA_USAGE}"
            )
            return
        apikey, player_id = parts[:2]
        server = self._keyword(parts[2]) if len(parts) == 3 else ""
        async for result in self.bind(event, apikey, player_id, server):
            yield result

    async def bind(self, event: AstrMessageEvent, apikey: str, player_id: str, server: str = ""):
        if not event.is_private_chat():
            self.binding_chat.note_group(event)
            yield event.plain_result(BIND_PRIVATE_MESSAGE)
            return
        msg = await self._bind_from_chat(event, self.service.bind, apikey, player_id, server)
        yield event.plain_result(msg)

    async def _bind_from_chat(self, event, bind, *args):
        origin, pending = await self.binding_chat.origin(event)
        ok, message = await bind(
            event.get_sender_id(), *args, nickname=sender_nickname(event), origin=origin
        )
        if ok:
            self.binding_chat.complete(event, pending)
        return message

    async def source_cmd(self, event: AstrMessageEvent, *, args: str):
        source = self._keyword(args)
        if source and source not in ("kinoko", "sakura"):
            yield event.plain_result(f"用法：{COMMAND_BY_NAME['source'].usage}")
            return
        yield event.plain_result(await self.service.source_text(event.get_sender_id(), source))

    async def unbind(self, event: AstrMessageEvent):
        _, msg = await self.service.unbind(event.get_sender_id())
        yield event.plain_result(msg)

    async def list_bindings(self, event: AstrMessageEvent):
        if not event.is_admin():
            yield event.plain_result("无权限：仅管理员可查看全部绑定。")
            return
        warning = await self.service.low_space_warning_text()
        yield event.plain_result(warning + await self.service.list_bindings())

    async def score(self, event: AstrMessageEvent, *, args: str | None = None):
        song_name = self._command_args(event, "score") if args is None else args
        if not song_name:
            yield event.plain_result(f"用法：{COMMAND_BY_NAME['score'].usage}")
            return
        yield event.plain_result(await self.service.query_score_text(event.get_sender_id(), song_name))

    async def rating_cmd(self, event: AstrMessageEvent):
        outcome = await self.service.generate_report_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def profile_cmd(self, event: AstrMessageEvent):
        outcome = await self.service.generate_profile_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def update_cmd(self, event: AstrMessageEvent):
        outcome = await self.service.generate_update_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def progress_cmd(self, event: AstrMessageEvent):
        outcome = await self.service.generate_configuration_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def weakness_cmd(self, event: AstrMessageEvent):
        outcome = await self.service.generate_weakness_image(event.get_sender_id())
        yield self._image_reply(event, outcome)

    async def improve_cmd(self, event: AstrMessageEvent, *, args: str | None = None):
        text = self._command_args(event, "improve") if args is None else args
        selection = self._parse_improve_args(text)
        if selection is None:
            yield event.plain_result(
                f"用法：{COMMAND_BY_NAME['improve'].usage} 或 {IMPROVE_SHORT_USAGE}。"
                "难度可选鬼（4）或里（5），两个数字依次为评价和难度。"
            )
            return
        outcome = await self.service.generate_rank_improve_image(event.get_sender_id(), *selection)
        yield self._image_reply(event, outcome)

    async def dan_cmd(self, event: AstrMessageEvent, *, args: str | None = None):
        """段位道场课题曲查询：`/rtlink dan [年份] [区域] [段位] [曲名]`，参数顺序不限。

        曲名支持国服名、日文名、罗马字与常用别名；不带参数时列出可查询的年份与段位。
        """
        text = self._command_args(event, "dan") if args is None else args
        yield event.plain_result(
            query_dan_courses_text(
                self.dan_courses,
                alias_data=getattr(self, "aliases", None),
                **self._parse_dan_args(text),
            )
        )

    @classmethod
    def _parse_dan_args(cls, text: str) -> dict:
        """解析段位查询参数：年份、区域、段位、曲名，顺序不限。"""
        args = {"year": 0, "region": "", "rank": "", "song_name": ""}
        song_parts = []
        for token in re.split(r"[\s,，、]+", str(text or "").strip()):
            if not token:
                continue
            keyword = cls._keyword(token)
            if re.fullmatch(r"20[0-9]{2}", keyword) and not args["year"]:
                args["year"] = int(keyword)
                continue
            if not args["rank"]:
                rank = match_rank(token)
                if rank:
                    args["rank"] = rank
                    continue
            if not args["region"] and match_region(token):
                args["region"] = token
                continue
            song_parts.append(token)
        args["song_name"] = " ".join(song_parts).strip()
        return args

    async def library_cmd(self, event: AstrMessageEvent, *, args: str | None = None):
        action = self._command_args(event, "library") if args is None else args
        action = self._keyword(action)
        if action and action != "retry":
            usage = COMMAND_BY_NAME["library"].usage
            if event.is_admin():
                usage += f" 或 {LIBRARY_RETRY_USAGE}"
            yield event.plain_result(f"用法：{usage}")
            return
        if action:
            if not event.is_admin():
                yield event.plain_result("无权限：仅管理员可重试安装公共谱面分析库。")
                return
            self.chart_installer.start(force=True)
        yield event.plain_result(await self.service.chart_library_status_text())

    async def storage_cmd(self, event: AstrMessageEvent):
        if not event.is_admin():
            yield event.plain_result("无权限：仅管理员可查看存储用量。")
            return
        yield event.plain_result(await self.service.storage_status_text())

    async def cleanup_cmd(self, event: AstrMessageEvent):
        if not event.is_admin():
            yield event.plain_result("无权限：仅管理员可回收空间。")
            return
        yield event.plain_result(await self.service.cleanup())

    async def alias_cmd(self, event: AstrMessageEvent, *, args: str | None = None):
        text = self._command_args(event, "alias") if args is None else args
        pair = self._parse_alias_args(text)
        if pair is None:
            yield event.plain_result(
                f"用法：{COMMAND_BY_NAME['alias'].usage}。含空格的曲名请加引号。"
            )
            return
        yield event.plain_result(
            await self.service.request_alias(event.get_sender_id(), *pair)
        )

    async def aliaslist_cmd(self, event: AstrMessageEvent):
        if not event.is_admin():
            yield event.plain_result("无权限：仅管理员可查看待审批别名。")
            return
        yield event.plain_result(await self.service.list_pending_aliases_text())

    async def aliasapprove_cmd(self, event: AstrMessageEvent, *, args: str | None = None):
        if not event.is_admin():
            yield event.plain_result("无权限：仅管理员可审批别名。")
            return
        text = self._command_args(event, "aliasapprove") if args is None else args
        if not text:
            yield event.plain_result(f"用法：{COMMAND_BY_NAME['aliasapprove'].usage}")
            return
        yield event.plain_result(await self.service.approve_aliases_text(text))

    async def about(self, event: AstrMessageEvent):
        yield event.plain_result(f"{PLUGIN_NAME} {PLUGIN_VERSION}\n{PLUGIN_DESC}")

    @staticmethod
    def _keyword(text: str) -> str:
        return unicodedata.normalize("NFKC", text).casefold()

    @staticmethod
    def _image_reply(event, outcome):
        ok, result = outcome
        return event.image_result(result) if ok else event.plain_result(result)

    @classmethod
    def _split_command(cls, text: str) -> tuple[str, str]:
        parts = text.split(maxsplit=1)
        if not parts:
            return "", ""
        return cls._keyword(parts[0]), parts[1] if len(parts) == 2 else ""

    @classmethod
    def _bare_rest(cls, msg: str) -> str:
        text = (msg or "").strip()
        if text.startswith(("/", "／")):
            text = text[1:].lstrip()
        name, args = cls._split_command(text)
        return args if name == COMMAND_NAME else text

    @classmethod
    def _command_args(cls, event: AstrMessageEvent, expected: str) -> str:
        name, args = cls._split_command(cls._bare_rest(event.get_message_str()))
        return args if COMMAND_BY_NAME.get(name) == COMMAND_BY_NAME[expected] else ""

    @staticmethod
    def _parse_alias_args(text: str) -> tuple[str, str] | None:
        """曲名可以加引号，别名取剩余全文。"""
        if not text:
            return None
        end_quote = {'"': '"', "＂": "＂", "“": "”", "「": "」"}.get(text[0])
        if end_quote:
            target, _, remainder = text[1:].partition(end_quote)
            if target.strip() and remainder and remainder[0].isspace() and remainder.strip():
                return target.strip(), remainder.strip()
            return None
        parts = text.split(maxsplit=1)
        return (parts[0], parts[1]) if len(parts) == 2 else None

    @staticmethod
    def _parse_levels(text: str):
        """解析难度筛选，支持「鬼」「4,5」「鬼 里」「鬼里」等写法；返回 tuple 或 None。"""
        raw = (text or "").strip()
        if not raw:
            return None
        whole = parse_difficulty(raw)
        if whole in RATED_LEVELS:
            return (whole,)
        compact = re.sub(r"[\s+／/、,，]+", "", raw).lower()
        if compact in ("鬼里", "里鬼", "45", "54", "oniura", "uraoni", "maniaura", "uramania"):
            return (4, 5)
        levels = []
        for token in re.split(r"[\s,，、/／+]+", raw):
            if not token:
                continue
            level = parse_difficulty(token)
            if level in RATED_LEVELS and level not in levels:
                levels.append(level)
        return tuple(sorted(levels)) or None

    @classmethod
    def _parse_improve_args(cls, text: str) -> tuple[int | None, int | None] | None:
        """目标评价和难度均可省略。数字优先用作目标评价，其次用作难度。"""
        target = level = None
        for token in text.split():
            token = cls._keyword(token)
            try:
                rank = parse_score_rank(token)
                difficulty = parse_difficulty(token)
            except ValueError:
                return None
            if rank is not None and target is None:
                target = rank
                continue
            if difficulty in RATED_LEVELS and level is None:
                level = difficulty
                continue
            return None
        return target, level

    @staticmethod
    def _level_arg(level: int) -> int | None:
        return level if level in RATED_LEVELS else (None if level == 0 else level)

    # ------------------------------------------------------------------
    # 注册六个入口；组合查询优先 query_rtlink，旧方法作为内部查询能力保留。
    # ------------------------------------------------------------------
    async def _run_player_tool(self, event, key, producer, target):
        try:
            owner = query_owner(event, target)
        except ValueError as error:
            return str(error)

        async def query():
            result = await producer(owner)
            return (
                f"查询对象：{BOT_NAME}（AI 自己）\n{result}"
                if target == "bot"
                else result
            )

        return await self._run_ai_tool(event, (*key, target), query)

    @property
    def ai_query_limit_per_message(self):
        limit = getattr(self, "cfg", {}).get("ai_query_limit_per_message")
        if type(limit) is int and limit >= 0:
            return limit
        return DEFAULT_AI_QUERY_LIMIT

    async def _run_ai_tool(self, event, key, producer, max_chars=2500):
        """Per-message budget and deduplication, isolated from ordinary commands."""
        state = getattr(event, "_rtlink_ai_state", None)
        if state is None:
            state = {"lock": asyncio.Lock(), "seen": set(), "calls": 0}
            event._rtlink_ai_state = state
        async with state["lock"]:
            if key in state["seen"]:
                return "本次请求已提供该查询材料，请复用已有结果直接回答，不要重复调用。"
            if state["calls"] >= self.ai_query_limit_per_message:
                return "本次请求的 RTLink 查询预算已用完，请根据已有材料回答，说明仍缺少的依据。"
            state["calls"] += 1
            started = time.perf_counter()
            result = await producer()
            state["seen"].add(key)
            # All normal coach results are bounded structurally. For legacy dan
            # or error text, retain both the beginning and the final limitations.
            if len(result) > max_chars:
                result = result[:1600] + "\n部分材料已省略，勿推断未显示项目。\n" + result[-800:]
            logger.info(f"rt_link AI：tool={key[0]} calls={state['calls']} chars={len(result)} "
                        f"elapsed={time.perf_counter() - started:.3f}s")
            return result

    @property
    def registered_query_limit(self):
        limit = self.cfg.get("registered_query_limit_per_message", 1)
        return limit if type(limit) is int and 0 <= limit <= 3 else 1

    def _ai_group_allowed(self, event):
        allowed = getattr(event, "plugins_name", None)
        return (
            bool(event.get_group_id()) and not event.is_private_chat()
            and (allowed is None or "*" in allowed or PLUGIN_NAME in allowed)
            and self.ai_query_limit_per_message > 0
        )

    def _registered_group_allowed(self, event):
        return self._ai_group_allowed(event) and self.registered_query_limit > 0

    def _leaderboard_allowed(self, event):
        return self._ai_group_allowed(event) and event.get_platform_name() == "aiocqhttp"

    @filter.on_llm_request(priority=-50)
    async def registered_query_catalog(self, event, request):
        event._rtlink_leaderboard_allowed = False
        event._rtlink_registered_allowed = False
        event._rtlink_registered_ids = frozenset()
        event._rtlink_draft_allowed = False
        tools = request.func_tool
        if tools is None:
            return
        stable = tools.get_tool(REGISTERED_QUERY_TOOL)
        board = tools.get_tool(LEADERBOARD_TOOL)
        if board is None and stable is None and tools.get_tool(TOOL_NAME) is None:
            return
        # Some host requests share a ToolSet with their persona. Keep mutations local.
        tools = copy(tools)
        tools.tools = list(tools.tools)
        request.func_tool = tools
        if board is not None:
            if board.active and self._leaderboard_allowed(event):
                event._rtlink_leaderboard_allowed = True
            else:
                tools.remove_tool(LEADERBOARD_TOOL)
        tools.remove_tool(TOOL_NAME)
        if stable is None or not self._registered_group_allowed(event) or not stable.active:
            tools.remove_tool(REGISTERED_QUERY_TOOL)
            return
        available = await asyncio.to_thread(self.query_registry.list, True)
        if available:
            event._rtlink_registered_allowed = True
            event._rtlink_registered_ids = frozenset(row["definition"]["id"] for row in available)
            stable = copy(stable)
            entries = []
            for row in available:
                definition = row["definition"]
                actions = sorted({step["action"] for step in definition["steps"]})
                parameters = sorted({key for step in definition["steps"] for key in step["inputs"]})
                entries.append(f"{definition['id']} ({'/'.join(actions)}) [{','.join(parameters)}]")
            marker = "\n已启用查询 ID（动作）[可传入参数]："
            base_desc = (stable.description or "").split(marker, 1)[0]
            stable.description = base_desc + marker + "；".join(entries)
            stable.parameters = {**(stable.parameters or {}), "additionalProperties": False,
                                 "required": ["query_id", "args"]}
            tools.add_tool(stable)
        else:
            tools.remove_tool(REGISTERED_QUERY_TOOL)
        if self.query_drafts.provider:
            event._rtlink_draft_allowed = True
            tools.add_tool(type(stable)(
                name=TOOL_NAME, description=TOOL_DESCRIPTION, parameters=TOOL_PARAMETERS,
                handler=self.draft_rtlink_query, handler_module_path=stable.handler_module_path,
            ))

    def _consume_registered_call(self, event, flag):
        if not getattr(event, flag, False) or not self._registered_group_allowed(event):
            raise QueryError("当前会话无权使用此 RTLink 工具。", 403)
        calls = getattr(event, "_rtlink_registered_calls", 0)
        if calls >= self.registered_query_limit:
            raise QueryError("本条消息的登记查询次数已用完。", 429)
        event._rtlink_registered_calls = calls + 1

    @staticmethod
    def _finish_registered_tool(event, status):
        status = status.split("，可用：", 1)[0][:80]
        event.set_extra("rtlink_registered_status", status)
        logger.info("rt_link：%s", status)
        # ToolExecutor sets this as the event result and signals the runner to
        # finish. An empty chain avoids sending again in a sibling tool call.
        return event.make_result().stop_event()

    @filter.llm_tool(name=LEADERBOARD_TOOL)
    async def show_rtlink_leaderboard(
        self, event: AstrMessageEvent, period: str = "", date: str = ""
    ):
        """在当前 QQ 群直接展示本群 RT 进步排行榜图片，发图后结束本轮，不解读榜单。仅查看，不能改设置或定时发送。

        Args:
            period(string): day 日榜、week 周榜、month 月榜。未指定周期时传空字符串，使用群榜默认配置。
            date(string): 北京时间，留空查本期。历史日榜或周榜传 YYYY-MM-DD（周内任一天），月榜传 YYYY-MM。
        """
        if (
            not getattr(event, "_rtlink_leaderboard_allowed", False)
            or not self._leaderboard_allowed(event)
        ):
            return event.make_result().stop_event()
        if isinstance(period, str) and isinstance(date, str):
            period = self._keyword(period.strip()) or default_progress_period(self.cfg)
            date = self._keyword(date.strip())
        else:
            period, date = "", ""

        async def send_board():
            try:
                if period not in PROGRESS_COMMANDS.values():
                    await event.send(event.plain_result("请选择进步日榜、周榜或月榜，日期可省略。"))
                else:
                    async for reply in self.leaderboard_cmd(event, period=period, args=date):
                        await event.send(reply)
            except Exception as error:  # noqa: BLE001 -- avoid leaking adapter errors or retrying sends
                logger.warning("rt_link：进步榜发送失败（%s）。", type(error).__name__)
                return "进步榜发送失败。"
            return "进步榜请求已处理。"

        status = await self._run_ai_tool(event, (LEADERBOARD_TOOL, period, date), send_board)
        event.set_extra("rtlink_leaderboard_status", status)
        return event.make_result().stop_event()

    @filter.llm_tool(name=REGISTERED_QUERY_TOOL)
    async def query_rtlink_registered(self, event: AstrMessageEvent, query_id: str = "", args: dict | None = None):
        """在当前群发送已启用的 RTLink 公共谱面查询结果。结果由插件展示，调用后结束本轮工具查询。

        Args:
            query_id(string): 从当前工具说明的已启用目录选择一个查询 ID。
            args(object): 白名单参数。配置可用 pattern（d/k/b 或 1/2/G）、gaps（四分拍数组）、bpm，或 song_name、start_measure、notes。近似难度用 song_name。可选 level、route、match_level、limit；ese: 谱面键需 build_id。
        """
        try:
            self._consume_registered_call(event, "_rtlink_registered_allowed")
            result = await self.query_executor.run({"id": query_id, "args": args}, group=True)
            message = event.plain_result(render_group_result(result))
        except QueryError as error:
            return self._finish_registered_tool(event, str(error))
        except Exception as error:
            logger.warning("rt_link 登记查询失败：%s", type(error).__name__)
            return self._finish_registered_tool(event, "登记查询执行失败。")

        try:
            await event.send(message)
        except Exception as error:
            logger.warning("rt_link 登记查询发送失败：%s", type(error).__name__)
            return self._finish_registered_tool(event, "登记查询发送失败。")
        return self._finish_registered_tool(event, f"查询结果已发送：{result['id']} v{result['version']}")

    async def draft_rtlink_query(self, event: AstrMessageEvent, kind=None, actions=None, fixed=None):
        if not self.query_drafts.provider:
            return self._finish_registered_tool(event, "AI 查询扩展未开启。")
        try:
            self._consume_registered_call(event, "_rtlink_draft_allowed")
            draft = await self.query_drafts.generate(event, kind, actions, fixed)
        except QueryError as error:
            return self._finish_registered_tool(event, str(error))
        except Exception as error:
            logger.warning("rt_link 草稿生成失败：%s", type(error).__name__)
            return self._finish_registered_tool(event, "草稿生成失败。")
        return self._finish_registered_tool(event, f"已保存待审核草稿：{draft['definition']['id']}")

    @filter.llm_tool(name="query_rtlink")
    async def query_rtlink(
        self,
        event: AstrMessageEvent,
        queries: list[dict] | None = None,
        export: bool = False,
        target: str = "caller",
    ) -> str:
        """读取发言者或可可子自己的太鼓达人/RTLink成绩、统计及查询依据；不调用子Agent。

        target=caller（默认）查询当前发言者：用户说「我的成绩」时使用；
        target=bot 查询 AI 可可子自己的独立账号：用户说「你的成绩」「可可子的 Rating」时使用。
        比较双方时分别查询 caller 和 bot，绝不将发言者的成绩当作 AI 自己的成绩。

        一次组合多项查询、多首歌曲或比较，通常一次取全，第二次仅补充或消歧。登记的公共配置和近似难度查询使用 query_rtlink_registered。
        本群 RT 进步排行榜请单独调用 show_rtlink_leaderboard，不要放入 queries。

        queries 中每项格式为 {"tool":"工具名","args":{参数}}，最多24项，省略 args 表示默认参数。
        玩家统计：get_player_overview/get_player_rating/get_player_profile/get_rhythm_weakness/get_genre_strength 无参数；
        get_difficulty_stats/get_rank_distribution/get_accuracy_summary/get_improvement_candidates 可选 level。
        歌曲：query_taiko_score/query_song_brief 需 song_name，可选 level；get_song_full 需 song_name。
        历史：get_recent_scores 可选 days；get_growth_trend 可选 song_name。
        条件检索 search_scores：可选 query,match_mode(contains/exact/regex/all/any),match_fields(any/title/titleJa/genre/alias),
        scope(played/unrated/unplayed/all),level(鬼/里或4,5),genre,song_no,constant_min/max,rating_min/max,accuracy_min/max,
        score_min/max,notes_min/max,rank_min/max,ok_min/max,ng_min/max,combo(full/no-fc/dondaful/no-miss/miss),
        target_rank,reached(yes/no),gap_max,sort(rating/score/accuracy/constant/notes/gap/rank/updated/title/id),order(asc/desc),
        detail(brief/full),limit(1–200),offset。上限-1表示不限，ok_max/ng_max/gap_max=0是有效条件。
        谱面 get_chart_analysis：需 song_name；可选 level,route(N/E/M/single),detail(summary/segments/features),
        start_measure,end_measure,limit(1–20),offset。按小节范围直接查，避免逐页试探。
        段位 query_dan_course：可选 year,region,rank,song_name,song_no；evaluate_player_dan 需 year,rank，可选 region。
        query_dan_course 只有公共课题资料，查询我的成绩/判定/实力必须选玩家查询；过段能力用 evaluate_player_dan。
        实际参战次数、逐次过段记录当前未接入，不能当作成绩同步失败，也不能用单曲最佳记录冒充。
        推荐 recommend_practice：可选 goal(general/weakness/accuracy/full_combo/score_rank/explore),level,target_rank,scope；
        find_rank_improvements 可选 target_rank,level。状态 get_library_status/get_source_status 无参数。
        多曲对比在一个数组内放多项同类查询；无需先获取概览。公开段位/谱面无需绑定，玩家查询固定当前来源。
        无账号绑定、切换来源、别名写入或发图操作。批次计一次查询预算；大结果自动发送完整JSON附件并返回各项摘要。
        返回 completed 表示子查询已执行，须读取 data 中的缺数据提示/status，不能据此断言数据齐全。

        Args:
            queries(array[object]): 查询列表，例如 [{"tool":"get_rank_distribution"},{"tool":"get_accuracy_summary","args":{"level":"鬼"}}]
            export(boolean): 是否同时发送完整结果JSON附件，默认false；文本过长时自动发送。检索/谱面附件保留本次limit/offset范围
            target(string): caller 当前发言者（默认），bot 可可子自己；不能传入其他用户 ID
        """
        try:
            queries = query_gateway.validate_queries(queries)
            if any(isinstance(item, dict) and item.get("tool") == LEADERBOARD_TOOL for item in queries):
                raise ValueError("请单独调用 show_rtlink_leaderboard 在当前 QQ 群发榜。")
            # A misrouted chart request must never open an account snapshot or
            # export an attachment. Legacy operation names keep their meaning.
            chart_ids = (set(query_gateway.CONFIGURATION_ACTIONS)
                         | getattr(event, "_rtlink_registered_ids", frozenset())
                         | {REGISTERED_QUERY_TOOL, TOOL_NAME})
            if any(isinstance(item, dict) and isinstance(item.get("tool"), str)
                   and item["tool"] in chart_ids and item["tool"] not in query_gateway.OPERATIONS
                   for item in queries):
                return self._finish_registered_tool(event, "登记查询须使用群谱面查询工具。")
            owner = query_owner(event, target)
            if not isinstance(export, bool):
                raise ValueError("export 必须是布尔值。")  # noqa: TRY004 -- consistent validation response
        except ValueError as error:
            return query_gateway.dumps(
                {
                    "status": "invalid_argument",
                    "message": str(error),
                    "usage": '使用 queries 对象数组，例如 {"queries":[{"tool":"get_player_overview"}]}；不再接受自然语言 question。',
                }
            )

        async def query():
            batch = await self.service.get_readonly_queries_text(
                owner,
                queries,
                self.dan_courses,
            )
            batch = {
                **batch,
                "subject": {
                    "target": target,
                    "name": BOT_NAME if target == "bot" else "当前发言者",
                },
            }
            attachment = None
            if (
                export
                or len(query_gateway.dumps(batch)) > query_gateway.MAX_OUTPUT_CHARS
            ):
                try:
                    from astrbot.api.message_components import File

                    folder = self.data_dir / "query_exports"
                    filename = f"rtlink-query-{uuid.uuid4().hex}.json"
                    path = folder / filename

                    def _write_and_prune(target_folder, target_path, content):
                        target_folder.mkdir(parents=True, exist_ok=True)
                        target_path.write_text(content, encoding="utf-8")
                        files = sorted(
                            target_folder.glob("rtlink-query-*.json"),
                            key=lambda p: p.stat().st_mtime_ns,
                            reverse=True,
                        )
                        for stale in files[20:]:
                            try:
                                stale.unlink(missing_ok=True)
                            except OSError:
                                pass

                    await asyncio.to_thread(
                        _write_and_prune, folder, path, query_gateway.dumps(batch)
                    )
                    await event.send(
                        event.chain_result([File(file=str(path), name=filename)])
                    )
                    attachment = {"status": "sent", "filename": filename}
                except Exception as error:  # noqa: BLE001 -- transport failure must not lose query results
                    logger.warning(f"rt_link 查询附件发送失败：{type(error).__name__}")
                    attachment = {
                        "status": "failed",
                        "message": "完整结果附件未送达；请依据已显示材料回答。",
                    }
                batch = {**batch, "attachment": attachment}
            return query_gateway.render_result(batch, attachment)

        return await self._run_ai_tool(
            event,
            ("query_rtlink", query_gateway.dumps(queries), export, target),
            query,
            max_chars=query_gateway.MAX_OUTPUT_CHARS,
        )

    @filter.llm_tool(name="get_player_overview")
    async def get_player_overview(
        self, event: AstrMessageEvent, target: str = "caller"
    ) -> str:
        """一次获取玩家的 Rating、能力、弱项与成绩证据；推荐歌曲直接用 recommend_practice。

        Args:
            target(string): caller 当前发言者（默认，「我的成绩」）；bot 可可子自己（「你的成绩」）
        """
        return await self._run_player_tool(
            event,
            ("get_player_overview",),
            lambda owner: self.service.get_ai_overview_text(owner),
            target,
        )

    @filter.llm_tool(name="recommend_practice")
    async def recommend_practice(
        self,
        event: AstrMessageEvent,
        goal: str = "general",
        level: str = "",
        target_rank: str = "",
        scope: str = "",
        target: str = "caller",
    ) -> str:
        """一次返回玩家背景及 5 首练习曲、成绩/配置依据和目标；不足 5 首会说明。拿到结果即可回答，不必逐曲补查。

        Args:
            goal(string): general 综合练习（默认）、weakness 补弱项、accuracy 精度、full_combo 全连、score_rank 升评价、explore 探索未玩曲
            level(string): 4/鬼或5/里；省略看鬼/里
            target_rank(string): 仅 score_rank 使用，白粹/铜粹/银粹/金雅/粉雅/紫雅/极；省略自动取常见评价上一档
            scope(string): played 已玩、unplayed 未玩、all；省略默认已玩，explore 默认未玩；精度/全连/升评价仅支持已玩
            target(string): caller 当前发言者（默认）；bot 可可子自己的练习建议
        """
        return await self._run_player_tool(
            event,
            ("recommend_practice", goal, level, target_rank, scope),
            lambda owner: self.service.recommend_practice_text(
                owner, goal, level, target_rank, scope
            ),
            target,
        )

    @filter.llm_tool(name="query_song_brief")
    async def query_song_brief(
        self,
        event: AstrMessageEvent,
        song_name: str,
        level: str = "",
        target: str = "caller",
    ) -> str:
        """一次查询单首歌的成绩和公共谱面配置摘要。支持未玩曲；不提供逐小节或原始特征翻页。

        Args:
            song_name(string): 单首歌的名称、别名或歌曲 ID，支持鬼夏祭这类前缀
            level(string): 4/鬼或5/里；省略返回该曲鬼/里资料
            target(string): caller 当前发言者（默认）；bot 可可子自己的成绩
        """
        return await self._run_player_tool(
            event,
            ("query_song_brief", song_name, level),
            lambda owner: self.service.get_song_brief_text(owner, song_name, level),
            target,
        )

    # 旧的单曲查分方法仅供内部兼容；AI 使用 query_song_brief。
    async def query_taiko_score(self, event: AstrMessageEvent, song_name: str, level: str = "") -> str:
        """查询当前 QQ 用户绑定账号中，指定歌曲的成绩与 Rating。支持别名与「鬼夏祭」这类难度前缀组合名。

        Args:
            song_name(string): 歌曲名称或别名，支持中文/日文/英文模糊匹配；可加难度前缀如「鬼夏祭」「里夏祭」
            level(string): 难度筛选，可省略。可选：4/鬼/魔王、5/里/里魔王、3/松/困难、2/竹/一般、1/梅/简单
        """
        return await self.service.query_score_text(
            event.get_sender_id(), song_name, parse_difficulty(level) if level else None
        )

    @filter.llm_tool(name="query_dan_course")
    async def query_dan_course(
        self,
        event: AstrMessageEvent,
        year: int = 0,
        region: str = "",
        rank: str = "",
        song_name: str = "",
        song_no: int = 0,
    ) -> str:
        """查询太鼓达人街机版段位道场课题曲、普通/金合格条件、开放时间与来源。

        用户询问「这首歌属于哪个段位」、某年段位内容或国服与日版差异时调用，无需绑定账号。
        按歌曲反查时只需 song_name 或 song_no，年份、区域和段位可省略，返回各届出现记录。
        若用户询问自己的过段能力，必须改用 evaluate_player_dan，不能只凭本工具的公开门槛进行判断。
        单曲成绩只能作为段位能力参考，不能据此断言玩家已通过段位。
        本工具不读取个人成绩；目录中没有个人记录不能说明同步失败。实际段位参战/过段历史当前未接入。

        Args:
            year(int): 年份，可选 2022、2023、2024、2025、2026；0 表示不限
            region(string): 区域，可选 cn/国服/中国大陆 或 jp/日版/国际版；空表示不限
            rank(string): 段位，如 五级、初段、十段、玄人、达人；空表示不限
            song_name(string): 按课题曲名称反查段位，可省略。支持国服曲名、日文曲名、罗马字与常用别名
                （例如「北埼玉」「きたさいたま2000」「六天」「罗特」「顿卡马」），
                也可以写成「鬼 天竺2000」这样带难度前缀
            song_no(int): 按 RTLink 曲目 ID 反查段位，0 表示不用 ID 筛选
        """
        async def query():
            return query_dan_courses_text(
                self.dan_courses,
                year=year,
                region=region,
                rank=rank,
                song_name=song_name,
                song_no=song_no,
                alias_data=getattr(self, "aliases", None),
            )

        return await self._run_ai_tool(
            event, ("query_dan_course", year, region, rank, song_name, song_no), query,
        )

    @filter.llm_tool(name="evaluate_player_dan")
    async def evaluate_player_dan(
        self,
        event: AstrMessageEvent,
        year: int,
        rank: str,
        region: str = "",
        target: str = "caller",
    ) -> str:
        """按玩家三首课题曲的实际良/可/不可/连打数据，核对指定段位的可计算合格条件。

        用于「我能不能过某段」「哪些课题条件没达到」。一次提供成绩与条件核对，
        不需要额外查询；单曲最佳成绩不能证明魂槽、连续演奏或实际过段。

        Args:
            year(int): 段位年份，可选 2022、2023、2024、2025、2026
            rank(string): 段位，如 五级、初段、十段、玄人、达人
            region(string): 区域，可选 cn/国服/中国大陆 或 jp/日版/国际版；省略时按玩家绑定服务器选择
            target(string): caller 当前发言者（默认）；bot 可可子自己的段位能力参考
        """
        return await self._run_player_tool(
            event,
            ("evaluate_player_dan", year, rank, region),
            lambda owner: self.service.get_player_dan_capability_text(
                owner, self.dan_courses, year, region, rank
            ),
            target,
        )

    async def get_player_rating(self, event: AstrMessageEvent) -> str:
        """查询当前 QQ 用户的综合 Rating 与七维能力（谱面底力/持续耐力/爆发手速/击打精度/配置处理/节奏适应/读谱）。

        说明：本 Rating 仅评估鬼/里（魔王/里魔王）谱面，1-3 难度不参与评级。
        返回文本含「覆盖谱面」分布，可作为判断玩家水平（新手/老手）的语境锚点。
        """
        return await self.service.get_rating_text(event.get_sender_id())

    async def get_player_profile(self, event: AstrMessageEvent) -> str:
        """查询当前 QQ 用户的实力画像：综合 Rating、七维能力、强项与弱项、全连/咚大福数量。

        用于回答「这个玩家什么水平、擅长什么、短板在哪」。
        """
        return await self.service.get_profile_text(event.get_sender_id())

    async def get_rhythm_weakness(self, event: AstrMessageEvent) -> str:
        """查询当前 QQ 用户在具体节奏型上的弱项，并给出参考曲目（用于回答「该练什么」）。

        按「节奏型 × BPM 档」给出处理 Rating 最低的几项，每项附带参考曲目。
        """
        return await self.service.get_rhythm_weakness_text(event.get_sender_id())

    async def get_difficulty_stats(self, event: AstrMessageEvent, level: int = 0) -> str:
        """查询指定难度的曲目数、全连率、咚大福数、平均 Rating、最高定数。

        Args:
            level(int): 难度等级。4=鬼（魔王），5=里鬼（里魔王）；0 或省略=鬼/里合计。1-3 难度不参与评级。
        """
        return await self.service.get_difficulty_stats_text(event.get_sender_id(), self._level_arg(level))

    async def get_rank_distribution(self, event: AstrMessageEvent, level: int = 0) -> str:
        """查询当前 QQ 用户评价等级的分布（不等同于段位道场等级），含各档代表曲目。

        Args:
            level(int): 4=鬼，5=里鬼；0 或省略=鬼/里合计。
        """
        return await self.service.get_rank_distribution_text(event.get_sender_id(), self._level_arg(level))

    async def get_genre_strength(self, event: AstrMessageEvent) -> str:
        """查询当前 QQ 用户各曲风分区（J-POP/アニメ/ナムコオリジナル等）的平均 Rating 与全连数，识别擅长曲风。"""
        return await self.service.get_genre_strength_text(event.get_sender_id())

    async def get_accuracy_summary(self, event: AstrMessageEvent, level: int = 0) -> str:
        """查询当前 QQ 用户的精度概况：平均精度、精度区间、精度最高/最低的曲目。

        Args:
            level(int): 4=鬼，5=里鬼；0 或省略=鬼/里合计。
        """
        return await self.service.get_accuracy_summary_text(event.get_sender_id(), self._level_arg(level))

    async def search_scores(
        self,
        event: AstrMessageEvent,
        query: str = "",
        match_mode: str = "contains",
        match_fields: str = "any",
        scope: str = "played",
        level: str = "",
        genre: str = "",
        song_no: int = 0,
        constant_min: float = 0.0,
        constant_max: float = -1.0,
        rating_min: float = 0.0,
        rating_max: float = -1.0,
        accuracy_min: float = 0.0,
        accuracy_max: float = -1.0,
        score_min: int = 0,
        score_max: int = -1,
        notes_min: int = 0,
        notes_max: int = -1,
        rank_min: int = 0,
        rank_max: int = -1,
        ok_min: int = 0,
        ok_max: int = -1,
        ng_min: int = 0,
        ng_max: int = -1,
        combo: str = "",
        target_rank: str = "",
        reached: str = "",
        gap_max: int = -1,
        sort: str = "rating",
        order: str = "desc",
        detail: str = "brief",
        limit: int = 20,
        offset: int = 0,
    ) -> str:
        """【通用检索】按任意条件组合检索成绩与谱面库，是回答各类成绩/曲目问题的首选工具。

        条件之间是「且」的关系，全部可省略、可自由组合；未提供的条件不参与筛选。
        用户问「有哪些…的歌」「我打得最好的定数 10 的歌」「哪些歌零不可」「哪些歌我没打过」
        「离金雅最近的歌」「日文名含 xx 的曲目」这类问题时都用本工具，一次查全。

        匹配方式：
        - match_mode：contains(包含，默认) / exact(精确相等) / regex(正则) / all(空格分词全部命中) / any(任一分词命中)
        - match_fields：any(曲名+日文名+分区+别名，默认) / title / titleJa / genre / alias
        - scope：played(只看已有成绩并已评级，默认) / unrated(打过但未参与评级) / unplayed(只看没打过的) / all(全部 1393 张谱面)

        数值条件的「不限」写法：下限用 0，上限用 -1 或直接省略；
        定数／Rating／精度／分数／音符数的上限传 0 也按「不限」处理。
        注意 ok_max=0 表示「一个『可』都没有」、ng_max=0 表示「零不可」、gap_max=0 表示「刚好达标」，
        这几个 0 是有效条件。

        Args:
            query(string): 关键词，可省略；支持空格分词与「鬼夏祭」这类难度前缀组合名
            match_mode(string): 匹配方式，见上。默认 contains
            match_fields(string): 匹配字段，见上。默认 any
            scope(string): played/unrated/unplayed/all，默认 played
            level(string): 难度，可省略。4/鬼/魔王、5/里/里魔王；多个用逗号，如「4,5」
            genre(string): 曲风分区关键词（如「ナムコ」「アニメ」「J-POP」），可省略
            song_no(int): 精确曲目 ID，0 表示不限
            constant_min(float): 最低定数，0 表示不限
            constant_max(float): 最高定数，0 或 -1 表示不限
            rating_min(float): 最低单谱 Rating，0 表示不限
            rating_max(float): 最高单谱 Rating，0 或 -1 表示不限
            accuracy_min(float): 最低精度，可用 0~1 或 0~100，0 表示不限
            accuracy_max(float): 最高精度，可用 0~1 或 0~100，0 或 -1 表示不限
            score_min(int): 最低分数，0 表示不限
            score_max(int): 最高分数，0 或 -1 表示不限
            notes_min(int): 最低音符数，0 表示不限
            notes_max(int): 最高音符数，0 或 -1 表示不限
            rank_min(int): 最低评价等级 1-8（1 无 / 2 白粹 / 3 铜粹 / 4 银粹 / 5 金雅 / 6 粉雅 / 7 紫雅 / 8 极），0 表示不限
            rank_max(int): 最高评价等级 1-8，-1 表示不限
            ok_min(int): 「可」数量下限，0 表示不限
            ok_max(int): 「可」数量上限，-1 表示不限；0 = 零「可」
            ng_min(int): 「不可」数量下限，0 表示不限
            ng_max(int): 「不可」数量上限，-1 表示不限；0 = 零「不可」
            combo(string): 连段条件，可省略。可选 full(已全连) / no-fc(未全连) / dondaful(已全良) / no-miss(零不可) / miss(有不可)
            target_rank(string): 目标评价，填了会给每条结果算出距该评价的门槛、缺口、所需良数与连打数
                                    （连打部分含：还差几打、总打数、要求秒速、是否打得出来；
                                    没有黄条的曲目会明确标出）
            reached(string): 是否已达 target_rank，可省略。no=只看还没达成的、yes=只看已达成的
            gap_max(int): 距 target_rank 门槛的最大分数缺口，-1 表示不限（用它筛「差一点就能升评价」；填了会自动排除已达成）
            sort(string): 排序字段：rating / score / accuracy / constant / notes / gap / rank / updated / title / id，默认 rating
            order(string): desc(默认) 或 asc
            detail(string): brief(默认，一行) 或 full(附良/可/不可/连打/全连/全良与更新时间)
            limit(int): 返回条数，默认 20，上限 200
            offset(int): 翻页偏移，默认 0
        """
        levels = self._parse_levels(level)
        filters = {
            "query": query or "",
            "match_mode": match_mode or "contains",
            "match_fields": match_fields or "any",
            "scope": scope or "played",
            "levels": levels,
            "genre": genre or "",
            "song_no": song_no or None,
            "constant_min": constant_min or None,
            "constant_max": constant_max if constant_max is not None and constant_max >= 0 else None,
            "rating_min": rating_min or None,
            "rating_max": rating_max if rating_max is not None and rating_max >= 0 else None,
            "accuracy_min": accuracy_min or None,
            "accuracy_max": accuracy_max if accuracy_max is not None and accuracy_max >= 0 else None,
            "score_min": score_min or None,
            "score_max": score_max if score_max is not None and score_max >= 0 else None,
            "notes_min": notes_min or None,
            "notes_max": notes_max if notes_max is not None and notes_max >= 0 else None,
            "rank_min": rank_min or None,
            "rank_max": rank_max if rank_max is not None and rank_max >= 1 else None,
            "ok_min": ok_min or None,
            "ok_max": ok_max if ok_max is not None and ok_max >= 0 else None,
            "ng_min": ng_min or None,
            "ng_max": ng_max if ng_max is not None and ng_max >= 0 else None,
            "combo": combo or "",
            "target_rank": parse_score_rank(target_rank) if target_rank else None,
            "reached": reached or "",
            "gap_max": gap_max if gap_max is not None and gap_max >= 0 else None,
            "sort": sort or "rating",
            "order": order or "desc",
            "limit": limit or 20,
            "offset": offset or 0,
        }
        return await self.service.query_scores_text(
            event.get_sender_id(), detail or "brief", **filters
        )

    async def get_chart_analysis(
        self, event: AstrMessageEvent, song_name: str, level: str = "",
        route: str = "", detail: str = "summary", start_measure: int = 0,
        end_measure: int = 0, offset: int = 0, limit: int = 8,
    ) -> str:
        """查询单首歌曲单个难度的 TJA 分析，包含整曲参数、分段密度、配色和变速资料。

        用户问某曲难点、某小节配置、未玩歌曲要求时调用。无需绑定或游玩成绩，
        从本地预计算库快速查询，不在调用时解析 TJA。默认只返回摘要及突出区间。
        分析是谱面参考，不是玩家表现预测；不能据此编造精度或过关概率。
        评估未玩歌曲适配度时，结合 get_player_profile、get_rhythm_weakness
        和已玩相似曲成绩作定性比较；谱面原始指标不能直接当玩家能力分数。
        遇到多个难度/同名变体须选择返回的 chartKey；解析警告与来源限制应保留。

        Args:
            song_name(string): 曲名、别名、歌曲 ID，或返回的 ese: 开头 chartKey；支持「鬼夏祭」难度前缀
            level(string): 4/鬼/魔王 或 5/里/里魔王；省略且存在多个难度时返回候选
            route(string): 分歧 N/普通、E/玄人、M/达人；不分歧为 single。省略用整曲特征对应路线，结果会说明
            detail(string): summary 为整曲摘要与突出小节；segments 为分段参数；features 为分页整曲原始特征
            start_measure(number): segments 的起始小节，1 起算，0 为不限
            end_measure(number): segments 的结束小节，包含该小节，0 为不限
            offset(number): segments/features 分页偏移，默认 0
            limit(number): 每次返回条目数，1–20，默认 8；按 nextOffset 继续查询
        """
        return await self.service.get_chart_analysis_text(
            song_name, level=level, route=route, detail=detail,
            start_measure=start_measure, end_measure=end_measure, offset=offset, limit=limit,
        )

    async def get_song_full(self, event: AstrMessageEvent, song_name: str) -> str:
        """查询指定歌曲的鬼/里全部难度成绩、定数、Rating 与七维能力。

        本工具查询玩家已有成绩；查询未玩歌曲的谱面要求或小节难点用 get_chart_analysis。

        Args:
            song_name(string): 歌曲名称，支持中文/日文/英文模糊匹配
        """
        return await self.service.get_song_full_text(event.get_sender_id(), song_name)

    async def get_recent_scores(self, event: AstrMessageEvent, days: int = 1) -> str:
        """查询当前 QQ 用户最近游玩/更新的成绩（按更新时间排序）。

        Args:
            days(int): 最近天数，默认 1
        """
        return await self.service.get_recent_scores_text(event.get_sender_id(), days)

    async def get_growth_trend(self, event: AstrMessageEvent, song_name: str = "") -> str:
        """查询指定歌曲（省略则取 Rating 最高的曲目）的分数/精度/评价随时间的变化。

        Args:
            song_name(string): 歌曲名称，可省略
        """
        return await self.service.get_growth_trend_text(event.get_sender_id(), song_name or None)

    async def get_improvement_candidates(self, event: AstrMessageEvent, level: int = 0) -> str:
        """查询「差一点全连/差一点咚大福」的谱面清单，用于给玩家提升建议。

        Args:
            level(int): 4=鬼，5=里鬼；0 或省略=鬼/里合计。
        """
        return await self.service.get_improvement_candidates_text(event.get_sender_id(), self._level_arg(level))

    async def set_song_alias(self, event: AstrMessageEvent, song: str, alias: str) -> str:
        """为指定歌曲设置别名（需管理员审核通过后生效）。设置前会返回歌曲 ID/名称等信息供确认。

        Args:
            song(string): 歌曲的精准 ID 或曲名（曲名建议用全名，避免多首匹配）
            alias(string): 要设置的别名
        """
        return await self.service.request_alias(event.get_sender_id(), song, alias)

    async def find_rank_improvements(
        self, event: AstrMessageEvent, target_rank: str = "", level: str = ""
    ) -> str:
        """查询「还差一点就能提升成绩评价」的曲目，按曲风分区列出所需分数、良数与连打打数/秒速。

        用户询问「怎么提高评价」「哪些歌能升评价」「我离金雅还差多少」「刷评价推荐哪些歌」
        「怎么把紫雅变成极」时调用本工具。

        评价门槛：スコア = 良×基本点 + 可×⌊基本点/2⌋ + 黄色連打×100，
        基本点 = 天井スコア ÷ 总音符数。
        评价门槛 = **该谱極スコア × 50/60/70/80/90/95/100%**：
        白粹 50% / 铜粹 60% / 银粹 70% / 金雅 80% / 粉雅 90% / 紫雅 95% / 极 100%
        （極スコア ≈ 100 万，所以数值上接近 50/60/70/80/90/95/100 万，但各曲有 ±1% 浮动）。

        两条路线：
        - 判定路线：把「可」/「不可」打成「良」；若必须把全部「可」「不可」都转成良，
          结果里会写「走判定就得全良」。
        - 连打路线：黄条每打固定 100 分。结果会给出还差几打、补完这局一共几打、
          以及对应秒速（= 黄色連打打数 ÷ 合计黄色連打秒数，风船连打不计入）。
          没有黄条的曲目会明确写「本曲没有黄条」，连打补不满（超过該谱連打理論値）的
          也会写「已超上限」，这时只能靠判定提升。若连全良＋黄条打满都够不到门槛，
          会直接写「本曲上限约 X，达不到门槛」。

        Args:
            target_rank(string): 目标评价，省略时取玩家最常拿到的评价的上一档。可选：白粹、铜粹、银粹、金雅、粉雅、紫雅、极，或 2-8
            level(string): 难度筛选，省略表示鬼/里都看。可选：4/鬼/魔王、5/里/里魔王
        """
        return await self.service.get_rank_improvement_text(
            event.get_sender_id(),
            parse_score_rank(target_rank) if target_rank else None,
            parse_difficulty(level) if level else None,
        )

    async def generate_rating_image(self, event: AstrMessageEvent):
        """生成当前 QQ 用户的鼓点画像评价图片（Rating 环 + 七维能力 + 强弱项 + 表现证据），并直接发送给用户。

        当用户想看「实力画像 / 评级报告 / 能力图 / 我的评价」时调用此工具。
        """
        ok, result = await self.service.generate_report_image(event.get_sender_id())
        if not ok:
            yield event.plain_result(result)
            return
        yield event.image_result(result)
