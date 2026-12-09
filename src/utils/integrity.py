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

安全解压的硬约束（对应漏洞 kaot-20261207112609-001，CWE-22）：

1. 成员名严格拒绝：出现 ``.``、``..``、空分量、反斜杠或绝对路径前缀时整包拒绝，
   **不做** ``normpath`` 折叠后放行——折叠后的名字与内核按原始名解析出的路径
   不一致，正是 symlink + ``..`` 绕过的根因；
2. 校验得到的绝对路径就是落盘路径，不再把 ``member.name`` 交给 tarfile/zipfile；
3. 先全量校验、后落盘，任一成员不合法则不留任何半成品；
4. 写入使用 ``O_NOFOLLOW``，并且不跟随已存在的符号链接。
"""
import hashlib
import os
import posixpath
import shutil
import stat
import tarfile
import zipfile
from typing import Dict, Optional

_DEFAULT_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "install",
    "checksums.txt",
)

# 允许的 tar 成员类型：普通文件、目录、符号链接、硬链接。
# 设备文件、FIFO、GNU sparse 等一律拒绝。
_ALLOWED_TYPES = (
    tarfile.REGTYPE,
    tarfile.AREGTYPE,
    tarfile.DIRTYPE,
    tarfile.SYMTYPE,
    tarfile.LNKTYPE,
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


def _verify_stream(fileobj, name: str, manifest_path: Optional[str] = None,
                   allow_unverified: Optional[bool] = None,
                   chunk_size: int = 1024 * 1024) -> bool:
    """在已打开的文件对象上做 SHA256 校验，不按路径二次打开。"""
    if allow_unverified is None:
        allow_unverified = os.environ.get("KAOT_INSTALL_ALLOW_UNVERIFIED", "0") == "1"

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

    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: fileobj.read(chunk_size), b""):
        digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected:
        raise IntegrityError(
            f"SHA256 mismatch for {name}: expected {expected}, got {actual}"
        )
    return True


def verify_fileobj(fileobj, name: str, manifest_path: Optional[str] = None,
                   allow_unverified: Optional[bool] = None) -> bool:
    """在已打开的文件对象上校验 SHA256，语义与 :func:`verify_file` 一致。

    用于“打开一次、复用同一个 fd 做校验与解压”，消除按路径二次打开之间的
    TOCTOU 替换窗口（rename 覆盖目录项这一种形态）。
    """
    return _verify_stream(fileobj, name, manifest_path, allow_unverified)


def verify_file(path: str, manifest_path: Optional[str] = None,
                allow_unverified: Optional[bool] = None) -> bool:
    """校验文件 SHA256。

    - 清单中存在该文件：哈希必须匹配；
    - 清单中不存在：默认抛 IntegrityError（fail-closed）；
    - allow_unverified 或 KAOT_INSTALL_ALLOW_UNVERIFIED=1：仅告警并放行。
    """
    if not os.path.isfile(path):
        raise IntegrityError(f"File does not exist: {path}")
    with open(path, "rb") as f:
        return _verify_stream(f, os.path.basename(path), manifest_path, allow_unverified)


def _is_within(base: str, target: str) -> bool:
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _normalize_member_name(name: str) -> str:
    """严格校验 tar/zip 成员名，返回可安全拼接的相对路径。

    与旧实现的关键区别：这里**拒绝**任何需要折叠的名字，
    而不是 ``normpath`` 之后放行，从根本上消除“校验名 != 落盘名”。
    """
    if not name:
        raise UnsafeArchiveError("empty member path")
    # 先拒绝反斜杠：Windows 上 os.path.isabs("\\foo") 为 True、posixpath.isabs 为 False，
    # 两者判断不一致；若不先拒 "\\"，同一个包在不同平台会走不同分支。
    if "\\" in name:
        raise UnsafeArchiveError(f"backslash in member path: {name!r}")
    if name.startswith("/") or posixpath.isabs(name):
        raise UnsafeArchiveError(f"absolute member path: {name!r}")
    # 目录成员的 name 可能带结尾 "/"（如 "sub/"），剥掉单个分隔符后再判断，
    # 否则会把合法目录当成“空分量”拒绝。剥离只影响末尾分隔符，不引入折叠。
    normalized = name[:-1] if name.endswith("/") else name
    if not normalized:
        raise UnsafeArchiveError(f"empty member path: {name!r}")
    for part in normalized.split("/"):
        if part in ("", ".", ".."):
            raise UnsafeArchiveError(f"dot or empty component in member path: {name!r}")
    # 用 posixpath 做词法兜底（成员名恒为 / 分隔）；真正的判定已由上面的严格规则完成，
    # 不依赖 normpath 的折叠结果放行。
    if posixpath.normpath(normalized) != normalized:
        raise UnsafeArchiveError(f"member path not canonical: {name!r}")
    return normalized


def _validate_tar_member(member, dest_real):
    """校验单个 tar 成员，返回 (normalized_name, target_path)。

    本函数**不产生文件系统副作用**（不建目录），因此可以在全量校验阶段安全重复调用，
    保证“任一成员不合法则整包拒绝、不留半成品”。
    """
    normalized = _normalize_member_name(member.name)
    target = os.path.join(dest_real, normalized)

    # 逐级向上做 realpath 检查：父目录若已被前面的成员换成 symlink，这里能发现。
    parent = os.path.dirname(target)
    if not _is_within(dest_real, os.path.realpath(parent)):
        raise UnsafeArchiveError(f"member parent escapes extraction dir: {member.name!r}")
    if not _is_within(dest_real, os.path.realpath(target)):
        raise UnsafeArchiveError(f"member escapes extraction dir: {member.name!r}")

    if member.type not in _ALLOWED_TYPES:
        raise UnsafeArchiveError(f"unsupported member type: {member.name!r}")

    if os.path.lexists(target) and os.path.isdir(target) and not member.isdir():
        raise UnsafeArchiveError(f"target already a directory: {member.name!r}")

    if member.issym():
        link = member.linkname
        if not link or link.startswith("/") or os.path.isabs(link) or "\\" in link:
            raise UnsafeArchiveError(f"symlink target not relative: {member.name!r} -> {link!r}")
        link_abs = os.path.join(os.path.dirname(target), link)
        if not _is_within(dest_real, os.path.realpath(link_abs)):
            raise UnsafeArchiveError(f"link escapes extraction dir: {member.name!r} -> {link!r}")
    elif member.islnk():
        # 硬链接目标同样必须是规范化相对名（不允许 "../outside" 之类）。
        link_norm = _normalize_member_name(member.linkname)
        link_abs = os.path.join(dest_real, link_norm)
        if not _is_within(dest_real, os.path.realpath(link_abs)):
            raise UnsafeArchiveError(f"hard link escapes extraction dir: {member.name!r}")
        # 这里不检查“源是否已存在”：全量校验阶段尚未落盘，源文件可能排在后面的成员里。
        # 存在性检查放到写入阶段。
    return normalized, target


def _strip_special_bits(mode: int) -> int:
    mode &= 0o777
    return mode & ~(stat.S_ISUID | stat.S_ISGID)


def _write_target(target: str, mode: int, src) -> None:
    """把内容写到已校验的 target：不跟随符号链接，剥离 setuid/setgid。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW  # 不跟随已存在的链接
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(src, out)
        out.flush()
        # 优先在 fd 上改权限，避免 chmod 按路径再次解析（可能跟随被替换的链接）。
        if hasattr(os, "fchmod"):
            os.fchmod(out.fileno(), mode)
    if not hasattr(os, "fchmod"):
        try:
            os.chmod(target, mode)
        except (OSError, NotImplementedError):
            pass  # Windows 上 chmod 基本无效，不影响安全性


