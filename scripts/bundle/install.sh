#!/usr/bin/env bash
# 离线安装或原地升级 weread-cli（macOS 15+ Apple Silicon，严格校验 wheel SHA-256）
set -euo pipefail

BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${HOME}/.local/share/weread-cli"
BIN_DIR="${HOME}/.local/bin"
VENV_DIR="${DATA_DIR}/venv"
BIN_PATH="${BIN_DIR}/weread"
UNINSTALL_DEST="${DATA_DIR}/uninstall.sh"
REQUIREMENTS_FILE="${BUNDLE_DIR}/requirements.lock.txt"
WHEELS_DIR="${BUNDLE_DIR}/wheels"

# 1. 平台与架构校验
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "错误：仅支持 macOS（当前系统：$(uname -s)）。" >&2
  exit 1
fi
if [[ "$(uname -m)" != "arm64" ]]; then
  echo "错误：当前离线安装包仅支持 Apple Silicon (arm64)，当前架构：$(uname -m)。" >&2
  exit 1
fi
macos_version="$(sw_vers -productVersion)"
macos_major="${macos_version%%.*}"
if [[ -z "${macos_major}" || "${macos_major}" -lt 15 ]]; then
  echo "错误：需要 macOS 15 及以上版本（当前版本：${macos_version}）。" >&2
  exit 1
fi

if [[ ! -f "${REQUIREMENTS_FILE}" || ! -d "${WHEELS_DIR}" ]]; then
  echo "错误：安装包结构不完整，缺少 requirements.lock.txt 或 wheels 目录。" >&2
  exit 1
fi

# 前置检查入口路径安全边界（拒绝覆盖或穿透非本安装包管理的入口/符号链接）
MARKER="# managed-by: weread-cli-bundle"
if [[ -e "${BIN_PATH}" || -L "${BIN_PATH}" ]]; then
  if [[ -L "${BIN_PATH}" ]] || ! grep -Fq "${MARKER}" "${BIN_PATH}" 2>/dev/null; then
    echo "错误：${BIN_PATH} 已存在且不由本离线安装包管理，拒绝覆盖。请先手动备份或移走该文件后重试。" >&2
    exit 1
  fi
fi

# 2. 解析 Python 3.13 解释器（不触发联网下载，不耦合项目 .venv）
is_python_313() {
  local candidate="$1"
  [[ -x "${candidate}" ]] || return 1
  "${candidate}" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 13) else 1)' >/dev/null 2>&1
}

resolve_base_python() {
  local candidate="$1"
  local resolved
  resolved="$("${candidate}" -c 'import os, sys; base = getattr(sys, "_base_executable", sys.executable); print(base if os.path.exists(base) else sys.executable)' 2>/dev/null || true)"
  if [[ -n "${resolved}" && -x "${resolved}" ]]; then
    printf '%s\n' "${resolved}"
  else
    printf '%s\n' "${candidate}"
  fi
}

PYTHON_BIN=""
if [[ -n "${WEREAD_PYTHON:-}" ]]; then
  if is_python_313 "${WEREAD_PYTHON}"; then
    PYTHON_BIN="$(resolve_base_python "${WEREAD_PYTHON}")"
  else
    echo "错误：WEREAD_PYTHON 指向的解释器不是 Python 3.13：${WEREAD_PYTHON}" >&2
    exit 1
  fi
elif is_python_313 "/opt/homebrew/opt/python@3.13/bin/python3.13"; then
  PYTHON_BIN="$(resolve_base_python "/opt/homebrew/opt/python@3.13/bin/python3.13")"
elif command -v python3.13 >/dev/null 2>&1 && is_python_313 "$(command -v python3.13)"; then
  PYTHON_BIN="$(resolve_base_python "$(command -v python3.13)")"
elif command -v uv >/dev/null 2>&1; then
  uv_python="$(cd /tmp && UV_PYTHON_DOWNLOADS=never uv python find --no-project --system 3.13 2>/dev/null || true)"
  if [[ -n "${uv_python}" ]] && is_python_313 "${uv_python}"; then
    PYTHON_BIN="$(resolve_base_python "${uv_python}")"
  fi
fi

if [[ -z "${PYTHON_BIN}" ]]; then
  echo "错误：未找到本机 Python 3.13 解释器。" >&2
  echo "请先安装 Python 3.13 后重试（任选其一）：" >&2
  echo "  brew install python@3.13" >&2
  echo "  uv python install 3.13" >&2
  exit 1
fi

# 3. 在临时 staging 目录创建隔离虚拟环境并严格离线安装，确保失败不破坏旧环境
mkdir -p "${DATA_DIR}" "${BIN_DIR}"
STAGING_VENV="${DATA_DIR}/.venv.staging.$$"
BACKUP_VENV="${DATA_DIR}/.venv.backup.$$"

