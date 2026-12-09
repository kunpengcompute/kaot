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

import os
import subprocess
from src.utils.log import get_logger
from src.utils.integrity import (
    IntegrityError,
    safe_extract_tar_fileobj,
    verify_fileobj,
)

# 全局安装目录配置
DEST_DIR = "/usr/local/bisheng_jdk_fusion"

logger = get_logger(__name__)


def _open_package_nofollow(path):
    """只读打开安装包，且不跟随符号链接；返回 fd 供校验与解压复用。"""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags)


def install_bisheng_jdk_fusion(install_dir):
    """安装 BiSheng JDK Fusion；返回 True 表示成功或已安装，False 表示失败。"""
    # 检查root权限
    if hasattr(os, 'geteuid'):
        if os.geteuid() != 0:
            logger.error("Root privileges are required to install BiSheng JDK Fusion. Please run as root or use sudo.")
            return False

    # 检查当前JAVA版本兼容性
    try:
        from src.feature_manager.feature.check_bisheng_fusion_jdk_installed import parse_jdk_info, COMPATIBLE_STR, SAME_AS_FUSION_VERSION
        jdk_info = parse_jdk_info()
        compatibility = jdk_info.get("compatibility", "unknown")
        if compatibility == COMPATIBLE_STR:
            logger.info(f"Current JAVA version compatibility check passed")
        elif compatibility == SAME_AS_FUSION_VERSION:
            logger.info(f"Current JAVA version is the same as BiSheng JDK Fusion version,stop installation to avoid conflicts")
            return True
        else:
            logger.error(f"Current JAVA version is not compatible with BiSheng JDK Fusion: {jdk_info}")
            return False

    except Exception as e:
        logger.error(f"Failed to check JAVA version compatibility: {e}")
        return False

    logger.info("Start installing BiSheng JDK Fusion...")
    # 支持 install_dir 为目录或文件
    tarfile = None
    package_path = None
    if os.path.isdir(install_dir):
        # 目录模式，查找tar包
        for fname in os.listdir(install_dir):
            if fname.endswith(".tar.gz") and all(k in fname.lower() for k in ["bisheng", "fusion", "aarch64"]):
                tarfile = fname
                package_path = os.path.join(install_dir, tarfile)
                break
        if not tarfile:
            logger.error("No installation package found with keywords 'bisheng', 'fusion', 'aarch64' in the filename.")
            return False
    elif os.path.isfile(install_dir):
        # 文件模式，直接使用
        tarfile = os.path.basename(install_dir)
        package_path = install_dir
        # 检查文件名关键字
        if not (tarfile.endswith(".tar.gz") and all(k in tarfile.lower() for k in ["bisheng", "fusion", "aarch64"])):
            logger.error("Specified file does not match required keywords or extension.")
            return False
        install_dir = os.path.dirname(install_dir)
    else:
        logger.error("install_dir is neither a directory nor a file.")
        return False
    # 安装前校验 + 解压：只按路径打开一次（不跟随符号链接），
    # 两个步骤复用同一个 fd，消除“校验后按路径重新打开”被替换的窗口。
    try:
        fd = _open_package_nofollow(package_path)
    except OSError as e:
        logger.error(f"Failed to open package {package_path}: {e}")
        return False
    try:
        # 安装前校验 tar 完整性；缺失/不匹配直接拒绝
        try:
            with os.fdopen(os.dup(fd), "rb") as fobj:
                verify_fileobj(fobj, tarfile)
        except IntegrityError as e:
            logger.error(f"Integrity verification failed for {package_path}: {e}")
            return False
        # 解压前，记录目录集合
        before_dirs = set([d for d in os.listdir(install_dir) if os.path.isdir(os.path.join(install_dir, d))])
        # 安全解压 tar 包，拒绝路径穿越与危险成员
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            with os.fdopen(os.dup(fd), "rb") as fobj:
                safe_extract_tar_fileobj(fobj, install_dir)
            logger.info(f"Package {tarfile} extracted successfully.")
        except Exception as e:
            logger.error(f"Failed to extract tar package: {e}")
            return False
    finally:
        os.close(fd)
    # 解压后，记录目录集合
    after_dirs = set([d for d in os.listdir(install_dir) if os.path.isdir(os.path.join(install_dir, d))])
    # 新增目录即为解压出的目录
    new_dirs = list(after_dirs - before_dirs)
    if not new_dirs:
        logger.error("No new directory found after extraction.")
        return False
    extracted_dir = os.path.join(install_dir, new_dirs[0])
    # 复制到目标目录
    try:
        subprocess.run(["cp", "-r", extracted_dir, DEST_DIR], check=True)
        logger.info(f"Copied JDK Fusion to {DEST_DIR}.")
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to copy files: {e}")
        return False
    # 设置系统级环境变量并持久化到/etc/profile.d/bisheng_jdk_fusion.sh
    profile_d_path = "/etc/profile.d/bisheng_jdk_fusion.sh"
    env_lines = [
        f'export JAVA_HOME={DEST_DIR}\n',
        'export PATH=$JAVA_HOME/bin:$PATH\n'
    ]
    try:
        with open(profile_d_path, "w", encoding="utf-8") as f:
            f.writelines(env_lines)
        logger.info(f"System environment variables set and persisted in {profile_d_path}.")
    except Exception as e:
        logger.error(f"Failed to persist system environment variables: {e}")
        return False
    logger.warning(f"BiSheng JDK Fusion installation completed. Please run 'source {profile_d_path}' in your shell to activate JAVA_HOME and PATH, then use 'java -version' or 'python3 kaot.py basecfg' to verify installation.")
    return True


def uninstall_bisheng_jdk_fusion():
    # 检查root权限
    if hasattr(os, 'geteuid'):
        if os.geteuid() != 0:
            logger.error("Root privileges are required to uninstall BiSheng JDK Fusion. Please run as root or use sudo.")
            return
    logger.info("Start uninstalling BiSheng JDK Fusion...")
    # 删除系统级环境变量文件
    profile_d_path = "/etc/profile.d/bisheng_jdk_fusion.sh"
    try:
        if os.path.exists(profile_d_path):
            os.remove(profile_d_path)
            logger.info(f"Removed system environment file {profile_d_path}.")
        else:
            logger.info(f"System environment file {profile_d_path} does not exist.")
    except Exception as e:
        logger.error(f"Failed to remove system environment file: {e}")
        return
    # 删除安装目录
    try:
        subprocess.run(["rm", "-rf", DEST_DIR], check=True)
        logger.info(f"Removed directory {DEST_DIR}.")
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to remove directory: {e}")
        return
    logger.warning(f"BiSheng JDK Fusion uninstallation completed. Please run 'source /etc/profile' or re-login, then use 'java -version' or 'python3 kaot.py basecfg' to verify environment restoration.")

