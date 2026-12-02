#!/usr/bin/env python3
# coding: utf-8
# Copyright 2025 Huawei Technologies Co., Ltd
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
"""安装包 SHA256 完整性校验与安全解压。

默认使用仓库内的 src/install/checksums.txt；可通过 KAOT_INSTALL_CHECKSUM_FILE
指向外部受控清单。未登记的文件默认拒绝安装（fail-closed），仅测试/应急场景
可显式设置 KAOT_INSTALL_ALLOW_UNVERIFIED=1。
"""
import copy
import hashlib
import os
import stat
import tarfile
import zipfile
from typing import Dict, Optional

_DEFAULT_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "install",
    "checksums.txt",
)


class IntegrityError(Exception):
    """安装包完整性校验失败。"""


class UnsafeArchiveError(Exception):
    """归档包含越界或危险成员，拒绝解压。"""


def get_manifest_path(manifest_path: Optional[str] = None) -> str:
    return manifest_path or os.environ.get("KAOT_INSTALL_CHECKSUM_FILE") or _DEFAULT_MANIFEST


def load_checksums(manifest_path: Optional[str] = None) -> Dict[str, str]:
    """读取清单，返回 {basename: sha256}；格式与 sha256sum 一致。"""
    path = get_manifest_path(manifest_path)
    checksums = {}
    if not os.path.isfile(path):
        return checksums
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            digest, name = parts
            name = name.lstrip("*").strip()
            if name:
                checksums[os.path.basename(name)] = digest.lower()
    return checksums


def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_file(path: str, manifest_path: Optional[str] = None,
                allow_unverified: Optional[bool] = None) -> bool:
    """校验文件 SHA256。

    - 清单中存在该文件：哈希必须匹配；
    - 清单中不存在：默认抛 IntegrityError（fail-closed）；
    - allow_unverified 或 KAOT_INSTALL_ALLOW_UNVERIFIED=1：仅告警并放行。
    """
    if not os.path.isfile(path):
        raise IntegrityError(f"File does not exist: {path}")
    if allow_unverified is None:
        allow_unverified = os.environ.get("KAOT_INSTALL_ALLOW_UNVERIFIED", "0") == "1"

    name = os.path.basename(path)
    checksums = load_checksums(manifest_path)
    if not checksums:
        if allow_unverified:
            print(
                f"WARNING: SHA256 manifest is empty, proceeding because "
                f"KAOT_INSTALL_ALLOW_UNVERIFIED=1"
            )
            return True
        raise IntegrityError(
            f"SHA256 manifest is empty or not populated: {get_manifest_path(manifest_path)}"
        )
    expected = checksums.get(name)
    if not expected:
        if allow_unverified:
            print(
                f"WARNING: no SHA256 checksum for {name}, proceeding because "
                f"KAOT_INSTALL_ALLOW_UNVERIFIED=1"
            )
            return True
        raise IntegrityError(
            f"No SHA256 checksum for {name} in {get_manifest_path(manifest_path)}"
        )

    actual = sha256_file(path)
    if actual != expected:
        raise IntegrityError(
            f"SHA256 mismatch for {name}: expected {expected}, got {actual}"
        )
    return True


def _is_within(base: str, target: str) -> bool:
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _check_zip_members(zip_path: str, dest: str) -> None:
    dest_real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or os.path.isabs(name):
                raise UnsafeArchiveError(f"absolute or empty member path: {name!r}")
            normalized = os.path.normpath(name)
            if normalized == ".." or normalized.startswith("../") or os.path.isabs(normalized):
                raise UnsafeArchiveError(f"path traversal member: {name!r}")
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                raise UnsafeArchiveError(f"symbolic link member not allowed: {name!r}")
            target = os.path.realpath(os.path.join(dest_real, normalized))
            if not _is_within(dest_real, target):
                raise UnsafeArchiveError(f"member escapes extraction dir: {name!r}")


def safe_extract_zip(zip_path: str, dest: str) -> None:
    """安全解压 zip：拒绝绝对路径、路径穿越、符号链接与越界成员。"""
    os.makedirs(dest, exist_ok=True)
    _check_zip_members(zip_path, dest)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest)


def _validate_tar_member(member, dest_real):
    """校验单个 tar 成员，返回 (normalized_name, target_path)。"""
    name = member.name
    if not name or os.path.isabs(name):
        raise UnsafeArchiveError(f"absolute or empty member path: {name!r}")
    normalized = os.path.normpath(name)
    if normalized == ".." or normalized.startswith("../") or os.path.isabs(normalized):
        raise UnsafeArchiveError(f"path traversal member: {name!r}")
    target = os.path.realpath(os.path.join(dest_real, normalized))
    if not _is_within(dest_real, target):
        raise UnsafeArchiveError(f"member escapes extraction dir: {name!r}")
    if member.isdev() or member.isfifo():
        raise UnsafeArchiveError(f"special file member not allowed: {name!r}")
    if member.issym() or member.islnk():
        link = member.linkname
        if os.path.isabs(link):
            link_target = os.path.realpath(link)
        else:
            base = dest_real if member.islnk() else os.path.dirname(target)
            link_target = os.path.realpath(os.path.join(base, link))
        if not _is_within(dest_real, link_target):
            raise UnsafeArchiveError(f"link escapes extraction dir: {name!r} -> {link!r}")
    return normalized, target


def _extract_tar_members_safely(tf, dest_real):
    """旧 Python 无 filter 支持时的逐成员安全解压。

    逐个成员在解压前重新校验，可识别“先创建软链接、再经由该链接写出”的链式绕过。
    """
    for member in tf.getmembers():
        _validate_tar_member(member, dest_real)
        if member.issym():
            target = os.path.realpath(os.path.join(dest_real, os.path.normpath(member.name)))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            os.symlink(member.linkname, target)
        elif member.islnk():
            target = os.path.realpath(os.path.join(dest_real, os.path.normpath(member.name)))
            src = os.path.realpath(os.path.join(dest_real, os.path.normpath(member.linkname)))
            if not _is_within(dest_real, src):
                raise UnsafeArchiveError(f"hard link escapes extraction dir: {member.name!r}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            os.link(src, target)
        else:
            safe_member = copy.copy(member)
            # 去掉 setuid/setgid，避免归档以 root 解压时落地提权文件
            safe_member.mode = member.mode & ~(stat.S_ISUID | stat.S_ISGID)
            tf.extract(safe_member, dest_real)


def safe_extract_tar(tar_path: str, dest: str) -> None:
    """安全解压 tar/tar.gz：拒绝绝对路径、路径穿越、设备/FIFO、越界软链接。"""
    dest_real = os.path.realpath(dest)
    os.makedirs(dest_real, exist_ok=True)
    with tarfile.open(tar_path) as tf:
        # 先做静态校验，尽早拒绝明显越界成员
        for member in tf.getmembers():
            _validate_tar_member(member, dest_real)
        try:
            tf.extractall(dest_real, filter="data")
        except TypeError:
            # 旧 Python 不支持 filter，改为逐成员校验后解压，避免无校验 extractall
            _extract_tar_members_safely(tf, dest_real)
