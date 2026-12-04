"""M-46 显式依赖注入通道。

core 模块通过 `_m()` 访问 main 的全局；历史上 `_m()` 直接反射 sys.modules，
任何模块都能拿任意全局，M-01 类耦合 bug 由此而来。本模块把依赖变成两件事：

1. 每个 core 模块声明 `REQUIRED_DEPS`（它真正用到的 main 名字）；
2. main 导入 core 后调用 `bind_core_deps(...)` 把自己的模块名绑进去。

`_m()` 仍保留一版作为兼容层：优先返回受限 DepsProxy（只放行已声明依赖，
每次属性访问按模块名动态解析当前 main 实例，支持 importlib.reload / 测试
替换 sys.modules 后的 patch 生效），未绑定时回退旧反射。

测试对 main.X 的 patch 继续生效，因为 proxy 访问的是同一个 main 模块对象，
不复制任何值。
"""

import sys

_BINDINGS = {}  # core module object -> DepsProxy


class DepsProxy:
    """受限依赖视图：仅暴露模块显式声明的名字，provider 按名动态解析。"""

    __slots__ = ("_module_name", "_provider_names", "_required")

    def __init__(self, module_name, provider_names, required):
        self._module_name = module_name
        self._provider_names = tuple(provider_names)
        self._required = frozenset(required)

    @property
    def required(self):
        return self._required

    def _provider(self):
        # 双 main 实例（main + app.main 同时导入）时，按本 core 的包归属选择
        # 提供者：包内 core（app.xxx_core）取 app.main，顶层 core 取 main。
        # 否则两者都在时固定顺序会让某一侧 patch 打偏（审计 R3 遗留项）。
        names = self._provider_names
        if self._module_name.startswith("app."):
            names = tuple(sorted(names, key=lambda n: 0 if n == "app.main" else 1))
        else:
            names = tuple(sorted(names, key=lambda n: 0 if n == "main" else 1))
        for name in names:
            module = sys.modules.get(name)
            if module is not None:
                return module
        raise RuntimeError(
            f"{self._module_name}: 依赖提供者 {self._provider_names} 已从 sys.modules 移除"
        )

    def __getattr__(self, name):
        if name not in self._required:
            raise AttributeError(
                f"{self._module_name}: 未声明的依赖 '{name}'（请在 REQUIRED_DEPS 中补充）"
            )
        try:
            return getattr(self._provider(), name)
        except AttributeError as e:
            raise AttributeError(
                f"{self._module_name}: 依赖 '{name}' 在 main 中不存在"
            ) from e

    def __repr__(self):
        return f"<DepsProxy {self._module_name}: {len(self._required)} deps>"


def _provider_names(provider):
    """同时登记 main / app.main，兼容两种导入形态与测试重新导入。"""
    if isinstance(provider, str):
        base = provider
    else:
        base = getattr(provider, "__name__", "main")
    return (base, "app.main" if base == "main" else "main")


def bind_module(module, provider, required):
    """把单个 core 模块绑定到 provider（通常是 main 模块对象）。"""
    proxy = DepsProxy(getattr(module, "__name__", "?"), _provider_names(provider), required)
    _BINDINGS[module] = proxy
    return proxy


def bind_core_deps(base_name, provider):
    """只绑定当前 main 实际导入的那份 core 模块。

    双模块实例（`main` + `app.main` 各导入一次 core）若被同一函数一起绑定，
    后一次 reload 会覆盖前一次的 provider，测试 patch 就会打在另一份 main 上。
    因此按 provider 名选择唯一对应的 core 别名。
    """
    provider_name = provider if isinstance(provider, str) else getattr(provider, "__name__", "main")
    core_name = "app." + base_name if provider_name == "app.main" else base_name
    module = sys.modules.get(core_name)
    if module is None or not hasattr(module, "REQUIRED_DEPS"):
        return []
    return [bind_module(module, provider, module.REQUIRED_DEPS)]


def get_deps(module):
    return _BINDINGS.get(module)


def fallback_main(module_name: str = ""):
    """未绑定时的回退 main：按 core 的包归属消除双实例分叉（R3 遗留项）。

    包内 core（名字以 app. 开头）回退 app.main，顶层 core 回退 main；
    目标不存在时退化到另一个，保证单实例场景仍可用。两实例都在时按归属
    选取，避免固定顺序导致某一侧 patch 打偏。
    """
    if module_name.startswith("app."):
        first, second = "app.main", "main"
    else:
        first, second = "main", "app.main"
    module = sys.modules.get(first) or sys.modules.get(second)
    if module is None:
        raise KeyError(first)
    return module


def clear_deps(module=None):
    """仅供边界测试使用：清理绑定，避免测试间互相污染。

    清绑定后 core 会走 _m() 回退分支；此时若 main 与 app.main 双实例共存，
    由 fallback_main() 按包归属选取，不再固定偏向 app.main。
    """
    if module is None:
        _BINDINGS.clear()
    else:
        _BINDINGS.pop(module, None)
