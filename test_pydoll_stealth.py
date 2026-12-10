"""pydoll 伪装开关的真库验证（需要本机装了 pydoll-python，未装则整文件跳过）。

为什么单独一个文件
------------------
`test_browser_launcher.py` 刻意要求「测试环境不装 pydoll」，用来证明启动器是懒加载的；
而伪装开关必须拿**真的** ChromiumOptions 走一遍，才能证明「设了就是设了」——
源码断言证明不了 `webrtc_leak_protection = True` 真的会变成那条命令行参数，
也证明不了偏好真的落进 Default/Preferences。

覆盖：
  1. WebRTC 策略真的变成 --force-webrtc-ip-handling-policy=disable_non_proxied_udp
  2. DNT / 语言偏好真的进了 options.browser_preferences（嵌套结构正确）
  3. 落盘时是「顶层浅合并」：既有 profile 块原样保留，我们点名的顶层键被写入
  4. 幂等：重复 apply 不会产生重复参数（pydoll 的 add_argument 重复会抛异常）

运行：python -m unittest test_pydoll_stealth -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

try:
    from pydoll.browser.chromium import Chrome
    from pydoll.browser.options import ChromiumOptions
    HAVE_PYDOLL = True
except Exception:  # noqa: BLE001 - 任何导入失败都按「没装」处理
    HAVE_PYDOLL = False

import pydoll_start  # noqa: E402 - 本身不依赖 pydoll（懒加载），先导进来


@unittest.skipUnless(HAVE_PYDOLL, "未安装 pydoll-python，跳过真库验证")
class ApplyStealthTests(unittest.TestCase):
    def test_webrtc_flag_lands_in_arguments(self):
        opts = ChromiumOptions()
        applied = pydoll_start.apply_stealth(opts)
        flag = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
        self.assertIn(flag, opts.arguments, "WebRTC 防泄漏必须真的变成启动参数")
        self.assertTrue(pydoll_start.WEBRTC_POLICY in applied, applied)

    def test_preferences_structure(self):
        opts = ChromiumOptions()
        pydoll_start.apply_stealth(opts)
        prefs = opts.browser_preferences
        self.assertIs(prefs["enable_do_not_track"], True)
        self.assertEqual(prefs["webrtc"]["ip_handling_policy"],
                         "disable_non_proxied_udp")
        self.assertEqual(prefs["intl"]["accept_languages"], pydoll_start.STEALTH_LANGUAGES)

    def test_idempotent(self):
        """重复 apply 不能把同一条参数加两遍（pydoll 对重复参数会抛异常）。"""
        opts = ChromiumOptions()
        pydoll_start.apply_stealth(opts)
        before = list(opts.arguments)
        pydoll_start.apply_stealth(opts)  # 第二次不能抛
        self.assertEqual(opts.arguments, before)

    def test_languages_overridable(self):
        """语言不写死：环境变量能换，换完真的进偏好。"""
        original = pydoll_start.STEALTH_LANGUAGES
        try:
            pydoll_start.STEALTH_LANGUAGES = "en-US,en"
            opts = ChromiumOptions()
            pydoll_start.apply_stealth(opts)
            self.assertEqual(opts.browser_preferences["intl"]["accept_languages"], "en-US,en")
        finally:
            pydoll_start.STEALTH_LANGUAGES = original


@unittest.skipUnless(HAVE_PYDOLL, "未安装 pydoll-python，跳过真库验证")
class PreferencesWriteTests(unittest.TestCase):
    """真实调用 pydoll 的 _setup_user_dir，看它到底怎么改 Preferences。"""

    def _write_and_read(self, existing: dict) -> dict:
        user_dir = Path(tempfile.mkdtemp(prefix="cdp-stealth-prefs-"))
        default_dir = user_dir / "Default"
        default_dir.mkdir(parents=True)
        (default_dir / "Preferences").write_text(
            json.dumps(existing), encoding="utf-8"
        )

        opts = ChromiumOptions()
        # 构造期不启动浏览器，这里只是让 pydoll 有个合法 binary_location。
        opts.binary_location = sys.executable
        opts.add_argument("--user-data-dir=" + str(user_dir))
        pydoll_start.apply_stealth(opts)

        browser = Chrome(options=opts, connection_port=65531)
        browser._setup_user_dir()  # start() 里就是这一步写盘的
        return json.loads((default_dir / "Preferences").read_text(encoding="utf-8"))

    def test_existing_profile_block_survives(self):
        """最关键的一条：持久目录里的 profile 块不能被伪装偏好抹掉。

        pydoll 是 ``preferences.update(...)`` 顶层浅合并，一旦有人把 ``profile``
        写进 STEALTH_PREFERENCES，密码管理/内容设置会整块丢失。
        """
        profile = {"password_manager_enabled": True,
                   "content_settings": {"exceptions": {"https://a.com,*": {"x": 1}}}}
        out = self._write_and_read({"profile": profile, "custom_key": 42})
        self.assertEqual(out["profile"], profile, "profile 块必须原样保留")
        self.assertEqual(out["custom_key"], 42, "无关的自定义键也要保留")

    def test_stealth_keys_written(self):
        out = self._write_and_read({"intl": {"accept_languages": "en-US,en"}})
        self.assertIs(out["enable_do_not_track"], True)
        self.assertEqual(out["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp")
        self.assertEqual(out["intl"]["accept_languages"], pydoll_start.STEALTH_LANGUAGES)

    def test_intl_siblings_are_replaced(self):
        """已知并接受的副作用：intl 整块被替换，同块兄弟键丢失（Chrome 会补默认值）。

        这条不是在“允许出错”，而是把实测结论钉死：如果哪天 pydoll 改成深合并，
        这条会红，我们就知道可以放开手写更多偏好了。
        """
        out = self._write_and_read(
            {"intl": {"accept_languages": "en-US,en", "charset_default": "ISO-8859-1"}}
        )
        self.assertEqual(out["intl"]["accept_languages"], pydoll_start.STEALTH_LANGUAGES)
        self.assertNotIn("charset_default", out["intl"], "浅合并会冲掉同块兄弟键")


if __name__ == "__main__":
    unittest.main(verbosity=2)
