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
"""安装包 SHA256 完整性校验。

默认使用仓库内的 src/install/checksums.txt；可通过 KAOT_INSTALL_CHECKSUM_FILE
指向外部受控清单。未登记的文件默认拒绝安装（fail-closed），仅测试/应急场景
可显式设置 KAOT_INSTALL_ALLOW_UNVERIFIED=1。
"""
import hashlib
import os
from typing import Dict, Optional

_DEFAULT_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "install",
    "checksums.txt",
)


class IntegrityError(Exception):
    """安装包完整性校验失败。"""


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
