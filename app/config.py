"""运行配置：全部来自环境变量，便于 Docker Compose 与本地裸机试跑共用同一套代码。"""

from __future__ import annotations

import os


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class Settings:
    #: 源告警 PostgreSQL 实例
    source_dsn: str = os.getenv(
        "SOURCE_DSN",
        "postgresql://duty:duty@source-db:5432/source?connect_timeout=5",
    )
    #: 下游副本 PostgreSQL 实例（订阅配置 + 实存告警）
    downstream_dsn: str = os.getenv(
        "DOWNSTREAM_DSN",
        "postgresql://duty:duty@downstream-db:5432/downstream?connect_timeout=5",
    )
    #: 增量同步轮询间隔（秒）
    sync_interval: float = _env_float("SYNC_INTERVAL_SECONDS", 2.0)
    #: 启动时是否幂等写入重叠站点换订样例
    seed_on_start: bool = _env_bool("SEED_ON_START", True)
    #: 是否开放演示重置接口（试跑脚本使用）
    allow_reset: bool = _env_bool("ALLOW_RESET", False)
    #: 每批读取的变更条数
    batch_size: int = 500


settings = Settings()
