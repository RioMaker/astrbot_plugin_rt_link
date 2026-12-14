# -*- coding: utf-8 -*-
"""
菌菌控制台公开 API 客户端（标准库实现，无第三方依赖）。

公开 API 契约（已实测验证）：
- Base URL : https://kinoko.zorua.cn/api/v1
- 鉴权     : Authorization: Bearer <tk_... API Key>
- 成绩端点 : GET /scores/hiroba | /scores/kinoko
              GET /scores/hiroba/recent | /scores/kinoko/recent
- 查询参数 : player_id (string, 可选，账号拥有的玩家 ID)
              server    (cn | jp | custom, 可选)

响应结构（hiroba 风格）：
    {"data": {"playedRecords": {"userid": "...", "server": "cn",
        "scoreInfo": [{song_no, level, high_score, best_score_rank,
                       good_cnt, ok_cnt, ng_cnt, pound_cnt, combo_cnt,
                       clear_cnt, full_combo_cnt, dondaful_combo_cnt,
                       highscore_datetime, song_detail: {...}}]}}}
"""

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from math import ceil


class KinokoAPIError(Exception):
    """菌菌 API 调用错误。"""

    def __init__(self, message, *, status=None, retry_after=None, temporary=False):
        super().__init__(message)
        # Keep retry decisions independent of untrusted response bodies.
        self.status = status if isinstance(status, int) else None
        self.retry_after = retry_after
        self.temporary = temporary or self.status in (408, 429) or (
            self.status is not None and 500 <= self.status < 600
        )


def retry_after_seconds(headers):
    """Retry-After may be seconds or an HTTP date."""
    value = (headers or {}).get("Retry-After", "").strip()
    if value.isascii() and value.isdigit() and len(value) <= 10:
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            return None
        return max(0, ceil(when.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class KinokoClient:
    DEFAULT_BASE_URL = "https://kinoko.zorua.cn/api/v1"

    def __init__(self, apikey: str, base_url: str | None = None, timeout: int = 30):
        self.apikey = apikey
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self._ctx = ssl.create_default_context()
        self._opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=self._ctx)
        )

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = self.base_url + path
        if params:
            query = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v not in (None, "")}
            )
            if query:
                url += "?" + query

        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": "Bearer " + self.apikey,
                "User-Agent": "astrbot-plugin-rt_link",
            },
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise KinokoAPIError("响应体积超出上限")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                body = e.read(65536).decode("utf-8", errors="replace")
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    detail = str(parsed.get("detail") or "")
            except (ValueError, OSError):
                detail = ""
            raise KinokoAPIError(
                f"HTTP {e.code}: {detail or e.reason}",
                status=e.code, retry_after=retry_after_seconds(e.headers),
            ) from None
        except urllib.error.URLError as e:
            raise KinokoAPIError(f"网络错误: {e.reason}", temporary=True) from None
        except (HTTPException, OSError):
            raise KinokoAPIError("网络请求超时或中断，请稍后重试", temporary=True) from None
        except (ValueError, UnicodeDecodeError):
            raise KinokoAPIError("响应不是有效的 JSON 数据") from None

    # -- 成绩查询 -----------------------------------------------------------
    def scores(self, style: str = "hiroba", recent: bool = False,
               player_id: str | None = None, server: str | None = None) -> dict:
        """style: hiroba | kinoko"""
        path = f"/scores/{style}" + ("/recent" if recent else "")
        return self._get(path, {"player_id": player_id, "server": server})

    def hiroba(self, player_id=None, server=None) -> dict:
        return self.scores("hiroba", player_id=player_id, server=server)

    def hiroba_recent(self, player_id=None, server=None) -> dict:
        return self.scores("hiroba", recent=True, player_id=player_id, server=server)

    def kinoko(self, player_id=None, server=None) -> dict:
        return self.scores("kinoko", player_id=player_id, server=server)

    def kinoko_recent(self, player_id=None, server=None) -> dict:
        return self.scores("kinoko", recent=True, player_id=player_id, server=server)
