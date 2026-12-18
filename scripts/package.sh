#!/usr/bin/env bash
# package.sh - 组装可安装的 Decky 插件 zip
#
# 产物：dist-artifacts/freedeckCY-v<package.json version>.zip
# zip 内顶层目录为 freedeckCY/（Decky 手动安装要求），其下包含：
#   main.py plugin.json package.json LICENSE README.md
#   dist/ py_modules/ defaults/（Node 回退脚本在 py_modules/node_fallback/）
# 排除：__pycache__、*.pyc、.DS_Store、node_modules、.git、tests、scripts、
#       .github、docs、gl、dist-artifacts（以及打包白名单之外的一切）。
# 默认复用已提交的 dist/index.js；只有传入 --build-ui 才执行 pnpm build。
# 运行时组件选择（P1.4）：留空（默认）时仍打包 aria2/7z/node，行为不变；
# 设置 RUNTIME_ONLY=aria2,7z 或 --only aria2,7z 时未选中的组件目录会从 staging
# 移除，runtime-manifest.txt 同步裁剪，便于打无 node 的包。
# 没有 zip 命令的环境（如 Windows/Git Bash）自动回退到 Python 标准库 zipfile
# （scripts/zip_dir.py，解释器取 PYTHON_BIN 或 python3/python）；有 zip 时行为不变。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
DEFAULT_OUT_DIR="$REPO_ROOT/dist-artifacts"

OUT_DIR="$DEFAULT_OUT_DIR"
OUT_DIR_INPUT=""
BUILD_UI=0
# 运行时组件白名单（RUNTIME_ONLY 环境变量 / --only 选项）：留空=全部 aria2,7z,node。
RUNTIME_ONLY_INPUT="${RUNTIME_ONLY:-}"
ONLY_FROM_CLI=0
RUNTIME_COMPONENTS=()
STAGE=""
TMP_BASE="${TMPDIR:-/tmp}"
TMP_BASE="${TMP_BASE%/}"

# 运行时组件全集（顺序固定：清单/日志输出稳定）。
RUNTIME_ALL_COMPONENTS=(aria2 7z node)

# 打包进入 zip 根的顶层目录（按顺序复制）。
PACKAGE_DIRS=(dist py_modules defaults)
# 打包进入 zip 根的文件（前三个必需，其余存在才复制）。
PACKAGE_FILES_REQUIRED=(main.py plugin.json package.json)
PACKAGE_FILES_OPTIONAL=(LICENSE README.md)

log() { printf '[package] %s\n' "$*"; }
warn() { printf '[package][warn] %s\n' "$*" >&2; }
die() {
    printf '[package][error] %s\n' "$*" >&2
    exit 2
}

usage() {
    cat <<'EOF'
用法: bash scripts/package.sh [选项]

组装 Decky 插件 zip 到 dist-artifacts/freedeckCY-v<version>.zip：
  - zip 顶层目录为 freedeckCY/，其下是 main.py / plugin.json / package.json /
    LICENSE / README.md 以及 dist/、py_modules/、defaults/
  - 版本号取自 package.json
  - 默认复用已提交的 dist/index.js，不强制构建前端
  - 若 defaults/runtime 缺失只警告（提示先跑 fetch_runtime.sh），不中断

环境变量:
  PACKAGE_ARCH       目标架构：x86_64（默认）| aarch64 | all
                     aarch64 产物名带 -arm64 后缀；all 产物名带 -universal 后缀
  RUNTIME_ONLY       进包的运行时组件：留空=全部（aria2,7z,node，默认行为不变）；
                     如 RUNTIME_ONLY=aria2,7z 则 zip 内不含 node（P1.4 无 node 构建）
  PYTHON_BIN         回退打包用的 Python 解释器路径；默认自动探测 python3/python
                     （只在系统没有 zip 命令时使用，有 zip 时行为不变）

选项:
  --build-ui         打包前执行 `pnpm build` 重新构建前端（需要 pnpm；默认不构建）
  --only <组件>      只打包指定运行时组件（aria2|7z|node，可逗号/空格分隔，可重复；
                     等价于 RUNTIME_ONLY 环境变量；默认全部）
  --out-dir <目录>   输出目录，默认 <repo>/dist-artifacts
  -h, --help         显示本帮助并退出

示例:
  bash scripts/package.sh
  RUNTIME_ONLY=aria2,7z bash scripts/package.sh   # 不含 node 的包
  bash scripts/package.sh --only aria2,7z          # 等价写法
  bash scripts/package.sh --build-ui
  bash scripts/package.sh --out-dir /tmp/freedeckcy-build

说明:
  打包过程在 mktemp 临时目录组装，zip 使用 `cd 临时目录 && zip -qr` 保证根结构；
  没有 zip 命令时（如 Windows/Git Bash）改用 PYTHON_BIN/python3/python 执行
  scripts/zip_dir.py 以标准库 zipfile 生成 zip，顶层目录与排除规则保持一致；
  退出时自动清理临时目录。
  RUNTIME_ONLY / --only 控制进包的运行时组件：未选中的组件目录会从 zip 移除，
  runtime-manifest.txt 同步裁剪；不含 node 的包在上传/分享时依赖纯 Python 实现，
  Node 实现仅作回退（需目标机系统 node 或 FREEDECKCY_NODE_BIN）。
  产物旁会生成 <zip>.sha256（供发布/校验使用）；若 defaults/runtime 存在但缺少
  runtime-manifest.txt，会提示重跑 make runtime（verify_runtime.sh 依赖它校验版本）。
EOF
}

