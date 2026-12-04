# coding: utf-8
"""
Common database config file utilities for feature classes.
Provides parameter lookup and config file update logic for Kingbase, OpenGauss, and future database features.
"""
import logging
import os
import re
import shlex

from src.utils.common import run_cmd
from src.utils import file_edit

logger = logging.getLogger(__name__)

# 允许写入的数据库配置文件基名，防止把调优参数写到系统文件
_ALLOWED_DB_CONFIG_BASENAMES = {
    "kingbase.conf",
    "postgresql.conf",
    "opengauss.conf",
    "dm.ini",
}

# 数据库配置项键名只允许普通标识符，值中禁止换行/回车/NUL，防止注入任意配置行
_SAFE_CONFIG_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_DENIED_CONFIG_KEYS = {
    "include",
    "include_dir",
    "include_if_exists",
    "hba_file",
    "ident_file",
    "local_preload_libraries",
    "shared_preload_libraries",
    "session_preload_libraries",
}


def validate_db_config_path(config_path, for_write=True):
    """校验数据库配置文件路径，返回 realpath。

    限制：绝对路径、无 NUL、原始基名与 realpath 基名都属于已知数据库配置文件名；
    写入场景要求目标已存在且为普通文件。用于阻断 YAML 中 config_path 指向
    /etc/passwd、/etc/sysctl.conf 等系统文件或符号链接逃逸。
    """
    if not isinstance(config_path, str) or not config_path:
        raise ValueError("config_path must be a non-empty string")
    if "\x00" in config_path:
        raise ValueError("config_path contains NUL byte")
    if not os.path.isabs(config_path):
        raise ValueError(f"config_path must be an absolute path: {config_path!r}")

    base_name = os.path.basename(config_path)
    real_path = os.path.realpath(config_path)
    real_base_name = os.path.basename(real_path)
    if base_name not in _ALLOWED_DB_CONFIG_BASENAMES:
        raise ValueError(
            f"config_path basename is not an allowed database config file: {base_name!r}"
        )
    if real_base_name not in _ALLOWED_DB_CONFIG_BASENAMES:
        raise ValueError(
            f"config_path resolves to an unexpected basename: {real_base_name!r}"
        )
    if for_write and not os.path.isfile(real_path):
        raise ValueError(f"config_path must be an existing regular file: {config_path!r}")
    return real_path


def _validate_config_entries(config_dict, keys_to_update):
    """在写盘前校验待写入的键值，拒绝危险键与可造成换行注入的值。"""
    for key in keys_to_update:
        if not isinstance(key, str) or not _SAFE_CONFIG_KEY_RE.match(key):
            raise ValueError(f"invalid config key: {key!r}")
        if key.lower() in _DENIED_CONFIG_KEYS:
            raise ValueError(f"config key is not allowed: {key}")
        value = config_dict[key]
        if value is None:
            continue
        text = str(value)
        if any(ch in text for ch in ("\n", "\r", "\x00")):
            raise ValueError(
                f"config value for {key} contains forbidden control characters"
            )


def find_gs_bin(bin_name="gs_ctl"):
    """探测 gs_ctl / gs_guc 可执行文件路径。

    覆盖常见安装目录；未命中返回 None（供调用方区分“未找到”与 PATH 兜底）。
    """
    candidates = [
        f"/opt/huawei/install/app/bin/{bin_name}",
        f"/usr/local/bin/{bin_name}",
        f"/usr/bin/{bin_name}",
        # 常见手动/OM 安装路径（通配 openGauss 安装根下的 app_* / app）
        f"/home/openGauss/install/app/bin/{bin_name}",
        f"/home/openGauss/app/bin/{bin_name}",
        f"/home/opengauss/app/bin/{bin_name}",
        f"/opt/openGauss/bin/{bin_name}",
    ]
    # 枚举 /home/openGauss/install 下的 app_* 目录
    for base in ("/home/openGauss/install", "/home/openGauss", "/home/opengauss", "/opt/openGauss", "/opt/huawei/install"):
        try:
            for entry in sorted(os.listdir(base)):
                p = os.path.join(base, entry, "bin", bin_name)
                if os.path.isfile(p):
                    return p
        except OSError:
            continue
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def _run_gsctl(config_path, action, timeout=120):
    """以实例属主身份执行 gs_ctl <action> -D <DN>。
    action: "restart" | "reload"
    :return: (ok: bool, message: str)
    """
    import pwd
    dn = os.path.dirname(config_path)
    gs_ctl = find_gs_bin("gs_ctl")
    if not gs_ctl:
        logger.warning(f"gs_ctl not found. Please run 'gs_ctl {action} -D {dn}' manually.")
        return False, f"gs_ctl not found; please run manually: gs_ctl {action} -D {dn}"
    gs_bin_dir = os.path.dirname(gs_ctl)
    lib_dir = os.path.join(os.path.dirname(gs_bin_dir), "lib")
    run_env = {"LD_LIBRARY_PATH": lib_dir}
    try:
        owner = pwd.getpwuid(os.stat(dn).st_uid).pw_name
    except Exception:
        owner = None
    try:
        if os.geteuid() == 0 and owner and owner != "root":
            lib_export = f"export LD_LIBRARY_PATH={shlex.quote(lib_dir)}"
            cmd_str = f"{lib_export}; {shlex.quote(gs_ctl)} {action} -D {shlex.quote(dn)}"
            run_cmd(["su", "-", owner, "-c", cmd_str], timeout=timeout, check=True, env=run_env)
        else:
            run_cmd([gs_ctl, action, "-D", dn], timeout=timeout, check=True, env=run_env)
        logger.info(f"gs_ctl {action} via {gs_ctl} -D {dn} OK")
        return True, f"{action} OK."
    except RuntimeError as e:
        logger.error(f"gs_ctl {action} failed: {e}")
        return False, f"gs_ctl {action} failed: {e}"
    except Exception as e:
        logger.exception(f"Failed to {action} OpenGauss: {e}")
        return False, f"{action} exception: {e}"


