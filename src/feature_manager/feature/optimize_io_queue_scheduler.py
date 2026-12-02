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
import re
import subprocess
from pydantic import field_validator
from src.feature_manager.feature import register_feature
from src.feature_manager.feature.base import BaseFeature
from typing import Dict, Any
from src.utils.log import get_logger
from src.utils import file_edit

logger = get_logger(__name__)


FEATURE_NAME = "optimize_io_queue_scheduler"
FEATURE_DES = "优化磁盘IO调度策略"

# 磁盘名只允许 1-32 位字母、数字、下划线与连字符，禁止引号、逗号、空格、换行、等号、大括号等 udev 语法字符
_DISK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# 可实际下发的 IO 调度器白名单（覆盖常见内核调度器）
_ALLOWED_SCHEDULERS = {"none", "mq-deadline", "bfq", "kyber", "deadline", "cfq", "noop"}
# 读取当前状态时可能得到 unknown（读取失败或内核未暴露），允许其进入 base 配置，但不允许下发
_SAFE_SCHEDULER_VALUES = _ALLOWED_SCHEDULERS | {"unknown"}
# 固定 udev 规则模板：仅由受限的磁盘名与枚举调度器填充，避免运行期任意文本拼接
_UDEV_RULE_TEMPLATE = 'ACTION=="{action}", KERNEL=="{disk}", ATTR{{queue/scheduler}}="{scheduler}"\n'


def _validate_scheduler_map(schedulers, allowed_values=_SAFE_SCHEDULER_VALUES):
    """严格校验磁盘名与调度器值；非法输入抛出 ValueError，由模型层或调用方 fail-closed。"""
    if not isinstance(schedulers, dict):
        raise ValueError("io_queue_scheduler must be a mapping of disk to scheduler")
    validated = {}
    for disk, value in schedulers.items():
        if not isinstance(disk, str) or not _DISK_NAME_RE.fullmatch(disk):
            raise ValueError(f"invalid disk name: {disk!r}")
        if not isinstance(value, str):
            raise ValueError(f"invalid io scheduler for disk {disk!r}: {value!r}")
        normalized = value.lower()
        if normalized not in allowed_values:
            raise ValueError(f"unsupported io scheduler for disk {disk!r}: {value!r}")
        validated[disk] = normalized
    return validated


