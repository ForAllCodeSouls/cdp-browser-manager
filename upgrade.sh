#!/bin/bash
# 一键升级：检查代码版本 -> 记录回滚快照 -> 拉取最新镜像 -> 列出并确认删除旧 browser 容器 -> 重建 manager -> 校验。
# 解决"改了代码但容器仍用旧镜像/旧启动脚本"的问题。
#
# 安全约定（2026-12 加固）：
#   1. 本脚本不会自行 git pull、不会更新自身；代码更新请先人工审阅后手动 git pull。
#   2. MANAGER_ID 必须显式提供（环境变量或参数），不再回退 default，避免误删别的部署容器。
#   3. 删除容器前先只读列出目标与运行状态，需人工确认；非交互环境需 CONFIRM=1/--yes。
#   4. 升级前把当前镜像 digest 写入 manager-data/rollback-<时间戳>.txt，保留最近 N 份。
#
# 用法：
#   MANAGER_ID=<部署ID> bash upgrade.sh                    # 交互式确认
#   MANAGER_ID=<部署ID> CONFIRM=1 bash upgrade.sh          # 非交互环境显式确认
#   bash upgrade.sh <部署ID> --yes                         # 参数形式，同上
#   ROLLBACK_KEEP=10 MANAGER_ID=<部署ID> bash upgrade.sh   # 自定义回滚快照保留份数（默认 5）
set -e

cd "$(dirname "$0")"

# ---------- 参数与环境变量 ----------
AUTO_CONFIRM="${CONFIRM:-0}"
POSITIONAL_MANAGER_ID=""
for arg in "$@"; do
    case "$arg" in
        -y|--yes)
            AUTO_CONFIRM=1
            ;;
        -h|--help)
            echo "用法：MANAGER_ID=<部署ID> bash upgrade.sh [--yes]"
            echo "  或：bash upgrade.sh <部署ID> [--yes]"
            echo "选项：--yes / CONFIRM=1  非交互环境中显式确认删除旧容器"
            echo "      ROLLBACK_KEEP=N    回滚快照保留份数（默认 5）"
            exit 0
            ;;
        *)
            if [ -n "$POSITIONAL_MANAGER_ID" ]; then
                echo "错误：只能指定一个 MANAGER_ID 参数。用法：bash upgrade.sh <部署ID> [--yes]"
                exit 1
            fi
            POSITIONAL_MANAGER_ID="$arg"
            ;;
    esac
done

MANAGER_ID="${MANAGER_ID:-}"
if [ -n "$POSITIONAL_MANAGER_ID" ] && [ -n "$MANAGER_ID" ] && [ "$POSITIONAL_MANAGER_ID" != "$MANAGER_ID" ]; then
    echo "错误：环境变量 MANAGER_ID=$MANAGER_ID 与参数 $POSITIONAL_MANAGER_ID 不一致，请只指定一处。"
    exit 1
fi
if [ -n "$POSITIONAL_MANAGER_ID" ]; then
    MANAGER_ID="$POSITIONAL_MANAGER_ID"
fi

# 取消 default 回退：多部署时取不到 ID 宁可退出，绝不盲删。
if [ -z "$MANAGER_ID" ]; then
    echo "错误：必须显式指定 MANAGER_ID，脚本不再使用 default 回退值。"
    echo "      MANAGER_ID=<部署ID> bash upgrade.sh [--yes]"
    echo "  或  bash upgrade.sh <部署ID> [--yes]"
    DETECTED_ID=$(docker compose exec -T cdp-manager printenv MANAGER_ID 2>/dev/null | tr -d '\r\n' || true)
    if [ -n "$DETECTED_ID" ]; then
        echo "      提示：当前 manager 容器报告 MANAGER_ID=$DETECTED_ID，确认无误后按上面方式传入。"
    fi
    exit 1
fi

echo "    当前部署 MANAGER_ID=$MANAGER_ID（显式指定）"

