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
from typing import Any, Dict, List, Union
from src.utils.log import get_logger

logger = get_logger(__name__)

def parse_configfile(configfile_str, supported_apps, check_path=True):
    """
    通用的--configfile参数解析函数。
    :param configfile_str: 传入的字符串，如 kingbase_database:/path1,opengauss_database:/path2
    :param supported_apps: 支持的应用如 kingbase_database、opengauss_database
    :param check_path: 是否校验路径存在
    :return: dict，key为类型，value为路径列表
    """
    if not configfile_str:
        return {}
    result = {}
    items = [item.strip() for item in configfile_str.split(",") if item.strip()]
    for item in items:
        if ":" not in item:
            raise ValueError( f"Invalid --configfile item: {item}, should be type:/path/to/config")
            # 跳过当前项
        dbtype, path = item.split(":", 1)
        dbtype = dbtype.strip().lower()
        path = path.strip()
        if dbtype not in supported_apps:
            raise ValueError(f"Unknown db type '{dbtype}' in --configfile. Supported types: {', '.join(sorted(supported_apps))}")
        if check_path and not os.path.exists(path):
            raise ValueError(f"Config file path not found: {path}")
        if check_path:
            # 延迟导入避免循环依赖；校验必须是指定的数据库配置文件，禁止指向任意系统文件
            from src.utils.db_config_utils import validate_db_config_path
            try:
                validate_db_config_path(path, for_write=False)
            except ValueError as e:
                raise ValueError(f"Invalid --configfile path for {dbtype}: {e}")
        result.setdefault(dbtype, []).append(path)
    return result

def is_features_config_equal(
    base_feature_config: Dict[str, Any],
    target_feature_config: Dict[str, Any],
    exclude_attrs: list = None,
) -> bool:
    exclude_attrs = exclude_attrs or []
    if not isinstance(base_feature_config, dict) or not isinstance(
        target_feature_config, dict
    ):
        raise TypeError("Both inputs must be dictionaries of Optimization Item instances")
    base_keys = set(base_feature_config.keys())
    target_keys = set(target_feature_config.keys())
    if base_keys != target_keys:
        missing_in_target = base_keys - target_keys
        missing_in_base = target_keys - base_keys
        logger.debug(
            f"Optimization Item name mismatch: \n"
            f"Missing in target_feature_config: {missing_in_target}\n"
            f"Missing in base_feature_config: {missing_in_base}"
        )
        return False

    for feat_name in base_keys:
        base_instance = base_feature_config[feat_name]
        target_instance = target_feature_config[feat_name]

        if not hasattr(base_instance, "__dict__") or not hasattr(
            target_instance, "__dict__"
        ):
            raise TypeError(
                f"Optimization Item [{feat_name}] value is not a custom class instance"
            )

        base_attrs = base_instance.__dict__.copy()
        target_attrs = target_instance.__dict__.copy()

        for attr in exclude_attrs:
            base_attrs.pop(attr, None)
            target_attrs.pop(attr, None)

        if base_attrs != target_attrs:
            logger.debug(
                f"Optimization Item [{feat_name}] instance mismatch: \n"
                f"base Optimization Item config attrs: {base_attrs}\n"
                f"target Optimization Item config attrs: {target_attrs}"
            )
            return False

    return True


def validate_subset(selected: List[str], valid: List[str]):
    """
    校验 selected 是否为 valid 的子集。
    如果 selected 中有元素不在 valid 中，则抛出 ValueError。
    """
    invalid = [f for f in selected if f not in valid]
    if invalid:
        raise ValueError(
            f"Invalid Optimization Items: {invalid}. "
            f"Optimization Items {selected} must be a subset of {valid}."
        )
    return


def build_feature_map(config):
    feature_map = {}
    feature_config = config.OPTIMIZATION_ITEMS

    for config in feature_config:
        name = config.name
        feature_map[name] = config

    return feature_map


def get_feature_keys(config):
    feature_map = build_feature_map(config)
    name_set = list(feature_map.keys())

    return name_set


def validate_yaml_name(file_name):
    yaml_suffixes = (".yaml", ".yml")
    if not file_name.lower().endswith(yaml_suffixes):
        raise RuntimeError(
            f"file name must be a YAML format file (suffix .yaml or .yml). Current input: {file_name}"
        )


def validate_yaml_path_exist(file_name):
    current_dir = os.getcwd()
    output_dir = os.path.join(current_dir, "output")

    if not os.path.isdir(output_dir):
        raise RuntimeError(
            f"Output directory not found! Current working directory: {current_dir}\nPlease create the 'output' folder first and place the target file in it"
        )

    # 只允许 output 目录下的纯文件名，阻断 ../、绝对路径与软链接逃逸
    if not isinstance(file_name, str) or not file_name or os.path.isabs(file_name) \
            or os.path.basename(file_name) != file_name:
        raise RuntimeError(
            f"Invalid configuration file path: {file_name!r}. "
            f"The file must be a plain file name placed in the 'output' folder"
        )

    output_root = os.path.realpath(output_dir)
    full_file_path = os.path.realpath(os.path.join(output_root, file_name))
    try:
        inside_output = os.path.commonpath([full_file_path, output_root]) == output_root
    except ValueError:
        inside_output = False
    if not inside_output:
        raise RuntimeError(
            f"Invalid configuration file path: {file_name!r}. "
            f"The file must be placed in the 'output' folder of the current directory"
        )

    if not os.path.isfile(full_file_path):
        raise RuntimeError(
            f"Configuration file does not exist! Please verify the path: {full_file_path}\n"
            f"Note: The file must be placed in the 'output' folder of the current directory and have a .yaml/.yml suffix"
        )

    return full_file_path


def run_cmd(cmd: Union[str, List[str]], timeout: int = 10, check: bool = True, is_str: bool = False, env: Dict = None) -> str:
        try:
            my_env = os.environ.copy()
            my_env["LANG"] = "C"
            if env:
                my_env.update(env)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check, shell=is_str, env=my_env)
            return result.stdout.strip()
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Command timeout: {' '.join(cmd)}")
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"Command failed: {' '.join(cmd)}\nstderr: {e.stderr}")
