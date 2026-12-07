#!/bin/bash
# Copyright(c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ===========================================================================
# -*- coding: utf-8 -*-
set -uo pipefail

# ----------------------------
# 配置区
# ----------------------------
DOWNLOAD_DIR="./install_files"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CHECKSUM_FILE="${KAOT_INSTALL_CHECKSUM_FILE:-$SCRIPT_DIR/../checksums.txt}"

# 制品名与下载地址支持通过环境变量覆盖，便于切换版本；默认保持原有版本
RAGEL_TAR_FILENAME="${KAOT_RAGEL_TAR:-ragel-6.10.tar.gz}"
BOOST_TAR_FILENAME="${KAOT_BOOST_TAR:-boost_1_87_0.tar.gz}"
PCRE_TAR_FILENAME="${KAOT_PCRE_TAR:-pcre-8.43.tar.gz}"
HYPERSCAN_ZIP_FILENAME="${KAOT_HYPERSCAN_ZIP:-v5.4.2.aarch64.zip}"
KSL_ZIP_FILENAME="${KAOT_KSL_ZIP:-BoostKit-ksl_2.5.2.zip}"
BUILD_SH_FILENAME="build.sh"
PATCH_FILENAME="khsel_enhanced.patch"

RAGEL_URL="${KAOT_RAGEL_URL:-https://www.colm.net/files/ragel/ragel-6.10.tar.gz}"
BOOST_URL="${KAOT_BOOST_URL:-https://archives.boost.io/release/1.87.0/source/boost_1_87_0.tar.gz}"
PCRE_URL="${KAOT_PCRE_URL:-https://sourceforge.net/projects/pcre/files/pcre/8.43/pcre-8.43.tar.gz}"
BUILD_SH_URL="${KAOT_BUILD_SH_URL:-https://gitee.com/kunpengcompute/hyperscan/raw/2c9ed63c76a8416df169768d1f84e7583c432f65/build.sh}"
HYPERSCAN_ZIP_URL="${KAOT_HYPERSCAN_ZIP_URL:-https://gitee.com/kunpengcompute/hyperscan/archive/refs/tags/v5.4.2.aarch64.zip}"
PATCH_URL="${KAOT_PATCH_URL:-https://gitee.com/kunpengcompute/hyperscan/raw/2c9ed63c76a8416df169768d1f84e7583c432f65/khsel_enhanced.patch}"

DOWNLOAD_URLS=(
  "$RAGEL_URL"
  "$BOOST_URL"
  "$PCRE_URL"
  "$BUILD_SH_URL"
  "$HYPERSCAN_ZIP_URL"
  "$PATCH_URL"
)
FILE_NAMES=(
  "$RAGEL_TAR_FILENAME"
  "$BOOST_TAR_FILENAME"
  "$PCRE_TAR_FILENAME"
  "$BUILD_SH_FILENAME"
  "$HYPERSCAN_ZIP_FILENAME"
  "$PATCH_FILENAME"
)
DEPENDENCIES=("gcc" "sqlite" "make" "cmake" "tar" "sqlite-devel" "gcc-c++" "patch")

SKIP_RAGEL=0
SKIP_BOOST=0

# 记录本次从“已校验归档”解压出的源码目录，后续编译只允许使用这些目录
EXTRACTED_DIR=""
BOOST_SRC_DIR=""
PCRE_SRC_DIR=""
HYPERSCAN_SRC_DIR=""

log() { echo "$*"; }
err() { log "ERROR: $*" >&2; }

usage() {
  cat <<EOF
Usage: $0 [-d <dir>]
  -d <dir>   指定已下载文件所在目录（脚本仅检查，不下载；若缺失则报错并退出）
  不指定 -d 时脚本会在 ${DOWNLOAD_DIR} 下载缺失文件
EOF
  exit 1
}

# 参数解析
CHECK_ONLY_DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    -d)
      if [ -z "${2:-}" ]; then
        err "缺少 -d 的目录参数"
        usage
      fi
      CHECK_ONLY_DIR="$2"
      shift 2
      ;;
    -skip_ragel)
      SKIP_RAGEL=1
      shift
      ;;
    -skip_boost)
      SKIP_BOOST=1
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      err "未知参数: $1"
      usage
      ;;
  esac