# ---------- 1/6 代码版本检查（只读，不 pull、不改自身） ----------
echo "==> 1/6 检查代码版本（本脚本不会自动 git pull / 不会更新自身）"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    UPSTREAM_REF='@{u}'
    if git rev-parse --verify --quiet "$UPSTREAM_REF" >/dev/null 2>&1; then
        LOCAL_COMMIT=$(git rev-parse HEAD)
        UPSTREAM_COMMIT=$(git rev-parse "$UPSTREAM_REF")
        if [ "$LOCAL_COMMIT" != "$UPSTREAM_COMMIT" ]; then
            if git merge-base --is-ancestor HEAD "$UPSTREAM_REF"; then
                BEHIND=$(git rev-list --count "HEAD..$UPSTREAM_REF")
                echo "错误：本地代码落后上游 $BEHIND 个提交（$UPSTREAM_REF 为上次 fetch 时的远端状态）。"
                echo "     请先人工审阅变更并手动执行 git pull，再运行本脚本。"
                echo "     本脚本绝不在运行中拉取代码或覆盖自身。"
                exit 1
            else
                echo "提示：本地提交与 $UPSTREAM_REF 已分叉，请人工确认代码状态；本脚本不做自动合并。"
            fi
        else
            echo "    本地 HEAD 与 $UPSTREAM_REF 一致。"
        fi
    else
        echo "提示：当前分支未配置上游跟踪分支，跳过版本检查；如需核对最新代码请先手动 git fetch。"
    fi
else
    echo "提示：当前目录不是 git 仓库，跳过版本检查。"
fi

# ---------- 2/6 升级前镜像 digest 快照（回滚路径，M-19 最小实现） ----------
echo "==> 2/6 记录升级前镜像摘要（回滚快照）"
ROLLBACK_DIR="./manager-data"
mkdir -p "$ROLLBACK_DIR"
TIMESTAMP=$(date +%Y%m%d-%H%M%S)
SNAPSHOT="$ROLLBACK_DIR/rollback-$TIMESTAMP.txt"

{
    echo "# 升级前镜像快照：$(date '+%Y-%m-%d %H:%M:%S %z')"
    echo "# MANAGER_ID=$MANAGER_ID"
    echo "# 代码提交：$(git rev-parse HEAD 2>/dev/null || echo unknown)"
    echo "# 回滚方法：执行下面的 docker tag 命令恢复旧 digest，再 docker compose up -d --remove-orphans。"
    echo "#"
    echo "# 当前镜像（docker images --digests）："
    docker images --digests | grep cdp-browser || true
    echo "#"
    echo "# 可直接复制的回滚命令："
    docker images --digests --format '{{.Repository}}|{{.Tag}}|{{.Digest}}' \
        | grep cdp-browser \
        | while IFS='|' read -r repo tag digest; do
            if [ -n "$digest" ] && [ "$digest" != "<none>" ] && [ -n "$tag" ] && [ "$tag" != "<none>" ]; then
                echo "docker tag ${repo}@${digest} ${repo}:${tag}"
            fi
          done
} > "$SNAPSHOT"
echo "    已保存：$SNAPSHOT"
echo "    回滚命令示例："
grep '^docker tag ' "$SNAPSHOT" | head -3 || true
echo "    完整命令见该文件；注意已删除的临时目录实例数据无法恢复，持久目录 Volume 会保留。"

ROLLBACK_KEEP="${ROLLBACK_KEEP:-5}"
case "$ROLLBACK_KEEP" in
    ''|*[!0-9]*) ROLLBACK_KEEP=5 ;;
esac
if [ "$ROLLBACK_KEEP" -ge 1 ]; then
    OLD_SNAPSHOTS=$(ls -1t "$ROLLBACK_DIR"/rollback-*.txt 2>/dev/null | tail -n "+$((ROLLBACK_KEEP + 1))" || true)
    if [ -n "$OLD_SNAPSHOTS" ]; then
        echo "$OLD_SNAPSHOTS" | while IFS= read -r old_file; do
            rm -f -- "$old_file"
        done
        echo "    已清理旧快照，仅保留最近 $ROLLBACK_KEEP 份。"
    fi
fi

# ---------- 3/6 拉取最新镜像 ----------
echo "==> 3/6 拉取最新镜像（manager + full/headless 两份 browser 镜像）"
# 显式带上 profile，确保两份带 profile 的占位服务也被拉取。
docker compose --profile no-auto-start pull

# ---------- 4/6 列出并确认删除旧 browser 容器 ----------
echo "==> 4/6 列出并确认删除本部署的旧 browser 实例容器"
LABEL_FILTER="label=cdp.browser.manager=$MANAGER_ID"
CONTAINER_IDS=$(docker ps -aq --filter "$LABEL_FILTER" 2>/dev/null || true)

