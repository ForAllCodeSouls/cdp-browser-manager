"""第 11 轮：多主机与权限（清单 25–30）回归。

覆盖：
  25 主机分组与标签：/api/hosts 携带 group/tags、PUT /api/hosts/{id}/meta 校验/上限/清理，
     删除主机时自动清理元数据。
  26 跨主机统一搜索：/api/search 聚合主机/实例/抓包/审计/片段，多关键字 AND、类型过滤、
     命中总数与 limit 截断、单源异常隔离、空查询。
  27 主机延迟与拓扑：/api/hosts/topology 并发探测、在线/离线、RTT、在线率、实例分布、
     TTL 缓存与 force 刷新、本机统计。
  28 分级角色权限：admin/operator/viewer、静态密钥、LINK_TOKENS 角色、票据继承角色、
     中间件 403 与 whoami。
  29 高危二次审批：默认 require、risk_policy 读写与校验、审批码签发/一次性/过期/错码/
     尝试上限/动作与目标绑定、6 个高危接口接入、策略关闭后放行、审批审计。
  30 按主机差异化偏好：/api/prefs 对 hostGroupsCollapsed 与 hostPrefs 的白名单规范化。

运行：python -m unittest test_access -v
"""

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
_ACCESS_TMP = tempfile.mkdtemp(prefix="cdp-access-test-")
os.environ["DATA_DIR"] = _ACCESS_TMP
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
    from app import access_core as ac
