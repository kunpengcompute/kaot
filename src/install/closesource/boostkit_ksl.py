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
import glob
import os
import shutil
import subprocess
import tempfile

from src.utils.log import get_logger
from src.utils.integrity import IntegrityError, safe_extract_zip, verify_file

logger = get_logger(__name__)


def _find_ksl_zip(install_dir):
    """定位 KSL zip：优先 KAOT_KSL_ZIP，其次匹配 BoostKit-ksl*.zip。"""
    override = os.environ.get("KAOT_KSL_ZIP")
    if override:
        return os.path.join(install_dir, override)
    matches = sorted(glob.glob(os.path.join(install_dir, "BoostKit-ksl*.zip")))
    return matches[0] if matches else None


def install_boostkit_ksl(install_dir):
    """安装 KSL；返回 True 表示成功或已安装，False 表示失败，便于调用方感知。"""
    logger.info("Installing hyperscan package...")
    package_path = _find_ksl_zip(install_dir)
    if not package_path or not os.path.exists(package_path):
        logger.error(f"Installation package BoostKit-ksl*.zip does not exist in {os.path.abspath(install_dir)}.")
        return False
    logger.info(f"KSL package path: {os.path.abspath(package_path)}")
    # 安装前校验 zip 完整性；缺失/不匹配直接拒绝
    try:
        verify_file(package_path)
    except IntegrityError as e:
        logger.error(f"Integrity verification failed for {package_path}: {e}")
        return False

    # 独立临时解压目录，避免从用户可写目录中选中被预先放置的恶意 RPM
    try:
        tmp_dir = tempfile.mkdtemp(prefix=".kaot_ksl_", dir=install_dir)
    except OSError as e:
        logger.error(f"Failed to create temporary extraction directory in {install_dir}: {e}")
        return False
    try:
        try:
            safe_extract_zip(package_path, tmp_dir)
        except Exception as e:
            logger.error(f"Failed to safely unzip installation package: {e}")
            return False
        rpm_file = None
        for root, _, files in os.walk(tmp_dir):
            for file in files:
                if file.startswith("boostkit-ksl") and file.endswith(".rpm"):
                    rpm_file = os.path.join(root, file)
                    break
            if rpm_file:
                break
        if not rpm_file:
            logger.error("No RPM file found after extraction.")
            return False
        # 校验最终 RPM 的 SHA256，确保其来自可信 zip
        try:
            verify_file(rpm_file)
        except IntegrityError as e:
            logger.error(f"Integrity verification failed for {rpm_file}: {e}")
            return False
        # 以 SHA256 清单为主校验；这里额外校验 RPM 自身摘要。
        # GPG 验签依赖厂商公钥分发，当前不强制（见漏洞 I-0006 的处理决策）。
        try:
            subprocess.run(["rpm", "-K", "--nosignature", rpm_file], check=True,
                           capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"RPM digest verification failed for {rpm_file}: {e.stderr or e}")
            return False
        # 检查是否已安装
        rpm_query = subprocess.run([
            "rpm", "-qa", "boostkit-ksl*"
        ], capture_output=True, text=True, check=False)
        installed_pkgs = [line.strip() for line in rpm_query.stdout.splitlines() if line.strip()]
        if installed_pkgs:
            logger.info(f"boostkit-ksl 已经安装: {installed_pkgs}，跳过安装。")
            return True
        logger.info(f"Found RPM file: {os.path.abspath(rpm_file)}, starting installation...")
        try:
            subprocess.run(["rpm", "-ivh", rpm_file], check=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to install RPM file: {e}")
            return False
        logger.info("boostkit_ksl installation completed successfully.")
        return True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def uninstall_boostkit_ksl():
    logger.info("Checking for installed boostkit-ksl RPM package...")
    rpm_query = subprocess.run(
        ["rpm", "-qa", "boostkit-ksl*"],
        capture_output=True,
        text=True,
        check=False,
    )
    pkgs = [line.strip() for line in rpm_query.stdout.splitlines() if line.strip()]
    if not pkgs:
        logger.info("No boostkit-ksl RPM package is currently installed.")
        return
    for pkg in pkgs:
        logger.info(f"Uninstalling package: {pkg}")
        try:
            subprocess.run(["rpm", "-e", pkg], check=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to uninstall {pkg}: {e}")
            return
    rpm_query2 = subprocess.run(
        ["rpm", "-qa", "boostkit-ksl*"],
        capture_output=True,
        text=True,
        check=False,
    )
    pkgs_left = [line.strip() for line in rpm_query2.stdout.splitlines() if line.strip()]
    if not pkgs_left:
        logger.info("boostkit_ksl uninstalled successfully.")
    else:
        logger.error(f"Some boostkit-ksl packages remain after uninstall: {pkgs_left}")