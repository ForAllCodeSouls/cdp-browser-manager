"""第 15 轮分享与短期票据生命周期回归测试。

覆盖：share_allows 同锁校验、角色失败关闭、expired 边界与清理、
低权限不挤掉管理员票据、分享落盘失败回滚、过期令牌不复活、sids 缺省保留。
运行：python -m unittest test_r15_fixes -v
"""

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main  # noqa: F401 —— 触发 core 绑定
from app import main as m
from app import share_core as sc
from fastapi import HTTPException


class R15TicketTests(unittest.TestCase):
    def setUp(self):
        self._tickets = dict(m._TICKETS)
        self._roles = dict(m._TICKET_ROLES)
        m._TICKETS.clear()
        m._TICKET_ROLES.clear()

    def tearDown(self):
        m._TICKETS.clear()
        m._TICKETS.update(self._tickets)
        m._TICKET_ROLES.clear()
        m._TICKET_ROLES.update(self._roles)

    def test_invalid_role_rejected_not_promoted(self):
        with self.assertRaises(ValueError):
            m.ticket_create("bogus")
        with self.assertRaises(ValueError):
            m.ticket_create("")
        self.assertEqual(m._TICKETS, {})

    def test_ticket_role_fails_closed_when_missing_or_expired(self):
        tok = m.ticket_create("viewer")
        self.assertEqual(m.ticket_role(tok), "viewer")
        m._TICKETS.pop(tok, None)  # 模拟有效票据但缺角色记录
        self.assertEqual(m.ticket_role(tok), "")
        tok2 = m.ticket_create("operator")
        m._TICKETS[tok2] = 0.0
        self.assertEqual(m.ticket_role(tok2), "")
        self.assertNotIn(tok2, m._TICKETS)
        self.assertNotIn(tok2, m._TICKET_ROLES)

    def test_low_privilege_does_not_evict_admin_ticket(self):
        old_max = m.UI_TICKET_MAX
        m.UI_TICKET_MAX = 2
        try:
            admin = m.ticket_create("admin")
            admin2 = m.ticket_create("admin")
            with self.assertRaises(OverflowError):
                m.ticket_create("viewer")
            self.assertTrue(m.ticket_ok(admin))
            self.assertTrue(m.ticket_ok(admin2))
            self.assertEqual(m.ticket_role(admin), "admin")
        finally:
            m.UI_TICKET_MAX = old_max

    def test_low_privilege_evicts_oldest_non_admin(self):
        old_max = m.UI_TICKET_MAX
        m.UI_TICKET_MAX = 2
        try:
            admin = m.ticket_create("admin")
            viewer = m.ticket_create("viewer")
            m._TICKETS[viewer] -= 1  # 让 viewer 更旧
            op = m.ticket_create("operator")
            self.assertTrue(m.ticket_ok(admin))
            self.assertFalse(m.ticket_ok(viewer))
            self.assertEqual(m.ticket_role(op), "operator")
        finally:
            m.UI_TICKET_MAX = old_max

    def test_api_ticket_rejects_unknown_role(self):
        fake_key = m.API_KEY
        m.API_KEY = ""
        try:
            with mock.patch.object(m._access(), "role_for", return_value=("bogus", "api_key")):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(m.api_ticket_create(mock.MagicMock()))
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            m.API_KEY = fake_key


class R15ShareTests(unittest.TestCase):
    def setUp(self):
        self._state = dict(m.SHARE_STATE)
        self._state["sids"] = list(m.SHARE_STATE["sids"])

    def tearDown(self):
        m.SHARE_STATE.clear()
        m.SHARE_STATE.update(self._state)

    def test_share_allows_single_lock(self):
        m.SHARE_STATE.update({"token": "tk", "expires": time.time() + 3600, "sids": ["a"]})
        with mock.patch.object(m, "share_active", side_effect=AssertionError("must not call")):
            self.assertTrue(m.share_allows("tk", "a"))
            self.assertFalse(m.share_allows("tk", "b"))
            self.assertFalse(m.share_allows("other", "a"))
        m.SHARE_STATE["expires"] = time.time() - 1
        self.assertFalse(m.share_allows("tk", "a"))

    def _call(self, coro):
        with mock.patch.object(sc, "require_manager_key", return_value=None), \
                mock.patch.object(sc, "share_payload", side_effect=lambda req: dict(m.SHARE_STATE)):
            return asyncio.run(coro)

    def test_update_rolls_back_memory_on_save_failure(self):
        m.SHARE_STATE.update({"token": "tk", "expires": time.time() + 3600,
                              "sids": ["a"], "ttl": 3600})
        before = dict(m.SHARE_STATE)
        before["sids"] = list(before["sids"])
        with mock.patch.object(m, "save_share", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                self._call(self._fake_json_req({"sids": ["b"], "ttl": 3600}))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(m.SHARE_STATE, before)

    def test_renew_rolls_back_memory_on_save_failure(self):
        before = {"token": "tk", "expires": time.time() + 3600, "sids": ["a"], "ttl": 3600}
        m.SHARE_STATE.clear()
        m.SHARE_STATE.update(before)
        with mock.patch.object(m, "save_share", return_value=False):
            with self.assertRaises(HTTPException):
                self._call(sc.api_share_renew(mock.MagicMock()))
        self.assertEqual(m.SHARE_STATE, before)

    def test_expired_token_is_rotated_not_revived(self):
        m.SHARE_STATE.update({"token": "old-expired", "expires": time.time() - 10,
                              "sids": ["a"], "ttl": 3600})
        with mock.patch.object(m, "save_share", return_value=True):
            self._call(self._fake_json_req({"ttl": 3600}))
        self.assertNotEqual(m.SHARE_STATE["token"], "old-expired")
        self.assertGreater(m.SHARE_STATE["expires"], time.time())

    def _fake_json_req(self, payload):
        """构造带 async json() 的假请求并直接调用 api_share_update。"""
        async def req():
            class R:
                async def json(self_inner):
                    return payload
            return await sc.api_share_update(R())
        return req()

    def test_omitted_sids_preserves_whitelist(self):
        m.SHARE_STATE.update({"token": "tk", "expires": time.time() + 3600,
                              "sids": ["a", "b"], "ttl": 3600})
        with mock.patch.object(m, "save_share", return_value=True):
            self._call(self._fake_json_req({"ttl": 3600}))
        self.assertEqual(m.SHARE_STATE["sids"], ["a", "b"])
        # 显式空数组仍可清空
        with mock.patch.object(m, "save_share", return_value=True):
            self._call(self._fake_json_req({"sids": [], "ttl": 3600}))
        self.assertEqual(m.SHARE_STATE["sids"], [])


class R15ShareHtmlTests(unittest.TestCase):
    def test_share_page_token_and_ws_guards(self):
        html = (ROOT / "app" / "templates" / "share.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="referrer" content="no-referrer">', html)
        self.assertIn("history.replaceState", html)
        self.assertIn('!/^\\/(?!\\/)/.test(tpl0)', html)
        self.assertIn('stateEl.textContent = "画面不可用"', html)


if __name__ == "__main__":
    unittest.main()