done

# ----------------------------
# 公共工具函数
# ----------------------------
file_exists_and_not_empty() {
  [ -f "$1" ] && [ -s "$1" ]
}

verify_checksum() {
  local f="$1"
  if [ ! -f "$f" ]; then
    err "文件不存在: $f"
    return 1
  fi
  if [ ! -f "$CHECKSUM_FILE" ]; then
    if [ "${KAOT_INSTALL_ALLOW_UNVERIFIED:-0}" = "1" ]; then
      log "WARNING: 未找到校验文件 $CHECKSUM_FILE，按 KAOT_INSTALL_ALLOW_UNVERIFIED=1 继续"
      return 0
    fi
    err "未找到 SHA256 校验文件: $CHECKSUM_FILE"
    return 1
  fi
  local name expected actual
  name="$(basename "$f")"
  # 区分“清单整体未填充”与“清单缺少该文件”
  if ! awk '!/^[[:space:]]*$/ && !/^[[:space:]]*[#;]/ { if (length($1)==64 && $1 ~ /^[0-9a-fA-F]+$/) {found=1; exit} } END{exit(found?0:1)}' "$CHECKSUM_FILE"; then
    if [ "${KAOT_INSTALL_ALLOW_UNVERIFIED:-0}" = "1" ]; then
      log "WARNING: SHA256 清单尚未填充，按 KAOT_INSTALL_ALLOW_UNVERIFIED=1 继续"
      return 0
    fi
    err "SHA256 清单尚未填充: $CHECKSUM_FILE"
    return 1
  fi
  # 跳过空行与注释行，只接受 64 位十六进制作为校验和
  expected=$(awk -v name="$name" '!/^[[:space:]]*$/ && !/^[[:space:]]*[#;]/ { n=$2; sub(/^\*/, "", n); if (n==name && length($1)==64 && $1 ~ /^[0-9a-fA-F]+$/) {print $1; exit} }' "$CHECKSUM_FILE")
  if [ -z "$expected" ]; then
    if [ "${KAOT_INSTALL_ALLOW_UNVERIFIED:-0}" = "1" ]; then
      log "WARNING: $name 无 SHA256 校验和，按 KAOT_INSTALL_ALLOW_UNVERIFIED=1 继续"
      return 0
    fi
    err "$name 无 SHA256 校验和"
    return 1
  fi
  actual=$(sha256sum "$f" | awk '{print $1}')
  if [ "$actual" != "$expected" ]; then
    err "$name SHA256 不匹配: expected=$expected actual=$actual"
    return 1
  fi
  log "SHA256 校验通过: $name"
  return 0
}

# 预检：在步骤1（文件检查/下载）后，对本次实际会使用的制品统一校验，
# 通过后才进入依赖安装/编译，避免编译到一半才发现哈希缺失或不匹配。
preflight_verify() {
  local failed=0

  # pcre 必填（步骤6 依赖）
  if file_exists_and_not_empty "$PCRE_TAR_FILENAME"; then
    verify_checksum "$PCRE_TAR_FILENAME" || failed=1
  else
    err "缺少必需制品: $PCRE_TAR_FILENAME"
    failed=1
  fi

  # ragel：未 skip 时，存在则校验；不存在则回退系统 ragel
  if [ "${SKIP_RAGEL:-0}" -ne 1 ]; then
    if file_exists_and_not_empty "$RAGEL_TAR_FILENAME"; then
      verify_checksum "$RAGEL_TAR_FILENAME" || failed=1
    else
      log "WARNING: 未提供 $RAGEL_TAR_FILENAME，将依赖系统已安装的 ragel"
    fi
  fi

  # boost：未 skip 时，存在则校验；不存在则回退系统 boost
  if [ "${SKIP_BOOST:-0}" -ne 1 ]; then
    if file_exists_and_not_empty "$BOOST_TAR_FILENAME"; then
      verify_checksum "$BOOST_TAR_FILENAME" || failed=1
    else
      log "WARNING: 未提供 $BOOST_TAR_FILENAME，将依赖系统已安装的 boost"
    fi
  fi

  # hyperscan 源码包存在时，校验 zip 及其独立 build.sh / patch
  if file_exists_and_not_empty "$HYPERSCAN_ZIP_FILENAME"; then
    verify_checksum "$HYPERSCAN_ZIP_FILENAME" || failed=1
    if file_exists_and_not_empty "$BUILD_SH_FILENAME"; then
      verify_checksum "$BUILD_SH_FILENAME" || failed=1
    fi
    if file_exists_and_not_empty "$PATCH_FILENAME"; then
      verify_checksum "$PATCH_FILENAME" || failed=1
    fi
  fi

  # KSL zip 存在时校验；内部 RPM 在解压后由 install_rpm_from_zip 校验
  if file_exists_and_not_empty "$KSL_ZIP_FILENAME"; then
    verify_checksum "$KSL_ZIP_FILENAME" || failed=1
  fi

  return $failed
}

