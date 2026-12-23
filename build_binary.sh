#!/usr/bin/env bash
# 构建免 Docker / 免 Python 的二进制部署包。
#
# 产物目录 dist-bundle/cdp-manager-<os>-<arch>/ 内含：
#   cdp-manager(.exe)   二进制管理器（PyInstaller onedir 的完整目录）
#   browsers/           浏览器内核（可选，由 --with-core 决定，见下）
#   browser_fetch.py    内核下载/导入工具（源码，需 Python；或无 Python 时用 manager 的 API）
#   start.sh / *.py     运行期辅助脚本
#   README-DEPLOY.txt   快速启动说明
#   data/               持久化目录（首次运行自动建）
#
# 两种分发策略（对应用户需求「浏览器可分开下载 / 在程序里下载」）：
#   1) 分开下载：构建时不带内核，把浏览器 zip 单独拷到目标机 browsers/ 下，
#      用 manager 的「工具→浏览器内核」或 /api/runtime/browser/install 导入。
#   2) 一起打包：--with-core full|headless 在构建时下载内核并打进包（需联网）。
#
# 用法：
#   bash build_binary.sh                       # 只打 manager，不带内核（离线分发推荐）
#   bash build_binary.sh --with-core full      # 连带下载并打入完整内核
#   bash build_binary.sh --with-core headless  # 连带下载并打入无头内核
#   bash build_binary.sh --version 159.0.8154.59 --sha256 <zip的sha256>
#   bash build_binary.sh --platform linux64    # 交叉下载其它平台内核
#   bash build_binary.sh --upx                 # 再用 UPX 压缩（默认关闭：压缩后易被杀软误报且首启变慢）

set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then PY=python; fi

WITH_CORE=""
VERSION=""
SHA256=""
PLATFORM=""
CORE_ZIP=""
BROWSER_MODE=""
USE_UPX="0"
while [ $# -gt 0 ]; do
    case "$1" in
        --with-core) WITH_CORE="${2:-}"; shift 2 ;;
        --version) VERSION="${2:-}"; shift 2 ;;
        --sha256) SHA256="${2:-}"; shift 2 ;;
        --platform) PLATFORM="${2:-}"; shift 2 ;;
        --zip) CORE_ZIP="${2:-}"; shift 2 ;;
        --browser-mode) BROWSER_MODE="${2:-}"; shift 2 ;;
        --upx) USE_UPX="1"; shift 1 ;;
        -h|--help) grep -E '^# ' "$0" | sed 's/^# //'; exit 0 ;;
        *) echo "未知参数: $1" >&2; exit 1 ;;
    esac
done

echo "[1/4] 检查依赖"
"$PY" -c "import PyInstaller, fastapi, uvicorn" || {
    echo "缺少构建依赖，请先: $PY -m pip install -r requirements.txt pyinstaller" >&2
    exit 1
}

echo "[2/4] PyInstaller 打包 manager（onedir，精简依赖）"
rm -rf build dist/cdp-manager
PYINSTALLER_UPX="$USE_UPX" "$PY" -m PyInstaller cdp-manager.spec --noconfirm

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$ARCH" in x86_64|amd64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; esac
BUNDLE="dist-bundle/cdp-manager-${OS}-${ARCH}"
rm -rf "$BUNDLE"
mkdir -p "$BUNDLE"
cp -a dist/cdp-manager/. "$BUNDLE"/

echo "[3/4] 放置辅助脚本与内核工具"
cp -f browser_fetch.py pydoll_start.py chrome_stealth.py start.sh "$BUNDLE/" 2>/dev/null || true
mkdir -p "$BUNDLE/browsers"

# --- 可选：把浏览器内核一起打进包 ---
# 优先级：--zip 离线导入 > --with-core 联网下载 > 不带内核（分开下载，离线分发推荐）
if [ -n "$CORE_ZIP" ]; then
    if [ ! -f "$CORE_ZIP" ]; then echo "zip 不存在: $CORE_ZIP" >&2; exit 1; fi
    echo "导入离线内核 zip: $CORE_ZIP"
    "$PY" browser_fetch.py import "$CORE_ZIP" \
        --mode "${BROWSER_MODE:-full}" --version "${VERSION:-custom}" \
        --out "$BUNDLE/browsers" ${PLATFORM:+--platform "$PLATFORM"} \
        ${SHA256:+--sha256 "$SHA256"}
elif [ -n "$WITH_CORE" ]; then
    echo "联网下载内核: mode=$WITH_CORE version=${VERSION:-stable}"
    DL_ARGS="download --mode $WITH_CORE --out $BUNDLE/browsers"
    [ -n "$VERSION" ] && DL_ARGS="$DL_ARGS --version $VERSION"
    [ -n "$SHA256" ] && DL_ARGS="$DL_ARGS --sha256 $SHA256"
    [ -n "$PLATFORM" ] && DL_ARGS="$DL_ARGS --platform $PLATFORM"
    "$PY" browser_fetch.py $DL_ARGS
else
    echo "未指定内核：产物不含浏览器，目标机可离线导入或在程序内下载（见下方说明）。"
fi

echo "=== 构建完成 ==="
echo "产物目录: $BUNDLE"
echo "体积: $(du -sh "$BUNDLE" 2>/dev/null | cut -f1)"
echo "二进制: $BUNDLE/cdp-manager"
echo
echo "目标机运行（无外网、无 Docker）："
echo "  cd cdp-manager-${OS}-${ARCH}"
echo "  export RUNTIME_BACKEND=local"
echo "  export LOCAL_BROWSER_DIR=./browsers"
echo "  ./cdp-manager"
echo
echo "先导入浏览器内核（如果构建时未带）："
echo "  python browser_fetch.py import <本地zip> --mode full --version <版本> --out ./browsers"