have_cmd() { command -v "$1" >/dev/null 2>&1; }

cleanup() {
    if [[ -n "${STAGE:-}" && -d "$STAGE" ]]; then
        # 只删除本脚本用 mktemp 创建的临时目录
        case "$STAGE" in
            "${TMP_BASE}"/freedeckcy-package.*) rm -rf -- "$STAGE" ;;
            *) warn "跳过清理非预期临时目录: ${STAGE}" ;;
        esac
    fi
}

# ---- 参数解析 ---------------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --build-ui)
            BUILD_UI=1
            shift
            ;;
        --only)
            [[ $# -ge 2 ]] || die "--only 需要一个值（aria2|7z|node，可逗号分隔）"
            if [[ "${ONLY_FROM_CLI}" -eq 0 ]]; then
                # 命令行首次 --only 覆盖 RUNTIME_ONLY 环境变量；重复 --only 追加。
                RUNTIME_ONLY_INPUT="$2"
                ONLY_FROM_CLI=1
            else
                RUNTIME_ONLY_INPUT="${RUNTIME_ONLY_INPUT},$2"
            fi
            shift 2
            ;;
        --only=*)
            if [[ "${ONLY_FROM_CLI}" -eq 0 ]]; then
                RUNTIME_ONLY_INPUT="${1#*=}"
                ONLY_FROM_CLI=1
            else
                RUNTIME_ONLY_INPUT="${RUNTIME_ONLY_INPUT},${1#*=}"
            fi
            shift
            ;;
        --out-dir)
            [[ $# -ge 2 ]] || die "--out-dir 需要一个目录路径"
            OUT_DIR_INPUT="$2"
            shift 2
            ;;
        --out-dir=*)
            OUT_DIR_INPUT="${1#*=}"
            shift
            ;;
        --)
            shift
            break
            ;;
        *)
            die "未知参数: $1（用 --help 查看用法）"
            ;;
    esac
