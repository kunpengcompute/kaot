#!/usr/bin/env python3
# coding: utf-8
"""对照实验：用「修复前」的 integrity.py 复现 kaot-20261207112609-001。

用法：python repro_vuln.py <path-to-original-integrity.py>

注意：PoC 的“逃逸到 dest 父目录”依赖 tarfile 的默认解压行为。
- Python <= 3.13：默认无 filter，原实现按 member.name 原始路径落盘，会逃逸；
- Python >= 3.14：标准库默认启用 data filter，会把 "d/../evil.txt" 规范化为
  "evil.txt" 写回 dest 内，从而“看起来没逃逸”，但这是标准库兜底而非本仓库修复。
  因此复核本漏洞请在 Python 3.9~3.13 上跑本脚本。
"""
import importlib.util
import io
import os
import shutil
import sys
import tarfile
import tempfile


def load(path):
    spec = importlib.util.spec_from_file_location("orig_integrity", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(path, members):
    with tarfile.open(path, "w:gz") as tf:
        for name, opt in members:
            info = tarfile.TarInfo(name)
            info.type = opt.get("type", tarfile.REGTYPE)
            info.mode = 0o644
            info.linkname = opt.get("linkname", "")
            data = opt.get("data")
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)


def run(mod, name, members):
    root = tempfile.mkdtemp(prefix="kaot_orig_")
    try:
        dest = os.path.join(root, "dest")
        os.makedirs(dest)
        archive = os.path.join(root, "a.tar.gz")
        build(archive, members)
        try:
            mod.safe_extract_tar(archive, dest)
            rejected = False
        except Exception as exc:  # noqa: BLE001
            rejected = True
            print(f"[{name}] 拒绝: {type(exc).__name__}: {exc}")
        outside = []
        for dirpath, _, files in os.walk(root):
            for f in files:
                if f == "evil.txt":
                    full = os.path.join(dirpath, f)
                    outside.append(("IN_DEST" if full.startswith(dest + os.sep) else "OUTSIDE", full))
        print(f"[{name}] rejected={rejected} evil={outside}")
        return rejected, outside
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    mod = load(sys.argv[1])
    print("case1 纯双点 a/../evil（无 symlink 依赖）")
    run(mod, "纯双点", [("a/", {"type": tarfile.DIRTYPE}),
                        ("a/../evil.txt", {"data": b"PWNED"})])
    print("case2 symlink d->. + d/../evil（报告 PoC，需 POSIX symlink 权限）")
    run(mod, "symlink绕过", [("d", {"type": tarfile.SYMTYPE, "linkname": "."}),
                             ("d/../evil.txt", {"data": b"PWNED"})])


if __name__ == "__main__":
    main()