def _remove_existing(target: str, member_name: str, is_dir_member: bool) -> None:
    if not os.path.lexists(target):
        return
    if os.path.isdir(target) and not os.path.islink(target):
        if is_dir_member:
            return
        raise UnsafeArchiveError(f"target is a directory: {member_name!r}")
    os.unlink(target)


def _extract_tar_members_safely(tf, dest_real):
    """严格两遍解压：先全量校验，再按已校验的 target 落盘。"""
    members = tf.getmembers()
    # 第一遍：全量校验。此阶段不碰文件系统，任一成员不合法即整包拒绝，不留半成品。
    for member in members:
        _validate_tar_member(member, dest_real)

    # 第二遍：落盘只用已校验的 target，绝不再把 member.name 交给 tarfile。
    for member in members:
        _, target = _validate_tar_member(member, dest_real)
        if member.isdir():
            if os.path.lexists(target) and not os.path.isdir(target):
                raise UnsafeArchiveError(f"target exists and is not a directory: {member.name!r}")
            os.makedirs(target, exist_ok=True)
            if not os.path.islink(target):
                try:
                    os.chmod(target, _strip_special_bits(member.mode))
                except (OSError, NotImplementedError):
                    pass
            continue

        # 建父目录只在写入阶段做，避免校验阶段产生副作用。
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # 再确认一次父目录没被前面的成员换成 symlink。
        if not _is_within(dest_real, os.path.realpath(os.path.dirname(target))):
            raise UnsafeArchiveError(f"parent escaped during extraction: {member.name!r}")
        _remove_existing(target, member.name, member.isdir())

        if member.issym():
            os.symlink(member.linkname, target)
            continue
        if member.islnk():
            link_src = os.path.join(dest_real, _normalize_member_name(member.linkname))
            if not os.path.lexists(link_src):
                # 写入阶段源仍不存在，说明归档里的硬链接悬空；抛档案异常而非 FileNotFoundError。
                raise UnsafeArchiveError(
                    f"hard link target missing: {member.name!r} -> {member.linkname!r}"
                )
            os.link(link_src, target)
            continue

        src = tf.extractfile(member)
        if src is None:
            raise UnsafeArchiveError(f"cannot read member: {member.name!r}")
        _write_target(target, _strip_special_bits(member.mode), src=src)