done
[[ $# -eq 0 ]] || die "无法识别的多余参数: $*"

if [[ -n "$OUT_DIR_INPUT" ]]; then
    case "$OUT_DIR_INPUT" in
        /*) OUT_DIR="$OUT_DIR_INPUT" ;;
        *) OUT_DIR="$(pwd -P)/$OUT_DIR_INPUT" ;;
    esac
fi
[[ -n "$OUT_DIR" ]] || die "--out-dir 不能为空"

# ---- 运行时组件选择（RUNTIME_ONLY 环境变量 / --only 选项） ------------------
# 留空 = 全部 aria2,7z,node（默认行为不变）；显式指定时只打包选中的组件，
# 未选中的组件目录与 runtime-manifest.txt 条目会从 staging 移除（见下方组装流程）。
split_runtime_components() { # raw -> 每行一个组件（逗号/分号/空白分隔，小写、去空项）
    local raw="${1:-}" item
    # 末尾补换行：否则 while read 会丢掉没有行尾的最后一项（如 "bogus" / "aria2,7z"）。
    printf '%s\n' "${raw}" | tr ',;[:space:]' '\n' | while IFS= read -r item; do
        item="$(printf '%s' "${item}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
        [[ -n "${item}" ]] && printf '%s\n' "${item}"
    done
    return 0
}

runtime_component_enabled() { # comp
    local comp="$1" item
    for item in "${RUNTIME_COMPONENTS[@]}"; do
        [[ "${item}" == "${comp}" ]] && return 0
    done
    return 1
}

runtime_binary_name() { # comp -> defaults/runtime 内的二进制文件名
    case "$1" in
        aria2) printf 'aria2c' ;;
        7z) printf '7zz' ;;
        node) printf 'node' ;;
        *) printf '' ;;
    esac
}

if [[ -n "${RUNTIME_ONLY_INPUT}" ]]; then
    _only_items="$(split_runtime_components "${RUNTIME_ONLY_INPUT}")"
    while IFS= read -r _item; do
        [[ -n "${_item}" ]] || continue
        case "${_item}" in
            aria2 | 7z | node) ;;
            *) die "RUNTIME_ONLY/--only 只接受 aria2|7z|node（可重复或逗号分隔），收到: ${_item}" ;;
        esac
    done <<<"${_only_items}"
    # 按固定顺序（aria2 7z node）收集，顺带去重，保证清单/日志输出稳定。
    for _component in "${RUNTIME_ALL_COMPONENTS[@]}"; do
        if grep -qx -- "${_component}" <<<"${_only_items}"; then
            RUNTIME_COMPONENTS+=("${_component}")
        fi
    done
    [[ ${#RUNTIME_COMPONENTS[@]} -gt 0 ]] ||
        die "RUNTIME_ONLY/--only 需要至少一个组件（可用: aria2|7z|node）"
    log "运行时组件: ${RUNTIME_COMPONENTS[*]}（RUNTIME_ONLY/--only；未选中的组件不会打包）"
else
    RUNTIME_COMPONENTS=("${RUNTIME_ALL_COMPONENTS[@]}")
fi

# ---- 打包工具选择 -----------------------------------------------------------
# zip：Linux/CI 优先使用系统 zip；Windows/Git Bash 等没有 zip 的环境回退到
# Python 标准库 zipfile（scripts/zip_dir.py，解释器取 PYTHON_BIN 或 python3/python）。
resolve_python_bin() {
    local candidate="${PYTHON_BIN:-}" name
    if [[ -n "$candidate" ]]; then
        if [[ -x "$candidate" ]] || command -v "$candidate" >/dev/null 2>&1; then
            printf '%s' "$candidate"
            return 0
        fi
        warn "PYTHON_BIN 不可用（不存在或不可执行）: ${candidate}"
    fi
    for name in python3 python; do
        if have_cmd "$name"; then
            command -v "$name"
            return 0
        fi
    done
    return 1
}

HAVE_ZIP=0
if have_cmd zip; then
    HAVE_ZIP=1
fi
PYTHON_BIN="$(resolve_python_bin || true)"
if [[ "$HAVE_ZIP" -eq 0 ]]; then
    [[ -n "$PYTHON_BIN" ]] || die "缺少 zip 命令，且未找到可用的 python3/python 作为回退。
  建议：安装 zip（Debian/Ubuntu: apt install zip；Arch: pacman -S zip），
  或用 PYTHON_BIN=/path/to/python3 bash scripts/package.sh 指定 Python 解释器。"
    [[ -f "$SCRIPT_DIR/zip_dir.py" ]] || die "缺少 zip 回退脚本: ${SCRIPT_DIR}/zip_dir.py"
fi
command -v tar >/dev/null 2>&1 || die "缺少 tar 命令，无法组装插件包"

# 用 Python 标准库 zipfile 打包目录（zip 缺失时的回退）。zip 内保持 source_dir
# 下的相对路径，因此顶层目录仍是 freedeckCY/。
zip_dir() { # source_dir archive_path
    local src="$1" out="$2"
    [[ -n "${PYTHON_BIN:-}" ]] || die "内部错误：Python 打包回退缺少 PYTHON_BIN"
    "$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/zip_dir.py" "$src" "$out"
}

# ---- 前置检查 ---------------------------------------------------------------
cd "$REPO_ROOT"

for _f in "${PACKAGE_FILES_REQUIRED[@]}"; do
    [[ -f "$REPO_ROOT/$_f" ]] || die "缺少必需文件: ${_f}（请在仓库根目录执行：${REPO_ROOT}）"
done
for _d in "${PACKAGE_DIRS[@]}"; do
    [[ -d "$REPO_ROOT/$_d" ]] || die "缺少必需目录: ${_d}/（请在仓库根目录执行：${REPO_ROOT}）"
done

if [[ "$BUILD_UI" -eq 1 ]]; then
    if ! have_cmd pnpm; then
        die "--build-ui 需要 pnpm，但当前 PATH 中没有 pnpm。
  建议：去掉 --build-ui 直接复用已提交的 dist/index.js；
  或先安装 pnpm（corepack enable pnpm / npm i -g pnpm）并执行 pnpm install。"
    fi
    log "构建前端: pnpm build"
    if ! pnpm build; then
        die "pnpm build 失败：请检查 node/pnpm 版本及依赖安装（pnpm install）后重试"
    fi
fi
[[ -f "$REPO_ROOT/dist/index.js" ]] ||
    die "dist/index.js 不存在：请先构建前端（pnpm build 或 bash scripts/package.sh --build-ui），或恢复已提交的 dist/"

# 版本号：优先 Python 解析 JSON（PYTHON_BIN/自动探测），回退 sed；只允许安全字符。
read_version() {
    local pkg="$1" version=""
    if [[ -n "${PYTHON_BIN:-}" ]]; then
        version="$("$PYTHON_BIN" -X utf8 - "$pkg" <<'PY'
import json
import sys

try:
    # package.json 可能带 UTF-8 BOM，用 utf-8-sig 兼容（否则会误报解析失败）。
    with open(sys.argv[1], encoding="utf-8-sig") as fh:
        data = json.load(fh)
except Exception as exc:
    print("PARSE_ERROR:%s" % exc, file=sys.stderr)
    sys.exit(1)
version = str(data.get("version") or "").strip()
if not version:
    print("PARSE_ERROR:package.json 缺少 version 字段", file=sys.stderr)
    sys.exit(1)
print(version)
PY
)" || version=""
    fi
    if [[ -z "$version" ]]; then
        version="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$pkg" | head -n 1)"
    fi
    printf '%s' "$version"
}

VERSION_RAW="$(read_version "$REPO_ROOT/package.json")"
[[ -n "$VERSION_RAW" ]] || die "无法从 package.json 读取 version 字段"
VERSION="$(printf '%s' "$VERSION_RAW" | tr -cd 'A-Za-z0-9._+~-')"
[[ -n "$VERSION" ]] || die "package.json version 含非法字符，处理后为空: ${VERSION_RAW}"

PACKAGE_ARCH="${PACKAGE_ARCH:-x86_64}"
case "$PACKAGE_ARCH" in
    x86_64 | aarch64 | all) ;;
    *) die "PACKAGE_ARCH 仅支持 x86_64|aarch64|all（当前: ${PACKAGE_ARCH}）" ;;
esac
ARCH_SUFFIX=""
if [[ "$PACKAGE_ARCH" == "aarch64" ]]; then
    ARCH_SUFFIX="-arm64"
elif [[ "$PACKAGE_ARCH" == "all" ]]; then
    ARCH_SUFFIX="-universal"
fi

log "插件版本: ${VERSION_RAW}"
log "目标架构: ${PACKAGE_ARCH}"

# ---- 运行时提示（缺失只警告） ----------------------------------------------
runtime_has_binary() { # comp_file_name arch
    local name="$1" arch="$2" found
    found="$(find "$REPO_ROOT/defaults/runtime" -type f -path "*/${arch}/*" -name "$name" | sed -n '1p')"
    [[ -n "${found}" ]]
}

warn_missing_runtime() { # arch
    local arch="$1" _component _name
    for _component in "${RUNTIME_COMPONENTS[@]}"; do
        _name="$(runtime_binary_name "${_component}")"
        runtime_has_binary "${_name}" "${arch}" ||
            warn "defaults/runtime/${arch}/ 中没有 ${_name}：建议先 bash scripts/fetch_runtime.sh --arch ${arch} --only ${_component}"
    done
}

if [[ ! -d "$REPO_ROOT/defaults/runtime" ]]; then
    warn "defaults/runtime/ 不存在：插件将回退系统命令（本次打包运行时组件: ${RUNTIME_COMPONENTS[*]}），Steam Deck 上通常没有。"
    warn "建议先执行: bash scripts/fetch_runtime.sh（或 make runtime）"
else
    if [[ -n "${RUNTIME_ONLY_INPUT}" ]]; then
        log "按 RUNTIME_ONLY/--only 只打包运行时组件: ${RUNTIME_COMPONENTS[*]}（其余组件不进入 zip）"
    fi
    if [[ "$PACKAGE_ARCH" == "all" ]]; then
        # universal 包必须两套运行时都在，否则 ARM/x86 用户装上去会缺二进制。
        for _arch in x86_64 aarch64; do
            warn_missing_runtime "${_arch}"
        done
    else
        warn_missing_runtime "$PACKAGE_ARCH"
    fi
    if ! ls "$REPO_ROOT"/defaults/runtime/*/*/ >/dev/null 2>&1; then
        warn "defaults/runtime/ 下没有任何 <组件>/<架构>/ 目录：请先 bash scripts/fetch_runtime.sh"
    fi
    if [[ ! -f "$REPO_ROOT/defaults/runtime/runtime-manifest.txt" ]]; then
        warn "defaults/runtime/ 缺少 runtime-manifest.txt（旧版运行时目录）：verify_runtime.sh 会跳过版本一致性校验，建议重跑 make runtime"
    fi
    [[ -f "$REPO_ROOT/defaults/ludusavi/manifest.json.gz" ]] || warn "缺少 defaults/ludusavi/manifest.json.gz：自动云存档只会退回 Proton 目录扫描（make ludusavi-manifest）"
fi

# ---- 组装暂存目录 -----------------------------------------------------------
STAGE="$(mktemp -d "${TMP_BASE}/freedeckcy-package.XXXXXX")"
PLUGIN_NAME="freedeckCY"
PLUGIN_ROOT="$STAGE/$PLUGIN_NAME"
mkdir -p "$PLUGIN_ROOT"
trap cleanup EXIT INT TERM

# macOS 下避免 tar 把扩展属性写成 ._* 文件
export COPYFILE_DISABLE=1

copy_file() { # rel_path
    local rel="$1" src="$REPO_ROOT/$1"
    if [[ ! -f "$src" ]]; then
        warn "跳过不存在的文件: ${rel}"
        return 0
    fi
    mkdir -p "$PLUGIN_ROOT/$(dirname "$rel")"
    cp -p "$src" "$PLUGIN_ROOT/$rel"
    log "复制 ${rel}"
    return 0
}

copy_tree() { # rel_dir
    local rel="$1" src="$REPO_ROOT/$1"
    if [[ ! -d "$src" ]]; then
        warn "跳过不存在的目录: ${rel}/"
        return 0
    fi
    mkdir -p "$PLUGIN_ROOT/$rel"
    # 白名单复制 + 统一排除缓存/版本库/依赖目录
    tar -C "$src" -cf - \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='*.pyo' \
        --exclude='.DS_Store' \
        --exclude='node_modules' \
        --exclude='.git' \
        . | tar -C "$PLUGIN_ROOT/$rel" -xf -
    log "复制 ${rel}/"
    return 0
}

for _f in "${PACKAGE_FILES_REQUIRED[@]}"; do
    copy_file "$_f"
done
for _f in "${PACKAGE_FILES_OPTIONAL[@]}"; do
    copy_file "$_f"
done
for _d in "${PACKAGE_DIRS[@]}"; do
    copy_tree "$_d"
done

# RUNTIME_ONLY / --only：未选中的运行时组件不进入 zip（默认包含全部，行为不变）。
# 同时裁剪 runtime-manifest.txt，避免清单声明了未打包的组件（verify_runtime.sh 会据此校验）。
if [[ -n "${RUNTIME_ONLY_INPUT}" && -d "$PLUGIN_ROOT/defaults/runtime" ]]; then
    for _component in "${RUNTIME_ALL_COMPONENTS[@]}"; do
        runtime_component_enabled "${_component}" && continue
        _component_dir="$PLUGIN_ROOT/defaults/runtime/${_component}"
        [[ -e "${_component_dir}" ]] || continue
        rm -rf -- "${_component_dir}"
        log "按 RUNTIME_ONLY/--only 排除运行时组件: ${_component}"
    done
    _staged_manifest="$PLUGIN_ROOT/defaults/runtime/runtime-manifest.txt"
    if [[ -f "${_staged_manifest}" ]]; then
        _trimmed_manifest="${_staged_manifest}.tmp.$$"
        while IFS= read -r _manifest_line; do
            case "${_manifest_line}" in
                aria2=* | 7z=* | node=*)
                    _manifest_component="${_manifest_line%%=*}"
                    runtime_component_enabled "${_manifest_component}" || continue
                    ;;
            esac
            printf '%s\n' "${_manifest_line}"
        done <"${_staged_manifest}" >"${_trimmed_manifest}"
        mv -f "${_trimmed_manifest}" "${_staged_manifest}"
        log "已按 RUNTIME_ONLY/--only 裁剪 runtime-manifest.txt"
    fi
fi

# 单架构打包：删掉 defaults/runtime 下其它架构，避免包体积翻倍
if [[ "$PACKAGE_ARCH" != "all" && -d "$PLUGIN_ROOT/defaults/runtime" ]]; then
    for _component in "${RUNTIME_COMPONENTS[@]}"; do
        _dir="$PLUGIN_ROOT/defaults/runtime/$_component"
        [[ -d "$_dir" ]] || continue
        find "$_dir" -mindepth 1 -maxdepth 1 -type d ! -name "$PACKAGE_ARCH" -exec rm -rf {} + 2>/dev/null || true
    done
    log "已裁剪运行时到 ${PACKAGE_ARCH}"
fi

# 运行时架构自检：有二进制时必须与目标架构一致，避免 ARM 包装进 x86 二进制。
if command -v file >/dev/null 2>&1; then
    _verify_arches=()
    if [[ "$PACKAGE_ARCH" == "all" ]]; then
        _verify_arches=(x86_64 aarch64)
    else
        _verify_arches=("$PACKAGE_ARCH")
    fi
    for _arch in "${_verify_arches[@]}"; do
        case "$_arch" in
            x86_64) _elf_pattern="x86-64" ;;
            aarch64) _elf_pattern="aarch64" ;;
            *) continue ;;
        esac
        for _component in "${RUNTIME_COMPONENTS[@]}"; do
            case "${_component}" in
                aria2) _rel="aria2/aria2c" ;;
                7z) _rel="7z/7zz" ;;
                node) _rel="node/bin/node" ;;
                *) continue ;;
            esac
            _bin="$PLUGIN_ROOT/defaults/runtime/${_rel%%/*}/${_arch}/${_rel#*/}"
            [[ -f "$_bin" ]] || continue
            if ! file "$_bin" | grep -q "$_elf_pattern"; then
                die "运行时架构不匹配: ${_bin} 不是 ${_arch}"
            fi
        done
    done
    log "运行时架构校验通过（${_verify_arches[*]}）"