@register_feature(scenarios=["kingbase_database", "dameng_database"])
class OptimizeIOQueueScheduler(BaseFeature):
    name: str = FEATURE_NAME
    io_queue_scheduler: Dict[str, str] = {}  # {disk: scheduler}

    @field_validator("io_queue_scheduler", mode="before")
    @classmethod
    def _validate_io_queue_scheduler(cls, value):
        """在 Pydantic 模型构建阶段拒绝注入字符与非枚举调度器，确保 execute 前即失败。"""
        if value is None:
            return {}
        return _validate_scheduler_map(value)

    def get_current_config(self) -> dict:
        """
        查询所有SSD磁盘的调度策略，返回feature配置字典。
        只返回SSD磁盘，HDD磁盘不包含在配置中。
        """
        self.deploy = "NA"
        schedulers = {}
        try:
            lsblk_proc = subprocess.run(["lsblk", "-dn", "-o", "NAME,TYPE"], capture_output=True, text=True, check=True, timeout=30)
            disks = [line.split()[0] for line in lsblk_proc.stdout.strip().splitlines() if line.strip() and line.split()[1] == "disk"]
            for disk in disks:
                if not _DISK_NAME_RE.fullmatch(disk):
                    logger.warning(f"Invalid disk name {disk!r}, skipped in get_current_config.")
                    continue
                if not self._is_ssd(disk):
                    logger.debug(f"Disk {disk} is HDD, skipped in get_current_config.")
                    continue
                path = f"/sys/block/{disk}/queue/scheduler"
                try:
                    with open(path, "r") as f:
                        value = f.read().strip()
                    scheduler_list = value.split()
                    current_scheduler = None
                    for s in scheduler_list:
                        if s.startswith("[") and s.endswith("]"):
                            current_scheduler = s[1:-1]
                            break
                    if current_scheduler and current_scheduler.lower() in _SAFE_SCHEDULER_VALUES:
                        schedulers[disk] = current_scheduler.lower()
                    else:
                        schedulers[disk] = "unknown"
                    logger.debug(f"Disk {disk} is SSD, current scheduler '{schedulers[disk]}'.")
                except Exception as e:
                    logger.warning(f"Failed to get IO scheduler for {disk}: {e}")
                    schedulers[disk] = "unknown"
        except Exception as e:
            logger.warning(f"Failed to list disks: {e}")
        self.io_queue_scheduler = schedulers
        config = self.model_dump()
        logger.debug(f"Optimization Item {self.name} current config yaml is generated")
        return config

    def _is_ssd(self, disk: str) -> bool:
        """
        判断磁盘是否为SSD。
        优先通过rotational判断，其次通过discard_granularity（TRIM支持）判断。
        """
        try:
            rotational_path = f"/sys/block/{disk}/queue/rotational"
            with open(rotational_path, "r") as f:
                is_rotational = f.read().strip()
            if is_rotational == "0":
                logger.info(f"Disk {disk} rotational=0, identified as SSD.")
                return True
        except Exception as e:
            logger.warning(f"Failed to read rotational for {disk}: {e}")

        try:
            discard_path = f"/sys/block/{disk}/queue/discard_granularity"
            with open(discard_path, "r") as f:
                discard_gran = f.read().strip()
            if discard_gran and int(discard_gran) > 0:
                logger.info(f"Disk {disk} supports TRIM (discard_granularity={discard_gran}), identified as SSD.")
                return True
        except Exception as e:
            logger.warning(f"Failed to read discard_granularity for {disk}: {e}")

        return False

    def pre_generate_config(self):
        """
        获取所有SSD磁盘的调度策略，将其调度策略设为none。
        """
        logger.info("Starting pre_generate_config for io_queue_scheduler.")
        config = self.get_current_config()
        schedulers = config.get("io_queue_scheduler", {})
        for disk, current_scheduler in schedulers.items():
            self.io_queue_scheduler[disk] = "none"
            if current_scheduler == "none":
                logger.info(f"Disk {disk} is SSD and scheduler already 'none'.")
            else:
                logger.info(f"Disk {disk} is SSD, current scheduler '{current_scheduler}', target scheduler 'none'.")
    
    def generate_config(self) -> Dict[str, Any]:
        """
        通用配置生成逻辑
        :return: 统一格式的配置字典
        """ 
        self.pre_generate_config()
        self.deploy = "Y"
        config = self.model_dump()
        logger.debug(f"Optimization Item {self.name} config yaml is generated")
        return config
    
    def _apply_config_impl(self) -> dict:
        """
        使用udev规则对SSD盘下发IO调度策略。
        """
        # 纵深防御：即使绕过模型校验直接赋值，也在落盘前再次严格校验并 fail-closed
        try:
            schedulers = _validate_scheduler_map(self.io_queue_scheduler)
        except ValueError as e:
            logger.error(f"Rejected io_queue_scheduler: {e}")
            raise RuntimeError(f"Rejected io_queue_scheduler: {e}")

        writable = {}
        skipped = []
        for disk, value in schedulers.items():
            if value not in _ALLOWED_SCHEDULERS:
                logger.warning(f"Skip disk {disk}: unsupported io scheduler {value!r}")
                skipped.append((disk, value))
                continue
            writable[disk] = value

        if not writable:
            if skipped:
                detail = ", ".join(f"{disk}={value}" for disk, value in skipped)
                logger.error(f"No writable io scheduler; all disks skipped: {detail}")
                return {
                    "status": "error",
                    "message": f"No writable io scheduler; all disks skipped: {detail}",
                }
            logger.info("No SSD disks found, no optimization needed.")
            return {
                "status": "success",
                "message": "No SSD disks found.",
            }
        if skipped:
            detail = ", ".join(f"{disk}={value}" for disk, value in skipped)
            logger.warning(f"Some disks skipped due to unsupported io scheduler: {detail}")

        # 创建udev规则文件：固定模板 + 受限占位符，避免运行期任意文本拼接
        udev_rule_path = "/etc/udev/rules.d/io-queue-scheduler.rules"
        rule_content = ""
        for disk, value in writable.items():
            rule_content += _UDEV_RULE_TEMPLATE.format(action="add", disk=disk, scheduler=value)
            rule_content += _UDEV_RULE_TEMPLATE.format(action="change", disk=disk, scheduler=value)
        try:
            with file_edit.file_lock("udev-io-queue-scheduler"):
                file_edit.atomic_write(udev_rule_path, rule_content)
            logger.info(f"Udev rules written to {udev_rule_path}")
        except Exception as e:
            logger.error(f"Failed to write udev rules to {udev_rule_path}: {e}")
            return {
                "status": "error",
                "message": f"Failed to write udev rules: {e}"
            }
        
        # 重载udev规则
        try:
            reload_result = subprocess.run(
                ["udevadm", "control", "--reload-rules"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30
            )
            if reload_result.returncode != 0:
                logger.error(f"Failed to reload udev rules: {reload_result.stderr}")
                return {
                    "status": "error",
                    "message": f"Failed to reload udev rules: {reload_result.stderr}"
                }
        except Exception as e:
            logger.error(f"Exception when reloading udev rules: {e}")
            return {
                "status": "error",
                "message": f"Exception when reloading udev rules: {e}"
            }
        
        # 对当前存在的SSD应用规则；不存在于 sysfs 的设备不触发，避免无效触发与参数污染
        results = {}
        for disk, value in writable.items():
            if not os.path.isdir(os.path.join("/sys/block", disk)):
                logger.warning(f"Device {disk} not present under /sys/block, skip udevadm trigger.")
                results[disk] = {"status": "skipped", "message": f"device {disk} not present"}
                continue
            try:
                trigger_result = subprocess.run(
                    ["udevadm", "trigger", "--name-match=" + disk],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30
                )
                if trigger_result.returncode == 0:
                    logger.info(f"IO scheduler for {disk} set to {value} successfully via udev rule.")
                    results[disk] = {"status": "success", "message": f"IO scheduler for {disk} set to {value} via udev rule"}
                else:
                    logger.error(f"Failed to trigger udev rule for {disk}: {trigger_result.stderr}")
                    results[disk] = {"status": "error", "message": f"Failed to trigger udev rule for {disk}: {trigger_result.stderr}"}
            except Exception as e:
                logger.error(f"Exception when triggering udev rule for {disk}: {e}")
                results[disk] = {"status": "error", "message": f"Exception: {e}"}

        return results
      