def _validate_zip_member(info, dest_real):
    """校验单个 zip 成员，返回 (normalized_name, target_path)。"""
    name = info.filename
    if getattr(info, "flag_bits", 0) & 0x1:
        raise UnsafeArchiveError(f"encrypted member not allowed: {name!r}")
    normalized = _normalize_member_name(name)
    target = os.path.join(dest_real, normalized)

    mode = info.external_attr >> 16
    if mode:
        if stat.S_ISLNK(mode):
            raise UnsafeArchiveError(f"symbolic link member not allowed: {name!r}")
        if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode):
            raise UnsafeArchiveError(f"special file member not allowed: {name!r}")

    parent = os.path.dirname(target)
    if not _is_within(dest_real, os.path.realpath(parent)):
        raise UnsafeArchiveError(f"member parent escapes extraction dir: {name!r}")
    if not _is_within(dest_real, os.path.realpath(target)):
        raise UnsafeArchiveError(f"member escapes extraction dir: {name!r}")
    return normalized, target


def safe_extract_zip(zip_path: str, dest: str) -> None:
    """安全解压 zip：严格逐成员校验后解压，不合规成员整体拒绝。

    不调用 ``zf.extractall``：落盘只使用校验得到的 target，
    与 tar 的解压路径保持同一套规则（拒绝 ``..``/``.``/空分量/绝对路径）。
    """
    dest_real = os.path.realpath(dest)
    os.makedirs(dest_real, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        members = zf.infolist()
        for info in members:
            _validate_zip_member(info, dest_real)
        for info in members:
            _, target = _validate_zip_member(info, dest_real)
            if info.is_dir():
                if os.path.lexists(target) and not os.path.isdir(target):
                    raise UnsafeArchiveError(
                        f"target exists and is not a directory: {info.filename!r}"
                    )
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if not _is_within(dest_real, os.path.realpath(os.path.dirname(target))):
                raise UnsafeArchiveError(f"parent escaped during extraction: {info.filename!r}")
            _remove_existing(target, info.filename, False)
            mode = info.external_attr >> 16
            mode = _strip_special_bits(mode) if mode else 0o644
            with zf.open(info) as src:
                _write_target(target, mode, src=src)


def safe_extract_tar_fileobj(fileobj, dest: str) -> None:
    """从已打开的文件对象解压 tar/tar.gz，避免按路径二次打开。"""
    dest_real = os.path.realpath(dest)
    os.makedirs(dest_real, exist_ok=True)
    with tarfile.open(fileobj=fileobj, mode="r:*") as tf:
        _extract_tar_members_safely(tf, dest_real)


def safe_extract_tar(tar_path: str, dest: str) -> None:
    """安全解压 tar/tar.gz：严格逐成员校验后解压，不合规成员整体拒绝。"""
    with open(tar_path, "rb") as fobj:
        safe_extract_tar_fileobj(fobj, dest)