else
    warn "未找到 file 命令，跳过运行时架构校验"
fi

# ---- 校验暂存内容 -----------------------------------------------------------
for _f in main.py plugin.json package.json dist/index.js; do
    [[ -f "$PLUGIN_ROOT/$_f" ]] || die "打包暂存目录缺少 ${_f}"
done
[[ -d "$PLUGIN_ROOT/py_modules" ]] || die "打包暂存目录缺少 py_modules/"
[[ -d "$PLUGIN_ROOT/defaults" ]] || die "打包暂存目录缺少 defaults/"
for _js_fallback in tianyi_share_resolver.js tianyi_cloud_upload.js tianyi_cloud_upload.cjs; do
    [[ -f "$PLUGIN_ROOT/py_modules/node_fallback/${_js_fallback}" ]] || warn "py_modules/node_fallback/${_js_fallback} 缺失：Node 回退可能不可用"
done

# ---- 生成 zip ---------------------------------------------------------------
mkdir -p "$OUT_DIR"
[[ -d "$OUT_DIR" ]] || die "无法创建输出目录: ${OUT_DIR}"
OUT_ZIP="$OUT_DIR/freedeckCY-v${VERSION}${ARCH_SUFFIX}.zip"
if [[ -f "$OUT_ZIP" ]]; then
    rm -f -- "$OUT_ZIP"
