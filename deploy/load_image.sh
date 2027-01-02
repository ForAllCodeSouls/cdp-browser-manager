#!/usr/bin/env bash
# 加载 zstd 压缩的 Docker 镜像包：一次性解压进 docker 存储层，
# 加载成功后自动删除压缩包（运行期不再需要它）；下次更新直接加载新包。
# 用法: ./deploy/load_image.sh <镜像包.tar.zst> [--prune]
#   --prune  顺带清理悬空旧镜像（<none>:<none>），释放磁盘
set -euo pipefail

ARCHIVE="${1:?用法: load_image.sh <镜像包.tar.zst> [--prune]}"
PRUNE=0
[ "${2:-}" = "--prune" ] && PRUNE=1

command -v zstd >/dev/null 2>&1 || {
    echo "缺少 zstd，请先安装: apt-get install -y zstd" >&2
    exit 1
}
[ -f "$ARCHIVE" ] || {
    echo "文件不存在: $ARCHIVE" >&2
    exit 1
}

echo "加载 $ARCHIVE（一次性解压，解压完成前请勿中断）"
zstdcat -T0 "$ARCHIVE" | docker load

# 加载成功才删档，避免半途失败留下坏包误判为已就绪。
rm -f "$ARCHIVE"
echo "已删除压缩包: $ARCHIVE"

if [ "$PRUNE" = "1" ]; then
    echo "清理悬空旧镜像:"
    docker image prune -f || true
fi
docker images | head -10
