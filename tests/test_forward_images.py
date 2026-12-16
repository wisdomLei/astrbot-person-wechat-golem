"""合并转发记录图片：解析、下载、上限与「先转发再引用」回查。

所有下载都注入假客户端，不访问网络；CDN id/key 全部是合成的十六进制串。
重点覆盖线上实测形态：``dataitem datatype=2`` 里只有
``cdndataurl``/``cdndatakey`` + ``cdnthumburl``/``cdnthumbkey``。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from astrbot.api.message_components import Image, Plain, Reply  # noqa: E402
from PIL import Image as PILImage  # noqa: E402

from plugins.wechat_golem.golem_forward_images import (  # noqa: E402
    ForwardImageIndex,
)
from plugins.wechat_golem.golem_inbound_media import (  # noqa: E402
    DEFAULT_FORWARD_RECORD_MAX_IMAGES,
    MAX_FORWARD_IMAGE_BYTES,
    InboundMediaService,
    build_rich_message,
    parse_forward_record,
    render_forward_record,
)
from plugins.wechat_golem.golem_mapper import parse_inbound  # noqa: E402
from plugins.wechat_golem.golem_recall import scope_dir_name  # noqa: E402

SCOPE = "astrbot:GroupMessage:123@chatroom"

# 合成的 194 位 cdn id（16 进制）与 32 位 key。
FILE_A = "a1" * 97
FILE_B = "b2" * 97
FILE_C = "c3" * 97
THUMB_A = "d4" * 97
THUMB_B = "e5" * 97
KEY_A = "0a" * 16
KEY_B = "1b" * 16
KEY_C = "2c" * 16


def _encode_image(fmt: str = "PNG", size: tuple[int, int] = (8, 8)) -> bytes:
    image = PILImage.new("RGB", size)
    pixels = image.load()
    assert pixels is not None
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = ((x * 37) % 256, (y * 53) % 256, ((x + y) * 29) % 256)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


PNG = _encode_image()


class FakeClient:
    """可配置的下载替身；按 file_id 返回不同图片，并遵守 max_bytes。"""

    def __init__(
        self,
        *,
        fail: bool = False,
        payloads: dict[str, bytes] | None = None,
        external: bytes | None = None,
        enforce_max_bytes: bool = True,
    ) -> None:
        self.fail = fail
        self.payloads = payloads or {}
        self.external = external
        self.enforce_max_bytes = enforce_max_bytes
        self.calls: list[tuple[str, tuple, dict]] = []

    async def download_cdn_media(
        self, kind, file_id, key, *, name="", max_bytes=None
    ):
        self.calls.append(("cdn", (kind, file_id, key), {"max_bytes": max_bytes}))
        if self.fail:
            raise RuntimeError("cdn download failed")
        data = self.payloads.get(file_id, PNG)
        if self.enforce_max_bytes and max_bytes is not None and len(data) > max_bytes:
            raise RuntimeError("downloaded image is too large")
        return data, "image/png"

    async def download_external(self, url, *, max_bytes=None, timeout=60.0):
        self.calls.append(("external", (url,), {"max_bytes": max_bytes}))
        if self.fail or self.external is None:
            raise RuntimeError("external download failed")
        data = self.external
        if self.enforce_max_bytes and max_bytes is not None and len(data) > max_bytes:
            raise RuntimeError("downloaded image is too large")
        return data, "image/png"

    async def download_message_image(
        self, message_id, new_id, sender, size, *, max_bytes=None
    ):
        self.calls.append(
            ("message", (message_id, new_id, sender, size), {"max_bytes": max_bytes})
        )
        raise RuntimeError("record images must never use the message download API")


def image_item(
    *,
    file_id: str = FILE_A,
    key: str = KEY_A,
    thumb_id: str = THUMB_A,
    thumb_key: str = KEY_B,
    sender: str = "乙",
    time_text: str = "2026-11-23 19:56:02",
    size: int = 4096,
) -> str:
    """线上实测的图片条目形态：只有 data/thumb 两对 id+key。"""
    return (
        '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
        f"<sourcename>{sender}</sourcename><sourcetime>{time_text}</sourcetime>"
        f"<cdndataurl>{file_id}</cdndataurl><cdndatakey>{key}</cdndatakey>"
        f"<cdnthumburl>{thumb_id}</cdnthumburl><cdnthumbkey>{thumb_key}</cdnthumbkey>"
        f"<datasize>{size}</datasize><datafmt>jpg</datafmt></dataitem>"
    )


def text_item(text: str, *, sender: str = "甲", time_text: str = "2026-11-23 19:55:31") -> str:
    return (
        '<dataitem datatype="1">'
        f"<datadesc>{text}</datadesc><sourcename>{sender}</sourcename>"
        f"<sourcetime>{time_text}</sourcetime></dataitem>"
    )


def record_xml(items: str, *, count: int | None = None, title: str = "群聊的聊天记录") -> str:
    return (
        "<msg><appmsg>"
        f"<title>{title}</title><des>预览</des><type>19</type>"
        "<recorditem><recordinfo>"
        f"<title>{title}</title><datalist count=\"{count or 0}\">{items}</datalist>"
        "</recordinfo></recorditem></appmsg></msg>"
    )


def forward_raw(
    *,
    new_id: int = 2019,
    core_id: int = 1019,
    room_id: str = "123@chatroom",
    content: str | None = None,
    body: str | None = None,
) -> dict:
    raw = {
        "sender": {"value": "wxid_sender"},
        "receiver": {"value": "wxid_bot"},
        "create_time": 1700000000,
        "id": core_id,
        "new_id": new_id,
        "type": 49,
        "content": {"value": content if content is not None else f"wxid_sender:\n{body}"},
    }
    if room_id:
        raw["room_id"] = room_id
        raw["room_name"] = "测试群"
    return raw


def quoted_forward_raw(
    *,
    svrid: str = "2019",
    newid: str = "2019",
    outer_title: str = "这啥",
    inner: str | None = None,
) -> dict:
    """引用一条合并转发：默认 refermsg 里只有空 recorditem 和标题。"""
    body = inner or (
        "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
        "<recorditem></recorditem></appmsg></msg>"
    )
    escaped = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    refer = (
        "<refermsg><type>49</type>"
        f"<svrid>{svrid}</svrid><newid>{newid}</newid>"
        "<displayname>甲</displayname><chatusr>wxid_sender</chatusr>"
        f"<content>{escaped}</content></refermsg>"
    )
    return forward_raw(
        new_id=71,
        core_id=70,
        content=(
            "wxid_sender:\n<msg><appmsg>"
            f"<title>{outer_title}</title><type>57</type>{refer}"
            "</appmsg></msg>"
        ),
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-forward-images-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "inbound"

    def service(self, client) -> InboundMediaService:
        return InboundMediaService(
            client,
            adapter_id="test",
            root=self.root,
            cache_max_bytes=8 * 1024 * 1024,
            cache_ttl_s=3600,
            forward_index_root=self.root.parent / "forward_records",
        )

    def build(
        self,
        raw: dict,
        client=None,
        *,
        service: InboundMediaService | None = None,
        **kwargs,
    ):
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=service or self.service(client or FakeClient()),
                **kwargs,
            )
        )

    def index_file(self, scope: str = SCOPE) -> Path:
        name = scope_dir_name(scope)
        assert name is not None
        return self.root.parent / "forward_records" / f"{name}.json"


class ForwardRecordImageParseTests(unittest.TestCase):
    """各历史形态的图片条目都应解析成可下载的 MediaSpec。"""

    def parse_images(self, item_xml: str):
        record = parse_forward_record(record_xml(item_xml, count=1))
        assert record is not None
        return record.images()

    def test_data_and_thumb_pair(self) -> None:
        images = self.parse_images(image_item())
        self.assertEqual(len(images), 1)
        spec = images[0]
        self.assertTrue(spec.from_record)
        self.assertEqual(spec.file_id, FILE_A)
        self.assertEqual(spec.key, KEY_A)
        self.assertEqual(spec.alt_file_id, THUMB_A)
        self.assertEqual(spec.alt_key, KEY_B)
        self.assertEqual(spec.size, 4096)
        # 记录条目没有消息身份，绝不能走当前消息的取图接口。
        self.assertEqual((spec.message_id, spec.new_id), (0, 0))

    def test_big_and_mid_pairs_with_shared_aeskey(self) -> None:
        item = (
            '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            f"<cdnbigimgurl>{FILE_A}</cdnbigimgurl><cdnbigimgaeskey>{KEY_A}</cdnbigimgaeskey>"
            f"<cdnmidimgurl>{FILE_B}</cdnmidimgurl><cdnmidimgaeskey>{KEY_B}</cdnmidimgaeskey>"
            f"<aeskey>{KEY_C}</aeskey><cdnbigimgsize>2048</cdnbigimgsize>"
            "</dataitem>"
        )
        spec = self.parse_images(item)[0]
        self.assertEqual((spec.file_id, spec.key), (FILE_A, KEY_A))
        self.assertEqual((spec.mid_file_id, spec.mid_key), (FILE_B, KEY_B))
        self.assertEqual(spec.size, 2048)

    def test_group_fields(self) -> None:
        item = (
            '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            "<group>"
            f"<fileid>{FILE_A}</fileid><midfileid>{FILE_B}</midfileid>"
            f"<thumbfileid>{THUMB_A}</thumbfileid><key>{KEY_A}</key>"
            "<filesize>777</filesize>"
            "</group></dataitem>"
        )
        spec = self.parse_images(item)[0]
        self.assertEqual((spec.file_id, spec.key), (FILE_A, KEY_A))
        self.assertEqual((spec.mid_file_id, spec.mid_key), (FILE_B, KEY_A))
        self.assertEqual((spec.alt_file_id, spec.alt_key), (THUMB_A, KEY_A))
        self.assertEqual(spec.size, 777)

    def test_nested_img_element(self) -> None:
        item = (
            '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            f'<img cdnbigimgurl="{FILE_A}" aeskey="{KEY_A}" length="999"'
            f' cdnthumburl="{THUMB_A}" cdnthumbkey="{KEY_B}"/>'
            "</dataitem>"
        )
        spec = self.parse_images(item)[0]
        self.assertEqual((spec.file_id, spec.key), (FILE_A, KEY_A))
        self.assertEqual((spec.alt_file_id, spec.alt_key), (THUMB_A, KEY_B))

    def test_http_url_only(self) -> None:
        item = (
            '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            "<cdnbigimgurl>https://cdn.example.com/record-image.jpg</cdnbigimgurl>"
            "<length>123</length></dataitem>"
        )
        spec = self.parse_images(item)[0]
        self.assertEqual(spec.url, "https://cdn.example.com/record-image.jpg")
        self.assertEqual(spec.file_id, "")
        self.assertEqual(spec.size, 123)

    def test_missing_download_fields_is_skipped(self) -> None:
        record = parse_forward_record(
            record_xml('<dataitem datatype="2"><datadesc>[图片]</datadesc></dataitem>', count=1)
        )
        assert record is not None
        self.assertEqual(record.images(), ())
        self.assertEqual(record.items[0].text, "[图片]")

    def test_render_keeps_placeholders_in_position(self) -> None:
        items = (
            text_item("你好")
            + image_item()
            + text_item("看这张")
            + image_item(file_id=FILE_B, key=KEY_B, thumb_id=THUMB_B, thumb_key=KEY_C)
        )
        xml = record_xml(items, count=4)
        record = parse_forward_record(xml)
        assert record is not None
        lines = render_forward_record(record).splitlines()
        self.assertEqual(len(record.images()), 2)
        self.assertEqual(
            [line.split("] ", 1)[-1] for line in lines],
            ["你好", "[图片]", "看这张", "[图片]"],
        )

    def test_nested_record_images_follow_parent_order(self) -> None:
        nested_info = (
            "<recordinfo><title>子记录</title><datalist count=\"1\">"
            '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            "<sourcename>子乙</sourcename><sourcetime>2026-11-23 19:57:00</sourcetime>"
            f"<cdndataurl>{FILE_C}</cdndataurl><cdndatakey>{KEY_C}</cdndatakey>"
            "</dataitem></datalist></recordinfo>"
        )
        nested_item = (
            '<dataitem datatype="1"><datadesc>嵌套</datadesc>'
            "<sourcename>甲</sourcename><sourcetime>2026-11-23 19:56:00</sourcetime>"
            f"{nested_info}</dataitem>"
        )
        record = parse_forward_record(record_xml(image_item() + nested_item, count=2))
        assert record is not None
        self.assertIsNotNone(record.items[1].nested)
        self.assertEqual(
            [spec.file_id for spec in record.images()],
            [FILE_A, FILE_C],
        )

    def test_same_image_appearing_twice_is_deduped(self) -> None:
        xml = record_xml(image_item() + image_item(), count=2)
        record = parse_forward_record(xml)
        assert record is not None
        self.assertEqual(len(record.images()), 1)


class ForwardRecordImageDownloadTests(_Base):
    def test_success_attaches_images_in_record_order(self) -> None:
        items = text_item("你好") + image_item() + text_item("看这张") + image_item(
            file_id=FILE_B, key=KEY_B, thumb_id=THUMB_B, thumb_key=KEY_C
        )
        client = FakeClient()
        message = self.build(forward_raw(body=record_xml(items, count=4)), client)
        assert message is not None
        # 文本占位不动
        self.assertIn("- [乙 19:56] [图片]", message.message_str)
        self.assertEqual(message.message_str.count("[图片]"), 2)
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 2)
        for image in images:
            self.assertEqual(Path(image.path).read_bytes(), PNG)
        cdn_ids = [call[1][1] for call in client.calls if call[0] == "cdn"]
        self.assertEqual(cdn_ids, [FILE_A, FILE_B])
        # 图片挂在正文之后，正文 Plain 仍然存在。
        self.assertIsInstance(message.message[0], Plain)

    def test_index_is_written_with_text_and_metadata(self) -> None:
        message = self.build(
            forward_raw(body=record_xml(text_item("你好") + image_item(), count=2)),
            FakeClient(),
        )
        assert message is not None
        payload = json.loads(self.index_file().read_text(encoding="utf-8"))
        entry = payload["entries"]["2019"]
        self.assertEqual(entry["ids"], ["2019", "1019"])
        self.assertIn("群聊的聊天记录", entry["text"])
        self.assertEqual(len(entry["images"]), 1)
        self.assertEqual(entry["images"][0]["file_id"], FILE_A)
        self.assertTrue(Path(entry["images"][0]["local_path"]).is_file())

    def test_download_failure_keeps_placeholder_and_warns(self) -> None:
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warn:
            message = self.build(
                forward_raw(body=record_xml(image_item(), count=1)),
                FakeClient(fail=True),
            )
        assert message is not None
        self.assertEqual(message.message_str, "[聊天记录] 群聊的聊天记录\n- [乙 19:56] [图片]")
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        self.assertTrue(
            any("forward record image" in str(call.args[0]) for call in warn.call_args_list)
        )
        # 下载失败也要把元数据写进索引，引用时可以再试一次。
        payload = json.loads(self.index_file().read_text(encoding="utf-8"))
        self.assertEqual(len(payload["entries"]["2019"]["images"]), 1)

    def test_oversize_image_keeps_placeholder_and_warns(self) -> None:
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.MAX_FORWARD_IMAGE_BYTES",
            len(PNG) - 1,
        ), unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warn:
            message = self.build(
                forward_raw(body=record_xml(image_item(), count=1)),
                FakeClient(),
            )
        assert message is not None
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        self.assertIn("[图片]", message.message_str)
        self.assertTrue(warn.called)

    def test_max_images_limit_truncates_and_warns(self) -> None:
        items = (
            image_item()
            + image_item(file_id=FILE_B, key=KEY_B, thumb_id=THUMB_B, thumb_key=KEY_C)
            + image_item(file_id=FILE_C, key=KEY_C, thumb_id=THUMB_A, thumb_key=KEY_A)
        )
        client = FakeClient()
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warn:
            message = self.build(
                forward_raw(body=record_xml(items, count=3)),
                client,
                forward_record_max_images=2,
            )
        assert message is not None
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 2)
        cdn_ids = [call[1][1] for call in client.calls if call[0] == "cdn"]
        self.assertEqual(cdn_ids, [FILE_A, FILE_B])
        self.assertTrue(
            any(
                "only the first" in (call.args[0] % call.args[1:])
                for call in warn.call_args_list
            )
        )
        # 上限之外的图片在正文里仍然是占位
        self.assertEqual(message.message_str.count("[图片]"), 3)

    def test_max_images_zero_disables_downloads_but_keeps_text_index(self) -> None:
        client = FakeClient()
        message = self.build(
            forward_raw(body=record_xml(image_item(), count=1)),
            client,
            forward_record_max_images=0,
        )
        assert message is not None
        self.assertEqual(client.calls, [])
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        # 不下载图片不等于不建索引：正文仍要能被引用回查。
        payload = json.loads(self.index_file().read_text(encoding="utf-8"))
        entry = payload["entries"]["2019"]
        self.assertIn("群聊的聊天记录", entry["text"])
        self.assertEqual(entry["images"], [])

    def test_download_images_off_skips_record_images(self) -> None:
        client = FakeClient()
        message = self.build(
            forward_raw(body=record_xml(image_item(), count=1)),
            client,
            download_images=False,
        )
        assert message is not None
        self.assertEqual(client.calls, [])
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        self.assertIn("[图片]", message.message_str)

    def test_text_only_record_is_indexed_for_quote_lookup(self) -> None:
        client = FakeClient()
        message = self.build(
            forward_raw(
                body=record_xml(
                    text_item("你好") + text_item("没事", sender="乙"),
                    count=2,
                )
            ),
            client,
        )
        assert message is not None
        self.assertEqual(client.calls, [])
        self.assertEqual(
            message.message_str,
            "[聊天记录] 群聊的聊天记录\n- [甲 19:55] 你好\n- [乙 19:55] 没事",
        )
        payload = json.loads(self.index_file().read_text(encoding="utf-8"))
        entry = payload["entries"]["2019"]
        self.assertIn("没事", entry["text"])
        self.assertEqual(entry["images"], [])


class ForwardImageIndexTests(unittest.TestCase):
    """索引本身的 TTL、条数与损坏容错。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-forward-index-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def make_index(self, **kwargs) -> ForwardImageIndex:
        return ForwardImageIndex(self.root, **kwargs)

    def payload(self, file_id: str = FILE_A) -> dict:
        return {"file_id": file_id, "key": KEY_A, "size": 10}

    def test_record_and_lookup_by_any_candidate_id(self) -> None:
        index = self.make_index()
        self.assertTrue(
            index.record(
                SCOPE,
                ["2019", "1019"],
                text="[聊天记录] 记录\n- [甲] [图片]",
                images=[self.payload()],
            )
        )
        for target in ("2019", "1019"):
            entry = index.lookup([target], SCOPE)
            assert entry is not None, target
            self.assertEqual(entry.message_id, "2019")
            self.assertEqual(entry.ids, ("2019", "1019"))
            self.assertIn("[图片]", entry.text)
            self.assertEqual(entry.images[0]["file_id"], FILE_A)

    def test_rerecord_replaces_duplicate(self) -> None:
        index = self.make_index()
        index.record(SCOPE, ["2019"], text="第一版", images=[self.payload()])
        index.record(SCOPE, ["2019"], text="第二版", images=[self.payload(FILE_B)])
        raw = json.loads((self.root / f"{scope_dir_name(SCOPE)}.json").read_text("utf-8"))
        self.assertEqual(len(raw["entries"]), 1)
        entry = index.lookup(["2019"], SCOPE)
        assert entry is not None
        self.assertEqual(entry.text, "第二版")

    def test_ttl_expiry(self) -> None:
        index = self.make_index(ttl_s=60, clock=lambda: 1000.0)
        index.record(SCOPE, ["2019"], text="旧", images=[self.payload()], timestamp=1000.0)
        self.assertIsNotNone(index.lookup(["2019"], SCOPE, now=1030.0))
        self.assertIsNone(index.lookup(["2019"], SCOPE, now=2000.0))

    def test_entry_limit_evicts_oldest(self) -> None:
        index = self.make_index(max_entries=2)
        for offset, message_id in enumerate(("1", "2", "3")):
            index.record(
                SCOPE,
                [message_id],
                text=message_id,
                images=[self.payload()],
                timestamp=1000.0 + offset,
            )
        self.assertIsNone(index.lookup(["1"], SCOPE, now=1000.0 + offset))
        self.assertIsNotNone(index.lookup(["2"], SCOPE, now=1000.0 + offset))
        self.assertIsNotNone(index.lookup(["3"], SCOPE, now=1000.0 + offset))

    def test_image_limit_per_entry(self) -> None:
        index = self.make_index()
        index.record(
            SCOPE,
            ["2019"],
            text="多图",
            images=[self.payload(str(i)) for i in range(40)],
        )
        entry = index.lookup(["2019"], SCOPE)
        assert entry is not None
        self.assertEqual(len(entry.images), 20)

    def test_corrupt_file_is_ignored(self) -> None:
        path = self.root / f"{scope_dir_name(SCOPE)}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        index = self.make_index()
        self.assertIsNone(index.lookup(["2019"], SCOPE))
        # 写入时能覆盖坏文件。
        self.assertTrue(index.record(SCOPE, ["2019"], text="新", images=[self.payload()]))
        self.assertIsNotNone(index.lookup(["2019"], SCOPE))

    def test_cross_scope_fallback(self) -> None:
        index = self.make_index()
        other_scope = "astrbot:FriendMessage:wxid_other"
        index.record(other_scope, ["777"], text="跨会话", images=[self.payload()])
        entry = index.lookup(["777"], SCOPE)
        assert entry is not None
        self.assertEqual(entry.text, "跨会话")

    def test_empty_scope_or_ids_are_rejected(self) -> None:
        index = self.make_index()
        self.assertFalse(index.record("", ["2019"], text="x"))
        self.assertFalse(index.record(SCOPE, [], text="x"))
        self.assertIsNone(index.lookup([], SCOPE))

    def test_storage_cap_drops_oldest(self) -> None:
        index = self.make_index(max_bytes=4096, max_entries=200)
        hit = False
        for offset in range(30):
            ok = index.record(
                SCOPE,
                [str(1000 + offset)],
                text="长" * 200,
                images=[self.payload()],
                timestamp=1000.0 + offset,
            )
            hit = hit or ok
        self.assertTrue(hit)
        path = self.root / f"{scope_dir_name(SCOPE)}.json"
        self.assertLessEqual(path.stat().st_size, 4096)