fi

# Python 回退前从 staging 清理与 `zip -x` 等价的兜底排除项，保证两种后端产物
# 内容一致（staging 已由 copy_tree 白名单过滤，通常只剩 dist/*.map 这类安全网条目）。
prune_stage_exclusions() {
    local before after
    before="$(find "$PLUGIN_ROOT" | wc -l | tr -d '[:space:]')"
    find "$PLUGIN_ROOT" -mindepth 1 \
        \( -name '__pycache__' -o -name 'node_modules' -o -name '.git' \
        -o -name '.github' -o -name 'tests' -o -name 'scripts' \
        -o -name 'docs' -o -name 'gl' -o -name 'dist-artifacts' \
        -o -name '.DS_Store' -o -name '*.pyc' -o -name '*.pyo' \) \
        -prune -exec rm -rf -- {} + 2>/dev/null || true
    # 与 zip -x '*/dist/*.map' 对齐：只删 dist/ 目录下的直接子文件。
    find "$PLUGIN_ROOT" -type f -path '*/dist/*.map' ! -path '*/dist/*/*' -delete 2>/dev/null || true
    after="$(find "$PLUGIN_ROOT" | wc -l | tr -d '[:space:]')"
    if [[ "$before" -ne "$after" ]]; then
        warn "Python 打包回退：已从 staging 清理 $((before - after)) 个兜底排除条目"
    fi
}

