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
- 提供 sysctl key 等键值的幂等更新函数。
"""
import fcntl
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from typing import Callable, Optional

_DEFAULT_LOCK_DIR = os.environ.get("KAOT_LOCK_DIR", "/run/lock/kaot")


def _secure_lock_dir(path: str) -> bool:
    """校验锁目录不是符号链接、属主为当前用户、权限不含组/其他用户。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_uid != os.geteuid():
        return False
    if st.st_mode & 0o077:
        try:
            os.chmod(path, 0o700)
        except OSError:
            return False
    return True


def _lock_dir() -> str:
    """按运行身份选择锁目录，避免 root 回退到全局可写的共享目录。"""
    candidates = []
    if os.geteuid() == 0:
        candidates.append(_DEFAULT_LOCK_DIR)
    else:
        candidates.append(os.path.join(_DEFAULT_LOCK_DIR, str(os.geteuid())))
    candidates.append(os.path.join(tempfile.gettempdir(), f"kaot-locks-{os.geteuid()}"))
    for directory in candidates:
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        except OSError:
            continue
        if _secure_lock_dir(directory):
            return directory
    raise RuntimeError("no secure lock directory available for kaot")


def _lock_path(name: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return os.path.join(_lock_dir(), safe_name + ".lock")


@contextmanager
def file_lock(name: str):
    """基于 flock 的排他锁；锁文件放在受控的锁目录。"""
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



