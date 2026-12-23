# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec：把 manager 打成单目录程序（onedir，便于携带浏览器内核）。

为什么用 onedir 而不是 onefile：
  - 浏览器内核（几百 MB）放在程序同级的 browsers/ 目录，随程序一起分发；
  - onedir 启动快、缓存友好，且 DATA_DIR 默认落到 exe 同级 ./data，天然持久化；
  - 升级时替换整个目录即可，回滚保留旧目录。

体积极简化（本 spec 的重点）：
  - excludes 裁掉运行期用不到的重型可选依赖与开发/测试组件。依据是对核心依赖
    （fastapi/uvicorn/websockets/docker/requests/jinja2）的静态排查：
      * numpy / PIL / Cython：仅被 pydantic.v1、setuptools 的可选分支间接拉入，运行期未用；
      * cryptography：仅 requests/help.py 版本自述与 urllib3 pyopenssl 可选后端引用，
        requests 默认走标准库 ssl，不依赖它；
      * rich / pygments：pydantic、fastapi 的可选输出依赖；
      * chardet：requests 可选（默认 charset_normalizer）；
      * tzdata：仅 zoneinfo 数据，本项目不读 Python 时区库（时区是传给 Chrome 的 TZ 环境变量）。
    win32 保留（docker SDK 的 Windows 命名管道需要它）；win32com/pythonwin 等 MFC 组件裁掉。
  - 非 Windows 平台开启 strip，去掉二进制符号表。
  - UPX 默认关闭（压缩后易被杀软误报、且首启需解压）：需要再压可设 PYINSTALLER_UPX=1。

构建：pyinstaller cdp-manager.spec --noconfirm
产物：dist/cdp-manager/（Windows 为 dist/cdp-manager/cdp-manager.exe）
"""

import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = []
# 前端模板与静态资源：冻结后 main.py 从 _MEIPASS/templates 与 /static 读取。
datas += collect_data_files('app', includes=[
    'templates/*', 'static/*', 'static/js/*', 'static/themes/*',
    'static/favicon.ico', 'static/theme-vars.css', 'static/js/theme-init.js',
])
# 顶层脚本（本地后端与下载器会 import 它们）。
datas += [('start.sh', '.'), ('pydoll_start.py', '.'), ('chrome_stealth.py', '.'),
          ('browser_fetch.py', '.')]

hiddenimports = []
hiddenimports += collect_submodules('app')
# uvicorn / websockets / fastapi 的动态导入分支
hiddenimports += [
    'uvicorn.protocols.websockets.websockets_sansio_impl',
    'uvicorn.protocols.http.h11_impl',
    'websockets', 'websockets.legacy', 'websockets.asyncio',
    'anyio', 'anyio._backends._asyncio',
    'jinja2.ext', 'starlette.templating',
]

EXCLUDES = [
    # 标准库里的开发/测试/教学组件
    'tkinter', '_tkinter', 'turtle', 'turtledemo', 'idlelib', 'pydoc', 'pydoc_data',
    'unittest', 'doctest', 'test', 'lib2to3',
    # 可选重型依赖（运行期未使用，见文件头说明）
    'numpy', 'PIL', 'cryptography', 'Cython', 'rich', 'pygments', 'chardet',
    'setuptools', 'pkg_resources', 'pip',
    'matplotlib', 'scipy', 'pandas', 'cv2', 'onnxruntime',
    'IPython', 'jupyter', 'notebook', 'pytest',
    # Windows 专属：docker 只需 pywin32 核心（win32/win32api/...），MFC/GUI 组件不需要
    'win32com', 'win32comext', 'pythonwin', 'flet', 'webview',
    # 仅 zoneinfo 数据，本项目不读 Python 时区库
    'tzdata',
]

_STRIP = sys.platform != 'win32'
_USE_UPX = os.environ.get('PYINSTALLER_UPX', '').strip() in ('1', 'true', 'True', 'yes')

block_cipher = None

a = Analysis(
    ['run_binary.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='cdp-manager',
    debug=False,
    bootloader_ignore_signals=False,
    strip=_STRIP,
    upx=_USE_UPX,
    console=True,
    icon='app/static/favicon.ico',  # 深色主题桌面图标（Windows exe；非 Windows 平台 PyInstaller 自动忽略）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe, a.binaries, a.zipfiles, a.datas,
    strip=_STRIP, upx=_USE_UPX, upx_exclude=[], name='cdp-manager',
)