def restart_opengauss_db(config_path, timeout=120):
    """重启 openGauss 数据库，使 postmaster 级参数生效。DN 目录取配置文件的父目录。"""
    return _run_gsctl(config_path, "restart", timeout=timeout)


def reload_opengauss_db(config_path, timeout=120):
    """重载(reload/SIGHUP) openGauss 配置，使普通(sighup 级)参数生效，无需重启。"""
    return _run_gsctl(config_path, "reload", timeout=timeout)

def get_config_file_lines(config_path):
    """Read config file lines, return list."""
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return f.readlines()
    return []

def find_last_value_in_config(key, config_lines):
    """Find last value for key in config file lines, ignoring comments."""
    values = []
    for line in config_lines:
        line_no_comment = line.split('#', 1)[0].strip()
        if not line_no_comment:
            continue
        if "=" in line_no_comment:
            k, v = line_no_comment.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == key:
                values.append(v)
    return values[-1] if values else None

def update_config_file(config_path, config_dict, non_config_keys=None):
    """
    Update config file with values from config_dict.
    Only keys not in non_config_keys are updated.
    Preserves original line formatting (indentation, spacing, trailing comments).
    """
    if non_config_keys is None:
        non_config_keys = set()
    try:
        real_path = validate_db_config_path(config_path, for_write=True)
    except ValueError as e:
        logger.error(f"Rejected database config path {config_path}: {e}")
        return False
    keys_to_update = {k for k in config_dict if k not in non_config_keys}
    try:
        _validate_config_entries(config_dict, keys_to_update)
    except ValueError as e:
        logger.error(f"Rejected config update for {config_path}: {e}")
        return False

    new_lines = []
    try:
        with file_edit.file_lock(os.path.basename(real_path)):
            config_lines = get_config_file_lines(real_path)
            new_lines = config_lines[:]
            new_lines = _build_updated_lines(
                config_lines, new_lines, config_dict, keys_to_update
            )
            # 写前备份：读取内容后用原子替换写入，避免 copy2 跟随预置的 .kaot.bak 符号链接
            backup_path = real_path + ".kaot.bak"
            try:
                with open(real_path, "r", encoding="utf-8") as src:
                    backup_content = src.read()
                file_edit.atomic_write(backup_path, backup_content)
            except OSError as e:
                logger.warning(f"Failed to backup config file: {e}")
            file_edit.atomic_write(real_path, "".join(new_lines))
        return True
    except Exception as e:
        logger.exception(f"Failed to update config file: {e}")
        return False


def _build_updated_lines(config_lines, new_lines, config_dict, keys_to_update):
    """在已读取的配置行基础上生成更新后的行列表。"""
    comment_chars = ('#', ';')
    # 记录每个key最后一次出现的行号
    last_occurrence = {}
    for idx, line in enumerate(config_lines):
        line_strip = line.strip()
        if not line_strip or "=" not in line_strip:
            continue
        # 跳过注释行
        if line_strip.startswith(comment_chars):
            continue
        k, v = line_strip.split("=", 1)
        k = k.strip()
        if k in keys_to_update:
            last_occurrence[k] = idx

    # 先处理已存在的（只改最后一个）
    for k in keys_to_update:
        if k in last_occurrence:
            idx = last_occurrence[k]
            if config_dict[k] is None:
                new_lines[idx] = None
            else:
                line = config_lines[idx]
                # 保留前导空白（缩进）
                prefix = line[:len(line) - len(line.lstrip())]
                eq_pos = line.find('=')
                if eq_pos != -1:
                    key_part = line[len(prefix):eq_pos + 1]
                    rhs = line[eq_pos + 1:]
                    val_start_spaces = rhs[:len(rhs) - len(rhs.lstrip())]
                    stripped_rhs = rhs.lstrip()

                    # 找到注释起始位置
                    comment_idx = len(stripped_rhs)
                    for c in comment_chars:
                        p = stripped_rhs.find(c)
                        if p != -1 and p < comment_idx:
                            comment_idx = p

                    val_and_padding = stripped_rhs[:comment_idx]
                    new_val_str = str(config_dict[k])
                    actual_old_val = val_and_padding.rstrip()
                    trailing_padding = val_and_padding[len(actual_old_val):]
                    after_part = stripped_rhs[comment_idx:]

                    new_lines[idx] = f"{prefix}{key_part}{val_start_spaces}{new_val_str}{trailing_padding}{after_part}"
                else:
                    new_lines[idx] = f"{prefix}{k} = {config_dict[k]}\n"

    # 再处理没出现过的，且值不为None，追加到文件末尾
    for k in keys_to_update:
        if k not in last_occurrence and config_dict[k] is not None:
            new_line = f"{k} = {config_dict[k]}\n"
            new_lines.append(new_line)

    # 删除被标记为None的行
    new_lines = [line for line in new_lines if line is not None]
    return new_lines