log "生成 ${OUT_ZIP}"
if [[ "$HAVE_ZIP" -eq 1 ]]; then
    (
        cd "$STAGE"
        # Decky 手动安装要求 zip 内有且仅有一个顶层插件目录（如 freedeckCY/plugin.json）。
        zip -qr "$OUT_ZIP" "$PLUGIN_NAME" \
            -x '*/__pycache__/*' '__pycache__/*' '*__pycache__*' \
            '*.pyc' '*.pyo' \
            '*/.DS_Store' '.DS_Store' \
            '*/node_modules/*' 'node_modules/*' '*node_modules*' \
            '*/.git/*' '.git/*' \
            '*/tests/*' 'tests/*' \
            '*/scripts/*' 'scripts/*' \
            '*/.github/*' '.github/*' \
            '*/docs/*' 'docs/*' \
            '*/gl/*' 'gl/*' \
            '*/dist/*.map' 'dist/*.map' \
            '*/dist-artifacts/*' 'dist-artifacts/*'
    )
else
    log "未找到 zip 命令，改用 Python 标准库打包: ${PYTHON_BIN}"
    prune_stage_exclusions
    zip_dir "$STAGE" "$OUT_ZIP"
fi
[[ -f "$OUT_ZIP" ]] || die "zip 生成失败: ${OUT_ZIP}"