cleanup() {
  rm -rf "${STAGING_VENV}"
}
trap cleanup EXIT

PIP_CMD=()
if "${PYTHON_BIN}" -m venv "${STAGING_VENV}" >/dev/null 2>&1 && "${STAGING_VENV}/bin/python" -m pip --version >/dev/null 2>&1; then
  PIP_CMD=("${STAGING_VENV}/bin/python" -m pip)
elif "${PYTHON_BIN}" -m pip --version >/dev/null 2>&1; then
  rm -rf "${STAGING_VENV}"
  "${PYTHON_BIN}" -m venv --without-pip "${STAGING_VENV}"
  PIP_CMD=("${PYTHON_BIN}" -m pip "--python=${STAGING_VENV}/bin/python")
else
  echo "错误：Python 3.13 缺少 ensurepip 与 pip，无法执行离线安装：${PYTHON_BIN}" >&2
  exit 1
fi

echo "正在使用 ${PYTHON_BIN} 执行离线校验安装..."
"${PIP_CMD[@]}" install \
  --disable-pip-version-check \
  --no-index \
  --no-deps \
  --only-binary=:all: \
  --require-hashes \
  --find-links "${WHEELS_DIR}" \
  -r "${REQUIREMENTS_FILE}"

"${PIP_CMD[@]}" check

# 4. 原子切换虚拟环境（保留 progress.sqlite3 等用户数据）
if [[ -d "${VENV_DIR}" ]]; then
  rm -rf "${BACKUP_VENV}"
  mv "${VENV_DIR}" "${BACKUP_VENV}"
fi
if mv "${STAGING_VENV}" "${VENV_DIR}"; then
  rm -rf "${BACKUP_VENV}"
else
  if [[ -d "${BACKUP_VENV}" && ! -d "${VENV_DIR}" ]]; then
    mv "${BACKUP_VENV}" "${VENV_DIR}"
  fi
  echo "错误：切换虚拟环境目录失败，已回滚原有安装。" >&2
  exit 1
fi

# 5. 安装卸载脚本副本与命令包装入口
if [[ -f "${BUNDLE_DIR}/uninstall.sh" ]]; then
  cp "${BUNDLE_DIR}/uninstall.sh" "${UNINSTALL_DEST}"
  chmod 755 "${UNINSTALL_DEST}"
fi

HOMEBREW_LIB_CANDIDATES=(
  "${HOMEBREW_PREFIX:+${HOMEBREW_PREFIX}/lib}"
  "/opt/homebrew/opt/pango/lib"
  "/opt/homebrew/lib"
  "/usr/local/lib"
)

cat > "${BIN_PATH}" <<'EOF'
#!/usr/bin/env bash
# managed-by: weread-cli-bundle
set -euo pipefail
export WEREAD_CLI_INSTALL_SOURCE="bundle"
if [[ -z "${WEREAD_CLI_HOMEBREW_LIB:-}" ]]; then
  _weread_libs=""
  for _dir in "${HOMEBREW_PREFIX:+${HOMEBREW_PREFIX}/lib}" "/opt/homebrew/opt/pango/lib" "/opt/homebrew/lib" "/usr/local/lib"; do
    if [[ -n "${_dir}" && -d "${_dir}" ]]; then
      _weread_libs="${_weread_libs:+${_weread_libs}:}${_dir}"
    fi
  done
  if [[ -n "${_weread_libs}" ]]; then
    export WEREAD_CLI_HOMEBREW_LIB="${_weread_libs}"
  fi
fi
# 直接以 venv 内的 python -m weread_cli 启动，规避原子切换与长路径导致的 shebang 截断失效。
exec "${HOME}/.local/share/weread-cli/venv/bin/python" -m weread_cli "$@"
EOF
chmod 755 "${BIN_PATH}"

# 7. 安装后自检与环境提示
installed_version="$("${BIN_PATH}" --version)"
echo "安装完成：${installed_version}"
echo "命令入口：${BIN_PATH}"
echo "卸载脚本：${UNINSTALL_DEST}"

pango_found=0
for lib_dir in "${HOMEBREW_LIB_CANDIDATES[@]}"; do
  if [[ -n "${lib_dir}" && -f "${lib_dir}/libpango-1.0.dylib" ]]; then
    pango_found=1
    break
  fi
done
if [[ "${pango_found}" -eq 0 ]]; then
  echo "提示：未检测到系统 Pango 动态库，请先运行：brew install pango"
fi

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo "提示：${BIN_DIR} 尚未加入 PATH，请将以下配置添加到 ~/.zshrc 后重启终端："
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac
