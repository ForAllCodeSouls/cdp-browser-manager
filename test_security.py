"""第 12 轮：安全与合规（清单 31–36）回归。

覆盖：
  31 会话级统一拦截策略：规则清洗/上限、通配与方法匹配、CDP 动作构造（block/mock/header/delay）、
     事件处理、策略读写与失败 500、会话挂载/卸载/删除联动、干跑测试。
  32 敏感信息泄漏扫描：抓包与审计多类模式识别、AND 去重、脱敏预览不泄漏原串、上限截断。
  33 鉴权失败锁定：按 host 计数窗口、达阈值 429 + Retry-After、锁定期有效密钥也拒绝、
     成功清零、管理员解锁快照与 operator 越权。
  34 TLS 证书校验报告：目标解析与校验、报告生成（自签名/过期/旧协议/临期）、连接失败降级。
  35 审计日志哈希链：哈希确定性与链式关系、增量锚点、篡改/截断检出、重置、接口校验与导出。
  36 自定义脱敏规则：增删改查、非法正则/空匹配拒绝、上限、即时预览计数、抓包输出与审计读写生效。

运行：python -m unittest test_security -v
"""

import base64
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_SECU_TMP = tempfile.mkdtemp(prefix="cdp-security-test-")
os.environ["DATA_DIR"] = _SECU_TMP
os.environ.pop("API_KEY", None)
os.environ.pop("OPERATOR_KEYS", None)
os.environ.pop("VIEWER_KEYS", None)

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

if TestClient is not None:
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import app.main as main
    from app import security_core as sec
    from app import global_capture_core as gc
    from app import store_core as sc
else:  # pragma: no cover
    main = sec = gc = sc = None


def _audit_recorder():
    calls = []

    def rec(action, sid="", host="local", detail=""):
        calls.append({"action": action, "sid": sid, "host": host, "detail": detail})

    rec.calls = calls
    return rec


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cdp-secu-case-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        self._patches = []
        self.patch(main, "DATA_DIR", self.dir)
        store_map = dict(sc.STORE_FILES)
        store_map["audit"] = self.dir / "audit_log.json"
        self.patch(sc, "STORE_FILES", store_map)
        self.patch(main, "STORE_FILES", store_map)
        self.audit = _audit_recorder()
        self.patch(main, "audit", self.audit)
        self._rec_bak = list(gc._RECORDS)
        with gc._RECORD_LOCK:
            gc._RECORDS.clear()
        self._api_key_bak = main.API_KEY
        self._tokens_bak = dict(main.LINK_TOKENS)
        self._inst_bak = dict(main.INSTANCES)
        with sec._AUTH_LOCK:
            sec._AUTH_FAILS.clear()
        sec._REDACT_CACHE.update({"sig": None, "compiled": [], "path": "", "checked": 0.0})
        sec.stop_all_intercept()
        with sec._INTERCEPT_LOCK:
            sec._INTERCEPT_RUNNERS.clear()
            sec._INTERCEPT_STATS.clear()

    def tearDown(self):
        sec.stop_all_intercept()
        for p in reversed(self._patches):
            p.stop()
        with gc._RECORD_LOCK:
            gc._RECORDS.clear()
            gc._RECORDS.extend(self._rec_bak)
        main.API_KEY = self._api_key_bak
        main.LINK_TOKENS.clear()
        main.LINK_TOKENS.update(self._tokens_bak)
        main.INSTANCES.clear()
        main.INSTANCES.update(self._inst_bak)
        with sec._AUTH_LOCK:
            sec._AUTH_FAILS.clear()
        sec._REDACT_CACHE.update({"sig": None, "compiled": [], "path": "", "checked": 0.0})

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)
        return value

    def write_json(self, name, data):
        path = self.dir / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path