if [ -z "$CONTAINER_IDS" ]; then
    echo "    未发现属于 MANAGER_ID=$MANAGER_ID 的容器，跳过删除。"
else
    echo "    以下容器将被删除（只读列出）："
    docker ps -a --filter "$LABEL_FILTER" --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}'
    RUNNING_IDS=$(docker ps -q --filter "$LABEL_FILTER" 2>/dev/null || true)
    if [ -n "$RUNNING_IDS" ]; then
        RUNNING_COUNT=$(echo "$RUNNING_IDS" | wc -l | tr -d ' ')
        TOTAL_COUNT=$(echo "$CONTAINER_IDS" | wc -l | tr -d ' ')
        STOPPED_COUNT=$((TOTAL_COUNT - RUNNING_COUNT))
        echo "    告警：其中 $RUNNING_COUNT 个容器正在运行（另 $STOPPED_COUNT 个已停止）。"
        echo "          运行中容器可能存在活跃 CDP 会话 / 自动化任务 / 脚本注入连接，删除后会立即断开。"
        echo "          使用临时目录的实例数据会随容器删除丢失；持久目录 Volume 不受影响。"
    else
        echo "    以上容器均已停止，删除不会影响活跃会话。"
    fi

    if [ "$AUTO_CONFIRM" = "1" ]; then
        echo "    已通过 CONFIRM=1 / --yes 显式确认，继续删除。"
    elif [ -t 0 ]; then
        printf "    确认删除以上容器？[y/N] "
        read -r reply || reply=""
        case "$reply" in
            y|Y|yes|YES|Yes) ;;
            *)
                echo "    已取消，未删除任何容器。"
                exit 0
                ;;
        esac
    else
        echo "    非交互环境且未显式确认：未删除任何容器，脚本退出（退出码 1）。"
        echo "    确认已知晓会话中断与临时数据丢失风险后，请设置 CONFIRM=1 或传 --yes 重跑。"
        exit 1
    fi

    echo "$CONTAINER_IDS" | xargs -r docker rm -f
fi

# ---------- 5/6 重建 manager ----------
echo "==> 5/6 重建 manager"
docker compose up -d --remove-orphans

# ---------- 6/6 等待 manager 就绪并校验（最多 30 秒） ----------
echo "==> 6/6 等待 manager 就绪并校验（最多 30 秒）"
ready=0
for i in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
        ready=1
        echo "manager 已就绪"
        break
    fi
    sleep 1
done
HEALTH_OK=0
LIST_OK=0
if [ "$ready" -eq 1 ]; then
    HEALTH_OK=1
else
    echo "错误：manager 30 秒内未就绪，升级未通过校验，不可上线。" >&2
    echo "诊断：docker compose logs -f cdp-manager" >&2
    echo "      curl -fsS http://127.0.0.1:8000/api/health" >&2
fi
# 以前 /api/list 的失败被 || true 吞掉，最后照样打印「完成」；
# 这里必须单独记结果，让自动化能靠退出码判断这次升级到底成没成。
if curl -fsS http://127.0.0.1:8000/api/list >/dev/null 2>&1; then
    LIST_OK=1
else
    echo "错误：/api/list 校验失败，升级未通过校验，不可上线。" >&2
    echo "诊断：curl -fsS http://127.0.0.1:8000/api/list" >&2
fi

echo
echo "当前镜像摘要："
docker images --digests | grep cdp-browser || true
echo
echo "如需回滚：参见 $SNAPSHOT 中的 docker tag 命令，再执行 docker compose up -d --remove-orphans。"
echo
echo "浏览器容器（应为空，新建实例后才出现）："
docker ps -a --filter "$LABEL_FILTER" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
echo
echo "持久用户目录（升级后应完整保留）："
docker volume ls --filter label=cdp.profile=1 --format 'table {{.Name}}'
echo
if [ "$HEALTH_OK" -eq 1 ] && [ "$LIST_OK" -eq 1 ]; then
    echo "完成。打开面板：http://$(hostname -I 2>/dev/null | awk '{print $1}'):8000"
    echo "然后点「新建实例」，卡片 CDP 徽章应在 15 秒内变为「CDP 已就绪」。"
else
    echo "升级未通过校验 / 不可上线：health=$HEALTH_OK list=$LIST_OK" >&2
    echo "旧实例容器已按确认流程删除；请先按上面的诊断命令排查，确认后再决定是否继续发布。" >&2
    exit 1
fi
