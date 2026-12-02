"""第3批：DevTools 语言注入加固（同时写 localStorage['language']）。

取证的结论（本地 DevTools 前端 bundle + devtools-frontend 源码，详见
app/devtools_core.py 中 DEVTOOLS_LANG_SNIPPET 上方的注释）：

  entrypoints/main/main.js
    settingLanguage = Settings.instance().resolve(MainSettings.languageSettingDescriptor).get()
    DevToolsLocale.instance({create:true, data:{navigatorLanguage:navigator.language, settingLanguage}})
  core/i18n/i18n.js
    settingLanguage === 'browserLanguage' ? locale = navigatorLanguage || 'en-US'
                                          : locale = settingLanguage
  ui/settings/settings.js
    languageSettingDescriptor = {name:'language', type:'enum', defaultValue:'en-US', storageType:'Synced'}
  core/host/host.js
    getPreference(n, cb){ cb(window.localStorage[n]) } / setPreference(n, v){ window.localStorage[n] = v }
  core/common/common.js
    SettingsStorage: register/set/get 都做 storagePrefix + name，而 storagePrefix 只有在
    前端以 devtools://devtools-remote|custom|bundled 加载时才非空；经 manager 的 http
    代理访问 /devtools/inspector.html 时为空 -> 持久化键名就是 'language'。
  另外：前端全程不读 lang= query（只读 can_dock / debugFrontend / firstLaunch 等）。

即：**设置值优先**，只覆盖 navigator.language 在默认 'en-US' 状态下无效——这正是
"顶栏选中文但 DevTools 仍英文"的根因。本文件把加固后的脚本按真 JS 语义跑一遍
（有 node 时），无 node 时退化为结构断言。
"""

import json
import os
import re
import shutil
import subprocess
import unittest

from app import devtools_core as dt


SNIPPET = dt.DEVTOOLS_LANG_SNIPPET
NODE = shutil.which("node")

# 取出 <script> 里的 JS 主体（含注释占位 *__cdmpLang*，注释在 JS 里合法）。
_INNER = re.search(r"<script[^>]*>(?P<js>.*)</script>\s*$", SNIPPET, re.S)
JS_BODY = _INNER.group("js") if _INNER else ""

# 在 node 里给 window/localStorage/location 打桩后执行注入脚本：
# - store 记录 setItem 写入（键名与值都要能断言）
# - navBefore/langsBefore 用于证明"无 cdmp_lang 时零变化"
_HARNESS = r"""
const store = {};
globalThis.window = {localStorage: {setItem: function (k, v) { store[k] = v; }}};
globalThis.location = {search: process.env.CDMP_SEARCH || ''};
const navBefore = navigator.language;
const langsBefore = JSON.stringify(navigator.languages);
const body = process.env.CDMP_BODY || '';
const repeat = parseInt(process.env.CDMP_REPEAT || '1', 10);
for (let i = 0; i < repeat; i++) {
  (0, eval)(body);
}
console.log(JSON.stringify({
  store: store,
  navBefore: navBefore,
  langsBefore: langsBefore,
  navAfter: navigator.language,
  langsAfter: navigator.languages,
  keys: Object.keys(store),
}));
"""


