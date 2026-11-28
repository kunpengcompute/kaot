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
"""
This is the kaot main module
"""

import os
import signal

from src.commands.cli import main
from src.utils.exceptions import ExecutionInterrupted


def _handle_sigterm(signum, frame):
    """收到 SIGTERM 时转发给本任务进程组，并触发基线补偿回滚。"""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        # 仅当本进程是进程组组长时转发，避免手动运行时误伤 shell 所在进程组
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGTERM)
    except Exception:
        pass
    raise ExecutionInterrupted()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_sigterm)
    main()
