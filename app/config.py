"""运行配置。

数据库路径可用环境变量 REVIEW_DB_PATH 覆盖；
Docker Compose 中固定为 /data/review.db 并挂载 ./data 卷。
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

MAX_METERS = 20
MAX_ROUND_NO = 1_000_000
MAX_METER_ID_LEN = 64
MAX_NAME_LEN = 100
MAX_NOTE_LEN = 500

DB_PATH = Path(os.environ.get("REVIEW_DB_PATH", str(BASE_DIR / "data" / "review.db")))

# 提交并发冲突时的乐观重试次数（每次重试都基于最新已生效报告重新求解）
PUBLISH_MAX_ATTEMPTS = 8

# 轮次提交/删除/重算在全枚举求解前插入的人工延迟（毫秒），默认 0。
# 仅用于演示与确定性并发测试：把枚举窗口拉长，便于观察“枚举期间别笔
# 提交先生效、本笔重试复用求解结果”的交错场景；生产环境保持 0。
SOLVE_DELAY_MS = int(os.environ.get("REVIEW_SOLVE_DELAY_MS", "0"))
