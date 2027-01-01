"""第 19 轮浅色主题对比度与窄屏适配回归测试。

按 WCAG 2.1 相对亮度公式核算 light / mint 两套主题的关键前景/背景对比度，
并检查指纹表格与侧栏把手的窄屏规则。
运行：python -m unittest test_r19_fixes -v
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def _lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    ch = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    ch = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def _ratio(a: str, b: str) -> float:
    hi, lo = sorted([_lum(a), _lum(b)], reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _parse_theme_vars(text: str, theme: str) -> dict:
    m = re.search(r'html\[data-theme="%s"\]\s*\{([^}]*)\}' % theme, text)
    assert m, "未找到主题块 " + theme
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})", m.group(1)))


class R19ContrastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vars = (ROOT / "app" / "static" / "theme-vars.css").read_text(encoding="utf-8")
        cls.panel = (ROOT / "app" / "static" / "panel.css").read_text(encoding="utf-8")

    def test_light_and_mint_meet_wcag_aa(self):
        for css_text, label in ((self.vars, "theme-vars"), (self.panel, "panel")):
            for theme in ("light", "mint"):
                v = _parse_theme_vars(css_text, theme)
                backgrounds = [v["--bg"], v["--surface"], v.get("--bar", v["--bg"])]
                if label == "panel":
                    backgrounds.append(v.get("--surface-2", v["--bg"]))
                for key in ("--muted", "--accent", "--success", "--danger", "--warn"):
                    for bg in backgrounds:
                        r = _ratio(v[key], bg)
                        self.assertGreaterEqual(
                            r, 4.5, "%s/%s %s on %s = %.2f < 4.5" % (label, theme, key, bg, r))
                self.assertGreaterEqual(_ratio("#ffffff", v["--accent"]), 4.5,
                                        "%s/%s 白字强调按钮对比不足" % (label, theme))

    def test_two_css_files_keep_same_light_colors(self):
        for theme in ("light", "mint"):
            a = _parse_theme_vars(self.vars, theme)
            b = _parse_theme_vars(self.panel, theme)
            for key in ("--muted", "--accent", "--success", "--danger", "--warn"):
                self.assertEqual(a[key].lower(), b[key].lower(),
                                 "%s %s 两处主题变量不一致" % (theme, key))

    def test_responsive_rules_contain_overflow_and_touch_area(self):
        self.assertIn(".fp-table { display: flex; flex-direction: column; font-size: 12px; min-width: 0; overflow-x: auto; }",
                      self.panel)
        self.assertIn("min-width: calc(96px + var(--fp-cols, 1) * 96px);", self.panel)
        m = re.search(r"\.sidebar-handle \{ left: 0; right: 0; top: auto; bottom: 0; transform: none;\s*"
                      r"width: auto; height: (\d+)px; \}", self.panel)
        self.assertTrue(m and int(m.group(1)) >= 20, "窄屏把手命中区仍过小")


if __name__ == "__main__":
    unittest.main()
