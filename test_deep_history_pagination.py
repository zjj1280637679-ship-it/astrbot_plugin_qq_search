# -*- coding: utf-8 -*-
"""Regression tests for multi-week QQ history search (NapCat hash seq + deep_msg_history bridge)."""

from __future__ import annotations

import asyncio
import datetime
import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from search_engine import QQHistoryEngine, format_message_line  # noqa: E402


class TestDeepHistoryPagination(unittest.TestCase):
    def test_non_monotonic_napcat_hash_seq_paginates_across_weeks(self) -> None:
        """
        Simulate real NapCat behavior where `message_seq == message_id` is a non-monotonic
        32-bit hash shortId (including negative and larger-than-previous values) while
        `real_seq` & `time` are truly monotonic across 3 weeks.
        Old code stopped on page 2 due to `min_seq_in_batch >= current_cursor`!
        """
        now = int(datetime.datetime.now().timestamp())
        # 4 pages, newest -> oldest spanning 21 days, with intentionally chaotic shortIds
        pages = [
            [
                {"message_id": 1500000000, "message_seq": 1500000000, "real_seq": "400", "time": now - 86400 * 1, "user_id": 1001, "sender": {"user_id": 1001, "nickname": "A"}, "raw_message": "今天聊点别的", "message": [{"type": "text", "data": {"text": "今天聊点别的"}}]},
                {"message_id": 1200000000, "message_seq": 1200000000, "real_seq": "399", "time": now - 86400 * 2, "user_id": 1001, "sender": {"user_id": 1001, "nickname": "A"}, "raw_message": "昨天也没提", "message": [{"type": "text", "data": {"text": "昨天也没提"}}]},
            ],
            [
                # Notice: hash shortId 1999999999 > previous cursor 1200000000!
                {"message_id": 1999999999, "message_seq": 1999999999, "real_seq": "300", "time": now - 86400 * 7, "user_id": 1002, "sender": {"user_id": 1002, "nickname": "B"}, "raw_message": "一周前的日常", "message": [{"type": "text", "data": {"text": "一周前的日常"}}]},
                {"message_id": -1800000000, "message_seq": -1800000000, "real_seq": "299", "time": now - 86400 * 10, "user_id": 1002, "sender": {"user_id": 1002, "nickname": "B"}, "raw_message": "十天前的闲聊", "message": [{"type": "text", "data": {"text": "十天前的闲聊"}}]},
            ],
            [
                # Notice: negative shortId -> positive shortId jump!
                {"message_id": 1777777777, "message_seq": 1777777777, "real_seq": "150", "time": now - 86400 * 18, "user_id": 1003, "sender": {"user_id": 1003, "nickname": "C"}, "raw_message": "三周前的绝密部署密钥=XYZ", "message": [{"type": "text", "data": {"text": "三周前的绝密部署密钥=XYZ"}}]},
                {"message_id": 1666666666, "message_seq": 1666666666, "real_seq": "149", "time": now - 86400 * 21, "user_id": 1003, "sender": {"user_id": 1003, "nickname": "C"}, "raw_message": "更早的消息", "message": [{"type": "text", "data": {"text": "更早的消息"}}]},
            ],
        ]

        cursor_to_page = {
            None: pages[0],
            1200000000: pages[1],
            -1800000000: pages[2],
            1666666666: [],
        }
        seen_calls = []

        async def mock_caller(action: str, params: dict):
            if action == "deep_msg_history":
                raise RuntimeError("not installed")
            if action == "get_group_msg_history":
                cur = params.get("message_seq")
                seen_calls.append(cur)
                return {"messages": cursor_to_page.get(cur, [])}
            raise RuntimeError(f"unexpected {action}")

        engine = QQHistoryEngine(api_caller=mock_caller)
        res = asyncio.run(
            engine.search_history(
                target_type="group",
                target_id=123456,
                keyword="绝密部署密钥",
                count=10,
                batch_size=10,
                max_scan_depth=500,
            )
        )
        self.assertEqual(len(res), 1)
        self.assertIn("XYZ", res[0]["raw_message"])
        # Verify it traversed all 3 pages including non-monotonic and negative hash cursors!
        self.assertEqual(seen_calls, [None, 1200000000, -1800000000, 1666666666])
        self.assertEqual(engine.last_scan_meta["strategy"], "onebot_standard_scroll_fixed")
        self.assertEqual(engine.last_scan_meta["scanned_count"], 6)
        # Verify older-than-today timestamp includes date (not just HH:MM:SS)
        line = format_message_line(res[0])
        self.assertRegex(line, r"^\[\d{2}-\d{2} \d{2}:\d{2}:\d{2}|^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    def test_deep_msg_history_bridge_preferred(self) -> None:
        now = int(datetime.datetime.now().timestamp())
        calls = []

        async def mock_caller(action: str, params: dict):
            calls.append((action, params))
            if action == "deep_msg_history":
                return {
                    "ok": True,
                    "strategy": "ntqq_scroll+seq_backfill",
                    "scanned_count": 2400,
                    "oldest_time": now - 86400 * 25,
                    "newest_time": now,
                    "next_cursor_msg_id": "7412345678901234567",
                    "next_cursor_seq": 88,
                    "has_more": True,
                    "gaps_backfilled": 2,
                    "messages": [
                        {
                            "message_id": -99887766,
                            "message_seq": -99887766,
                            "real_seq": "120",
                            "nt_msg_id": "7412345678909999999",
                            "time": now - 86400 * 20,
                            "user_id": 2001,
                            "sender": {"user_id": 2001, "nickname": "老王"},
                            "raw_message": "三周前的会议纪要",
                            "message": [{"type": "text", "data": {"text": "三周前的会议纪要"}}],
                        }
                    ],
                }
            raise RuntimeError("should not fall back when deep_msg_history succeeds")

        engine = QQHistoryEngine(api_caller=mock_caller)
        res = asyncio.run(
            engine.search_history(
                target_type="group",
                target_id=888888,
                keyword="会议纪要",
                cursor="nt:7412345678901234567",
                max_scan_depth=5000,
            )
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(calls[0][0], "deep_msg_history")
        self.assertEqual(calls[0][1]["before_msg_id"], "7412345678901234567")
        self.assertEqual(engine.last_scan_meta["strategy"], "ntqq_scroll+seq_backfill")
        self.assertEqual(engine.last_scan_meta["next_cursor"], "nt:7412345678901234567")
        self.assertEqual(engine.last_scan_meta["gaps_backfilled"], 2)

    def test_open_context_uses_deep_lens_and_safe_hash_fallback(self) -> None:
        now = int(datetime.datetime.now().timestamp())
        fallback_calls = []

        async def mock_caller(action: str, params: dict):
            if action == "deep_msg_context":
                raise RuntimeError("not installed")
            if action == "get_group_msg_history":
                fallback_calls.append(params)
                # Ensure it NEVER adds +4 to a huge NapCat hash shortId!
                self.assertEqual(params["message_seq"], -1884231999)
                if params.get("reverseOrder") is False:
                    return {"messages": [
                        {"message_id": 111, "message_seq": 111, "real_seq": "49", "time": now - 20, "user_id": 1, "sender": {"user_id": 1}, "raw_message": "前一条"},
                        {"message_id": -1884231999, "message_seq": -1884231999, "real_seq": "50", "time": now - 10, "user_id": 2, "sender": {"user_id": 2}, "raw_message": "中心句"},
                    ]}
                return {"messages": [
                    {"message_id": -1884231999, "message_seq": -1884231999, "real_seq": "50", "time": now - 10, "user_id": 2, "sender": {"user_id": 2}, "raw_message": "中心句"},
                    {"message_id": 222, "message_seq": 222, "real_seq": "51", "time": now, "user_id": 3, "sender": {"user_id": 3}, "raw_message": "后一条"},
                ]}
            raise RuntimeError(f"unexpected {action}")

        engine = QQHistoryEngine(api_caller=mock_caller)
        ctx_msgs = asyncio.run(
            engine.open_context("group", 123456, message_seq=-1884231999, before=2, after=2)
        )
        self.assertEqual([m["raw_message"] for m in ctx_msgs], ["前一条", "中心句", "后一条"])
        self.assertEqual([c["reverseOrder"] for c in fallback_calls], [False, True])

    def test_04_64bit_ntqq_seq_preserves_exact_string_precision(self) -> None:
        """64 位 19 位 NTQQ 序号 (> 2^53-1) 在传给 Node/NapCat 时必须保持精确字符串，杜绝 float64 尾数归零。"""
        now = int(datetime.datetime.now().timestamp())
        seq64 = "7000000000000000303"
        seen_deep = []
        seen_fallback = []

        async def mock_caller(action: str, params: dict):
            if action == "deep_msg_context":
                seen_deep.append(params)
                raise RuntimeError("not installed")
            if action == "get_friend_msg_history":
                seen_fallback.append(params)
                return {"messages": [
                    {"message_id": int(seq64), "message_seq": int(seq64), "time": now, "user_id": 10001, "sender": {"user_id": 10001}, "raw_message": "精准锚点"},
                ]}
            raise RuntimeError(f"unexpected {action}")

        engine = QQHistoryEngine(api_caller=mock_caller)
        ctx_msgs = asyncio.run(
            engine.open_context("friend", 10001, message_seq=seq64, before=2, after=2)
        )
        self.assertEqual(len(seen_deep), 1)
        self.assertEqual(seen_deep[0]["message_id"], seq64)
        self.assertIsInstance(seen_deep[0]["message_id"], str)
        self.assertTrue(seen_fallback)
        self.assertEqual(seen_fallback[0]["message_seq"], seq64)
        self.assertIsInstance(seen_fallback[0]["message_seq"], str)
        self.assertEqual([m["raw_message"] for m in ctx_msgs], ["精准锚点"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
