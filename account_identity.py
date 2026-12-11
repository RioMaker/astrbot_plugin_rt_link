"""RTLink account identity and metadata from QQ conversations."""

import asyncio
import time
from collections.abc import Mapping

BOT_OWNER_ID = "__rtlink_ai__"
BOT_NAME = "可可子"
GROUP_BIND_WINDOW = 30 * 60


def _label(value):
    return value.strip()[:200] if isinstance(value, str) else ""


def _raw_field(event, key):
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    getter = getattr(raw, "get", None)
    return getter(key) if callable(getter) else None


def sender_nickname(event):
    sender = _raw_field(event, "sender")
    nickname = _label(sender.get("nickname")) if isinstance(sender, Mapping) else ""
    if not nickname:
        getter = getattr(event, "get_sender_name", None)
        nickname = _label(getter()) if callable(getter) else ""
    return "" if nickname in {str(event.get_sender_id()), "N/A"} else nickname


async def _onebot_data(client, action, *, timeout=2, **params):
    try:
        result = await asyncio.wait_for(
            client.call_action(action, **params), timeout=timeout
        )
    except Exception:  # noqa: BLE001 -- optional metadata, even when OneBot is offline
        return None
    if isinstance(result, dict):
        return result.get("data", result) if result.get("status", "ok") == "ok" else None
    return result


class BindingChat:
    """Match a recent group bind prompt to the same QQ user's private bind."""

    def __init__(self):
        self._pending = {}

    @staticmethod
    def _key(event):
        return event.get_platform_id(), event.get_self_id(), str(event.get_sender_id())

    def note_group(self, event):
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return
        now = time.monotonic()
        self._pending = {
            key: entry for key, entry in self._pending.items() if entry[0] > now
        }
        group = getattr(getattr(event, "message_obj", None), "group", None)
        name = _label(getattr(group, "group_name", None)) or _label(
            _raw_field(event, "group_name")
        )
        self._pending[self._key(event)] = (now + GROUP_BIND_WINDOW, group_id, name)

    async def origin(self, event):
        pending = self._pending.get(self._key(event))
        group_id, name = "", ""
        if _raw_field(event, "sub_type") == "group":
            group_id = str(_raw_field(event, "group_id") or "")
        if pending and pending[0] > time.monotonic():
            if not group_id:
                _, group_id, name = pending
            elif pending[1] == group_id and pending[2]:
                name = pending[2]
        if (
            not name
            and group_id.isascii()
            and group_id.isdecimal()
            and len(group_id) <= 19
            and event.get_platform_name() == "aiocqhttp"
        ):
            bot_id = event.get_self_id()
            params = {"self_id": bot_id} if bot_id else {}
            group = await _onebot_data(
                getattr(event, "bot", None),
                "get_group_info",
                group_id=int(group_id),
                **params,
            )
            if isinstance(group, dict):
                name = _label(group.get("group_name"))
        return {"kind": "private", "group_id": group_id, "group_name": name}, pending

    def complete(self, event, pending):
        key = self._key(event)
        if pending is not None and self._pending.get(key) is pending:
            del self._pending[key]


def onebot_accounts(client):
    connections = getattr(client, "_wsr_api_clients", None)
    if isinstance(connections, Mapping):
        return [{"self_id": key} for key in connections if key != "*"] or [{}]
    return [{}]


class QQFriendNicknames:
    """Backfill existing QQ users from the bot's friend list without per-user calls."""

    def __init__(self, context):
        self.context = context
        self._lock = asyncio.Lock()
        self._expires_at = 0
        self._names = {}

    async def __call__(self):
        async with self._lock:
            if time.monotonic() < self._expires_at:
                return dict(self._names)
            calls = []
            manager = getattr(self.context, "platform_manager", None)
            get_adapters = getattr(manager, "get_insts", None)
            for adapter in get_adapters() if callable(get_adapters) else ():
                meta_fn = getattr(adapter, "meta", None)
                get_client = getattr(adapter, "get_client", None)
                if not callable(meta_fn) or not callable(get_client):
                    continue
                if getattr(meta_fn(), "name", None) != "aiocqhttp":
                    continue
                client = get_client()
                if client is None:
                    continue
                for params in onebot_accounts(client):
                    calls.append(_onebot_data(client, "get_friend_list", **params))
            names = {}
            any_succeeded = False
            for rows in await asyncio.gather(*calls):
                if not isinstance(rows, list):
                    continue
                any_succeeded = True
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    owner = str(row.get("user_id") or "")
                    name = _label(row.get("nickname"))
                    if owner and name and owner != name:
                        names.setdefault(owner, name)
            if not calls or any_succeeded:
                self._names = names
                self._expires_at = time.monotonic() + 60
            else:
                # 全部 OneBot 调用失败或超时时保留旧缓存并缩短重试间隔。
                self._expires_at = time.monotonic() + 15
            return dict(self._names)


def query_owner(event, target):
    if target == "bot":
        return BOT_OWNER_ID
    if target != "caller":
        raise ValueError("target 仅支持 caller（当前发言者）或 bot（可可子自己）。")
    owner = str(event.get_sender_id() or "")
    if not owner or owner == BOT_OWNER_ID:
        raise ValueError("无法识别当前发言者。")
    return owner


BOT_UNBOUND = "可可子的当前数据源尚未绑定。请管理员在 AstrBot 插件管理页的「可可子账号」中保存凭据并选择当前来源。"
PLAYER_UNBOUND = (
    "当前数据源尚未绑定。请在私聊发送 /rtlink bind <apikey> <player_id> [server] "
    "或 /rtlink bind sakura <token>。"
)


def unbound_message(owner):
    return BOT_UNBOUND if owner == BOT_OWNER_ID else PLAYER_UNBOUND
