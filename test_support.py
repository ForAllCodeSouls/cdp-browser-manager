"""测试辅助：把物理拆分后的模块拼成「逻辑源码视图」供源码断言使用。

拆分前所有符号都在 app/main.py；拆分后部分纯逻辑挪到 app/devtools_core.py，
main.py 通过 `from devtools_core import *` 保持命名空间不变。源码断言测试
若只读 main.py 会看不到被挪走的符号，因此统一走这里的 read_main_source()。

前端同理：index.html 的 CSS/JS 已拆到 app/static/，read_index_source() 与
read_panel_js() 负责拼出拆分前的完整视图。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read_main_source() -> str:
    """返回 main.py + 被拆出模块的拼接文本，保持拆分前的断言可见性。"""
    parts = [(ROOT / "app" / "main.py").read_text(encoding="utf-8")]
    for name in ("devtools_core.py", "store_core.py", "scripts_core.py",
                 "schedules_core.py", "hosts_core.py", "share_core.py"):
        p = ROOT / "app" / name
        if p.exists():
            parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)


def panel_js_files() -> list:
    """按加载顺序返回拆分出的前端 JS 文件列表（文件名前缀保证排序）。"""
    d = ROOT / "app" / "static" / "js"
    if not d.exists():
        return []
    return sorted(p for p in d.glob("*.js"))


def read_panel_js() -> str:
    """返回全部拆分 JS 的拼接文本（与页面 <script> 顺序一致）。"""
    return "\n".join(p.read_text(encoding="utf-8") for p in panel_js_files())


def read_panel_css() -> str:
    """返回拆分出的 panel.css 全文。"""
    p = ROOT / "app" / "static" / "panel.css"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def read_index_source() -> str:
    """返回 index.html + 拆出的 CSS 与前端脚本拼接文本（供源码断言）。"""
    parts = [(ROOT / "app" / "templates" / "index.html").read_text(encoding="utf-8")]
    css = ROOT / "app" / "static" / "panel.css"
    if css.exists():
        parts.append(css.read_text(encoding="utf-8"))
    for p in panel_js_files():
        parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)