# 解压前校验归档成员路径，拒绝绝对路径与 ../ 穿越
check_archive_paths() {
  local archive="$1"
  local entries=""
  case "$archive" in
    *.zip) entries=$(unzip -Z1 "$archive" 2>/dev/null) ;;
    *.tar.gz|*.tgz) entries=$(tar -tzf "$archive" 2>/dev/null) ;;
    *) return 0 ;;
  esac
  if [ -z "$entries" ]; then
    err "无法读取归档成员列表: $archive"
    return 1
  fi
  while IFS= read -r entry; do
    [ -z "$entry" ] && continue
    case "$entry" in
      /*|../*|*/../*|*/..)
        err "归档包含越界路径: $archive -> $entry"
        return 1
        ;;
    esac
  done <<EOF
$entries
EOF
  return 0
}

# 读取归档的唯一顶层目录名；用于把编译目录绑定到本次已校验的归档
archive_top_level() {
  local archive="$1"
  local entries
  case "$archive" in
    *.zip) entries=$(unzip -Z1 "$archive" 2>/dev/null) ;;
    *.tar.gz|*.tgz) entries=$(tar -tzf "$archive" 2>/dev/null) ;;
    *) return 1 ;;
  esac
  [ -n "$entries" ] || return 1
  local tops
  tops=$(printf '%s\n' "$entries" | awk -F/ 'NF>0 && $1!="" {print $1}' | sort -u)
  # 只接受唯一的顶层目录，避免歧义或预置目录混入
  if [ "$(printf '%s\n' "$tops" | grep -c .)" -ne 1 ]; then
    return 1
  fi
  printf '%s\n' "$tops"
}

dir_exists() {
  [ -d "$1" ]
}

extract_tar_gz() {
  local tarfile="$1"
  check_archive_paths "$tarfile" || return 1
  log "解压 $tarfile"
  tar -xzf "$tarfile"
}

extract_zip() {
  local zipfile="$1"
  check_archive_paths "$zipfile" || return 1
  log "解压 $zipfile"
  unzip -o "$zipfile" >/dev/null 2>&1
}

# 通用解压并查找源码目录函数
extract_and_check_dir() {
  local tarfile="$1"
  local dir_pattern="$2"
  if [ -z "$tarfile" ] || [ -z "$dir_pattern" ]; then
    err "未指定 tar 文件名或目录模式"
    return 1
  fi
  if [ ! -f "$tarfile" ] || [ ! -s "$tarfile" ]; then
    err "包不存在或为空: $tarfile"
    return 1
  fi
  check_archive_paths "$tarfile" || return 1
  local topdir
  topdir=$(archive_top_level "$tarfile") || {
    err "无法从归档确定唯一顶层目录: $tarfile"
    return 1
  }
  case "$topdir" in
    $dir_pattern) ;;
    *)
      err "归档顶层目录 $topdir 与预期模式 $dir_pattern 不匹配"
      return 1
      ;;
  esac
  # 清理同名旧目录，避免与预置目录合并后被当作可信源码
  if [ -e "$topdir" ]; then
    rm -rf -- "$topdir" || { err "无法清理旧目录: $topdir"; return 1; }
  fi
  log "解压：$tarfile"
  if ! tar -zxf "$tarfile"; then
    err "解压失败: $tarfile"
    return 1
  fi
  if [ ! -d "$topdir" ]; then
    err "解压后未找到预期目录: $topdir"
    return 1
  fi
  EXTRACTED_DIR="$topdir"
  log "已解压到目录: $topdir"
  return 0
}

