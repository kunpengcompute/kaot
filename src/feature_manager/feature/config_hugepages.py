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
import re
from src.feature_manager.feature import register_feature
from src.feature_manager.feature.base import BaseFeature
from src.utils.log import get_logger
from src.utils import file_edit

logger = get_logger(__name__)

FEATURE_NAME = "config_hugepages"
FEATURE_DES = "使用大页内存"


@register_feature(scenarios=["boundary_gateway_appliance"])
class ConfigHugepages(BaseFeature):
    name: str = FEATURE_NAME
    hugepagesz: str = "1G"
    hugepages: int = 4

    def get_current_config(self) -> dict:
        config_keys = [k for k in self.__dict__.keys() if k != "name"]
        self.deploy = "NA"
        self.hugepagesz = "NA"
        self.hugepages = -1
        with open("/etc/default/grub", "r") as f:
            # 目标字段都在GRUB_CMDLINE_LINUX行
            content = f.read()
            match = re.search(
                r'^\s*GRUB_CMDLINE_LINUX\s*=\s*"([^"]*)"', content, re.MULTILINE
            )
            if match:
                cmdline_value = match.group(1)
                for part in cmdline_value.split():
                    if "=" in part:
                        k, v = part.split("=", 1)
                        if k in config_keys:
                            self.__dict__[k] = v
                            if k == "hugepages":
                                self.__dict__[k] = int(v)
            else:
                raise RuntimeError("GRUB_CMDLINE_LINUX not found")
        config = self.model_dump()
        logger.debug(f"Optimization Item {self.name} current config yaml is generated")
        return config

    def _format_hugepage_size(self, size):
        kb = int(size.rstrip("kB"))
        if kb >= 1024 * 1024:  # 1GB = 1024*1024 KB
            return f"{kb // (1024 * 1024)}G"
        elif kb >= 1024:  # 1MB = 1024 KB
            return f"{kb // 1024}M"
        else:
            return f"{kb}K"

    def _parse_size_to_kb(self, size_str: str) -> int:
        """
        将字符串形式的内存大小（如 '64MB', '1GB', '2048KB'）转换为 KB 整数
        支持单位：KB, MB, GB
        """
        size_str = size_str.strip().upper()
        match = re.match(r"(\d+)(K|M|G)", size_str)
        if not match:
            raise ValueError(f"Failed to parse memory size: {size_str}")
        value, unit = match.groups()
        value = int(value)
        if unit == "K":
            return value
        elif unit == "M":
            return value * 1024
        elif unit == "G":
            return value * 1024 * 1024
        else:
            raise ValueError(f"Unknown unit: {unit}")

    def update_grub_cmdline(
        self, hugepagesz: str, hugepages: int, grub_file="/etc/default/grub"
    ):
        """
        修改 /etc/default/grub 文件中的 GRUB_CMDLINE_LINUX 行，添加或更新 hugepages 参数。
        通过 file_edit 在 flock 锁内重读并原子替换，避免并发覆盖。
        """
        if not os.path.exists(grub_file):
            raise RuntimeError(f"{grub_file} not found")
        file_edit.safe_update(
            grub_file,
            lambda content: file_edit.update_grub_cmdline(
                content, {"hugepagesz": hugepagesz, "hugepages": hugepages}
            ),
            lock_name="grub",
        )
        logger.warning(
            "GRUB_CMDLINE_LINUX has been updated. Changes will take effect after reboot."
        )

    def _extract_from_fstab(self):
        """
        从 /etc/fstab 中提取所有 hugetlbfs 挂载项的 pagesize 值。

        Returns:
            List[str]: 例如 ['2M', '1G']
        """
        pagesizes = []
        try:
            with open("/etc/fstab", "r") as f:
                for line in f:
                    line = line.strip()
                    # 跳过空行和注释
                    if not line or line.startswith("#"):
                        continue
                    # 仅处理包含 hugetlbfs 的行
                    if "hugetlbfs" in line:
                        match = re.search(r"pagesize=(\S+)", line)
                        if match:
                            pagesizes.append(match.group(1))
        except FileNotFoundError:
            raise RuntimeError(
                "/etc/fstab not found. This file is expected to exist on a standard Linux system."
            )
        except PermissionError:
            raise RuntimeError(
                "Permission denied while reading /etc/fstab. Please run the program as root."
            )

        return pagesizes

    def _apply_config_impl(self):
        """
        根据配置文件执行配置内存大页的操作。
        基线为 NA/-1 时作为回滚模式：删除本次目标 pagesize 对应的 fstab/GRUB 配置。
        """
        hugepagesz = self.hugepagesz
        hugepages = self.hugepages

        if str(hugepagesz).upper() == "NA" or (isinstance(hugepages, int) and hugepages < 0):
            target = getattr(self, "_applied_target", None)
            target_ps = getattr(target, "hugepagesz", None) if target is not None else None
            if target_ps and str(target_ps).upper() != "NA":
                if os.path.exists("/etc/fstab"):
                    file_edit.safe_update(
                        "/etc/fstab",
                        lambda content: file_edit.remove_fstab_hugepage(content, target_ps),
                        lock_name="fstab",
                    )
                file_edit.safe_update(
                    "/etc/default/grub",
                    lambda content: file_edit.update_grub_cmdline(
                        content, {"hugepagesz": None, "hugepages": None}
                    ),
                    lock_name="grub",
                )
                try:
                    subprocess.run(
                        ["grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=True,
                    )
                except Exception as e:
                    logger.error(f"Failed to regenerate grub after rollback: {e}")
                    return {"status": "error", "message": f"Grub rollback failed: {e}"}
                logger.warning(f"Rollback removed hugepages configuration for pagesize {target_ps}.")
                return {"status": "success", "message": "Hugepages rollback applied."}
            logger.warning("Cannot rollback hugepages: target configuration is missing.")
            return {"status": "error", "message": "Cannot rollback hugepages without target info."}

        valid_hugepagesz_values = []
        content = os.listdir("/sys/kernel/mm/hugepages")
        for item in content:
            _, val = item.split("-", 1)
            valid_hugepagesz_values.append(val)
        for i in range(len(valid_hugepagesz_values)):
            valid_hugepagesz_values[i] = self._format_hugepage_size(
                valid_hugepagesz_values[i]
            )

        if hugepagesz not in valid_hugepagesz_values:
            raise RuntimeError(
                f"Invalid default_hugepagesz configuration! Current value: '{hugepagesz}', "
                f"valid values are: {valid_hugepagesz_values}"
            )
        if hugepages < 0:
            raise RuntimeError(
                f"Invalid hugepages configuration! Current value: '{hugepages}', must be a non-negative integer"
            )
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                    hugepagesz_kb = self._parse_size_to_kb(hugepagesz)
                    if hugepagesz_kb * hugepages >= total_kb:
                        raise RuntimeError(
                            f"Invalid hugepages configuration! Current value: '{hugepages}', "
                            f"hugepages * hugepagesz_kb = {hugepagesz_kb * hugepages}, total memory = {total_kb}"
                        )
        self.update_grub_cmdline(hugepagesz=hugepagesz, hugepages=hugepages)

        commands = [
            ["grub2-mkconfig","-o","/boot/grub2/grub.cfg"],
            ["mkdir","-p",f"/mnt/kap/huge_{hugepagesz}"],
        ]
        
        if not os.path.exists("/etc/fstab"):
            raise RuntimeError("/etc/fstab not found")
        mountpoint = f"/mnt/kap/huge_{hugepagesz}"
        file_edit.safe_update(
            "/etc/fstab",
            lambda content: file_edit.upsert_fstab_hugepage(content, hugepagesz, mountpoint),
            lock_name="fstab",
        )

        timeout = 10
        for cmd in commands:
            logger.info(f"Executing: {cmd}")
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=True,
            )
            if result.stdout.strip():
                logger.info(f"Command {cmd} output: {result.stdout.strip()}")