# ---------------------------------------------------------------------------
# 33 鉴权失败锁定
# ---------------------------------------------------------------------------
class AuthLockTests(_Base):
    def test_01_direct_threshold_and_window(self):
        self.assertEqual(sec.auth_locked("1.2.3.4"), 0.0)
        for i in range(2):
            info = sec.auth_fail("1.2.3.4")
            self.assertFalse(info["locked"])
            self.assertEqual(info["fails"], i + 1)
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 3), \
                mock.patch.object(sec, "AUTH_LOCK_SECONDS", 30):
            info = sec.auth_fail("1.2.3.4")
            self.assertTrue(info["locked"])
            self.assertEqual(info["retry_after"], 30)
            # 锁定期内仍如实报告累计失败次数（= 阈值），而非清零
            self.assertEqual(info["fails"], 3)
            self.assertGreater(sec.auth_locked("1.2.3.4"), 0.0)
            info2 = sec.auth_fail("1.2.3.4")
            self.assertTrue(info2["locked"])
            self.assertEqual(info2["fails"], 3)
            # 成功鉴权不清除已生效的锁定
            sec.auth_ok("1.2.3.4")
            self.assertGreater(sec.auth_locked("1.2.3.4"), 0.0)
            self.assertTrue(sec.auth_unlock("1.2.3.4"))
            self.assertEqual(sec.auth_locked("1.2.3.4"), 0.0)

    def test_02_window_expiry_and_ok_reset(self):
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 3):
            sec.auth_fail("h")
            sec.auth_fail("h")
            sec.auth_ok("h")
            self.assertEqual(sec.auth_fail("h")["fails"], 1)
            # 窗口外的旧失败不累计
            sec._AUTH_FAILS["h"]["fails"] = [time.time() - 9999]
            self.assertFalse(sec.auth_fail("h")["locked"])
            self.assertEqual(sec.auth_fail("h")["fails"], 2)

    def test_02b_lock_expiry_gives_fresh_window(self):
        """锁定到期后累计失败清零（新窗口从 0 起算），不会一次失败就再次锁定。"""
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 2), \
                mock.patch.object(sec, "AUTH_LOCK_SECONDS", 20):
            sec.auth_fail("exp-1")
            self.assertTrue(sec.auth_fail("exp-1")["locked"])
            with sec._AUTH_LOCK:
                sec._AUTH_FAILS["exp-1"]["locked_until"] = time.time() - 1
            # 到期后查询：归零 + 快照不再列出该 host 的残留失败
            self.assertEqual(sec.auth_locked("exp-1"), 0.0)
            self.assertNotIn("exp-1", {r["host"] for r in sec.auth_lock_snapshot()["rows"]})
            info = sec.auth_fail("exp-1")
            self.assertFalse(info["locked"])
            self.assertEqual(info["fails"], 1)
            self.assertTrue(sec.auth_fail("exp-1")["locked"])
            # 不经 auth_locked / snapshot，直接 auth_fail 也按到期处理
            with sec._AUTH_LOCK:
                sec._AUTH_FAILS["exp-1"]["locked_until"] = time.time() - 1
            info = sec.auth_fail("exp-1")
            self.assertFalse(info["locked"])
            self.assertEqual(info["fails"], 1)

    def test_03_snapshot_contains_locked_and_failing(self):
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 2), \
                mock.patch.object(sec, "AUTH_LOCK_SECONDS", 20):
            sec.auth_fail("locked-host")
            sec.auth_fail("locked-host")
            sec.auth_fail("try-host")
            snap = sec.auth_lock_snapshot()
            self.assertEqual(snap["threshold"], 2)
            self.assertEqual(snap["locked_count"], 1)
            rows = {r["host"]: r for r in snap["rows"]}
            self.assertTrue(rows["locked-host"]["locked"])
            self.assertEqual(rows["locked-host"]["retry_after"], 20)
            self.assertFalse(rows["try-host"]["locked"])
            self.assertEqual(rows["try-host"]["fails"], 1)

    def test_04_http_lock_sequence_and_retry_after(self):
        self.patch(main, "API_KEY", "sekret")
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 3), \
                mock.patch.object(sec, "AUTH_LOCK_SECONDS", 30):
            r1 = self.client.get("/api/audit", headers={"X-API-Key": "bad"})
            self.assertEqual(r1.status_code, 401, r1.text)
            r2 = self.client.get("/api/audit", headers={"X-API-Key": "bad"})
            self.assertEqual(r2.status_code, 401)
            r3 = self.client.get("/api/audit", headers={"X-API-Key": "bad"})
            self.assertEqual(r3.status_code, 429, r3.text)
            self.assertEqual(r3.json()["code"], "auth_locked")
            self.assertGreaterEqual(int(r3.headers["Retry-After"]), 1)
            # 锁定期内即使密钥正确也拒绝
            r4 = self.client.get("/api/audit", headers={"X-API-Key": "sekret"})
            self.assertEqual(r4.status_code, 429, r4.text)
            self.assertTrue(any(c["action"] == "auth.lock" for c in self.audit.calls))
            # 管理员解锁后可继续访问
            r5 = self.client.delete("/api/auth/lockouts/testclient",
                                    headers={"X-API-Key": "sekret"})
            self.assertEqual(r5.status_code, 200, r5.text)
            self.assertTrue(r5.json()["removed"])
            r6 = self.client.get("/api/audit", headers={"X-API-Key": "sekret"})
            self.assertEqual(r6.status_code, 200, r6.text)

    def test_05_http_success_resets_and_lockout_list(self):
        self.patch(main, "API_KEY", "sekret")
        with mock.patch.object(sec, "AUTH_LOCK_THRESHOLD", 3):
            for _ in range(2):
                self.assertEqual(self.client.get("/api/audit", headers={"X-API-Key": "bad"}).status_code, 401)
            self.assertEqual(self.client.get("/api/audit", headers={"X-API-Key": "sekret"}).status_code, 200)
            for _ in range(2):
                self.assertEqual(self.client.get("/api/audit", headers={"X-API-Key": "bad"}).status_code, 401)
            self.assertEqual(sec.auth_locked("testclient"), 0.0)
        r = self.client.get("/api/auth/lockouts", headers={"X-API-Key": "sekret"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("rows", r.json())

    def test_06_operator_cannot_unlock(self):
        self.patch(main, "API_KEY", "sekret")
        main.LINK_TOKENS["tok-op"] = {"created": int(time.time()), "role": "operator", "name": "op"}
        r = self.client.delete("/api/auth/lockouts/1.2.3.4", headers={"X-API-Key": "tok-op"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["code"], "role_forbidden")


# ---------------------------------------------------------------------------
# 36 自定义脱敏规则
# ---------------------------------------------------------------------------
class RedactTests(_Base):
    def _save(self, **kw):
        body = {"name": "隐藏房间号", "pattern": r"casino-\d+", "replacement": "[GAME]"}
        body.update(kw)
        return self.client.post("/api/redact/rules", json=body)

    def test_01_get_payload_shape(self):
        r = self.client.get("/api/redact/rules")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["rules"], [])
        self.assertIn("builtin", d)
        self.assertEqual(d["limits"]["rules"], 50)

    def test_02_validate_bad_inputs(self):
        cases = [
            ({"name": "", "pattern": "abc"}, "名称"),
            ({"name": "x", "pattern": ""}, "长度"),
            ({"name": "x", "pattern": "a("}, "正则表达式无效"),
            ({"name": "x", "pattern": ".*"}, "空字符串"),
            ({"name": "x", "pattern": "abc", "replacement": "r" * 41}, "替换文本"),
        ]
        for body, hint in cases:
            r = self.client.post("/api/redact/rules", json=body)
            self.assertEqual(r.status_code, 400, f"{body} -> {r.text}")
            self.assertIn(hint, r.json()["detail"])
        r = self.client.post("/api/redact/rules", json=["not", "dict"])
        self.assertEqual(r.status_code, 400)

    def test_03_save_list_upsert_delete(self):
        r = self._save()
        self.assertEqual(r.status_code, 200, r.text)
        rule = r.json()["rule"]
        self.assertTrue(rule["id"])
        self.assertTrue(rule["enabled"])
        self.assertEqual(rule["replacement"], "[GAME]")
        self.assertEqual(len(self.client.get("/api/redact/rules").json()["rules"]), 1)
        # 按 id 更新
        r2 = self._save(id=rule["id"], replacement="[MASK]")
        self.assertEqual(r2.status_code, 200, r2.text)
        rules = self.client.get("/api/redact/rules").json()["rules"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["replacement"], "[MASK]")
        self.assertTrue(any(c["action"] == "redact.rule.save" for c in self.audit.calls))
        on_disk = json.loads((self.dir / "redact_rules.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["rules"][0]["pattern"], r"casino-\d+")
        r3 = self.client.delete(f"/api/redact/rules/{rule['id']}")
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertEqual(self.client.get("/api/redact/rules").json()["rules"], [])
        r4 = self.client.delete("/api/redact/rules/not-exist")
        self.assertEqual(r4.status_code, 404)

    def test_04_disabled_rule_and_limit(self):
        r = self._save(enabled=False)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sec.redact_text("casino-123"), "casino-123")
        self.write_json("redact_rules.json", {"rules": [
            {"id": f"r{i}", "name": f"n{i}", "pattern": f"x{i}", "replacement": "*", "enabled": True}
            for i in range(50)]})
        sec._REDACT_CACHE.update({"sig": None})
        r2 = self._save()
        self.assertEqual(r2.status_code, 400)
        self.assertIn("最多", r2.json()["detail"])

    def test_05_preview_counts_and_truncation(self):
        self._save()
        self._save(name="二", pattern="vip", replacement="[VIP]")
        r = self.client.post("/api/redact/preview", json={"text": "casino-1 casino-2 vip vip vip"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["text"], "[GAME] [GAME] [VIP] [VIP] [VIP]")
        self.assertEqual(d["total"], 5)
        hits = {h["name"]: h["count"] for h in d["hits"]}
        self.assertEqual(hits["隐藏房间号"], 2)
        self.assertEqual(hits["二"], 3)
        big = "casino-1 " * 3000
        d2 = self.client.post("/api/redact/preview", json={"text": big}).json()
        self.assertTrue(d2["truncated"])
        self.assertLessEqual(len(d2["text"]), 20000)

    def test_06_applied_to_capture_public_and_audit(self):
        self._save()
        rec = {"seq": 1, "url": "https://x.test/casino-777", "post_data": "room=casino-888",
               "req_headers": {"X-Room": "casino-999", "Authorization": "Bearer secret-token"},
               "resp_headers": {}}
        pub = gc._public(rec, redact=True)
        self.assertEqual(pub["url"], "https://x.test/[GAME]")
        self.assertEqual(pub["post_data"], "room=[GAME]")
        self.assertEqual(pub["req_headers"]["X-Room"], "[GAME]")
        self.assertEqual(pub["req_headers"]["Authorization"], "***")
        self.assertIn("casino-777", rec["url"])  # 原记录不变
        # 关闭默认脱敏时不追加自定义规则
        raw = gc._public(rec, redact=False)
        self.assertEqual(raw["url"], "https://x.test/casino-777")
        # 审计写入（_mask_secrets_text）同时应用默认凭据掩码 + 自定义规则
        out = main._mask_secrets_text("token=abcdefghijklmnop123 room casino-321")
        self.assertNotIn("abcdefghijklmnop123", out)
        self.assertIn("[GAME]", out.replace("[GAME]", "[GAME]"))
        self.assertNotIn("casino-321", out)


# ---------------------------------------------------------------------------
# 32 敏感信息泄漏扫描
# ---------------------------------------------------------------------------
class LeakScanTests(_Base):
    def _add_rec(self, **kw):
        rec = {"seq": len(gc._RECORDS) + 1, "ts": int(time.time()), "sid": "s1",
               "method": "POST", "url": "https://api.example.com/order", "status": 200,
               "req_headers": {}, "resp_headers": {}, "post_data": ""}
        rec.update(kw)
        with gc._RECORD_LOCK:
            gc._RECORDS.append(rec)

    def test_01_scan_patterns_and_masking(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"
        self._add_rec(post_data="aws=AKIAIOSFODNN7EXAMPLE jwt=" + jwt + " key=sk-proj-abcdefghijklmnopqrstuvwxyz")
        self._add_rec(url="https://user:supersecret@inner.example/x",
                      req_headers={"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz012345"})
        self._add_rec(post_data="-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----")
        (self.dir / "audit_log.json").write_text(json.dumps([
            {"ts": 1, "action": "host.meta", "sid": "", "host": "local",
             "detail": "token=abcdefghijklmnop12345 added"}], ensure_ascii=False), encoding="utf-8")
        r = self.client.get("/api/leak-scan")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        kinds = {f["kind"] for f in d["findings"]}
        self.assertTrue({"aws_ak", "jwt", "openai_key", "url_cred", "bearer", "private_key"} <= kinds,
                        f"kinds={kinds}")
        self.assertTrue(any(f["where"] == "audit" for f in d["findings"]))
        self.assertEqual(d["scanned"]["capture"], 3)
        self.assertEqual(d["scanned"]["audit"], 1)
        blob = json.dumps(d, ensure_ascii=False)
        for raw in ("AKIAIOSFODNN7EXAMPLE", "supersecret@", "abcdefghijklmnopqrstuvwxyz012345",
                    jwt, "sk-proj-abcdefghijklmnopqrstuvwxyz"):
            self.assertNotIn(raw, blob, "扫描结果不能回传原始秘密")
        self.assertGreater(d["by_severity"].get("high", 0), 0)

    def test_02_limit_clamp_and_empty(self):
        r = self.client.get("/api/leak-scan?capture_limit=0&audit_limit=99999")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["total"], 0)
        self.assertEqual(r.json()["findings"], [])

    def test_03_truncated_at_max(self):
        secrets = " ".join("sk-" + "a" * 18 + chr(97 + i // 26) + chr(97 + i % 26)
                           for i in range(210))
        self._add_rec(post_data=secrets)
        d = sec.scan_leaks(10, 10)
        self.assertEqual(d["total"], sec.LEAK_MAX)
        self.assertTrue(d["truncated"])

    def test_04_findings_are_deduplicated(self):
        self._add_rec(post_data="api_key=abcdefghijklmnop api_key=abcdefghijklmnop")
        d = sec.scan_leaks(10, 10)
        self.assertEqual(d["total"], 1)


# ---------------------------------------------------------------------------
# 31 会话级统一拦截策略
# ---------------------------------------------------------------------------
class _FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, raw):
        self.sent.append(json.loads(raw))


class InterceptTests(_Base):
    def _cmd(self, **kw):
        body = {"name": "测试策略", "rules": [{"url_pattern": "*://api.example.com/*",
                                               "method": "POST", "action": "mock",
                                               "status": 201, "body": "{\"ok\":true}"}]}
        body.update(kw)
        return self.client.post("/api/intercept/policies", json=body)

    def test_01_rule_and_policy_validation(self):
        bad_rules = [
            ({"url_pattern": "", "action": "block"}, "URL 模式"),
            ({"url_pattern": "*", "action": "nope"}, "动作"),
            ({"url_pattern": "*", "method": "TRACE", "action": "block"}, "请求方法"),
            ({"url_pattern": "*", "action": "mock", "status": 999}, "状态码"),
            ({"url_pattern": "*", "action": "mock", "body": "x" * 20001}, "响应体"),
            ({"url_pattern": "*", "action": "header"}, "至少需要 1 个头"),
            ({"url_pattern": "*", "action": "header", "headers": {"Bad Name": "v"}}, "请求头名称"),
            ({"url_pattern": "*", "action": "delay", "delay_ms": 0}, "延迟"),
        ]
        for rule, hint in bad_rules:
            r = self.client.post("/api/intercept/policies", json={"name": "x", "rules": [rule]})
            self.assertEqual(r.status_code, 400, f"{rule} -> {r.text}")
            self.assertIn(hint, r.json()["detail"])
        r = self.client.post("/api/intercept/policies", json={"rules": "nope"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/intercept/policies", json={"rules": [{"url_pattern": "*", "action": "block"}] * 51})
        self.assertEqual(r.status_code, 400)

    def test_02_wildcard_and_method_matching(self):
        pol = {"rules": [
            {"url_pattern": "*://api.example.com/v1/*", "method": "GET", "action": "header",
             "headers": {"X-A": "1"}},
            {"url_pattern": "*://api.example.com/*", "method": "", "action": "block"},
        ]}
        self.assertEqual(sec.intercept_match(pol, "https://api.example.com/v1/a", "GET")["action"], "header")
        self.assertIsNone(sec.intercept_match(pol, "https://api.example.com/v1/a", "POST") and None)
        self.assertEqual(sec.intercept_match(pol, "https://api.example.com/v1/a", "POST")["action"], "block")
        self.assertEqual(sec.intercept_match(pol, "https://api.example.com/x", "GET")["action"], "block")
        self.assertIsNone(sec.intercept_match(pol, "https://other.test/x", "GET"))
        exact = {"rules": [{"url_pattern": "https://a.test/x", "action": "block"}]}
        self.assertIsNotNone(sec.intercept_match(exact, "https://a.test/x", "GET"))
        self.assertIsNone(sec.intercept_match(exact, "https://a.test/x/y", "GET"))

    def test_03_build_commands_for_each_action(self):
        params = {"requestId": "r1", "request": {"url": "https://a/x", "method": "GET",
                                                  "headers": {"Accept": "*/*", "X-Old": "1"}}}
        c = sec.build_paused_commands({"action": "block"}, params)
        self.assertEqual(c[0]["method"], "Fetch.failRequest")
        self.assertEqual(c[0]["params"]["errorReason"], "BlockedByClient")
        c = sec.build_paused_commands({"action": "mock", "status": 201, "content_type": "application/json",
                                       "body": "hello", "headers": {"X-M": "1"}}, params)
        self.assertEqual(c[0]["method"], "Fetch.fulfillRequest")
        self.assertEqual(c[0]["params"]["responseCode"], 201)
        self.assertEqual(base64.b64decode(c[0]["params"]["body"]).decode(), "hello")
        names = [h["name"] for h in c[0]["params"]["responseHeaders"]]
        self.assertIn("Content-Type", names)
        self.assertIn("X-M", names)
        c = sec.build_paused_commands({"action": "header", "headers": {"x-old": "2", "X-New": "3"}}, params)
        self.assertEqual(c[0]["method"], "Fetch.continueRequest")
        hdrs = {h["name"].lower(): h["value"] for h in c[0]["params"]["headers"]}
        self.assertEqual(hdrs["x-old"], "2")
        self.assertEqual(hdrs["x-new"], "3")
        self.assertEqual(hdrs["accept"], "*/*")
        self.assertEqual(sum(1 for h in c[0]["params"]["headers"] if h["name"].lower() == "x-old"), 1)
        c = sec.build_paused_commands({"action": "delay", "delay_ms": 10}, params)
        self.assertEqual(c[0]["method"], "Fetch.continueRequest")
        self.assertNotIn("headers", c[0]["params"])

    def test_04_handle_paused_event(self):
        policy = {"rules": [{"url_pattern": "*://a.test/mock", "action": "mock", "status": 200, "body": "ok"},
                            {"url_pattern": "*://a.test/slow", "action": "delay", "delay_ms": 1}]}
        ws = _FakeWS()
        evt = {"requestId": "r1", "request": {"url": "https://a.test/mock", "method": "GET"}}
        self.assertEqual(sec.handle_paused_event(ws, policy, evt, ""), "mock")
        self.assertEqual(ws.sent[0]["method"], "Fetch.fulfillRequest")
        ws2 = _FakeWS()
        self.assertEqual(sec.handle_paused_event(ws2, policy, {
            "requestId": "r2", "request": {"url": "https://a.test/pass", "method": "GET"}}), "passthrough")
        self.assertEqual(ws2.sent[0]["params"]["requestId"], "r2")
        ws3 = _FakeWS()
        self.assertEqual(sec.handle_paused_event(ws3, policy, {
            "requestId": "r3", "request": {"url": "https://a.test/slow", "method": "GET"}}), "delay")
        self.assertEqual(ws3.sent[0]["method"], "Fetch.continueRequest")

    def test_05_policy_crud_and_dry_run(self):
        r = self._cmd()
        self.assertEqual(r.status_code, 200, r.text)
        pid = r.json()["policy"]["id"]
        self.assertEqual(r.json()["policy"]["rules"][0]["status"], 201)
        self.assertEqual(r.json()["policy"]["rules"][0]["content_type"], "text/plain; charset=utf-8")
        g = self.client.get("/api/intercept").json()
        self.assertEqual(len(g["policies"]), 1)
        self.assertIn("limits", g)
        # 干跑：自有规则命中
        t = self.client.post("/api/intercept/test", json={
            "policy_id": pid, "url": "https://api.example.com/order", "method": "POST"}).json()
        self.assertTrue(t["matched"])
        self.assertEqual(t["rule"]["action"], "mock")
        self.assertTrue(t["preview"][0]["method"].startswith("Fetch.fulfill"))
        t2 = self.client.post("/api/intercept/test", json={
            "policy_id": pid, "url": "https://api.example.com/order", "method": "GET"}).json()
        self.assertFalse(t2["matched"])
        # 临时规则干跑
        t3 = self.client.post("/api/intercept/test", json={
            "rules": [{"url_pattern": "*blocked*", "action": "block"}],
            "url": "https://x.test/blocked/page", "method": "GET"}).json()
        self.assertTrue(t3["matched"])
        t4 = self.client.post("/api/intercept/test", json={"policy_id": "missing", "url": "https://x/"})
        self.assertEqual(t4.status_code, 404)
        t5 = self.client.post("/api/intercept/test", json={"url": ""})
        self.assertEqual(t5.status_code, 400)
        # 删除
        d = self.client.delete(f"/api/intercept/policies/{pid}")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(self.client.get("/api/intercept").json()["policies"], [])
        self.assertEqual(self.client.delete(f"/api/intercept/policies/{pid}").status_code, 404)

    def test_06_write_failure_500(self):
        with mock.patch.object(sec, "_write_obj", return_value=False):
            r = self._cmd()
            self.assertEqual(r.status_code, 500, r.text)
            self.assertIn("拦截策略保存失败", r.json()["detail"])

    def test_07_session_attach_detach_lifecycle(self):
        pid = self._cmd().json()["policy"]["id"]
        self.patch(main, "INSTANCES", {"sid-t": {"sid": "sid-t", "status": "running"}})
        self.patch(main, "get_instance", lambda sid: {"sid": sid})
        self.patch(main, "container_ip_for_sid", lambda sid, item=None: "")
        self.patch(main, "cdp_http", lambda *a, **k: [])
        # 未知策略 / 未知实例
        self.assertEqual(self.client.put("/api/intercept/sessions/sid-t",
                                         json={"policy_id": "nope"}).status_code, 404)
        self.assertEqual(self.client.put("/api/intercept/sessions/nope-sid",
                                         json={"policy_id": pid}).status_code, 404)
        r = self.client.put("/api/intercept/sessions/sid-t", json={"policy_id": pid})
        self.assertEqual(r.status_code, 200, r.text)
        sess = r.json()["session"]
        self.assertEqual(sess["policy_id"], pid)
        self.assertEqual(sess["policy_name"], "测试策略")
        self.assertTrue(sess["active"])
        g = self.client.get("/api/intercept").json()
        self.assertEqual(len(g["sessions"]), 1)
        self.assertTrue(any(c["action"] == "intercept.attach" for c in self.audit.calls))
        # 停用策略后不可再挂载
        p = self._cmd(id=pid, enabled=False)
        self.assertEqual(p.status_code, 200, p.text)
        self.assertEqual(self.client.put("/api/intercept/sessions/sid-t",
                                         json={"policy_id": pid}).status_code, 400)
        # 删除策略联动卸载
        d = self.client.delete(f"/api/intercept/policies/{pid}")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(d.json()["detached"], ["sid-t"])
        self.assertEqual(self.client.get("/api/intercept").json()["sessions"], [])

    def test_08_session_detach_endpoint(self):
        pid = self._cmd().json()["policy"]["id"]
        self.patch(main, "INSTANCES", {"sid-t": {"sid": "sid-t", "status": "running"}})
        self.patch(main, "get_instance", lambda sid: {"sid": sid})
        self.patch(main, "container_ip_for_sid", lambda sid, item=None: "")
        self.patch(main, "cdp_http", lambda *a, **k: [])
        self.assertEqual(self.client.put("/api/intercept/sessions/sid-t", json={"policy_id": pid}).status_code, 200)
        r = self.client.delete("/api/intercept/sessions/sid-t")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["removed"])
        self.assertEqual(self.client.get("/api/intercept").json()["sessions"], [])
        # 空 policy_id 等价卸载
        self.assertEqual(self.client.put("/api/intercept/sessions/sid-t", json={"policy_id": pid}).status_code, 200)
        r2 = self.client.put("/api/intercept/sessions/sid-t", json={"policy_id": ""})
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["detached"])


# ---------------------------------------------------------------------------
# 34 TLS 证书校验报告
# ---------------------------------------------------------------------------
class TlsTests(_Base):
    def test_01_parse_target(self):
        self.assertEqual(sec._parse_tls_target("example.com"), ("example.com", 443))
        self.assertEqual(sec._parse_tls_target("https://example.com:8443/p?q=1"), ("example.com", 8443))
        self.assertEqual(sec._parse_tls_target("https://example.com/a"), ("example.com", 443))
        self.assertEqual(sec._parse_tls_target("example.com", "9443"), ("example.com", 9443))
        self.assertEqual(sec._parse_tls_target("example.com:10443", 443), ("example.com", 443))
        for bad in ("", "bad host", "https://", "http:///x", "a" * 400, "exa mple.com"):
            with self.assertRaises(Exception) as cm:
                sec._parse_tls_target(bad)
            self.assertEqual(getattr(cm.exception, "status_code", None), 400, bad)
        with self.assertRaises(Exception):
            sec._parse_tls_target("example.com", "abc")
        with self.assertRaises(Exception):
            sec._parse_tls_target("example.com", 70000)

    def test_02_build_report_warnings(self):
        now = 1_800_000_000
        leaf = {"subject": "CN=a.test", "issuer": "CN=a.test",
                "not_before": now - 86400 * 400, "not_after": now - 86400}
        rep = sec.build_tls_report("a.test", 443, leaf=leaf, chain=[leaf], verified=False,
                                   verify_error="certificate has expired", tls_version="TLSv1",
                                   cipher="AES", now=now)
        self.assertTrue(rep["self_signed"])
        self.assertEqual(rep["days_left"], -1)
        joined = " | ".join(rep["warnings"])
        self.assertIn("过期", joined)
        self.assertIn("自签名", joined)
        self.assertIn("TLS 协议版本过旧", joined)
        self.assertFalse(rep["verified"])
        # 正常证书：无告警，剩余天数正确
        good = {"subject": "CN=good.test", "issuer": "CN=CA", "not_before": now - 86400,
                "not_after": now + 86400 * 60}
        rep2 = sec.build_tls_report("good.test", 443, leaf=good, chain=[good, {"issuer": "CN=CA"}],
                                    verified=True, verify_error="", tls_version="TLSv1.3",
                                    cipher="X", now=now)
        self.assertEqual(rep2["warnings"], [])
        self.assertEqual(rep2["days_left"], 60)
        self.assertEqual(rep2["chain_len"], 2)
        # 临期
        soon = {"subject": "CN=s.test", "issuer": "CN=CA", "not_after": now + 86400 * 5}
        rep3 = sec.build_tls_report("s.test", 443, leaf=soon, chain=[soon], verified=True,
                                    verify_error="", tls_version="TLSv1.3", cipher="X", now=now)
        self.assertTrue(any("天内过期" in w for w in rep3["warnings"]))

    def test_03_inspect_refused_and_http(self):
        with mock.patch.object(sec.socket, "create_connection", side_effect=OSError("refused")):
            rep = sec.tls_inspect("example.com")
        self.assertFalse(rep["ok"])
        self.assertIn("连接失败", rep["error"])
        with mock.patch.object(sec.socket, "create_connection", side_effect=OSError("refused")):
            r = self.client.post("/api/tls/inspect", json={"target": "example.com"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["ok"])
        r2 = self.client.post("/api/tls/inspect", json={"target": "bad host"})
        self.assertEqual(r2.status_code, 400)
        r3 = self.client.post("/api/tls/inspect", json=["x"])
        self.assertEqual(r3.status_code, 400)


# ---------------------------------------------------------------------------
# 35 审计日志哈希链
# ---------------------------------------------------------------------------
class AuditChainTests(_Base):
    ROWS = [
        {"ts": 1, "action": "instance.start", "sid": "s1", "host": "local", "detail": "ok"},
        {"ts": 2, "action": "tag.set", "sid": "s1", "host": "local", "detail": "vip"},
        {"ts": 3, "action": "host.meta", "sid": "", "host": "local", "detail": "g=电商"},
    ]

    def test_01_hash_deterministic_and_sensitive(self):
        a = sec.audit_hash(sec.AUDIT_GENESIS, self.ROWS[0])
        b = sec.audit_hash(sec.AUDIT_GENESIS, self.ROWS[0])
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)
        c = sec.audit_hash(sec.AUDIT_GENESIS, dict(self.ROWS[0], detail="tampered"))
        self.assertNotEqual(a, c)
        entries = sec.build_audit_chain(self.ROWS)
        self.assertEqual(entries[0]["prev"], sec.AUDIT_GENESIS)
        self.assertEqual(entries[1]["prev"], entries[0]["hash"])
        self.assertEqual(entries[2]["prev"], entries[1]["hash"])

    def test_02_anchor_incremental_match_and_tamper(self):
        sec.audit_anchor_after_write(self.ROWS[:2])
        sec.audit_anchor_after_write(self.ROWS)
        snap = sec.audit_chain_snapshot(self.ROWS)
        self.assertEqual(snap["count"], 3)
        self.assertEqual(snap["anchor_state"], "match")
        self.assertTrue(snap["anchor_ok"])
        self.assertEqual(snap["tip"], sec.build_audit_chain(self.ROWS)[-1]["hash"])
        # 篡改内容
        bad = [dict(r) for r in self.ROWS]
        bad[1]["detail"] = "tampered"
        snap2 = sec.audit_chain_snapshot(bad)
        self.assertEqual(snap2["anchor_state"], "mismatch")
        self.assertFalse(snap2["anchor_ok"])
        # 截断尾部
        snap3 = sec.audit_chain_snapshot(self.ROWS[:2])
        self.assertFalse(snap3["anchor_ok"])
        # 重置
        sec.audit_anchor_reset()
        snap4 = sec.audit_chain_snapshot([])
        self.assertEqual(snap4["count"], 0)
        self.assertTrue(snap4["anchor_ok"])

    def test_03_first_read_initializes_anchor(self):
        snap = sec.audit_chain_snapshot(self.ROWS)
        self.assertEqual(snap["anchor_state"], "initialized")
        self.assertTrue(snap["anchor_ok"])
        snap2 = sec.audit_chain_snapshot(self.ROWS)
        self.assertEqual(snap2["anchor_state"], "match")

    def test_04_store_audit_updates_anchor(self):
        sc.audit("first.action", detail="d1")
        sc.audit("second.action", sid="s9", detail="d2")
        snap = sec.audit_chain_snapshot()
        self.assertEqual(snap["count"], 2)
        self.assertTrue(snap["anchor_ok"], snap)
        rows = json.loads((self.dir / "audit_log.json").read_text(encoding="utf-8"))
        rows[0]["detail"] = "改过了"
        (self.dir / "audit_log.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        snap2 = sec.audit_chain_snapshot()
        self.assertFalse(snap2["anchor_ok"])

    def test_05_verify_and_export_endpoints(self):
        sc.audit("one", detail="a")
        sc.audit("two", detail="token=abcdefghijklmnop123")
        r = self.client.get("/api/audit/verify")
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(v["count"], 2)
        self.assertTrue(v["anchor_ok"])
        self.assertEqual(v["algo"], "sha256")
        r2 = self.client.get("/api/audit/export")
        self.assertEqual(r2.status_code, 200, r2.text)
        ex = r2.json()
        self.assertEqual(ex["format"], "cdp-audit-chain")
        self.assertEqual(ex["count"], 2)
        prev = sec.AUDIT_GENESIS
        for i, row in enumerate(ex["rows"]):
            self.assertEqual(row["index"], i)
            self.assertEqual(row["prev"], prev)
            h = sec.audit_hash(prev, {"ts": row["ts"], "action": row["action"], "sid": row["sid"],
                                      "host": row["host"], "detail": row["detail"]})
            self.assertEqual(row["hash"], h)
            prev = h
        self.assertEqual(ex["tip"], prev)
        self.assertNotIn("abcdefghijklmnop123", json.dumps(ex, ensure_ascii=False))
        self.assertTrue(any(c["action"] == "audit.export" for c in self.audit.calls))

    def test_06_audit_clear_resets_anchor(self):
        sc.audit("before.clear")
        self.assertTrue(self.client.get("/api/audit/verify").json()["anchor_ok"])
        with mock.patch.object(main, "require_approval", lambda *a, **k: None):
            r = self.client.delete("/api/audit")
        self.assertEqual(r.status_code, 200, r.text)
        v = self.client.get("/api/audit/verify").json()
        self.assertEqual(v["count"], 0)
        self.assertTrue(v["anchor_ok"], v)

    def test_07_get_audit_applies_custom_redaction(self):
        sc.audit("room.open", detail="room=secretroom-1")
        self.client.post("/api/redact/rules", json={
            "name": "房间", "pattern": r"secretroom-\d+", "replacement": "[ROOM]"})
        rows = self.client.get("/api/audit").json()["rows"]
        self.assertTrue(rows)
        self.assertIn("[ROOM]", rows[0]["detail"])
        self.assertNotIn("secretroom-1", json.dumps(rows, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=1)
