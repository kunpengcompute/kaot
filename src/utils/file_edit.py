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
"""系统文件安全写入与幂等更新工具。

所有对 /etc 等系统文件的写入应通过本模块：
- fcntl.flock 排他锁，跨进程串行；
- 锁内重新读取，避免 TOCTOU；
- 临时文件 + fsync + os.replace 原子替换；
- 保留原文件 mode/owner；
- 提供 sysctl key、fstab hugetlbfs、GRUB_CMDLINE_LINUX 的幂等更新函数。
"""
import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from typing import Callable, Dict, Optional

_DEFAULT_LOCK_DIR = os.environ.get("KAOT_LOCK_DIR", "/run/lock/kaot")

_GRUB_CMDLINE_RE = re.compile(r'^(\s*GRUB_CMDLINE_LINUX\s*=\s*")(.*?)("\s*)$')


def _lock_dir() -> str:
    try:
        os.makedirs(_DEFAULT_LOCK_DIR, mode=0o700, exist_ok=True)
        return _DEFAULT_LOCK_DIR
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "kaot-locks")
        os.makedirs(fallback, mode=0o700, exist_ok=True)
        return fallback


def _lock_path(name: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return os.path.join(_lock_dir(), safe_name + ".lock")


@contextmanager
def file_lock(name: str):
    """基于 flock 的排他锁；锁文件放在 /run/lock/kaot 或临时目录。"""
    lock_path = _lock_path(name)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def atomic_write(path: str, content: str, encoding: str = "utf-8") -> None:
    """同目录临时文件 + fsync + 原子替换，尽量保留原文件权限与属主。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".kaot_", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            try:
                st = os.stat(path)
                os.chmod(tmp_path, st.st_mode)
                os.chown(tmp_path, st.st_uid, st.st_gid)
            except OSError:
                pass
        else:
            try:
                os.chmod(tmp_path, 0o644)
            except OSError:
                pass
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def safe_update(path: str, updater: Callable[[str], str],
                lock_name: Optional[str] = None, encoding: str = "utf-8") -> bool:
    """在 flock 锁内重新读取文件并应用 updater，内容变化时原子写回。"""
    lock_name = lock_name or os.path.basename(path)
    with file_lock(lock_name):
        if os.path.exists(path):
            with open(path, "r", encoding=encoding) as f:
                old_content = f.read()
        else:
            old_content = ""
        new_content = updater(old_content)
        if new_content == old_content:
            return False
        atomic_write(path, new_content, encoding=encoding)
        return True


def _split_kv(line: str):
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith(";"):
        return None
    if "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    return key.strip(), value


def upsert_kv(content: str, key: str, value, separator: str = " = ") -> str:
    """按 key 幂等替换一行；同一 key 只保留一行。"""
    lines = content.splitlines()
    result = []
    for line in lines:
        kv = _split_kv(line)
        if kv is not None and kv[0] == key:
            continue
        result.append(line)
    result.append(f"{key}{separator}{value}")
    return "\n".join(result) + "\n"


def remove_kv(content: str, key: str) -> str:
    lines = content.splitlines()
    result = []
    for line in lines:
        kv = _split_kv(line)
        if kv is not None and kv[0] == key:
            continue
        result.append(line)
    return "\n".join(result) + ("\n" if result else "")


def upsert_fstab_hugepage(content: str, pagesize: str, mountpoint: str) -> str:
    """按 pagesize 幂等写入 hugetlbfs 挂载项，保证同一 pagesize 只有一条。"""
    marker = f"pagesize={pagesize}"
    lines = content.splitlines()
    result = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "hugetlbfs" in stripped and marker in stripped:
            continue
        result.append(line)
    result.append(f"none {mountpoint} hugetlbfs {marker} 0 0")
    return "\n".join(result) + "\n"


def remove_fstab_hugepage(content: str, pagesize: str) -> str:
    marker = f"pagesize={pagesize}"
    lines = content.splitlines()
    result = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "hugetlbfs" in stripped and marker in stripped:
            continue
        result.append(line)
    return "\n".join(result) + ("\n" if result else "")


def update_grub_cmdline(content: str, updates: Dict[str, Optional[str]]) -> str:
    """更新 GRUB_CMDLINE_LINUX 中的内核参数；值为 None 表示删除。"""
    lines = content.splitlines()
    result = []
    for line in lines:
        match = _GRUB_CMDLINE_RE.match(line)
        if not match:
            result.append(line)
            continue
        prefix, value, suffix = match.groups()
        tokens = value.split()
        new_tokens = []
        for token in tokens:
            key = token.split("=", 1)[0]
            if key in updates:
                continue
            new_tokens.append(token)
        for key, val in updates.items():
            if val is not None:
                new_tokens.append(f"{key}={val}")
        result.append(f"{prefix}{' '.join(new_tokens)}{suffix}")
    return "\n".join(result) + ("\n" if content.endswith("\n") else "")