# ---- 产物校验与清单 ---------------------------------------------------------
ZIP_BYTES="$(wc -c <"$OUT_ZIP" | tr -d '[:space:]')"
ZIP_MB="$(awk -v s="$ZIP_BYTES" 'BEGIN { printf "%.1f", s / 1048576 }')"

if have_cmd unzip; then
    # 一次性取出条目列表：避免 `unzip | grep -q` 在 pipefail 下因 SIGPIPE 误报失败。
    ZIP_LIST="$(unzip -Z1 "$OUT_ZIP")"
    ENTRIES="$(printf '%s\n' "$ZIP_LIST" | wc -l | tr -d '[:space:]')"
    log "条目数: ${ENTRIES}"
    log "zip 顶层结构:"
    printf '%s\n' "$ZIP_LIST" | awk -F/ 'NF > 0 && $1 != "" { print $1 }' | sort -u | sed 's/^/  /'

    # Decky 安装要求：顶层有且仅有一个插件目录，且其下是 plugin.json。
    TOP_LEVEL="$(printf '%s\n' "$ZIP_LIST" | awk -F/ 'NF > 0 && $1 != "" { print $1 }' | sort -u)"
    if [[ "$TOP_LEVEL" != "$PLUGIN_NAME" ]]; then
        die "zip 顶层目录不是单个 ${PLUGIN_NAME}/: ${OUT_ZIP}"
    fi
    if ! grep -qx "${PLUGIN_NAME}/plugin.json" <<<"$ZIP_LIST"; then
        die "zip 内缺少 ${PLUGIN_NAME}/plugin.json: ${OUT_ZIP}"
    fi
    # 插件根必需条目检查
    ROOT_ENTRIES_OK=1
    for _entry in main.py plugin.json package.json dist/index.js py_modules/aria2_manager.py; do
        if grep -qx "${PLUGIN_NAME}/${_entry}" <<<"$ZIP_LIST"; then
            log "条目存在: ${PLUGIN_NAME}/${_entry}"
        else
            warn "zip 缺少必需条目: ${PLUGIN_NAME}/${_entry}"
            ROOT_ENTRIES_OK=0
        fi
    done
    if [[ "$ROOT_ENTRIES_OK" -ne 1 ]]; then
        die "zip 结构校验失败: ${OUT_ZIP}"
    fi

    # 排除规则检查
    LEAKED="$(printf '%s\n' "$ZIP_LIST" |
        grep -E '(__pycache__|\.pyc$|\.pyo$|\.DS_Store$|(^|/)node_modules/|(^|/)\.git/|^freedeckCY/(tests|scripts|\.github|docs|gl|dist-artifacts)/)' || true)"
    if [[ -n "$LEAKED" ]]; then
        warn "zip 中发现应排除的条目（请检查打包规则）:"
        printf '%s\n' "$LEAKED" | sed 's/^/  /'
    else
        log "排除规则检查通过（无 __pycache__/*.pyc/.DS_Store/node_modules/.git/tests/scripts/docs/gl）"
    fi
