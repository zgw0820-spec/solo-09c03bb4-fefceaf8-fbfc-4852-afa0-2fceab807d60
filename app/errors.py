"""统一的业务异常与 HTTP 状态码映射。"""

from __future__ import annotations


class DutyError(Exception):
    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code


class NotFound(DutyError):
    status_code = 404


class SourceUnavailable(DutyError):
    """源库不可达：换订快照/增量同步无法进行，旧订阅必须保持。"""

    status_code = 502


class SwitchFailed(DutyError):
    """下游换订事务失败并已回滚。"""

    status_code = 500