class QuotedForwardImageTests(_Base):
    """线上核心场景：先转发，再引用它 @bot。"""

    def forward_then_quote(
        self,
        *,
        client=None,
        quote_client=None,
        **quote_kwargs,
    ):
        client = client or FakeClient()
        forward = self.build(
            forward_raw(
                body=record_xml(text_item("你好") + image_item(), count=2)
            ),
            service=self.service(client),
        )
        assert forward is not None
        quote_message = self.build(
            quoted_forward_raw(),
            service=self.service(quote_client or FakeClient()),
            **quote_kwargs,
        )
        assert quote_message is not None
        return forward, quote_message

    def test_quote_recovers_text_and_images_from_index(self) -> None:
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record"
        ) as lookup:
            forward, quote = self.forward_then_quote()
        lookup.assert_not_called()
        self.assertIn("- [甲 19:55] 你好", quote.quoted_text)
        self.assertIn("- [乙 19:56] [图片]", quote.quoted_text)
        self.assertEqual(quote.quoted_media_kind, "app")
        self.assertEqual(quote.quoted_media_state, "fetched")
        reply = quote.message[0]
        self.assertIsInstance(reply, Reply)
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        # 转发入站时已把图片落盘，引用时直接复用，不再请求 CDN。
        self.assertEqual(Path(images[0].path).read_bytes(), PNG)

    def test_quote_reuses_downloaded_file_without_new_requests(self) -> None:
        quote_client = FakeClient()
        _, quote = self.forward_then_quote(quote_client=quote_client)
        self.assertEqual(quote_client.calls, [])

    def test_quote_redownloads_when_local_file_gone(self) -> None:
        forward, _ = self.forward_then_quote()
        # 删掉转发入站时落盘的图片，模拟媒体缓存被清理。
        for image in [item for item in forward.message if isinstance(item, Image)]:
            Path(image.path).unlink()
        quote_client = FakeClient()
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record"
        ):
            quote = self.build(
                quoted_forward_raw(),
                service=self.service(quote_client),
            )
        assert quote is not None
        self.assertEqual(quote.quoted_media_state, "fetched")
        self.assertEqual([call[1][1] for call in quote_client.calls], [FILE_A])

    def test_quote_index_miss_falls_back_to_memory_person_text(self) -> None:
        full_text = "[聊天记录] 群聊的聊天记录\n- [甲 19:55] 更早的转发"
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record",
            return_value={"message_id": "2019", "text": full_text},
        ) as lookup:
            message = self.build(quoted_forward_raw(), FakeClient())
        lookup.assert_called_once()
        assert message is not None
        self.assertEqual(message.quoted_text, full_text)
        self.assertEqual(message.quoted_media_state, "none")
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))

    def test_quote_copy_with_items_but_no_cdn_still_gets_index_images(self) -> None:
        forward = self.build(
            forward_raw(body=record_xml(text_item("你好") + image_item(), count=2)),
            FakeClient(),
        )
        assert forward is not None
        copy_items = (
            text_item("副本正文")
            + '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
            "<sourcename>乙</sourcename></dataitem>"
        )
        copy = (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
            f"<recorditem><recordinfo><title>群聊的聊天记录</title>"
            f'<datalist count="2">{copy_items}</datalist>'
            "</recordinfo></recorditem></appmsg></msg>"
        )
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record"
        ) as lookup:
            quote = self.build(
                quoted_forward_raw(inner=copy),
                service=self.service(FakeClient()),
            )
        lookup.assert_not_called()
        assert quote is not None
        # 引用副本已有条目文本：沿用副本文本，不被索引文本覆盖。
        self.assertIn("副本正文", quote.quoted_text)
        self.assertNotIn("你好", quote.quoted_text)
        self.assertEqual(quote.quoted_media_state, "fetched")
        reply = quote.message[0]
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)

    def test_quote_with_download_images_off_skips_images(self) -> None:
        quote_client = FakeClient()
        self.forward_then_quote(quote_client=quote_client)
        quote_client.calls.clear()
        quote = self.build(
            quoted_forward_raw(),
            service=self.service(quote_client),
            download_images=False,
        )
        assert quote is not None
        self.assertEqual(quote_client.calls, [])
        self.assertEqual(quote.quoted_media_state, "skipped")
        self.assertIn("- [甲 19:55] 你好", quote.quoted_text)
        reply = quote.message[0]
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))

    def test_quote_media_failure_keeps_text(self) -> None:
        forward = self.build(
            forward_raw(body=record_xml(image_item(), count=1)),
            FakeClient(),
        )
        assert forward is not None
        # 删掉本地文件并让下载失败：引用仍有文本，只是没有图。
        for image in [item for item in forward.message if isinstance(item, Image)]:
            Path(image.path).unlink()
        quote = self.build(
            quoted_forward_raw(),
            service=self.service(FakeClient(fail=True)),
        )
        assert quote is not None
        self.assertEqual(quote.quoted_media_state, "failed")
        self.assertIn("[聊天记录] 群聊的聊天记录", quote.quoted_text)
        self.assertIn("[图片]", quote.quoted_text)

    def test_forward_and_quote_in_different_scope_falls_back(self) -> None:
        service = self.service(FakeClient())
        forward = self.build(
            forward_raw(body=record_xml(image_item(), count=1)),
            service=service,
        )
        assert forward is not None
        raw = quoted_forward_raw()
        raw["room_id"] = "456@chatroom"
        raw["room_name"] = "另一个群"
        quote = self.build(raw, service=service)
        assert quote is not None
        self.assertIn("[图片]", quote.quoted_text)
        self.assertEqual(quote.quoted_media_state, "fetched")


