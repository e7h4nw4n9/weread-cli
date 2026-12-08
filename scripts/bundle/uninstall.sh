#!/usr/bin/env bash
# 安全卸载通过离线归档安装的 weread-cli（默认保留阅读进度、缓存、日志与 Keychain 凭据）
set -euo pipefail

PURGE_DATA=0
ASSUME_YES=0

usage() {
  cat <<'EOF'
用法：uninstall.sh [--purge-data] [--yes]

选项：
  --purge-data  一并删除本地阅读进度、缓存与诊断日志目录（不包含 Keychain 凭据）
  -y, --yes     与 --purge-data 搭配时跳过交互确认
  -h, --help    显示本帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge-data)
      PURGE_DATA=1
      shift
      ;;
    -y|--yes)
      ASSUME_YES=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误：未知参数：$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

DATA_DIR="${HOME}/.local/share/weread-cli"
CACHE_DIR="${HOME}/.cache/weread-cli"
STATE_DIR="${HOME}/.local/state/weread-cli"
VENV_DIR="${DATA_DIR}/venv"
BIN_PATH="${HOME}/.local/bin/weread"
UNINSTALL_COPY="${DATA_DIR}/uninstall.sh"
MARKER="# managed-by: weread-cli-bundle"

if [[ "${PURGE_DATA}" -eq 1 && "${ASSUME_YES}" -eq 0 ]]; then
  if [[ ! -t 0 ]]; then
    echo "错误：非交互终端执行 --purge-data 时必须显式传入 --yes。" >&2
    exit 1
  fi
  echo "警告：即将删除程序及全部本地阅读进度、缓存与日志目录："
  echo "  - ${DATA_DIR}"
  echo "  - ${CACHE_DIR}"
  echo "  - ${STATE_DIR}"
  echo "提示：本操作不会清除 macOS Keychain 登录凭据；如需清除，请先取消并执行 weread logout。"
  read -r -p "确认继续？输入 yes 确认：" confirm
  if [[ "${confirm}" != "yes" ]]; then
    echo "已取消卸载。"
    exit 0
  fi
fi

# 仅删除带有本安装包标记的入口脚本，防止误删 Homebrew 或自定义链接
if [[ -f "${BIN_PATH}" || -L "${BIN_PATH}" ]]; then
  if [[ -f "${BIN_PATH}" ]] && grep -Fq "${MARKER}" "${BIN_PATH}" 2>/dev/null; then
    rm -f "${BIN_PATH}"
    echo "已移除命令入口：${BIN_PATH}"
  else
    echo "跳过非离线安装包管理的入口文件：${BIN_PATH}"
  fi
fi

if [[ -d "${VENV_DIR}" ]]; then
  rm -rf "${VENV_DIR}"
  echo "已移除虚拟环境：${VENV_DIR}"
fi

if [[ -f "${UNINSTALL_COPY}" ]]; then
  rm -f "${UNINSTALL_COPY}"
fi

if [[ "${PURGE_DATA}" -eq 1 ]]; then
  rm -rf "${DATA_DIR}" "${CACHE_DIR}" "${STATE_DIR}"
  echo "已清理全部本地数据、缓存与日志目录。"
  echo "提示：如需同时清除 macOS Keychain 中的登录凭据，请在「钥匙串访问」中删除服务 weread-cli。"
else
  # 若数据目录已完全为空则顺手清理空目录，否则保留 progress.sqlite3 等用户数据
  if [[ -d "${DATA_DIR}" ]]; then
    rmdir "${DATA_DIR}" 2>/dev/null || true
  fi
  echo "卸载完成。以下用户数据已默认保留："
  echo "  - 阅读进度：${DATA_DIR}/progress.sqlite3"
  echo "  - 原始缓存：${CACHE_DIR}"
  echo "  - 诊断日志：${STATE_DIR}"
  echo "  - 登录凭据：macOS Keychain（服务名 weread-cli）"
fi