run_with_log() {
  log "执行命令: $*"
  "$@"
}

ensure_in_download_dir() {
  if [ "$(pwd -P)" != "$download_dir_abs" ]; then
    log "检测到当前目录不在下载目录，返回到: $download_dir_abs"
    cd "$download_dir_abs" || { err "无法返回到下载目录: $download_dir_abs"; exit 1; }
  fi
}

# ----------------------------
# 依赖检查与安装
# ----------------------------
check_installed_deps() {
  local missing=()
  for pkg in "${DEPENDENCIES[@]:-}"; do
    if ! rpm -q "$pkg" >/dev/null 2>&1; then
      missing+=("$pkg")
    fi
  done
  if [ ${#missing[@]} -gt 0 ]; then
    for m in "${missing[@]}"; do log "$m"; done
  fi
}

yum_repo_ok() {
  command -v yum >/dev/null 2>&1 && yum repolist enabled >/dev/null 2>&1
}

yum_query_available() {
  local pkgs=("$@")
  local found=()
  for p in "${pkgs[@]}"; do
    if command -v yumdownloader >/dev/null 2>&1 && yumdownloader --urls "$p" >/dev/null 2>&1; then
      found+=("$p")
    elif yum list available "$p" >/dev/null 2>&1 || yum info "$p" >/dev/null 2>&1; then
      found+=("$p")
    fi
  done
  if [ ${#found[@]} -gt 0 ]; then
    for f in "${found[@]}"; do log "$f"; done
  fi
}

install_via_yum() {
  local pkgs=("$@")
  [ ${#pkgs[@]} -eq 0 ] && return 0
  command -v yum >/dev/null 2>&1 || { err "系统缺少 yum，无法安装依赖"; return 1; }
  log "尝试通过 yum 安装：${pkgs[*]}"
  yum -y install "${pkgs[@]}"
}

# 通用源码包编译安装函数
build_and_install_from_tar() {
  # $1: tar包名
  # $2: 解压后目录名模式（如 ragel* 或 boost_*）
  # $3: configure命令（如 ./configure 或 ./bootstrap.sh ...）
  # $4: make命令（如 make 或 ./b2 toolset=gcc ...）
  # $5: install命令（如 make install 或 ./b2 install ...）
  # $6: 是否忽略 make/install 错误（0=致命，1=仅警告）
  local tarfile="$1"
  local dir_pattern="$2"
  local configure_cmd="$3"
  local make_cmd="$4"
  local install_cmd="$5"
  local ignore_error="${6:-0}"

  # 解压并查找源码目录（只使用本次从已校验归档解压出的目录）
  extract_and_check_dir "$tarfile" "$dir_pattern" || return 1
  local topdir="$EXTRACTED_DIR"
  if [ -z "$topdir" ] || [ ! -d "$topdir" ]; then
    err "未得到已校验归档的解压目录: $tarfile"
    return 1
  fi
  log "进入源码目录: $topdir"
  pushd "$topdir" >/dev/null || { err "进入 $topdir 失败"; return 1; }

  log "执行 configure: $configure_cmd"
  if ! eval "$configure_cmd"; then
    err "configure 失败: $configure_cmd"
    popd >/dev/null
    return 1
  fi

  log "执行 build: $make_cmd"
  if ! eval "$make_cmd"; then
    if [ "$ignore_error" = "1" ]; then
      log "警告: build 命令失败但被忽略: $make_cmd"
    else
      err "build 失败: $make_cmd"
      popd >/dev/null
      return 1
    fi
  fi

  log "执行 install: $install_cmd"
  if ! eval "$install_cmd"; then
    if [ "$ignore_error" = "1" ]; then
      log "警告: install 命令失败但被忽略: $install_cmd"
    else
      err "install 失败: $install_cmd"
      popd >/dev/null
      return 1
    fi
  fi

  popd >/dev/null
  log "源码包 $topdir 构建和安装完成"
  return 0
}

# Boost专用动态库刷新
refresh_ldconfig() {
  log "Running ldconfig to refresh dynamic linker cache"
  if ! ldconfig; then
    err "ldconfig failed"
    return 1
  fi
  return 0
}

# ragel编译安装
install_ragel() {
  build_and_install_from_tar \
    "$RAGEL_TAR_FILENAME" \
    "ragel*" \
    "./configure" \
    "make -j$(nproc 2>/dev/null || echo 1)" \
    "make install" \
    0
  # 检查ragel命令
  if command -v ragel >/dev/null 2>&1; then
    log "ragel installed and available: $(ragel -v 2>&1 | head -n1)"
    return 0
  else
    err "ragel executable not found after install"
    return 1
  fi
}

# boost编译安装
install_boost() {
  build_and_install_from_tar \
    "$BOOST_TAR_FILENAME" \
    "boost_*" \
    "./bootstrap.sh --with-libraries=all --with-toolset=gcc" \
    "./b2 toolset=gcc -j$(nproc 2>/dev/null || echo 1)" \
    "./b2 install --prefix=/usr" \
    1 || return 1
  BOOST_SRC_DIR="$EXTRACTED_DIR"
  refresh_ldconfig || return 1
  log "Boost install finished (errors in build/install are ignored)"
  return 0
}

install_rpm_from_zip() {
  local zipfile="$1"
  verify_checksum "$zipfile" || return 1
  check_archive_paths "$zipfile" || return 1
  # 独立临时目录解压，避免从预置目录中选中被替换的 RPM
  local tmp_dir
  tmp_dir=$(mktemp -d "./.kaot_ksl.XXXXXX") || { err "无法创建 KSL 临时解压目录"; return 1; }
  if ! unzip -o "$zipfile" -d "$tmp_dir" >/dev/null 2>&1; then
    err "解压 KSL zip 失败: $zipfile"
    rm -rf -- "$tmp_dir"
    return 1
  fi
  local rpm_file
  rpm_file=$(find "$tmp_dir" -type f -name 'boostkit-ksl*.rpm' | head -n1 || true)
  if [ -z "$rpm_file" ]; then
    err "未找到 boostkit-ksl*.rpm，KSL 安装失败"
    rm -rf -- "$tmp_dir"
    return 1
  fi
  if ! verify_checksum "$rpm_file"; then
    rm -rf -- "$tmp_dir"
    return 1
  fi
  log "安装 KSL RPM：$rpm_file"
  local out rc
  out=$(rpm -ivh "$rpm_file" 2>&1)
  rc=$?
  rm -rf -- "$tmp_dir"
  if [ $rc -eq 0 ] || echo "$out" | grep -qi "already installed"; then
    log "KSL RPM 安装完成或已安装: $rpm_file"
    return 0
  fi
  err "安装 KSL RPM 失败: $rpm_file"
  log "$out" | sed 's/^/  /' >&2
  return $rc
}

run_build_sh_from_zip() {
  local zipfile="$1"
  verify_checksum "$zipfile" || return 1
  # 使用前校验下载目录中独立的 build.sh / patch；zip 内文件由 zip 的 SHA256 传递保证
  if file_exists_and_not_empty "./$BUILD_SH_FILENAME"; then
    verify_checksum "./$BUILD_SH_FILENAME" || return 1
  fi
  if file_exists_and_not_empty "./$PATCH_FILENAME"; then
    verify_checksum "./$PATCH_FILENAME" || return 1
  fi
  local topdir
  topdir=$(archive_top_level "$zipfile") || {
    err "无法从 Hyperscan zip 确定唯一顶层目录: $zipfile"
    return 1
  }
  case "$topdir" in
    hyperscan*) ;;
    *) err "Hyperscan zip 顶层目录不符合预期: $topdir"; return 1 ;;
  esac
  # 清理同名旧目录，避免与预置目录合并
  if [ -e "$topdir" ]; then
    rm -rf -- "$topdir" || { err "无法清理旧目录: $topdir"; return 1; }
  fi
  extract_zip "$zipfile" || return 1
  HYPERSCAN_SRC_DIR="$topdir"
  if file_exists_and_not_empty "./build.sh"; then
    log "在下载目录找到 build.sh，执行 ./build.sh"
    sh ./build.sh || { err "执行 Hyperscan build.sh 失败"; return 1; }
    log "Hyperscan build.sh 执行完成"
    return 0
  fi
  if [ -n "$topdir" ] && file_exists_and_not_empty "$topdir/build.sh"; then
    log "在 $topdir 找到 build.sh，进入并执行"
    (cd "$topdir" && sh build.sh) || { err "执行 Hyperscan build.sh 失败：$topdir/build.sh"; return 1; }
    log "Hyperscan build.sh 执行完成（$topdir）"
    return 0
  fi
  err "未找到 build.sh，执行失败"
  return 1
}

build_hyperscan_from_source() {
  # 3) 编译 Hyperscan：准备 boost 头文件、拷贝 pcre、修改 pcre/CMakeLists.txt 并 cmake/make
  local hyperscan_dir="${1:-}"

  # 只使用本次从已校验 Hyperscan zip 解压出的源码目录
  if [ -z "$hyperscan_dir" ] || [ ! -d "$hyperscan_dir" ]; then
    err "未找到本次已校验 Hyperscan 源码目录: $hyperscan_dir"
    return 1
  fi
  local hs_src="$hyperscan_dir"

  # 只使用本次从已校验 Boost 归档解压出的目录
  local boost_src="${BOOST_SRC_DIR:-}"
  if [ -z "$boost_src" ] || [ ! -d "$boost_src" ]; then
    err "未找到本次已校验 Boost 源码目录（请提供并校验 boost 归档）"
    return 1
  fi
  boost_src=$(realpath "$boost_src")

  log "Hyperscan 源码目录: $hs_src"
  log "Boost 源码目录: $boost_src"

  # 在 hyperscan 源码下创建 include 目录并建立到 boost 的符号链接（使用绝对路径）
  pushd "$hs_src" >/dev/null || { err "进入 $hs_src 失败"; return 1; }

  mkdir -p include
  # 如果已有链接或目录，先移除再创建
  if [ -L include/boost ] || [ -d include/boost ]; then
    rm -rf include/boost
  fi
  log "创建 Boost 头文件软链接: include/boost -> $boost_src/boost"
  ln -s "$boost_src/boost" include/boost || { err "创建软链接失败"; popd >/dev/null; return 1; }
  popd >/dev/null

  # 拷贝 PCRE 源码到 hyperscan/pcre（只使用本次已校验归档解压出的目录）
  local pcre_src="${PCRE_SRC_DIR:-}"
  if [ -z "$pcre_src" ] || [ ! -d "$pcre_src" ]; then
    err "未找到本次已校验 PCRE 源码目录"
    return 1
  fi

  rm -rf "$hs_src/pcre"
  log "拷贝 PCRE 到 Hyperscan 源码: $pcre_src -> $hs_src/pcre"
  cp -rf "$pcre_src" "$hs_src/pcre" || { err "拷贝 pcre 失败"; return 1; }

  # 注释掉 pcre/CMakeLists.txt 的第 77 行（兼容老 CMake）
  local pcre_cmake="$hs_src/pcre/CMakeLists.txt"
  if [ -f "$pcre_cmake" ]; then
    log "注释 pcre/CMakeLists.txt 第 77 行，兼容老版本 CMake"
    sed -i '77s/^[[:space:]]*/#&/' "$pcre_cmake" || true
  else
    log "警告: 未找到 $pcre_cmake，跳过注释步骤"
  fi

  # 进入 Hyperscan 源码目录进行编译
  pushd "$hs_src" >/dev/null || { err "进入 $hs_src 失败"; return 1; }

  # 三种编译模式：静态、共享、debug
  local builds=(
    "static:"
    "shared:-DBUILD_SHARED_LIBS=ON"
    "debug:-DCMAKE_BUILD_TYPE=DEBUG"
  )

  local build
  for build in "${builds[@]}"; do
    local mode="${build%%:*}"
    local extra_opts="${build#*:}"

    local build_dir="build_${mode}"
    rm -rf "$build_dir"
    mkdir -p "$build_dir" || { err "创建构建目录失败: $build_dir"; popd >/dev/null; return 1; }
    pushd "$build_dir" >/dev/null || { err "进入构建目录失败: $build_dir"; popd >/dev/null; return 1; }

    log "编译 Hyperscan (${mode})，构建目录: $hs_src/$build_dir"
    if [ -z "$extra_opts" ]; then
      log "执行 cmake .."
      if ! cmake ..; then
        err "cmake 配置失败（模式: $mode）"
        popd >/dev/null
        popd >/dev/null
        return 1
      fi
    else
      IFS=' ' read -r -a cmake_extra_arr <<< "$extra_opts"
      log "执行 cmake .. ${cmake_extra_arr[*]:-}"
      if ! cmake .. "${cmake_extra_arr[@]}"; then
        err "cmake 配置失败（模式: $mode）"
        popd >/dev/null
        popd >/dev/null
        return 1
      fi
    fi

    local jobs=${MAKE_JOBS:-32}
    log "执行 make -j$jobs (模式: $mode)"
    if ! make -j"$jobs"; then
      err "make 构建失败（模式: $mode）"
      popd >/dev/null
      popd >/dev/null
      return 1
    fi

    local lib_path="$hs_src/$build_dir/lib"
    local lib64_path="$hs_src/$build_dir/lib64"
    local bin_path="$hs_src/$build_dir/bin"
    if [ -d "$lib_path" ]; then
      log "构建完成（模式: $mode）。产物目录: $lib_path"
    elif [ -d "$lib64_path" ]; then
      log "构建完成（模式: $mode）。产物目录: $lib64_path"
    else
      log "构建完成（模式: $mode）。构建目录: $hs_src/$build_dir（未找到 lib 或 lib64，请检查输出）"
    fi
    if [ -d "$bin_path" ]; then
      log "可执行文件目录: $bin_path"
    fi

    popd >/dev/null
  done

  log "全部编译模式完成。构建目录: $hs_src/build_static, $hs_src/build_shared, $hs_src/build_debug"
  popd >/dev/null
  return 0
}

# ----------------------------
# 主流程
# ----------------------------
main() {
  ORIG_PWD="$(pwd -P 2>/dev/null || pwd)"

  # 1. 文件检查/下载
  if [ -n "$CHECK_ONLY_DIR" ]; then
    DOWNLOAD_DIR="$CHECK_ONLY_DIR"
    log "模式：check-only，检查目录：$DOWNLOAD_DIR"
  else
    log "模式：download-if-missing，下载目录：$DOWNLOAD_DIR"
    mkdir -p "$DOWNLOAD_DIR" || { err "无法创建下载目录：$DOWNLOAD_DIR"; exit 1; }
    for i in "${!FILE_NAMES[@]}"; do
      fname="${FILE_NAMES[i]}"
      url="${DOWNLOAD_URLS[i]:-}"
      fpath="$DOWNLOAD_DIR/$fname"
      if ! file_exists_and_not_empty "$fpath"; then
        [ -z "$url" ] && { log "无下载链接（跳过）: $fname"; continue; }
        log "下载：$url -> $fpath"
        if command -v wget >/dev/null 2>&1; then
          wget --show-progress -O "$fpath" "$url"
        elif command -v curl >/dev/null 2>&1; then
          curl -fSL --retry 3 -o "$fpath" "$url" --progress-bar
        else
          log "系统缺少 curl/wget，无法下载: $url"
        fi
      fi
    done
  fi

  cd "$DOWNLOAD_DIR" || { err "无法进入下载目录：$DOWNLOAD_DIR"; exit 1; }
  download_dir_abs="$(pwd -P)"
  log "步骤1 完成：文件检查/下载。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 1.1 预检：对本次实际会使用的制品统一校验（fail-closed）
  if ! preflight_verify; then
    err "安装包完整性预检失败，流程结束（请检查 checksums.txt 是否登记对应哈希）"
    cd "$ORIG_PWD" || true
    exit 1
  fi
  log "步骤1.1 完成：安装包完整性预检通过。当前目录: $(pwd -P)"

  # 2. 依赖检查与安装（sh 兼容写法）
  deps_missing_arr=""
  while IFS= read -r line; do
    [ -n "$line" ] && deps_missing_arr="$deps_missing_arr $line"
  done <<EOF
$(check_installed_deps | sed '/^$/d')
EOF
  set -- $deps_missing_arr
  if [ $# -ne 0 ]; then
    if ! yum_repo_ok; then
      err "yum 源不可用或系统缺少 yum，无法自动安装依赖，流程结束。请手动安装： $deps_missing_arr"
      cd "$ORIG_PWD" || true
      exit 1
    fi
    available_arr=""
    while IFS= read -r line; do
      [ -n "$line" ] && available_arr="$available_arr $line"
    done <<EOF
$(yum_query_available $deps_missing_arr | sed '/^$/d')
EOF
    unavailable=""
    for pkg in $deps_missing_arr; do
      local_found=0
      for a in $available_arr; do
        [ "$pkg" = "$a" ] && local_found=1 && break
      done
      [ "$local_found" -eq 0 ] && unavailable="$unavailable $pkg"
    done
    if [ -n "$unavailable" ]; then
      err "以下依赖在 yum 仓库中不可用，无法自动安装，流程结束： $unavailable"
      cd "$ORIG_PWD" || true
      exit 1
    fi
    install_via_yum $available_arr || { err "依赖安装失败，流程结束"; cd "$ORIG_PWD" || true; exit 1; }
  fi
  log "步骤2 完成：依赖检查/安装。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 3. ragel
  if [ "${SKIP_RAGEL:-0}" -eq 0 ] && file_exists_and_not_empty "$RAGEL_TAR_FILENAME"; then
    verify_checksum "$RAGEL_TAR_FILENAME" || { cd "$ORIG_PWD" || true; exit 1; }
    install_ragel || { err "ragel build/install failed"; exit 1; }
  fi
  log "步骤3 完成：ragel 编译/安装（或跳过）。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 4. boost
  if [ "${SKIP_BOOST:-0}" -eq 0 ] && file_exists_and_not_empty "$BOOST_TAR_FILENAME"; then
    verify_checksum "$BOOST_TAR_FILENAME" || { cd "$ORIG_PWD" || true; exit 1; }
    install_boost || { err "Boost build/install failed"; exit 1; }
  fi
  log "步骤4 完成：Boost 编译/安装（或跳过）。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 5. sqlite 校验
  if ! command -v pkg-config >/dev/null 2>&1 || ! pkg-config --libs sqlite3 | grep -q -- -lsqlite3; then
    err "sqlite3 校验失败"
    exit 1
  fi
  log "步骤5 完成：sqlite 校验。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 6. pcre
  PCRE_TAR="$PCRE_TAR_FILENAME"
  if file_exists_and_not_empty "$PCRE_TAR"; then
    verify_checksum "$PCRE_TAR" || { cd "$ORIG_PWD" || true; exit 1; }
    extract_and_check_dir "$PCRE_TAR" "pcre-*" || { err "PCRE 解压失败"; cd "$ORIG_PWD" || true; exit 1; }
    PCRE_SRC_DIR="$EXTRACTED_DIR"
  else
    err "未找到 PCRE 包：$PCRE_TAR，安装失败，流程结束"
    exit 1
  fi
  log "步骤6 完成。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 7. KSL
  if file_exists_and_not_empty "$KSL_ZIP_FILENAME"; then
    install_rpm_from_zip "$KSL_ZIP_FILENAME" || { err "KSL 安装失败"; exit 1; }
  fi
  log "步骤7 完成。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 8. hyperscan build.sh
  if file_exists_and_not_empty "$HYPERSCAN_ZIP_FILENAME"; then
    run_build_sh_from_zip "$HYPERSCAN_ZIP_FILENAME" || { err "Hyperscan build.sh 执行失败"; exit 1; }
  fi
  log "步骤8 完成。当前目录: $(pwd -P)"
  ensure_in_download_dir

  # 9. hyperscan源码编译（只编译本次已校验 zip 解压出的目录）
  if [ -n "${HYPERSCAN_SRC_DIR:-}" ] && [ -d "$HYPERSCAN_SRC_DIR" ]; then
    build_hyperscan_from_source "$HYPERSCAN_SRC_DIR" || { err "Hyperscan source build failed"; exit 1; }
  else
    log "未找到本次已校验 zip 解压出的 Hyperscan 源码目录，跳过步骤9"
  fi
  log "步骤9 完成。当前目录: $(pwd -P)"
  ensure_in_download_dir
  cd "$ORIG_PWD" || true
  log "主流程完成"
}

main "$@"