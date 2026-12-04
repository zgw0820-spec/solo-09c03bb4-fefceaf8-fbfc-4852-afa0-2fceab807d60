"""数据库连接小工具。

每次操作使用短连接：源库断开只会让当次源相关操作失败，
不会拖垮进程，也不会影响只访问下游库的查询接口。

事务约定（psycopg 3 注意点）
---------------------------
psycopg 3 默认非 autocommit：连接上第一条语句（哪怕是 SELECT）就会开启
隐式事务。若在同一连接上先执行 SELECT、再进入 ``with conn.transaction()``，
后者会被判定为“外层事务已存在”而退化为 SAVEPOINT 上下文，退出时只
RELEASE SAVEPOINT，并不 COMMIT 外层隐式事务；连接关闭时未提交内容回滚。
因此：
* 写事务尽量把 ``with conn.transaction()`` 作为连接上的第一个语句；
* 同一连接先读后写时，读之后显式 ``conn.commit()``；
* ``db_connect`` 在代码块正常结束时做一次兜底提交（异常路径不提交，
  交由连接关闭回滚），杜绝上述漏提交。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow, dict_row


@contextmanager
def db_connect(dsn: str) -> Iterator[psycopg.Connection[DictRow]]:
    conn = psycopg.connect(dsn, row_factory=dict_row)
    try:
        yield conn
        # 兜底：正常退出时若仍有打开的事务（典型：先 SELECT 后用
        # transaction() 形成 savepoint 的写法），提交之。
        if conn.info.transaction_status == TransactionStatus.INTRANS:
            conn.commit()
    finally:
        conn.close()


def ping(dsn: str, timeout: float = 3.0) -> tuple[bool, str]:
    """用于健康检查；返回 (是否可达, 说明)。"""
    try:
        conn = psycopg.connect(dsn, connect_timeout=timeout, row_factory=dict_row)
        try:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1), "ok"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 健康检查需要吞掉所有连接异常
        return False, f"{type(exc).__name__}: {exc}"