class ForwardIndexArchiveRootTests(unittest.TestCase):
    """独立安装写适配器自己的目录；装了 message_archive 才写归档目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-forward-archive-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.old_root = os.environ.get("ASTRBOT_ROOT")
        os.environ["ASTRBOT_ROOT"] = str(self.base)

    def tearDown(self) -> None:
        if self.old_root is None:
            os.environ.pop("ASTRBOT_ROOT", None)
        else:
            os.environ["ASTRBOT_ROOT"] = self.old_root

    def plugin_data(self) -> Path:
        return self.base / "data" / "plugin_data"

    def default_service(self) -> InboundMediaService:
        return InboundMediaService(
            FakeClient(),
            adapter_id="test",
            cache_max_bytes=1024 * 1024,
            cache_ttl_s=3600,
        )

    def test_standalone_without_archive_writes_own_forward_records(self) -> None:
        from plugins.wechat_golem.golem_recall import (
            archive_forward_records_root,
            legacy_forward_records_root,
        )

        self.assertIsNone(archive_forward_records_root())
        legacy_root = legacy_forward_records_root()
        assert legacy_root is not None
        self.assertEqual(
            legacy_root.resolve(),
            (self.plugin_data() / "wechat_golem" / "forward_records").resolve(),
        )

        service = self.default_service()
        self.assertEqual(
            service.forward_index.root.resolve(),
            legacy_root.resolve(),
        )
        self.assertEqual(service.forward_index.fallback_roots, [])
        self.assertTrue(
            service.forward_index.record(
                SCOPE,
                ["2019", "1019"],
                text="独立安装写入",
                images=[{"file_id": FILE_A, "key": KEY_A, "size": 10}],
            )
        )
        legacy_file = legacy_root / f"{scope_dir_name(SCOPE)}.json"
        self.assertTrue(legacy_file.is_file())
        # 未安装归档插件时绝不能替它建出空的 plugin_data/message_archive/。
        self.assertFalse((self.plugin_data() / "message_archive").exists())
        hit = service.forward_index.lookup(["2019"], SCOPE)
        assert hit is not None
        self.assertEqual(hit.text, "独立安装写入")

    def test_archive_present_writes_archive_and_reads_legacy_fallback(self) -> None:
        from plugins.wechat_golem.golem_recall import (
            archive_forward_records_root,
            legacy_forward_records_root,
        )

        archive_plugin_data = self.plugin_data() / "message_archive"
        archive_plugin_data.mkdir(parents=True)
        archive_root = archive_forward_records_root()
        assert archive_root is not None
        self.assertEqual(
            archive_root.resolve(),
            (archive_plugin_data / "forward_records").resolve(),
        )
        legacy_root = legacy_forward_records_root()
        assert legacy_root is not None

        # 旧目录里预先有一条数据；默认服务能回退读到旧目录。
        legacy_root.mkdir(parents=True, exist_ok=True)
        legacy_index = ForwardImageIndex(legacy_root)
        self.assertTrue(
            legacy_index.record(
                SCOPE,
                ["legacy-1"],
                text="旧索引文本",
                images=[{"file_id": FILE_A, "key": KEY_A, "size": 10}],
            )
        )

        service = self.default_service()
        self.assertEqual(
            service.forward_index.root.resolve(), archive_root.resolve()
        )
        self.assertEqual(
            [item.resolve() for item in service.forward_index.fallback_roots],
            [legacy_root.resolve()],
        )
        hit = service.forward_index.lookup(["legacy-1"], SCOPE)
        assert hit is not None
        self.assertEqual(hit.text, "旧索引文本")

        # 新写入落到归档目录；归档命中优先于旧目录。
        self.assertTrue(
            service.forward_index.record(
                SCOPE,
                ["2019", "1019"],
                text="归档索引文本",
                images=[{"file_id": FILE_B, "key": KEY_B, "size": 20}],
            )
        )
        archived_file = archive_root / f"{scope_dir_name(SCOPE)}.json"
        self.assertTrue(archived_file.is_file())
        hit = service.forward_index.lookup(["2019"], SCOPE)
        assert hit is not None
        self.assertEqual(hit.text, "归档索引文本")

    def test_archive_config_data_dir_override_is_followed(self) -> None:
        from plugins.wechat_golem.golem_recall import archive_forward_records_root

        archive_plugin_data = self.plugin_data() / "message_archive"
        archive_plugin_data.mkdir(parents=True)
        config_dir = self.base / "data" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "message_archive_config.json").write_text(
            json.dumps({"data_dir": "store"}, ensure_ascii=False),
            encoding="utf-8",
        )
        root = archive_forward_records_root()
        assert root is not None
        self.assertEqual(
            root.resolve(),
            (archive_plugin_data / "store" / "forward_records").resolve(),
        )

    def test_archive_absolute_data_dir_existing_counts_as_installed(self) -> None:
        from plugins.wechat_golem.golem_recall import archive_forward_records_root

        external = self.base / "external_archive"
        external.mkdir(parents=True)
        config_dir = self.base / "data" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "message_archive_config.json").write_text(
            json.dumps({"data_dir": str(external)}, ensure_ascii=False),
            encoding="utf-8",
        )
        root = archive_forward_records_root()
        assert root is not None
        self.assertEqual(
            root.resolve(),
            (external / "forward_records").resolve(),
        )

    def test_config_without_installed_plugin_stays_standalone(self) -> None:
        from plugins.wechat_golem.golem_recall import archive_forward_records_root

        config_dir = self.base / "data" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "message_archive_config.json").write_text(
            json.dumps({"data_dir": "store"}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertIsNone(archive_forward_records_root())
        service = self.default_service()
        self.assertEqual(
            service.forward_index.root.resolve(),
            (
                self.plugin_data() / "wechat_golem" / "forward_records"
            ).resolve(),
        )

    def test_archive_write_failure_falls_back_to_legacy_without_temp_left(self) -> None:
        archive_plugin_data = self.plugin_data() / "message_archive"
        archive_plugin_data.mkdir(parents=True)
        service = self.default_service()
        archive_root = service.forward_index.root
        legacy_root = service.forward_index.fallback_roots[0]
        real_replace = os.replace

        def flaky_replace(src, dst):
            if Path(dst).resolve().is_relative_to(archive_root.resolve()):
                raise OSError("archive dir is read-only")
            return real_replace(src, dst)

        with unittest.mock.patch(
            "plugins.wechat_golem.golem_forward_images.os.replace",
            side_effect=flaky_replace,
        ):
            self.assertTrue(
                service.forward_index.record(
                    SCOPE,
                    ["2019"],
                    text="回退写入",
                    images=[{"file_id": FILE_A, "key": KEY_A, "size": 10}],
                )
            )
        self.assertTrue(
            (legacy_root / f"{scope_dir_name(SCOPE)}.json").is_file()
        )
        archived_file = archive_root / f"{scope_dir_name(SCOPE)}.json"
        self.assertFalse(archived_file.exists())
        self.assertFalse(list(archive_root.glob("*.tmp")))


class ForwardImageConfigTests(unittest.TestCase):
    def test_default_limit(self) -> None:
        self.assertEqual(DEFAULT_FORWARD_RECORD_MAX_IMAGES, 6)

    def test_single_image_cap_is_under_global_cap(self) -> None:
        self.assertLessEqual(MAX_FORWARD_IMAGE_BYTES, 20 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