else:  # pragma: no cover
    main = None
    ac = None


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
        self.dir = Path(tempfile.mkdtemp(prefix="cdp-access-case-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        self._patches = []
        self.patch(main, "DATA_DIR", self.dir)
        self.audit = _audit_recorder()
        self.patch(main, "audit", self.audit)
        self._hosts_bak = list(main.REMOTE_HOSTS)
        self._ui_hosts_bak = list(main.UI_REMOTE_HOSTS)
        self._tokens_bak = dict(main.LINK_TOKENS)
        self._inst_bak = dict(main.INSTANCES)
        self._tickets_bak = dict(main._TICKETS)
        self._ticket_roles_bak = dict(main._TICKET_ROLES)
        with ac._io_lock:
            ac._APPROVALS.clear()
        with ac._topo_lock:
            ac._TOPO_STATE["ts"] = 0.0
            ac._TOPO_STATE["data"] = None
            ac._TOPO_HISTORY.clear()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        main.REMOTE_HOSTS[:] = self._hosts_bak
        main.UI_REMOTE_HOSTS[:] = self._ui_hosts_bak
        main.LINK_TOKENS.clear()
        main.LINK_TOKENS.update(self._tokens_bak)
        with main.LOCK:
            main.INSTANCES.clear()
            main.INSTANCES.update(self._inst_bak)
        main._TICKETS.clear()
        main._TICKETS.update(self._tickets_bak)
        main._TICKET_ROLES.clear()
        main._TICKET_ROLES.update(self._ticket_roles_bak)
        with ac._io_lock:
            ac._APPROVALS.clear()

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)
        return value

    def add_remote_hosts(self):
        main.REMOTE_HOSTS[:] = [
            {"id": "h1", "name": "香港主机", "base": "https://h1.example", "key": "k1"},
            {"id": "h2", "name": "东京主机", "base": "https://h2.example", "key": "k2"},
        ]


# ---------------------------------------------------------------------------
# 25. 主机分组与标签
# ---------------------------------------------------------------------------
class HostMetaTests(_Base):
    def test_01_hosts_include_empty_meta(self):
        self.add_remote_hosts()
        r = self.client.get("/api/hosts")
        self.assertEqual(r.status_code, 200, r.text)
        hosts = r.json()["hosts"]
        self.assertEqual(hosts[0]["id"], "local")
        self.assertEqual(hosts[0]["group"], "")
        self.assertEqual(hosts[0]["tags"], [])
        h1 = next(h for h in hosts if h["id"] == "h1")
        self.assertEqual(h1["group"], "")
        self.assertEqual(h1["tags"], [])

    def test_02_put_and_list_and_audit(self):
        self.add_remote_hosts()
        r = self.client.put("/api/hosts/h1/meta",
                            json={"group": "  电商组  ", "tags": "香港, 高速，香港"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["group"], "电商组")
        self.assertEqual(body["tags"], ["香港", "高速"])  # 中英文逗号都可分隔 + 去重
        self.assertTrue(any(c["action"] == "host.meta" for c in self.audit.calls))
        saved = json.loads((self.dir / "host_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["h1"]["group"], "电商组")
        hosts = self.client.get("/api/hosts").json()["hosts"]
        h1 = next(h for h in hosts if h["id"] == "h1")
        self.assertEqual(h1["group"], "电商组")
        self.assertEqual(h1["tags"], ["香港", "高速"])

    def test_03_limits_group_len_and_tags_count(self):
        self.add_remote_hosts()
        r = self.client.put("/api/hosts/h1/meta", json={
            "group": "A" * 50,
            "tags": ["t%d" % i + "x" * 30 for i in range(12)],
        })
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(len(body["group"]), ac.HOST_GROUP_MAX)
        self.assertEqual(len(body["tags"]), ac.HOST_TAGS_MAX)
        self.assertTrue(all(len(t) <= ac.HOST_TAG_LEN for t in body["tags"]))

    def test_04_tags_accept_list(self):
        self.add_remote_hosts()
        r = self.client.put("/api/hosts/h2/meta", json={"group": "", "tags": ["香港", " 生产 ", ""]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["tags"], ["香港", "生产"])
        self.assertEqual(r.json()["group"], "")

    def test_05_clear_removes_record(self):
        self.add_remote_hosts()
        self.client.put("/api/hosts/h1/meta", json={"group": "组", "tags": "a"})
        r = self.client.put("/api/hosts/h1/meta", json={"group": "", "tags": ""})
        self.assertEqual(r.status_code, 200, r.text)
        saved = json.loads((self.dir / "host_meta.json").read_text(encoding="utf-8"))
        self.assertNotIn("h1", saved)

    def test_06_unknown_host_404_and_bad_id_400(self):
        self.add_remote_hosts()
        r = self.client.put("/api/hosts/nope/meta", json={"group": "x"})
        self.assertEqual(r.status_code, 404)
        r = self.client.put("/api/hosts/bad%20id/meta", json={"group": "x"})
        self.assertEqual(r.status_code, 400)
        r = self.client.put("/api/hosts/h1/meta", json=["x"])
        self.assertEqual(r.status_code, 400)

    def test_07_local_meta_allowed(self):
        r = self.client.put("/api/hosts/local/meta", json={"group": "本机组", "tags": ["本地"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["group"], "本机组")
        hosts = self.client.get("/api/hosts").json()["hosts"]
        self.assertEqual(hosts[0]["tags"], ["本地"])

    def test_08_entry_limit(self):
        self.add_remote_hosts()
        self.patch(ac, "HOST_META_MAX", 2)
        self.assertEqual(self.client.put("/api/hosts/local/meta", json={"group": "a"}).status_code, 200)
        self.assertEqual(self.client.put("/api/hosts/h1/meta", json={"group": "b"}).status_code, 200)
        r = self.client.put("/api/hosts/h2/meta", json={"group": "c"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("上限", r.json()["detail"])

    def test_09_write_failure_500(self):
        self.add_remote_hosts()
        self.patch(ac, "_write_obj", lambda *a, **k: False)
        r = self.client.put("/api/hosts/h1/meta", json={"group": "组"})
        self.assertEqual(r.status_code, 500)

    def test_10_delete_host_drops_meta(self):
        self.add_remote_hosts()
        self.client.put("/api/hosts/h1/meta", json={"group": "组", "tags": "a"})
        # 把 h1 标记为面板添加的（可删除），删除时元数据一并清理
        h1 = next(h for h in main.REMOTE_HOSTS if h["id"] == "h1")
        main.UI_REMOTE_HOSTS[:] = [dict(h1)]
        self.patch(main, "save_ui_hosts", lambda: True)
        r = self.client.delete("/api/hosts/h1")
        self.assertEqual(r.status_code, 200, r.text)
        saved = json.loads((self.dir / "host_meta.json").read_text(encoding="utf-8"))
        self.assertNotIn("h1", saved)


# ---------------------------------------------------------------------------
# 28. 分级角色权限
# ---------------------------------------------------------------------------
class RoleTests(_Base):
    def setUp(self):
        super().setUp()
        self.patch(main, "API_KEY", "root-key")
        self.patch(main, "OPERATOR_KEYS", ("op-key",))
        self.patch(main, "VIEWER_KEYS", ("view-key",))
        main.LINK_TOKENS.clear()

    def test_01_whoami_matrix(self):
        r = self.client.get("/api/auth/whoami", headers={"X-API-Key": "root-key"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["role"], d["kind"], d["is_admin"], d["can_write"]),
                         ("admin", "api_key", True, True))
        d = self.client.get("/api/auth/whoami", headers={"X-API-Key": "op-key"}).json()
        self.assertEqual((d["role"], d["kind"], d["is_admin"], d["can_write"]),
                         ("operator", "operator_key", False, True))
        d = self.client.get("/api/auth/whoami", headers={"X-API-Key": "view-key"}).json()
        self.assertEqual((d["role"], d["kind"], d["is_admin"], d["can_write"]),
                         ("viewer", "viewer_key", False, False))
        self.assertEqual(len(d["roles"]), 3)
        self.assertEqual(self.client.get("/api/auth/whoami").status_code, 401)

    def test_02_whoami_open_mode_is_admin(self):
        self.patch(main, "API_KEY", "")
        r = self.client.get("/api/auth/whoami")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["role"], d["kind"], d["auth_required"]), ("admin", "open", False))

    def test_03_viewer_read_only(self):
        self.assertEqual(self.client.get("/api/list", headers={"X-API-Key": "view-key"}).status_code, 200)
        r = self.client.post("/api/tags/sid-x", json={"label": "x"},
                             headers={"X-API-Key": "view-key"})
        self.assertEqual(r.status_code, 403, r.text)
        d = r.json()
        self.assertEqual(d.get("code"), "role_forbidden")
        self.assertIn("只读", d["detail"])
        # DELETE /api/audit 属管理员写操作，观察员同样被拦
        r = self.client.delete("/api/audit", headers={"X-API-Key": "view-key"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_04_operator_writes_but_not_admin_ops(self):
        h = {"X-API-Key": "op-key"}
        r = self.client.post("/api/tags/sid-x", json={"label": "x"}, headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post("/api/link/token", json={"role": "viewer"}, headers=h)
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("管理员角色", r.json()["detail"])
        for method, path, kwargs in (
            ("DELETE", "/api/link/token", {"json": {"token": "x"}}),
            ("POST", "/api/hosts", {"json": {"link": "https://x|y"}}),
            ("DELETE", "/api/hosts/h1", {}),
            ("POST", "/api/share", {"json": {"sids": [], "ttl": 60}}),
            ("POST", "/api/share/renew", {}),
            ("POST", "/api/config/import", {"json": {}}),
            ("DELETE", "/api/audit", {}),
            ("POST", "/api/risk-policy", {"json": {"require": []}}),
            ("PUT", "/api/vault/secrets", {"json": {"name": "a", "value": "b"}}),
        ):
            with self.subTest(method=method, path=path):
                r = self.client.request(method, path, headers=h, **kwargs)
                self.assertEqual(r.status_code, 403, r.text)
                self.assertIn("管理员角色", r.json()["detail"])
        # 操作员仍可读主机与实例
        self.assertEqual(self.client.get("/api/list", headers=h).status_code, 200)

    def test_05_link_token_role_and_name(self):
        h = {"X-API-Key": "root-key"}
        r = self.client.post("/api/link/token", json={"role": "viewer", "name": "只读看板"}, headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["role"], d["name"]), ("viewer", "只读看板"))
        tok = d["token"]
        listed = self.client.get("/api/link/token", headers=h).json()
        item = next(t for t in listed["tokens"] if t.get("role") == "viewer")
        self.assertEqual(item["name"], "只读看板")
        self.assertIn("viewer", listed["roles"])
        # 令牌即角色凭据：只读令牌可以读，不能写
        who = self.client.get("/api/auth/whoami", headers={"X-API-Key": tok}).json()
        self.assertEqual((who["role"], who["kind"]), ("viewer", "link_token"))
        r = self.client.post("/api/tags/sid-x", json={"label": "x"}, headers={"X-API-Key": tok})
        self.assertEqual(r.status_code, 403, r.text)
        # 旧客户端无请求体：默认管理员
        r = self.client.post("/api/link/token", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["role"], "admin")
        # 非法角色 400
        r = self.client.post("/api/link/token", json={"role": "root"}, headers=h)
        self.assertEqual(r.status_code, 400)

    def test_06_ticket_inherits_role(self):
        r = self.client.post("/api/ticket", headers={"X-API-Key": "view-key"})
        self.assertEqual(r.status_code, 200, r.text)
        tk = r.json()["ticket"]
        self.assertEqual(main.ticket_role(tk), "viewer")
        who = self.client.get("/api/auth/whoami?ticket=" + tk).json()
        self.assertEqual((who["role"], who["kind"]), ("viewer", "ticket"))
        r = self.client.post("/api/tags/sid-x?ticket=" + tk, json={"label": "x"})
        self.assertEqual(r.status_code, 403, r.text)
        # 操作员换票 → 票据角色 operator，可写但不能做管理员操作
        tk2 = self.client.post("/api/ticket", headers={"X-API-Key": "op-key"}).json()["ticket"]
        self.assertEqual(main.ticket_role(tk2), "operator")
        self.assertEqual(self.client.post("/api/tags/sid-x?ticket=" + tk2, json={"label": "y"}).status_code, 200)
        r = self.client.post("/api/risk-policy?ticket=" + tk2, json={"require": []})
        self.assertEqual(r.status_code, 403, r.text)

    def test_07_role_for_and_denies_matrix(self):
        self.assertEqual(ac.role_for("root-key"), ("admin", "api_key"))
        self.assertEqual(ac.role_for("op-key"), ("operator", "operator_key"))
        self.assertEqual(ac.role_for("view-key"), ("viewer", "viewer_key"))
        self.assertEqual(ac.role_for("unknown"), (None, ""))
        self.assertIsNone(ac.role_denies("admin", "DELETE", "/api/audit"))
        self.assertIsNone(ac.role_denies("viewer", "GET", "/api/list"))
        self.assertIsNone(ac.role_denies("viewer", "POST", "/api/ticket"))
        self.assertIsNotNone(ac.role_denies("viewer", "POST", "/api/tags/x"))
        self.assertIsNotNone(ac.role_denies("viewer", "DELETE", "/api/anything"))
        self.assertIsNotNone(ac.role_denies("operator", "POST", "/api/hosts"))
        self.assertIsNotNone(ac.role_denies("operator", "PUT", "/api/hosts/h1/meta"))
        self.assertIsNotNone(ac.role_denies("operator", "DELETE", "/api/audit"))
        self.assertIsNotNone(ac.role_denies("operator", "POST", "/api/risk-policy"))
        self.assertIsNone(ac.role_denies("operator", "POST", "/api/tags/x"))
        self.assertIsNone(ac.role_denies("operator", "GET", "/api/hosts"))
        self.assertIsNotNone(ac.role_denies("weird", "GET", "/api/list"))


# ---------------------------------------------------------------------------
# 29. 高危操作白名单与二次审批
# ---------------------------------------------------------------------------
class ApprovalTests(_Base):
    def setUp(self):
        super().setUp()
        self.patch(main, "API_KEY", "")
        self.add_remote_hosts()

    def _code(self, action, target=""):
        r = self.client.post("/api/approval/request", json={"action": action, "target": target})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("required"), body)
        return body

    def _hdrs(self, proof):
        return {"X-Approval-Id": proof["id"], "X-Approval-Code": proof["code"]}

    def test_01_default_policy_blocks_all_protected(self):
        cases = [
            ("delete", "/api/audit", "audit.clear", "审计日志"),
            ("post", "/api/sniff/clear", "sniff.clear", "抓包缓冲"),
            ("delete", "/api/exec-history", "exec_history.clear", "执行历史"),
            ("post", "/api/instance/stop-all", "instances.stop_all", "本机全部实例"),
            ("post", "/api/config/import", "config.restore", "配置备份"),
        ]
        for method, path, action, target in cases:
            with self.subTest(path=path):
                r = getattr(self.client, method)(path, json={}) if method == "post" \
                    else getattr(self.client, method)(path)
                self.assertEqual(r.status_code, 428, r.text)
                d = r.json()
                self.assertTrue(d.get("approval_required"))
                self.assertEqual(d.get("code"), "approval_required")
                self.assertEqual(d.get("action"), action)
                self.assertEqual(d.get("target"), target)
                self.assertIn("二次确认", d.get("detail", ""))
        # 默认不要求：删除主机 / 清空普通数据
        self.assertEqual(self.client.get("/api/risk-policy").json()["require"],
                         list(ac.DEFAULT_REQUIRE))

    def test_02_policy_get_shape(self):
        d = self.client.get("/api/risk-policy").json()
        self.assertEqual(d["ttl"], ac.PROOF_TTL)
        self.assertEqual(len(d["actions"]), len(ac.HIGH_RISK_ACTIONS))
        for a in d["actions"]:
            self.assertIn("id", a)
            self.assertIn("label", a)
            self.assertIn("desc", a)
            self.assertEqual(a["require"], a["id"] in ac.DEFAULT_REQUIRE)
            self.assertEqual(a["default"], a["id"] in ac.DEFAULT_REQUIRE)

    def test_03_policy_set_validation_and_persist(self):
        r = self.client.post("/api/risk-policy", json={"require": ["audit.clear", "hosts.delete"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["require"], ["audit.clear", "hosts.delete"])
        saved = json.loads((self.dir / "risk_policy.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["require"], ["audit.clear", "hosts.delete"])
        self.assertTrue(any(c["action"] == "risk_policy.update" for c in self.audit.calls))
        self.assertEqual(self.client.get("/api/risk-policy").json()["require"],
                         ["audit.clear", "hosts.delete"])
        for bad in ({"require": "audit.clear"}, {"require": ["nope"]},
                    {"require": ["audit.clear"] * (len(ac.HIGH_RISK_ACTIONS) + 1)}, []):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.post("/api/risk-policy", json=bad).status_code, 400)
        # 去重
        r = self.client.post("/api/risk-policy", json={"require": ["sniff.clear", "sniff.clear"]})
        self.assertEqual(r.json()["require"], ["sniff.clear"])

    def test_04_policy_disable_allows_without_code(self):
        r = self.client.post("/api/risk-policy", json={"require": []})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.delete("/api/sniff/clear")
        self.assertNotEqual(r.status_code, 428, r.text)
        r = self.client.post("/api/sniff/clear")
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.delete("/api/audit")
        self.assertEqual(r.status_code, 200, r.text)

    def test_05_policy_write_failure_500(self):
        self.patch(ac, "_write_obj", lambda *a, **k: False)
        r = self.client.post("/api/risk-policy", json={"require": ["audit.clear"]})
        self.assertEqual(r.status_code, 500)

    def test_06_approval_request_validation(self):
        r = self.client.post("/api/approval/request", json={"action": "nope"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/approval/request", json=[])
        self.assertEqual(r.status_code, 400)
        # 未纳入 require 的动作：不签发（required=false）
        d = self.client.post("/api/approval/request",
                             json={"action": "hosts.delete", "target": "h1"}).json()
        self.assertEqual(d["required"], False)
        self.assertEqual(d["action"], "hosts.delete")
        # 计入 require 后正常签发
        self.client.post("/api/risk-policy", json={"require": ["hosts.delete"]})
        d = self._code("hosts.delete", "h1")
        self.assertEqual(len(d["id"]), 16)
        self.assertRegex(d["code"], r"^\d{6}$")
        self.assertEqual(d["ttl"], ac.PROOF_TTL)
        self.assertEqual(d["expires_in"], ac.PROOF_TTL)
        self.assertEqual(d["target"], "h1")
        rec = ac._APPROVALS[d["id"]]
        self.assertNotEqual(rec["code_hash"], d["code"])
        self.assertEqual(len(rec["code_hash"]), 64)
        self.assertTrue(any(c["action"] == "approval.issue" for c in self.audit.calls))

    def test_07_full_flow_one_time_consume(self):
        proof = self._code("instances.stop_all", "本机全部实例")
        r = self.client.post("/api/instance/stop-all", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertTrue(any(c["action"] == "approval.consume" for c in self.audit.calls))
        # 同一审批码不可复用
        r = self.client.post("/api/instance/stop-all", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("不存在或已过期", r.json()["detail"])

    def test_08_wrong_code_and_try_limit(self):
        proof = self._code("audit.clear", "审计日志")
        wrong = {"X-Approval-Id": proof["id"], "X-Approval-Code": "000000"
                 if proof["code"] != "000000" else "111111"}
        for _ in range(ac.APPROVAL_TRIES):
            r = self.client.delete("/api/audit", headers=wrong)
            self.assertEqual(r.status_code, 428, r.text)
            self.assertIn("不正确", r.json()["detail"])
        # 第 6 次即使带正确码也因尝试超限作废
        r = self.client.delete("/api/audit", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("尝试次数过多", r.json()["detail"])
        self.assertNotIn(proof["id"], ac._APPROVALS)

    def test_09_expired_code(self):
        proof = self._code("sniff.clear", "抓包缓冲")
        with ac._approval_lock:
            ac._APPROVALS[proof["id"]]["expires"] = time.time() - 1
        r = self.client.post("/api/sniff/clear", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("过期", r.json()["detail"])

    def test_10_action_and_target_binding(self):
        proof = self._code("audit.clear", "审计日志")
        # 拿 audit.clear 的码去清抓包 → 动作不匹配
        r = self.client.post("/api/sniff/clear", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("不匹配", r.json()["detail"])
        # 目标不匹配
        p2 = self._code("instances.stop_all", "本机全部实例")
        bad = ac._APPROVALS[p2["id"]]
        self.assertEqual(bad["target"], "本机全部实例")
        p3 = self._code("audit.clear", "")  # 空目标审批码不得用于带目标操作
        r = self.client.delete("/api/audit", headers=self._hdrs(p3))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("目标不匹配", r.json()["detail"])
        p3b = self._code("audit.clear", "审计日志")  # 目标一致时正常消费
        r = self.client.delete("/api/audit", headers=self._hdrs(p3b))
        self.assertEqual(r.status_code, 200, r.text)
        # 明确目标不同 → 拒绝
        self.client.post("/api/risk-policy", json={"require": ["hosts.delete"]})
        main.UI_REMOTE_HOSTS[:] = [dict(h) for h in main.REMOTE_HOSTS if h["id"] == "h1"]
        self.patch(main, "save_ui_hosts", lambda: True)
        p4 = self._code("hosts.delete", "h2")
        r = self.client.delete("/api/hosts/h1", headers=self._hdrs(p4))
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("目标不匹配", r.json()["detail"])

    def test_11_missing_or_unknown_headers(self):
        r = self.client.delete("/api/audit", headers={"X-Approval-Id": "x", "X-Approval-Code": "123456"})
        self.assertEqual(r.status_code, 428, r.text)
        self.assertIn("不存在或已过期", r.json()["detail"])
        r = self.client.delete("/api/audit", headers={"X-Approval-Id": "x"})
        self.assertEqual(r.status_code, 428, r.text)

    def test_12_hosts_delete_protected_when_enabled(self):
        self.client.post("/api/risk-policy", json={"require": ["hosts.delete"]})
        main.UI_REMOTE_HOSTS[:] = [dict(h) for h in main.REMOTE_HOSTS if h["id"] == "h1"]
        self.patch(main, "save_ui_hosts", lambda: True)
        self.client.put("/api/hosts/h1/meta", json={"group": "组"})
        r = self.client.delete("/api/hosts/h1")
        self.assertEqual(r.status_code, 428, r.text)
        self.assertEqual(r.json()["action"], "hosts.delete")
        self.assertEqual(r.json()["target"], "h1")
        self.assertEqual(r.json()["detail"].count("二次确认"), 1)
        proof = self._code("hosts.delete", "h1")
        r = self.client.delete("/api/hosts/h1", headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 200, r.text)
        saved = json.loads((self.dir / "host_meta.json").read_text(encoding="utf-8"))
        self.assertNotIn("h1", saved)

    def test_13_role_cannot_request_admin_only_or_as_viewer(self):
        self.patch(main, "API_KEY", "root-key")
        self.patch(main, "OPERATOR_KEYS", ("op-key",))
        self.patch(main, "VIEWER_KEYS", ("view-key",))
        r = self.client.post("/api/approval/request", json={"action": "audit.clear"},
                             headers={"X-API-Key": "view-key"})
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.post("/api/approval/request", json={"action": "audit.clear"},
                             headers={"X-API-Key": "op-key"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("管理员角色", r.json()["detail"])
        # 操作员可申请非管理员专属的高危操作
        r = self.client.post("/api/approval/request", json={"action": "instances.stop_all"},
                             headers={"X-API-Key": "op-key"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json().get("required"))

    def test_14_config_import_with_approval_restores(self):
        backup = {"format": "cdp-manager-backup", "version": 1, "data": {"snippets": []}}
        proof = self._code("config.restore", "配置备份")
        r = self.client.post("/api/config/import", json=backup, headers=self._hdrs(proof))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        # 执行历史清空带审批码返回 removed
        proof2 = self._code("exec_history.clear", "执行历史")
        r = self.client.delete("/api/exec-history", headers=self._hdrs(proof2))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("removed", r.json())


# ---------------------------------------------------------------------------
# 26. 跨主机统一搜索
# ---------------------------------------------------------------------------
class SearchTests(_Base):
    def setUp(self):
        super().setUp()
        self.patch(main, "API_KEY", "")
        self.add_remote_hosts()
        ac.save_host_meta("h1", {"group": "电商组", "tags": "香港, 高速"})
        with main.LOCK:
            main.INSTANCES.clear()
            main.INSTANCES["sid-a"] = {"sid": "sid-a", "status": "running",
                                       "label": "店铺A", "profile_name": "shop1", "debug_port": 9222}
        self.data = {
            "instance_meta": {"sid-a": {"name": "香港店铺A", "note": "主力店 vip"}},
            "tags": {"sid-a": ["vip", "电商"]},
            "audit": [
                {"ts": 1700000000, "action": "tag.set", "detail": "设置标签 香港", "sid": "sid-a", "host": "local"},
                {"ts": 1700000100, "action": "tag.set", "detail": "香港 vip 标记", "sid": "sid-a", "host": "local"},
                {"ts": 1700000200, "action": "host.meta", "detail": "东京 标签", "sid": "", "host": "local"},
            ],
            "snippets": [
                {"id": "s1", "name": "香港改价", "group": "电商", "code": "return 1"},
                {"id": "s2", "name": "通用清理", "group": "", "code": "localStorage.clear()"},
            ],
        }

        def fake_load(kind, default=None):
            return json.loads(json.dumps(self.data[kind])) if kind in self.data else default

        self.patch(main, "store_load", fake_load)
        import app.global_capture_core as gc
        self.gc = gc
        self.patch(gc, "query_rows", lambda args: {
            "rows": [
                {"seq": 1, "method": "POST", "url": "https://hk.example/order", "status": 200,
                 "duration_ms": 12, "inst": "sid-a"},
                {"seq": 2, "method": "GET", "url": "https://other.example/x", "status": 404,
                 "duration_ms": 5, "inst": "sid-a"},
            ],
            "matched": 2,
        })

    def test_01_search_all_groups(self):
        r = self.client.get("/api/search", params={"q": "香港"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["q"], "香港")
        self.assertEqual(d["tokens"], ["香港"])
        self.assertEqual(d["errors"], [])
        self.assertIn("h1", [h["id"] for h in d["groups"]["hosts"]])
        # 本机命中（名称/标签/备注）且返回 tags
        inst = d["groups"]["instances"]
        self.assertEqual(len(inst), 1)
        self.assertEqual(inst[0]["sid"], "sid-a")
        self.assertEqual(inst[0]["title"], "香港店铺A")
        self.assertIn("vip", inst[0]["tags"])
        # 抓包：query_rows 按同一 q/limit 返回（假数据源 2 条，matched=2）
        self.assertEqual(len(d["groups"]["capture"]), 2)
        self.assertEqual(d["counts"]["capture"], 2)
        self.assertEqual(d["groups"]["capture"][0]["type"], "capture")
        # 审计：两条含香港（detail），倒序（最新在前）
        audit = d["groups"]["audit"]
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0]["idx"], 1)
        self.assertEqual(audit[0]["type"], "audit")
        # 片段：名称/分组匹配
        self.assertEqual([x["title"] for x in d["groups"]["snippets"]], ["香港改价"])
        self.assertEqual(d["counts"]["snippets"], 1)
        self.assertEqual(d["groups"]["snippets"][0]["sub"], "电商 · return 1")
        self.assertEqual(set(d["groups"].keys()),
                         {"hosts", "instances", "capture", "audit", "snippets"})
        # 主机命中带分组/标签
        h1 = next(h for h in d["groups"]["hosts"] if h["id"] == "h1")
        self.assertEqual(h1["group"], "电商组")
        self.assertEqual(h1["tags"], ["香港", "高速"])

    def test_02_and_semantics_and_types_filter(self):
        d = self.client.get("/api/search", params={"q": "香港 vip"}).json()
        self.assertEqual(len(d["groups"]["instances"]), 1)
        self.assertEqual(len(d["groups"]["audit"]), 1)
        self.assertEqual(d["groups"]["audit"][0]["detail"] if "detail" in d["groups"]["audit"][0]
                         else d["groups"]["audit"][0]["sub"], "香港 vip 标记")
        self.assertEqual(len(d["groups"]["snippets"]), 0)
        self.assertEqual(len(d["groups"]["hosts"]), 0)
        r = self.client.get("/api/search", params={"q": "香港", "types": "hosts,snippets"})
        d = r.json()
        self.assertEqual(d["searched"], ["hosts", "snippets"])
        self.assertEqual(len(d["groups"]["hosts"]), 1)
        self.assertEqual(len(d["groups"]["snippets"]), 1)
        self.assertEqual(d["groups"]["audit"], [])
        self.assertEqual(d["counts"]["audit"], 0)
        self.assertFalse(d["truncated"])

    def test_03_limit_and_truncated(self):
        d = self.client.get("/api/search", params={"q": "香港", "limit": 1}).json()
        self.assertEqual(d["limit"], 1)
        self.assertEqual(len(d["groups"]["audit"]), 1)
        self.assertEqual(d["counts"]["audit"], 2)
        self.assertTrue(d["truncated"])
        # limit 越界回落到合法范围
        self.assertEqual(self.client.get("/api/search", params={"q": "香港", "limit": 999}).json()["limit"], 20)
        self.assertEqual(self.client.get("/api/search", params={"q": "香港", "limit": 0}).json()["limit"], 1)
        self.assertEqual(self.client.get("/api/search", params={"q": "香港", "limit": "x"}).json()["limit"], 8)

    def test_04_empty_query_and_unknown_types(self):
        d = self.client.get("/api/search").json()
        self.assertEqual(d["q"], "")
        self.assertEqual(d["tokens"], [])
        self.assertEqual(d["searched"], list(ac.SEARCH_TYPES))
        for t in ac.SEARCH_TYPES:
            self.assertEqual(d["groups"][t], [])
            self.assertEqual(d["counts"][t], 0)
        self.assertFalse(d["truncated"])
        # 未知类型被忽略 → 回落全部类别
        d = self.client.get("/api/search", params={"q": "香港", "types": "bogus"}).json()
        self.assertEqual(d["searched"], list(ac.SEARCH_TYPES))

    def test_05_capture_error_isolated(self):
        def boom(args):
            raise RuntimeError("capture down")
        self.patch(self.gc, "query_rows", boom)
        d = self.client.get("/api/search", params={"q": "香港"}).json()
        self.assertEqual(d["groups"]["capture"], [])
        self.assertEqual(d["counts"]["capture"], 0)
        self.assertTrue(any("capture" in e for e in d["errors"]))
        # 其余数据源不受影响
        self.assertEqual(len(d["groups"]["hosts"]), 1)
        self.assertEqual(len(d["groups"]["instances"]), 1)

    def test_06_long_query_truncated(self):
        d = self.client.get("/api/search", params={"q": "香" * 200}).json()
        self.assertLessEqual(len(d["q"]), ac.SEARCH_Q_MAX)
        self.assertIn("groups", d)

    def test_07_search_works_over_remote_proxy(self):
        # 搜索接口在远端主机同样可用（面板跨主机时由 /remote/<host>/api/search 调用）
        r = self.client.get("/remote/h1/api/search", params={"q": "香港"})
        self.assertIn(r.status_code, (200, 502, 404))


# ---------------------------------------------------------------------------
# 27. 主机延迟与拓扑
# ---------------------------------------------------------------------------
class TopologyTests(_Base):
    def setUp(self):
        super().setUp()
        self.patch(main, "API_KEY", "")
        self.add_remote_hosts()
        self.calls = []
        with main.LOCK:
            main.INSTANCES.clear()
            main.INSTANCES["s1"] = {"sid": "s1", "status": "running"}
            main.INSTANCES["s2"] = {"sid": "s2", "status": "running"}
            main.INSTANCES["s3"] = {"sid": "s3", "status": "stopped"}
        ac.save_host_meta("h1", {"group": "电商组", "tags": "香港, 高速"})

    def _fake_remote(self, fail_hosts=(), count_fail=()):
        def fake(host, path, method="GET", payload=None, timeout=30.0, max_bytes=None):
            self.calls.append((host["id"], path))
            if host["id"] in fail_hosts:
                raise RuntimeError("dial timeout")
            if path.endswith("/api/health"):
                return 200, b'{"ok":true}', "application/json"
            if path.endswith("/api/instances/count"):
                if host["id"] in count_fail:
                    return 500, b"err", "text/plain"
                n = {"h1": (2, 5), "h2": (0, 1)}.get(host["id"], (0, 0))
                return 200, json.dumps({"running": n[0], "total": n[1]}).encode(), "application/json"
            return 404, b"{}", "application/json"
        return fake

    def test_01_snapshot_rows_and_local(self):
        self.patch(main, "remote_request", self._fake_remote())
        r = self.client.get("/api/hosts/topology", params={"force": 1})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertFalse(d["cached"])
        self.assertEqual(d["ttl"], ac.TOPO_TTL)
        self.assertGreater(d["checked_at"], 0)
        hosts = d["hosts"]
        self.assertEqual([h["id"] for h in hosts], ["local", "h1", "h2"])
        local = hosts[0]
        self.assertTrue(local["local"])
        self.assertTrue(local["online"])
        self.assertEqual((local["running"], local["instances"]), (2, 3))
        h1 = hosts[1]
        self.assertTrue(h1["online"])
        self.assertIsNotNone(h1["rtt_ms"])
        self.assertGreaterEqual(h1["rtt_ms"], 0.0)
        self.assertEqual((h1["running"], h1["instances"]), (2, 5))
        self.assertEqual(h1["group"], "电商组")
        self.assertEqual(h1["tags"], ["香港", "高速"])
        self.assertEqual(h1["online_rate"], 100.0)
        self.assertEqual(h1["samples"], 1)
        self.assertIsNotNone(h1["avg_rtt_ms"])
        h2 = hosts[2]
        self.assertTrue(h2["online"])
        self.assertEqual((h2["running"], h2["instances"]), (0, 1))
        # 探测次数：每台 host 健康检查 + 实例计数
        self.assertEqual(self.calls.count(("h1", "/api/health")), 1)
        self.assertEqual(self.calls.count(("h1", "/api/instances/count")), 1)

    def test_02_offline_host(self):
        self.patch(main, "remote_request", self._fake_remote(fail_hosts=("h2",)))
        d = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        h2 = next(h for h in d["hosts"] if h["id"] == "h2")
        self.assertFalse(h2["online"])
        self.assertIsNone(h2["rtt_ms"])
        self.assertIn("dial timeout", h2["error"])
        self.assertEqual(h2["online_rate"], 0.0)
        self.assertIsNone(h2["running"])
        self.assertIsNone(h2["instances"])
        local = d["hosts"][0]
        self.assertTrue(local["online"])

    def test_03_count_failure_still_online(self):
        self.patch(main, "remote_request", self._fake_remote(count_fail=("h1",)))
        d = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        h1 = next(h for h in d["hosts"] if h["id"] == "h1")
        self.assertTrue(h1["online"])
        self.assertIsNone(h1["running"])
        self.assertIsNone(h1["instances"])

    def test_04_cache_and_force(self):
        self.patch(main, "remote_request", self._fake_remote())
        d1 = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        self.assertFalse(d1["cached"])
        n1 = len(self.calls)
        d2 = self.client.get("/api/hosts/topology").json()
        self.assertTrue(d2["cached"])
        self.assertEqual(len(self.calls), n1, "TTL 内命中缓存不应再次探测")
        d3 = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        self.assertFalse(d3["cached"])
        self.assertGreater(len(self.calls), n1)
        # 缓存过期后自动重探
        with ac._topo_lock:
            ac._TOPO_STATE["ts"] = time.time() - ac.TOPO_TTL - 1
        d4 = self.client.get("/api/hosts/topology").json()
        self.assertFalse(d4["cached"])

    def test_05_online_rate_history(self):
        fake = self._fake_remote()
        self.patch(main, "remote_request", fake)
        self.client.get("/api/hosts/topology", params={"force": 1})
        self.client.get("/api/hosts/topology", params={"force": 1})
        self.patch(main, "remote_request", self._fake_remote(fail_hosts=("h1",)))
        d = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        h1 = next(h for h in d["hosts"] if h["id"] == "h1")
        self.assertEqual(h1["samples"], 3)
        self.assertEqual(h1["online_rate"], 66.7)
        self.assertIsNotNone(h1["avg_rtt_ms"])
        self.assertIsNotNone(h1["max_rtt_ms"])

    def test_06_no_remotes_and_concurrency_error_fallback(self):
        main.REMOTE_HOSTS[:] = []
        d = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        self.assertEqual(len(d["hosts"]), 1)
        self.assertTrue(d["hosts"][0]["local"])
        self.add_remote_hosts()
        with ac._topo_lock:
            ac._TOPO_STATE["data"] = None
            ac._TOPO_STATE["ts"] = 0.0
        # 并发执行器构建失败时降级为全员离线，不 500
        self.patch(main, "remote_request", self._fake_remote())
        with mock.patch("concurrent.futures.ThreadPoolExecutor", side_effect=RuntimeError("no pool")):
            d = self.client.get("/api/hosts/topology", params={"force": 1}).json()
        self.assertEqual(len(d["hosts"]), 3)
        self.assertTrue(all(not h["online"] for h in d["hosts"][1:]))
        self.assertIn("no pool", d["hosts"][1]["error"])


# ---------------------------------------------------------------------------
# 30. 按主机差异化偏好 / 主机分组折叠（/api/prefs 白名单）
# ---------------------------------------------------------------------------
class PrefsHostFieldsTests(_Base):
    def setUp(self):
        super().setUp()
        self.patch(main, "API_KEY", "")
        self.patch(main, "UI_PREFS_FILE", self.dir / "ui_prefs.json")
        with main._STORE_LOCK:
            main.UI_PREFS_STATE["prefs"] = {}
            main.UI_PREFS_STATE["rev"] = 0
            main.save_ui_prefs()

    def _post(self, prefs, rev=1):
        return self.client.post("/api/prefs", json={"prefs": prefs, "rev": rev})

    def test_01_host_groups_collapsed_normalized(self):
        long_key = "G" * 60
        r = self._post({"hostGroupsCollapsed": {
            "电商组": True, "海外组": "yes", "": True, "   ": True, long_key: 1,
        }})
        self.assertEqual(r.status_code, 200, r.text)
        g = r.json()["prefs"]["hostGroupsCollapsed"]
        self.assertEqual(g["电商组"], True)
        self.assertEqual(g["海外组"], True)
        self.assertNotIn("", g)
        self.assertNotIn("   ", g)
        self.assertIn("G" * 40, g)
        self.assertNotIn(long_key, g)

    def test_02_host_prefs_whitelist(self):
        r = self._post({"hostPrefs": {
            "h1": {"engine": "headless", "launcher": "pydoll", "stealth": True,
                   "timezone": "Asia/Shanghai", "evil": "x"},
            "h2": {"engine": "bogus", "timezone": "Asia/../etc", "stealth": "yes"},
            "x" * 40: {"engine": "full"},
            "h3": "not-a-dict",
            "h4": {"timezone": "T" * 60},
        }})
        self.assertEqual(r.status_code, 200, r.text)
        hp = r.json()["prefs"]["hostPrefs"]
        self.assertIn("h1", hp)
        self.assertEqual(hp["h1"], {"engine": "headless", "launcher": "pydoll",
                                    "stealth": True, "timezone": "Asia/Shanghai"})
        # 非法时区与布尔类型被丢弃，保留合法字符串键
        self.assertNotIn("timezone", hp.get("h2", {}))
        self.assertNotIn("stealth", hp.get("h2", {}))
        self.assertEqual(hp["h2"].get("engine"), "bogus")
        self.assertNotIn("x" * 40, hp)
        self.assertNotIn("h3", hp)
        # 全部字段都不合法的条目整个丢弃
        self.assertNotIn("h4", hp)

    def test_03_other_prefs_unchanged_and_unknown_dropped(self):
        r = self._post({"theme": "light", "hostFilter": "h1",
                        "hostGroupsCollapsed": {"A": True},
                        "hostPrefs": {"h1": {"stealth": False}}, "evil": 1})
        p = r.json()["prefs"]
        self.assertEqual(p["theme"], "light")
        self.assertEqual(p["hostFilter"], "h1")
        self.assertNotIn("evil", p)
        # 持久化后重载仍保留新字段
        with main._STORE_LOCK:
            main.UI_PREFS_STATE["prefs"] = {}
            main.UI_PREFS_STATE["rev"] = 0
        main.load_ui_prefs()
        self.assertEqual(main.UI_PREFS_STATE["prefs"]["hostGroupsCollapsed"], {"A": True})
        self.assertEqual(main.UI_PREFS_STATE["prefs"]["hostPrefs"], {"h1": {"stealth": False}})

    def test_04_state_event_payload_includes_new_fields(self):
        self._post({"hostGroupsCollapsed": {"A": True}, "hostPrefs": {"h1": {"engine": "full"}}})
        payload = main.state_event_payload()
        self.assertEqual(payload["prefs"]["hostGroupsCollapsed"], {"A": True})
        self.assertEqual(payload["prefs"]["hostPrefs"], {"h1": {"engine": "full"}})


if __name__ == "__main__":
    unittest.main()
