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
"""KAOT 归档解压安全自检（对应漏洞 kaot-20261207112609-001）。

用法（无需 pytest）：

    python test/selftest_integrity.py

脚本对**仓库内真实的** ``src/utils/integrity.py`` 做端到端验证：
构建恶意/合法归档 → 调用 safe_extract_tar / safe_extract_zip →
断言“该拒绝的拒绝、该放行的放行、拒绝时不产生任何文件”。

全部用例通过时退出码为 0，可直接接入 CI。
Windows 上若无创建符号链接特权，symlink 相关用例会打印 SKIP 而不是 FAIL。
"""
import io
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from src.utils.integrity import (  # noqa: E402
    UnsafeArchiveError,
    safe_extract_tar,
    safe_extract_zip,
)

SYM, REG, DIR, LNK, CHR = (
    tarfile.SYMTYPE,
    tarfile.REGTYPE,
    tarfile.DIRTYPE,
    tarfile.LNKTYPE,
    tarfile.CHRTYPE,
)

# (名称, [(成员名, {data/type/linkname/mode})], 期望是否允许)
TAR_CASES = [
    ("symlink d->. + d/../evil（报告 PoC）",
     [("d", {"type": SYM, "linkname": "."}),
      ("d/../evil.txt", {"data": b"PWNED"})], False),
    ("symlink a->sub + a/../evil",
     [("sub/", {"type": DIR}),
      ("a", {"type": SYM, "linkname": "sub"}),
      ("a/../evil.txt", {"data": b"PWNED"})], False),
    ("纯双点 a/../evil",
     [("a/", {"type": DIR}),
      ("a/../evil.txt", {"data": b"PWNED"})], False),
    ("成员内含 ./ 分量 sub/./g.txt",
     [("sub/", {"type": DIR}),
      ("sub/./g.txt", {"data": b"x"})], False),
    ("反斜杠 a\\..\\evil.txt",
     [("a\\..\\evil.txt", {"data": b"PWNED"})], False),
    ("绝对路径 /tmp/evil",
     [("/tmp/evil.txt", {"data": b"PWNED"})], False),
    ("越界双点 a/../../evil",
     [("a/../../evil.txt", {"data": b"PWNED"})], False),
    ("越界硬链接 ../outside", [("h", {"type": LNK, "linkname": "../outside"})], False),
    ("越界软链接 ->/etc", [("s", {"type": SYM, "linkname": "/etc"})], False),
    ("设备文件", [("dev", {"type": CHR})], False),
    ("正常包",
     [("f.txt", {"data": b"ok"}),
      ("sub/", {"type": DIR}),
      ("sub/g.txt", {"data": b"ok2"})], True),
    ("合法硬链接",
     [("f.txt", {"data": b"ok"}),
      ("h.txt", {"type": LNK, "linkname": "f.txt"})], True),
    ("合法相对软链接",
     [("sub/", {"type": DIR}),
      ("sub/g.txt", {"data": b"ok"}),
      ("link.txt", {"type": SYM, "linkname": "sub/g.txt"})], True),
    ("混合包（合法在前 + 恶意在后）",
     [("good/", {"type": DIR}),
      ("good/ok.txt", {"data": b"ok"}),
      ("good/../evil.txt", {"data": b"PWNED"})], False),
]

ZIP_CASES = [
    ("zip 正常包", [("f.txt", {"data": b"ok"}), ("sub/", {"type": DIR}),
                    ("sub/g.txt", {"data": b"ok2"})], True),
    ("zip 双点 a/../evil", [("a/", {"type": DIR}),
                            ("a/../evil.txt", {"data": b"PWNED"})], False),
    ("zip 绝对路径 /tmp/evil", [("/tmp/evil.txt", {"data": b"PWNED"})], False),
    ("zip 符号链接成员", [("s", {"type": SYM, "linkname": "/etc/passwd"})], False),
    ("zip 反斜杠成员", [("a\\..\\evil.txt", {"data": b"PWNED"})], False),
]


def build_tar(path, members):
    """按用例描述构造 tar.gz。"""
    with tarfile.open(path, "w:gz") as tf:
        for name, opt in members:
            info = tarfile.TarInfo(name)
            info.type = opt.get("type", REG)
            info.mode = opt.get("mode", 0o644)
            info.linkname = opt.get("linkname", "")
            data = opt.get("data")
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)