else
    warn "未找到 unzip 命令，跳过 zip 结构检查（产物仍已生成）"
fi

# ---- 产物 SHA256（发布/校验用） ---------------------------------------------
SHA_FILE="${OUT_ZIP}.sha256"
ZIP_SHA=""
if command -v sha256sum >/dev/null 2>&1; then
    ZIP_SHA="$(sha256sum "$OUT_ZIP" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
    ZIP_SHA="$(shasum -a 256 "$OUT_ZIP" | awk '{print $1}')"
fi
if [[ -n "${ZIP_SHA}" ]]; then
    printf '%s  %s\n' "${ZIP_SHA}" "$(basename "$OUT_ZIP")" >"$SHA_FILE"
    log "SHA256: ${ZIP_SHA}"
    log "校验文件: ${SHA_FILE}"
else
    warn "缺少 sha256sum/shasum，跳过生成 ${SHA_FILE}"
fi

log "打包完成: ${OUT_ZIP} (${ZIP_MB} MB)"
if [[ -n "${RUNTIME_ONLY_INPUT}" ]]; then
    log "运行时组件: ${RUNTIME_COMPONENTS[*]}（RUNTIME_ONLY/--only；未选中的组件未进入 zip）"
    if ! runtime_component_enabled node; then
        log "本包不含 node 运行时：云存档上传/分享解析走纯 Python 实现，Node 实现仅作回退（需目标机系统 node 或 FREEDECKCY_NODE_BIN）"
    fi
fi
if [[ ! -d "$REPO_ROOT/defaults/runtime" ]]; then
    warn "提醒：本次包内不含 defaults/runtime/，安装后需系统具备相应的运行时命令（aria2c/7zz/node，可选），或先执行 make runtime 再重新打包"
fi
exit 0
