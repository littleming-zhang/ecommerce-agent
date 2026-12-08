"""tests/test_vision.py — 多模态图片凭证上传、魔数安全校验、VLM 提取与双视角集成离线测试。"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agent import handoff, vision
from backend import db
from auth_helpers import make_auth_service, TEST_PASSWORD
from web.server import ChatService, create_server

# 最小合法 PNG / JPEG / WebP 二进制头（>=16 字节）
VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
VALID_JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBP" + b"VP8 \x0c\x00\x00\x00" + b"\x00" * 12


def _to_data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


class _FakeVisionClient:
    def __init__(self, reply_text: str | None = None, should_fail: bool = False) -> None:
        self.reply_text = reply_text or json.dumps(
            {
                "evidence_type": "package_damage",
                "summary": "顺丰外箱右下角明显破损受潮，内盒轻微压痕",
                "visible_order_or_tracking": "ORD-1009",
                "visible_product": "机械键盘外包装",
                "damage_or_defect_detected": True,
                "appears_opened_or_activated": False,
                "suggested_action": "快递破损证据清晰，建议升级人工专员核验理赔",
                "confidence": 0.94,
            },
            ensure_ascii=False,
        )
        self.should_fail = should_fail
        self.calls: list[dict] = []

        outer = self

        class _Completions:
            def create(self, **kwargs):
                outer.calls.append(kwargs)
                if outer.should_fail:
                    raise RuntimeError("vision endpoint timeout")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=outer.reply_text))]
                )

        self.chat = SimpleNamespace(completions=_Completions())


class _FakeChatClient:
    def __init__(self) -> None:
        self.seen_messages: list[list[dict]] = []

        outer = self

        class _Completions:
            def create(self, **kwargs):
                outer.seen_messages.append(kwargs.get("messages", []))
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="已收到您上传的快递破损照片，画面显示外箱破损清晰，我马上为您跟进理赔处理。",
                                tool_calls=None,
                            )
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=120,
                        completion_tokens=32,
                        prompt_tokens_details=SimpleNamespace(cached_tokens=80),
                    ),
                )

        self.chat = SimpleNamespace(completions=_Completions())


class VisionUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_magic_byte_validation_accepts_png_jpg_webp_and_rejects_spoof(self) -> None:
        raw_p, mime_p, ext_p = vision.decode_and_validate_image_data_url(
            _to_data_url(VALID_PNG_BYTES, "image/png")
        )
        self.assertEqual((mime_p, ext_p), ("image/png", "png"))
        self.assertEqual(raw_p, VALID_PNG_BYTES)

        _, mime_j, ext_j = vision.decode_and_validate_image_data_url(
            _to_data_url(VALID_JPG_BYTES, "image/jpeg")
        )
        self.assertEqual((mime_j, ext_j), ("image/jpeg", "jpg"))

        _, mime_w, ext_w = vision.decode_and_validate_image_data_url(
            _to_data_url(VALID_WEBP_BYTES, "image/webp")
        )
        self.assertEqual((mime_w, ext_w), ("image/webp", "webp"))

        # 伪造 MIME：声称 PNG，实际是 HTML/脚本
        spoof_url = _to_data_url(b"<script>alert(1)</script>12345", "image/png")
        with self.assertRaises(ValueError):
            vision.decode_and_validate_image_data_url(spoof_url)

        # 超出 4MB 上限
        oversized = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (vision.MAX_IMAGE_BYTES + 10))
        with self.assertRaises(ValueError):
            vision.decode_and_validate_image_data_url(_to_data_url(oversized, "image/png"))

    def test_vlm_extraction_and_compact_context_without_base64(self) -> None:
        fake_vlm = _FakeVisionClient()
        rec = vision.save_and_analyze_evidence(
            user_id="U001",
            data_url=_to_data_url(VALID_PNG_BYTES, "image/png"),
            note="快递箱都被压烂了",
            db_path=self.db_path,
            vision_client=fake_vlm,
            vision_model="qwen-vl-plus",
        )
        self.assertEqual(rec["vision_mode"], "vlm:qwen-vl-plus")
        self.assertEqual(rec["order_id"], "ORD-1009")
        self.assertTrue(rec["analysis"]["damage_or_defect_detected"])
        self.assertTrue((self.db_path.parent / "uploads" / rec["filename"]).is_file())

        ctx_line = vision.format_evidence_for_context(rec, note="快递箱都被压烂了")
        self.assertIn(rec["evidence_id"], ctx_line)
        self.assertIn("快递破损凭证", ctx_line)
        self.assertNotIn("base64", ctx_line.lower())
        self.assertLess(len(ctx_line), 240)

    def test_offline_or_vlm_failure_gracefully_falls_back(self) -> None:
        # 1) VLM 接口超时失败自动优雅降级
        failing_vlm = _FakeVisionClient(should_fail=True)
        rec1 = vision.save_and_analyze_evidence(
            user_id="U001",
            data_url=_to_data_url(VALID_JPG_BYTES, "image/jpeg"),
            note="订单 ORD-1002 截图",
            db_path=self.db_path,
            vision_client=failing_vlm,
            vision_model="qwen-vl-plus",
        )
        self.assertEqual(rec1["vision_mode"], "fallback")
        self.assertEqual(rec1["order_id"], "ORD-1002")
        self.assertEqual(rec1["analysis"]["evidence_type"], "pending_manual_review")

        # 2) VISION_OFFLINE_ONLY=1 离线模式
        with patch.dict(os.environ, {"VISION_OFFLINE_ONLY": "1"}):
            rec2 = vision.save_and_analyze_evidence(
                user_id="U002",
                data_url=_to_data_url(VALID_WEBP_BYTES, "image/webp"),
                note="",
                db_path=self.db_path,
            )
        self.assertEqual(rec2["vision_mode"], "fallback")
        self.assertEqual(len(vision.list_evidence_uploads(db_path=self.db_path)), 2)


class VisionWebIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offline_embeddings = patch.dict(os.environ, {"EMBEDDING_API_KEY": ""})
        self.offline_embeddings.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "web_vision.db"
        self.chat_client = _FakeChatClient()
        self.vision_client = _FakeVisionClient()
        self.service = ChatService(
            client=self.chat_client,
            model="fake-deepseek",
            db_path=self.db_path,
            vision_client=self.vision_client,
            vision_model="qwen-vl-plus",
        )
        self.server = create_server(self.service, host="127.0.0.1", port=0, auth_service=make_auth_service(self.db_path))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        _, login, self.cookie = self._post('/api/auth/login', {'username': 'U001', 'password': TEST_PASSWORD})
        self.csrf = login['csrf_token']

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.service.close()
        self._tmp.cleanup()
        self.offline_embeddings.stop()

    def _post(self, path: str, body: dict, cookie: str = "") -> tuple[int, dict, str]:
        headers = {"Content-Type": "application/json"}
        if path != '/api/auth/login':
            cookie = cookie or self.cookie
            headers['X-CSRF-Token'] = self.csrf
        if cookie:
            headers["Cookie"] = cookie
        req = Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urlopen(req) as resp:
            set_cookie = resp.headers.get("Set-Cookie", "")
            cookie_val = set_cookie.split(";", 1)[0] if set_cookie else cookie
            return resp.status, json.loads(resp.read().decode("utf-8")), cookie_val

    def _get(self, path: str, cookie: str = "") -> tuple[int, bytes, str]:
        headers = {"Cookie": cookie or self.cookie}
        req = Request(f"http://127.0.0.1:{self.port}{path}", headers=headers, method="GET")
        with urlopen(req) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")

    def test_upload_bot_active_and_human_assigned_and_path_traversal_blocked(self) -> None:
        # 1) 路径穿越攻击严格返回 404
        with self.assertRaises(HTTPError) as ctx_err:
            self._get("/api/uploads/../web_vision.db")
        self.assertEqual(ctx_err.exception.code, 404)

        # 2) BOT_ACTIVE 下上传合法 PNG：自动留档 + VLM 核验 + 主模型立刻基于精简文本回复（无 base64）
        status, res, cookie = self._post(
            "/api/upload/evidence",
            {
                "data_url": _to_data_url(VALID_PNG_BYTES, "image/png"),
                "note": "快递破损了帮我看下",
                "request_id": "evidence-replay-1",
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(res["human_assigned"])
        self.assertIsNotNone(res["assistant_message"])
        self.assertEqual(res["user_message"]["card"]["type"], "evidence_image")
        self.assertEqual(len(self.chat_client.seen_messages), 1)
        sent_to_llm = json.dumps(self.chat_client.seen_messages[0], ensure_ascii=False)
        self.assertNotIn("顺丰外箱右下角明显破损受潮", sent_to_llm)
        self.assertNotIn("data:image/png;base64", sent_to_llm)
        _, replay, _ = self._post("/api/upload/evidence", {
            "data_url": _to_data_url(VALID_PNG_BYTES, "image/png"),
            "note": "快递破损了帮我看下", "request_id": "evidence-replay-1",
        }, cookie=cookie)
        self.assertEqual(replay["user_message"]["id"], res["user_message"]["id"])
        self.assertEqual(replay["assistant_message"]["id"], res["assistant_message"]["id"])
        self.assertEqual(len(self.chat_client.seen_messages), 1)
        with db.get_connection(self.db_path) as conn:
            run = conn.execute("SELECT stage FROM agent_runs WHERE run_id=?", ("evidence:U001:evidence-replay-1",)).fetchone()
            self.assertIsNotNone(run)
            self.assertEqual(run["stage"], "COMPLETED")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM evidence_uploads WHERE user_id='U001'").fetchone()[0], 1)

        # 验证 /api/uploads/<filename> 静态返回精确字节
        img_url = res["evidence"]["image_url"]
        img_status, img_bytes, content_type = self._get(img_url, cookie=cookie)
        self.assertEqual(img_status, 200)
        self.assertEqual(content_type, "image/png")
        self.assertEqual(img_bytes, VALID_PNG_BYTES)

        # 验证商家后台能看到该上传凭证
        _, _, merchant_cookie = self._post('/api/auth/login', {'username': 'merchant', 'password': TEST_PASSWORD})
        _, merch_bytes, _ = self._get("/api/merchant/state", cookie=merchant_cookie)
        merch = json.loads(merch_bytes.decode("utf-8"))
        self.assertEqual(len(merch["evidence_uploads"]), 1)
        self.assertEqual(merch["evidence_uploads"][0]["evidence_id"], res["evidence"]["evidence_id"])

        # 3) HUMAN_ASSIGNED 人工接管态下上传图片：AI 必须 0 LLM 静默，不抢答！
        handoff.take_over_session("U001", agent_name="售后专员·小陈", db_path=self.db_path)
        llm_calls_before = len(self.chat_client.seen_messages)
        status2, res2, _ = self._post(
            "/api/upload/evidence",
            {
                "data_url": _to_data_url(VALID_JPG_BYTES, "image/jpeg"),
                "note": "再补一张细节图",
            },
            cookie=cookie,
        )
        self.assertEqual(status2, 200)
        self.assertTrue(res2["human_assigned"])
        self.assertIsNone(res2["assistant_message"])
        self.assertEqual(len(self.chat_client.seen_messages), llm_calls_before)


if __name__ == "__main__":
    unittest.main()
