"""Optional generation of disabled drafts from structured group-AI requests."""

import asyncio
import hashlib
import json
import re

if __package__:
    from . import query_gateway as gateway
    from .registered_queries import QueryError, validate_definition
else:
    import query_gateway as gateway
    from registered_queries import QueryError, validate_definition

PRESET_FIELDS = {
    "level",
    "route",
    "start_measure",
    "start_tap",
    "notes",
    "match_level",
    "limit",
    "bpm",
    "pattern",
    "gaps",
}
TOOL_NAME = "draft_rtlink_query"
TOOL_DESCRIPTION = (
    "仅当用户明确要求保存新查询，且需要组合不同动作或固定参数时，提出一份待审核的只读草稿。"
    "查无结果、未登录、未安装索引、暂时失败时使用原有回复。"
    "只填写能力缺口与白名单参数，省略会话、账号及凭据。"
)
TOOL_PARAMETERS = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["composition", "preset"],
            "description": "composition 组合不同动作；preset 为单一动作固定默认筛选。",
        },
        "actions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "uniqueItems": True,
            "items": {"type": "string", "enum": list(gateway.CONFIGURATION_ACTIONS)},
        },
        "fixed": {
            "type": "object",
            "description": "preset 的默认参数，例如 {match_level:5,limit:4}。composition 省略。",
        },
    },
    "required": ["kind", "actions"],
}


def _request(kind, actions, fixed):
    if (
        not isinstance(actions, list)
        or not 1 <= len(actions) <= 3
        or any(
            not isinstance(action, str) or action not in gateway.CONFIGURATION_ACTIONS
            for action in actions
        )
        or len(set(actions)) != len(actions)
    ):
        raise QueryError("仅可请求 1–3 个不同的公共谱面动作。")
    if fixed is None:
        fixed = {}
    if not isinstance(fixed, dict) or set(fixed) - PRESET_FIELDS:
        raise QueryError("草稿只接受白名单预设参数。")
    if kind == "composition" and len(actions) >= 2 and not fixed:
        return {"kind": kind, "actions": actions, "fixed": {}}
    if kind == "preset" and len(actions) == 1 and fixed:
        if set(fixed) - set(gateway.CONFIGURATION_ACTIONS[actions[0]][1]):
            raise QueryError("预设参数不适用于该动作。")
        try:
            normalized = gateway.configuration_parameters(fixed)
        except ValueError as error:
            raise QueryError(str(error)) from error
        if actions[0] != "near_difficulty":
            has_pattern = bool(
                {"pattern", "gaps", "bpm"}.intersection(normalized)
            )
            has_measure = bool(
                {"start_measure", "start_tap", "notes", "level", "route"}.intersection(
                    normalized
                )
            )
            if has_pattern and has_measure:
                raise QueryError("预设参数不能同时混用配色/拍间距与参考谱面小节参数。")
            if (
                "pattern" in normalized
                and "gaps" in normalized
                and len(normalized["gaps"]) != len(normalized["pattern"]) - 1
            ):
                raise QueryError("gaps 长度须等于 pattern 长度减 1。")
        return {
            "kind": kind,
            "actions": actions,
            "fixed": normalized,
        }
    raise QueryError("请明确请求组合不同动作，或为单个动作保存固定参数。")


def _validate_example(definition, request):
    if [step["action"] for step in definition["steps"]] != request["actions"]:
        raise QueryError("模型草稿改变了请求的动作。")
    if any(step["fixed"] != request["fixed"] for step in definition["steps"]):
        raise QueryError("模型草稿改变了请求的预设值。")
    # Keep examples useful and public. Source selectors will be filled by a human
    # later except for the known public song used in the template.
    example = definition["example"]
    if "build_id" in example or (
        "song_name" in example and example["song_name"] != "天竺2000"
    ):
        raise QueryError("草稿示例须使用预设公共曲名或配色。")


class DraftGenerator:
    def __init__(self, registry, context, config):
        self.registry, self.context, self.config = registry, context, config
        self._lock = asyncio.Lock()

    @property
    def provider(self):
        value = self.config.get("registered_query_draft_provider")
        if self.config.get("registered_query_drafts_enabled") is True and isinstance(
            value, str
        ):
            return value.strip()
        return ""

    async def generate(self, event, kind, actions, fixed):
        provider = self.provider
        if not provider:
            raise QueryError("AI 查询扩展未开启或未配置独立模型。", 403)
        request = _request(kind, actions, fixed)
        digest = hashlib.sha256(gateway.dumps(request).encode()).hexdigest()
        if self._lock.locked():
            raise QueryError("已有草稿正在生成，请稍后重试。", 429)
        async with self._lock:
            try:
                main_provider = await self.context.get_current_chat_provider_id(
                    event.unified_msg_origin
                )
            except Exception as error:
                raise QueryError("无法核对当前群 AI 的模型。", 503) from error
            if (
                provider != self.provider
                or not main_provider
                or provider == main_provider
            ):
                raise QueryError("草稿生成需要与当前群 AI 不同的模型配置。", 403)
            await asyncio.to_thread(self.registry.reserve_draft_request, digest)
            if provider != self.provider:
                raise QueryError("扩展配置已变更，本次申请已取消。", 409)
            prompt = gateway.dumps(
                {
                    "request": request,
                    "allowed": {
                        action: gateway.CONFIGURATION_ACTIONS[action][1]
                        for action in actions
                    },
                    "parameters": gateway.CONFIGURATION_PARAMETERS,
                }
            )
            try:
                response = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider,
                        system_prompt=(
                            "生成一份 RTLink 公共谱面查询草稿。只输出 JSON 对象，包含 id、name、description、"
                            "steps、example。id 用 3–40 位小写标识，name 与 description 用中文。"
                            "steps 顺序与 request.actions 相同，每步含 action、inputs 字符串数组、fixed 对象。"
                            "fixed 原样使用 request.fixed。inputs 仅使用该动作的 allowed 键且与 fixed 无重叠。"
                            "example 必须能让所有步骤运行，可用公开曲名 天竺2000。禁止代码、网络和账号参数。"
                        ),
                        prompt=prompt,
                        max_tokens=1200,
                    ),
                    timeout=20,
                )
                text = response.completion_text
                if not isinstance(text, str) or len(text) > 4096:
                    raise ValueError("draft size")
                stripped = text.strip()
                fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", stripped, flags=re.DOTALL | re.IGNORECASE)
                if fence:
                    stripped = fence.group(1).strip()
                definition = validate_definition(json.loads(stripped))
                _validate_example(definition, request)
            except (
                Exception
            ) as error:  # Provider errors may include credentials or URLs.
                raise QueryError("模型未生成可验证的草稿。", 422) from error
            if provider != self.provider:
                raise QueryError("扩展配置已变更，本次草稿未保存。", 409)
            return await asyncio.to_thread(
                self.registry.create_draft,
                definition,
                provider=provider,
                request_hash=digest,
            )