def _run_injection(search, repeat=1):
    """用 node 真跑一遍注入脚本，返回解析后的结果字典。"""
    env = dict(os.environ)
    env["CDMP_SEARCH"] = search
    env["CDMP_BODY"] = JS_BODY
    env["CDMP_REPEAT"] = str(repeat)
    out = subprocess.run(
        [NODE, "-e", _HARNESS],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    if out.returncode != 0:
        raise AssertionError("node 执行注入脚本失败：%s\n%s" % (out.stdout, out.stderr))
    return json.loads(out.stdout.strip().splitlines()[-1])


class DevtoolsLangSnippetStructureTests(unittest.TestCase):
    """脚本静态形态：键名、守卫顺序、不依赖 lang=、幂等注入。"""

    def test_snippet_is_script_tag_with_marker(self):
        self.assertIn('<script id="__cdmpLang">', SNIPPET)
        self.assertIn("/*__cdmpLang*/", SNIPPET)
        self.assertTrue(JS_BODY.strip())

    def test_writes_localstorage_language_key(self):
        # 唯一真正驱动前端语言的入口：localStorage['language']
        self.assertIn("localStorage.setItem('language'", SNIPPET)
        # SettingsStorage 落盘值是 JSON 序列化字符串（DevTools 自写默认值实测为
        # '"browserLanguage"'，读取走 JSON.parse）：裸字符串会在首次迁移 parse
        # 失败后被覆盖回 browserLanguage，必须 JSON.stringify。
        self.assertIn("JSON.stringify(dtv)", SNIPPET)

    def test_localstorage_write_is_guarded(self):
        # localStorage 在隐私模式/被策略禁用时会抛异常，必须单独 try/catch
        self.assertRegex(
            SNIPPET,
            r"try\{window\.localStorage\.setItem\('language',JSON\.stringify\(dtv\)\);\}catch\(e3\)\{\}",
        )

    def test_navigator_overrides_still_present(self):
        self.assertIn("defineProperty(navigator,'language'", SNIPPET)
        self.assertIn("defineProperty(navigator,'languages'", SNIPPET)
        self.assertIn("configurable:true", SNIPPET)

    def test_early_return_precedes_all_writes(self):
        # 无 cdmp_lang 必须提前 return，零副作用
        guard = SNIPPET.index("if(!lang)return;")
        self.assertLess(guard, SNIPPET.index("defineProperty(navigator,'language'"))
        self.assertLess(guard, SNIPPET.index("localStorage.setItem"))

    def test_only_reads_cdmp_lang_not_lang(self):
        # 取证结论：前端不读 lang=，脚本也不该顺手处理它（避免和别的 lang 参数互相干扰）
        self.assertIn("get('cdmp_lang')", SNIPPET)
        self.assertNotIn("get('lang')", SNIPPET)
        self.assertNotIn('get("lang")', SNIPPET)
        self.assertNotIn("get('locale')", SNIPPET)

    def test_zh_uses_devtools_locale_hans(self):
        # 前端对 zh-CN 的硬映射是 zh-Hans：设置值就必须写 zh-Hans，否则可能被判成 zh-Hant
        self.assertIn("zh:'zh-Hans'", SNIPPET)
        self.assertIn("zh:'zh-CN'", SNIPPET)  # navigator.language 仍用真实浏览器值

    def test_whole_body_wrapped_in_try_catch(self):
        body = JS_BODY.replace("/*__cdmpLang*/", "", 1).strip()
        self.assertTrue(body.startswith("(function(){"))
        self.assertTrue(body.endswith("})();"))
        self.assertIn("}catch(e){}", body)

    def test_inject_after_title(self):
        html = "<html><head><title>DevTools</title><script src=x.js></script></head></html>"
        out = dt.inject_devtools_lang(html)
        self.assertIn("__cdmpLang", out)
        self.assertLess(out.index("</title>"), out.index("__cdmpLang"))
        self.assertLess(out.index("__cdmpLang"), out.index("<script src=x.js>"))

    def test_inject_is_idempotent(self):
        html = "<html><head><title>DevTools</title></head></html>"
        once = dt.inject_devtools_lang(html)
        twice = dt.inject_devtools_lang(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count("__cdmpLang"), 2)  # 注释占位 + id 各一次
        self.assertEqual(once.count("localStorage.setItem('language'"), 1)

    def test_inject_leaves_non_html_untouched(self):
        for text in ("", "no title here", '{"a":1}'):
            self.assertEqual(dt.inject_devtools_lang(text), text)

    def test_injected_html_keeps_cdmp_lang_untouched(self):
        # cdmp_lang 由脚本运行时从 URL 读，HTML 字节与查询参数无关（缓存变体只用 bare）
        html = "<html><head><title>DevTools</title></head></html>"
        a = dt.inject_devtools_lang(html)
        b = dt.inject_devtools_lang(html)
        self.assertEqual(a, b)
        self.assertNotIn("cdmp_lang=zh", a)


@unittest.skipUnless(NODE, "需要 node 才能按真 JS 语义执行注入脚本")
class DevtoolsLangRuntimeTests(unittest.TestCase):
    """按真 JS 语义执行：验证写入的键名/取值、无参零变化、重复执行幂等。"""

    def test_zh_writes_language_key_with_devtools_locale(self):
        r = _run_injection("?cdmp_bare=1&cdmp_lang=zh")
        # SettingsStorage 读 JSON.parse：落盘值必须带引号（JSON 字符串）
        self.assertEqual(r["store"], {"language": '"zh-Hans"'})
        self.assertEqual(r["navAfter"], "zh-CN")
        self.assertEqual(r["langsAfter"], ["zh-CN"])

    def test_en_writes_language_key(self):
        r = _run_injection("?cdmp_lang=en")
        self.assertEqual(r["store"], {"language": '"en-US"'})
        self.assertEqual(r["navAfter"], "en-US")

    def test_ja_ko_ru_fr_de_es_mapping(self):
        expect = {
            "ja": ("ja", '"ja"'),
            "ko": ("ko-KR", '"ko"'),
            "ru": ("ru", '"ru"'),
            "fr": ("fr-FR", '"fr"'),
            "de": ("de-DE", '"de"'),
            "es": ("es-ES", '"es"'),
        }
        for lang, (nav, dtv) in expect.items():
            with self.subTest(lang=lang):
                r = _run_injection("?cdmp_lang=" + lang)
                self.assertEqual(r["store"], {"language": dtv})
                self.assertEqual(r["navAfter"], nav)

    def test_unknown_lang_passes_through(self):
        r = _run_injection("?cdmp_lang=it")
        self.assertEqual(r["store"], {"language": '"it"'})
        self.assertEqual(r["navAfter"], "it")

    def test_no_cdmp_lang_is_zero_side_effect(self):
        for search in ("", "?", "?cdmp_bare=1", "?cdmp_bare=1&foo=bar"):
            with self.subTest(search=search):
                r = _run_injection(search)
                self.assertEqual(r["store"], {})
                self.assertEqual(r["keys"], [])
                self.assertEqual(r["navAfter"], r["navBefore"])
                self.assertEqual(json.dumps(r["langsAfter"]), r["langsBefore"])

    def test_lang_query_alone_is_ignored(self):
        # 前端不认 lang=，脚本也不认：只有 cdmp_lang 生效
        r = _run_injection("?lang=zh")
        self.assertEqual(r["store"], {})
        self.assertEqual(r["navAfter"], r["navBefore"])

    def test_repeat_is_idempotent(self):
        once = _run_injection("?cdmp_lang=zh", repeat=1)
        thrice = _run_injection("?cdmp_lang=zh", repeat=3)
        self.assertEqual(once["store"], thrice["store"])
        self.assertEqual(once["navAfter"], thrice["navAfter"])
        self.assertEqual(once["langsAfter"], thrice["langsAfter"])

    def test_broken_localstorage_does_not_throw(self):
        # localStorage 抛异常（隐私模式/策略禁用）时 navigator 覆盖仍要生效、脚本不炸
        body = JS_BODY.replace(
            "window.localStorage.setItem('language',JSON.stringify(dtv))",
            "window.localStorage.setItem=function(){throw new Error('blocked')}",
        )
        env = dict(os.environ)
        env["CDMP_SEARCH"] = "?cdmp_lang=zh"
        env["CDMP_BODY"] = body
        env["CDMP_REPEAT"] = "1"
        out = subprocess.run(
            [NODE, "-e", _HARNESS], capture_output=True, text=True, timeout=60, env=env
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(r["store"], {})
        self.assertEqual(r["navAfter"], "zh-CN")


if __name__ == "__main__":
    unittest.main()
