#!/usr/bin/env bash
# 导出 Docker 镜像为 zstd 压缩包（小体积，方便传输/备份/迁移到新服务器）。
# 用法: ./deploy/export_image.sh <镜像:标签> [输出文件.tar.zst]
# 示例: ./deploy/export_image.sh cdp-manager:qa-fix
# 压缩包在目标机器用 load_image.sh 一次性解压加载，加载成功后自动删除，
# 运行期不再依赖该文件；下次更新导出新包、加载新包即可。
set -euo pipefail

IMAGE="${1:?用法: export_image.sh <镜像:标签> [输出文件.tar.zst]}"
NAME="${IMAGE%%:*}"
OUT="${2:-${NAME}.tar.zst}"
LEVEL="${ZSTD_LEVEL:-3}"

command -v zstd >/dev/null 2>&1 || {
    echo "缺少 zstd，请先安装: apt-get install -y zstd" >&2
    exit 1
}
docker image inspect "$IMAGE" >/dev/null 2>&1 || {
    echo "镜像不存在: $IMAGE" >&2
    exit 1
}

echo "导出 $IMAGE -> $OUT (zstd -$LEVEL)"
docker save "$IMAGE" | zstd -T0 -"$LEVEL" -o "$OUT.tmp"
mv -f "$OUT.tmp" "$OUT"
echo "完成:"
ls -lh "$OUT"
echo "目标机器加载: ./deploy/load_image.sh $OUT --prune"