def build_zip(path, members):
    """按用例描述构造 zip；软链接成员的目标写在成员内容里（info-zip 约定）。"""
    with zipfile.ZipFile(path, "w") as zf:
        for name, opt in members:
            info = zipfile.ZipInfo(name)
            info.external_attr = (opt.get("mode", 0o644)) << 16
            if opt.get("type") == SYM:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            elif opt.get("type") == DIR:
                info.external_attr = (stat.S_IFDIR | 0o755) << 16
            data = opt.get("data")
            if data is None and opt.get("type") == SYM:
                data = opt.get("linkname", "").encode()
            zf.writestr(info, data or b"")


def _check_no_partial(dest, should_allow):
    """拒绝时 dest 必须为空：保证“先全量校验、后落盘”。"""
    if should_allow:
        return True
    leftovers = os.listdir(dest)
    return not leftovers


def _run_case(name, builder, archive_name, extractor, members, should_allow):
    """执行单条用例：构造归档、解压、断言拒绝/放行与“不留半成品”。"""
    root = tempfile.mkdtemp(prefix="kaot_selftest_")
    try:
        dest = os.path.join(root, "dest")
        os.makedirs(dest)
        archive = os.path.join(root, archive_name)
        try:
            builder(archive, members)
        except OSError as exc:
            # PermissionError 是 OSError 子类，这里只捕获父类，避免重复捕获（G.ERR.09）。
            if getattr(exc, "winerror", None) == 1314 or "privilege" in str(exc).lower():
                print(f"SKIP  {name}（本机无法构造该归档：{exc}）")
                return None
            raise
        try:
            extractor(archive, dest)
            rejected = False
        except UnsafeArchiveError:
            rejected = True
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:  # 无符号链接特权
                print(f"SKIP  {name}（本机无 symlink 权限）")
                return None
            raise

        escaped = sorted(os.listdir(root)) != sorted([archive_name, "dest"])
        no_partial = _check_no_partial(dest, should_allow)
        ok = (rejected != should_allow) and not escaped and no_partial
        detail = ""
        if ok and should_allow:
            detail = f" dest={sorted(os.listdir(dest))}"
        print(f"{'PASS' if ok else 'FAIL'}  {name}  rejected={rejected} escaped={escaped}"
              f" no_partial={no_partial}{detail}")
        return ok
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _check_setuid_stripped():
    """归档内 setuid 文件解压后必须失去 setuid 位（POSIX）。"""
    if os.name != "posix":
        print("SKIP  setuid 剥离（非 POSIX 平台）")
        return None
    root = tempfile.mkdtemp(prefix="kaot_selftest_")
    try:
        dest = os.path.join(root, "dest")
        os.makedirs(dest)
        archive = os.path.join(root, "a.tar.gz")
        build_tar(archive, [("suid", {"data": b"x", "mode": 0o4755})])
        safe_extract_tar(archive, dest)
        mode = stat.S_IMODE(os.stat(os.path.join(dest, "suid")).st_mode)
        ok = not (mode & (stat.S_ISUID | stat.S_ISGID))
        print(f"{'PASS' if ok else 'FAIL'}  setuid/setgid 剥离  mode={oct(mode)}")
        return ok
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _check_contents():
    """正常包解压后的目录结构与内容必须与修复前一致。"""
    root = tempfile.mkdtemp(prefix="kaot_selftest_")
    try:
        dest = os.path.join(root, "dest")
        os.makedirs(dest)
        archive = os.path.join(root, "a.tar.gz")
        build_tar(archive, [("f.txt", {"data": b"ok"}),
                            ("sub/", {"type": DIR}),
                            ("sub/g.txt", {"data": b"ok2"})])
        safe_extract_tar(archive, dest)
        content_ok = False
        with open(os.path.join(dest, "f.txt"), "rb") as fh:
            content_ok = fh.read() == b"ok"
        with open(os.path.join(dest, "sub", "g.txt"), "rb") as fh:
            content_ok = content_ok and fh.read() == b"ok2"
        ok = content_ok
        print(f"{'PASS' if ok else 'FAIL'}  正常包内容校验")
        return ok
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    """顺序执行全部用例，返回进程退出码（0 表示全部通过）。"""
    results = []
    for name, members, should_allow in TAR_CASES:
        results.append(_run_case(name, build_tar, "a.tar.gz", safe_extract_tar,
                                 members, should_allow))
    for name, members, should_allow in ZIP_CASES:
        results.append(_run_case(name, build_zip, "a.zip", safe_extract_zip,
                                 members, should_allow))
    results.append(_check_setuid_stripped())
    results.append(_check_contents())

    failed = [r for r in results if r is False]
    skipped = len([r for r in results if r is None])
    passed = len([r for r in results if r is True])
    print(f"\n通过 {passed} 项，跳过 {skipped} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
