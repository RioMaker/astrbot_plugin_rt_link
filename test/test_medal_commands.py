"""以真实的路由与临时数据库验证 QQ 勋章册，禁用网络下载。"""

import asyncio
import base64
import hashlib
import json
import sys
from io import BytesIO
from itertools import combinations
from types import SimpleNamespace

from PIL import Image, ImageChops, ImageStat
from test_command_dispatch import main, mock
from test_sources import setup_services

import medal_art


def test_shortcut_and_rtlink_show_the_same_private_collection(monkeypatch, tmp_path):
    monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _: str(tmp_path))
    monkeypatch.setitem(
        sys.modules,
        "astrbot.api.message_components",
        SimpleNamespace(Image=SimpleNamespace(fromBytes=bytes)),
    )

    async def run():
        plugin = main.RTLinkPlugin(
            mock.Context(), {"chart_library_auto_install": False}
        )
        try:
            plugin._kv["bindings_sakura"] = {"qq": {"player_id": "123"}}
            await plugin.initialize()
            assert (await plugin.service.medals.catalog())[0]["holder_count"] == 1
            group = mock.AstrMessageEvent("qq", False, False, "/勋章")
            private = mock.AstrMessageEvent("qq", True, False, "/rtlink 勋章")
            group.chain_result = private.chain_result = lambda chain: chain[0]
            (png,) = [reply async for reply in plugin.medals_cmd(group)]
            assert [reply async for reply in plugin.rtlink(private)] == [png]
            (detail,) = [r async for r in plugin.medals_cmd(group, "初次连结")]
            assert "初次连结  No.001" in detail
            assert "首次成功绑定" in detail
            with Image.open(BytesIO(png)) as canvas:
                assert canvas.size == (960, 386)
                canvas.verify()
            other = mock.AstrMessageEvent("other", False, False, "/rtlink 勋章")
            (reply,) = [r async for r in plugin.rtlink(other)]
            assert "还没有" in reply
            for args, expected in [("qq", "用法"), ("0", "用法"), ("2", "共 1 页")]:
                (reply,) = [r async for r in plugin.medals_cmd(group, args)]
                assert expected in reply
            await plugin.service.medals.manage({"action": "revoke", "id": "bound"})
            (reply,) = [r async for r in plugin.rtlink(private)]
            assert "还没有" in reply
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_medal_text_fallback_and_paging(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("private/path")

    monkeypatch.setattr(medal_art, "medal_page", fail)
    monkeypatch.setitem(
        sys.modules,
        "astrbot.api.message_components",
        SimpleNamespace(Image=SimpleNamespace(fromBytes=bytes)),
    )

    async def run():
        plugin = object.__new__(main.RTLinkPlugin)
        router, old, new = setup_services(tmp_path, {(1, 4): {"totalNotes": 20}})
        plugin.service = router
        try:
            await router.medals.backfill()
            for i in range(medal_art.PAGE_SIZE):
                result = await router.medals.manage(
                    {
                        "action": "create",
                        "name": "活动 纪念" if i == 2 else f"活动{i}",
                        "description": "",
                        "kind": "event",
                        "icon": "event",
                        "threshold": 0,
                        "enabled": False,
                    }
                )
                await router.medals.manage({"action": "grant", "id": result["id"]})
            event = mock.AstrMessageEvent("qq", False, False, "/rtlink 勋章 2")
            (reply,) = [r async for r in plugin.rtlink(event)]
            assert "第 2 页" in reply and "初次连结" in reply and "No.001" in reply
            assert "活动" not in reply and "private" not in reply
            shortcut = mock.AstrMessageEvent("qq", False, False, "/勋章")
            (first,) = [r async for r in plugin.medals_cmd(shortcut)]
            assert first.index("活动15") < first.index("活动0")
            assert "初次连结" not in first and first.count("No.001") == 16
            event = mock.AstrMessageEvent("qq", False, False, "/rtlink 勋章 活动1")
            (detail,) = [r async for r in plugin.rtlink(event)]
            assert "活动1  No.001" in detail and "活动10" not in detail
            shortcut = mock.AstrMessageEvent("qq", False, False, "/勋章 活动 纪念")
            (reply,) = [r async for r in plugin.medals_cmd(shortcut, "活动")]
            assert "活动 纪念  No.001" in reply
            assert new.calls == old.calls == 0
        finally:
            for service in router.services.values():
                service.db.close()

    asyncio.run(run())


def test_active_medal_art_matches_versioned_reference():
    root = medal_art.REFERENCE
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["active"] == medal_art.ACTIVE_ART
    assets = {entry["file"]: entry for entry in manifest["assets"]}
    for name in ("blank.png", "bound.png"):
        key = f"{medal_art.ACTIVE_ART}/{name}"
        file = root / key
        assert hashlib.sha256(file.read_bytes()).hexdigest() == assets[key]["sha256"]
        with Image.open(file) as image:
            assert image.mode == "RGBA" and image.size == (1254, 1254)
            assert image.getchannel("A").getbbox() == (80, 80, 1174, 1174)


def test_toss_animations_end_with_distinct_medal_faces():
    faces = []
    for icon in medal_art.ART:
        gif = medal_art.render_animation(icon, medal_art.TOSS_TEMPLATE)
        with Image.open(BytesIO(gif)) as image:
            assert image.format == "GIF" and image.is_animated
            assert image.size == (224, 224)
            image.seek(image.n_frames - 1)
            faces.append(image.convert("L").crop((55, 65, 165, 165)))
    # Shared backs can have small palette differences. The central emblems differ visibly.
    for first, second in combinations(faces, 2):
        assert ImageStat.Stat(ImageChops.difference(first, second)).mean[0] > 10


def test_offline_art_and_beijing_date():
    choices = medal_art.art_choices()
    assert len({art["image"] for art in choices}) == 4
    for art in choices:
        prefix, data = art["image"].split(",")
        assert prefix == "data:image/png;base64"
        with Image.open(BytesIO(base64.b64decode(data))) as icon:
            assert icon.mode == "RGBA" and icon.size == (112, 112)
            assert icon.getpixel((0, 0))[3] == 0
    items = [
        {
            "kind": key,
            "icon": key,
            "name": "测试",
            "serial": 1000,
            "description": "样例",
            "threshold": 1,
            "awarded_at": "2026-12-07T16:00:00+00:00",
        }
        for key in medal_art.ART
    ]
    assert "2026.12.08" in medal_art.medal_text(items)
    assert "No.1000" in medal_art.medal_text(items)
    assert medal_art.medal_page(items).startswith(b"\x89PNG")


def test_many_medals_render_one_bounded_page_at_a_time():
    awards = [
        {
            "name": "超长活动名" * 6,
            "icon": "event",
            "kind": "event",
            "threshold": 0,
            "description": "",
            "serial": n,
            "awarded_at": "2026-12-08T00:00:00+00:00",
        }
        for n in range(1, 102)
    ]
    for page, rows in [(1, 4), (7, 2)]:
        with Image.open(BytesIO(medal_art.medal_page(awards, page))) as wall:
            assert wall.size == (1120, 254 + 324 * rows)
    assert "No.101" in medal_art.medal_text(awards)
    assert "No.001" in medal_art.medal_text(awards, 7)
