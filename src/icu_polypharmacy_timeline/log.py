"""统一结构化 JSON 日志。

设计目标：
1. 所有模块共享同一 JSON 行格式（grep / jq / Loki 友好）。
2. 强制字段：``timestamp / level / module / message_type / order_id / state / latency_ms``。
3. 缺失字段在写入时显式补成 ``_missing_field_<name> = "<name>"``，而非静默丢弃。
4. 单例 ``get_logger(name)``：同一 ``name`` 多次调用返回同一 logger 实例，
   避免重复挂 handler。

使用：

    from icu_polypharmacy_timeline.log import get_logger
    log = get_logger(__name__)
    log.info(
        "merged event promoted",
        extra={
            "message_type": "MERGE",
            "order_id": "<EXAMPLE_ORDER_ID>",
            "state": "MERGED",
            "latency_ms": 12,
        },
    )
"""

from __future__ import annotations

import io
import json
import logging
import sys
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Dict, Iterable, Optional

# ---------------------------------------------------------------------------
# 必填字段约束（schema 由本模块做权威定义；调用方未传则补缺）
# ---------------------------------------------------------------------------

REQUIRED_FIELDS: tuple = (
    "timestamp",
    "level",
    "module",
    "message_type",
    "order_id",
    "state",
    "latency_ms",
)

# 仅在 Format 阶段允许出现的内部字段（不暴露给业务调用方）
_INTERNAL_FIELDS: frozenset = frozenset(
    {"timestamp", "level", "message", "module", "exc_info"}
)


class MissingFieldMarker(str):
    """缺失字段哨兵：序列化为 ``"_missing_field_<name>"`` 时仍为字符串。

    实现为 ``str`` 子类，方便调用方 ``if isinstance(v, MissingFieldMarker)``
    在测试断言里直接判断。
    """

    __slots__ = ("field_name",)

    def __new__(cls, field_name: str) -> "MissingFieldMarker":
        instance = super().__new__(cls, f"_missing_field_{field_name}")
        instance.field_name = field_name
        return instance


# ---------------------------------------------------------------------------
# JSON 格式化器
# ---------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """统一 JSON 行日志格式化器。

    输出形如（单行）::

        {"timestamp":"2026-10-16T...Z","level":"INFO","module":"...","message":"...",
         "message_type":"MERGE","order_id":"<EXAMPLE_ORDER_ID>","state":"MERGED",
         "latency_ms":12}

    异常通过 ``exc_info=True`` 自动展开为 ``exception`` 字段（含 traceback）。
    """

    def __init__(
        self,
        required_fields: Iterable[str] = REQUIRED_FIELDS,
        stream: Optional[io.TextIOBase] = None,
    ) -> None:
        super().__init__()
        self._required_fields = tuple(required_fields)
        # 单元测试可注入流以便捕获；默认 ``None`` 表示沿用 handler 的 stream。
        self._injected_stream: Optional[io.TextIOBase] = stream

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003 - logging 协议
        payload: Dict[str, Any] = {
            "timestamp": _iso8601_utc_now(),
            "level": record.levelname,
            "module": record.name,
            # record.getMessage() 会替换 %s 占位；这里强制走 message
            "message": record.getMessage(),
        }

        # 业务调用方通过 extra={"message_type": ..., ...} 传入字段，
        # 或在结构化路径下通过 LoggerAdapter 显式传入。
        for field_name in self._required_fields:
            if field_name in _INTERNAL_FIELDS:
                # 已处理的内置字段跳过后续冗余
                if field_name in {"timestamp", "level"}:
                    continue
                if field_name == "module":
                    continue
            value = getattr(record, field_name, _MISSING_SENTINEL)
            if value is _MISSING_SENTINEL:
                payload[field_name] = MissingFieldMarker(field_name)
            else:
                payload[field_name] = _normalize_value(value)

        # 透传额外字段（白名单 + 黑名单共同保留业务可扩展性）
        for k, v in record.__dict__.items():
            if k in _BUILTIN_LOGRECORD_ATTRS:
                continue
            if k in payload:
                # REQUIRED_FIELDS 已经塞过，避免被覆盖
                continue
            payload[k] = _normalize_value(v)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False)


# 本 sentinel 用于区分「未设置」与「设为 None」
_MISSING_SENTINEL = object()


# Python LogRecord 内置字段（与业务字段隔离，避免泄漏栈帧等元数据）
_BUILTIN_LOGRECORD_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "getMessage",
        "message",
        "asctime",
        # REQUIRED 字段名（避免重复序列化）
        *REQUIRED_FIELDS,
    }
)


def _normalize_value(value: Any) -> Any:
    """JSON 序列化兜底：datetime/Exception 转字符串，bytes 尝试 utf-8 解码。"""
    if isinstance(value, str) or value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, datetime):
        return _iso8601_utc(value)
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    if isinstance(value, Exception):
        return f"{type(value).__name__}: {value}"
    return str(value)


def _iso8601_utc_now() -> str:
    return _iso8601_utc(datetime.now(timezone.utc))


def _iso8601_utc(dt: datetime) -> str:
    # 统一带 Z 后缀，避免时区歧义
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------------------
# 单例 logger 管理
# ---------------------------------------------------------------------------


_LOCK = Lock()
_LOGGERS: Dict[str, logging.Logger] = {}
_DEFAULT_FORMATTER: Optional[JsonFormatter] = None


def _default_formatter() -> JsonFormatter:
    global _DEFAULT_FORMATTER
    if _DEFAULT_FORMATTER is None:
        _DEFAULT_FORMATTER = JsonFormatter()
    return _DEFAULT_FORMATTER


def configure_root(
    level: int = logging.INFO,
    stream: Optional[io.TextIOBase] = None,
) -> JsonFormatter:
    """挂载 root logger 的 JSON handler，供 ``get_logger`` 出来的 logger 继承。"""
    handler = logging.StreamHandler(stream or sys.stderr)
    formatter = _default_formatter()
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    # 幂等：先移除旧 handler 再挂新的（避免重复行）
    for existing in list(root.handlers):
        if isinstance(existing, logging.StreamHandler) and getattr(
            existing, "_icu_json_formatter", False
        ):
            root.removeHandler(existing)
    handler._icu_json_formatter = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.propagate = False
    return formatter


def get_logger(name: str) -> logging.Logger:
    """返回已配置 JSON handler 的 logger（同名多次调用返回同一实例）。

    若 ``name`` 尚未注册，会自动挂上与 root 一致的 handler；
    测试期间可调用 ``_reset_loggers_for_test()`` 清空缓存。
    """
    if not name:
        name = "icu_polypharmacy_timeline"
    # 优先返回缓存
    if name in _LOGGERS:
        return _LOGGERS[name]

    with _LOCK:
        if name in _LOGGERS:  # 双检
            return _LOGGERS[name]

        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        logger.propagate = True  # 走 root 的 JSON handler
        # 不挂本地 handler —— 全部走 root，单点配置
        _LOGGERS[name] = logger
        return logger


def reset_for_test() -> None:
    """清空 logger 缓存（仅供单元测试与热重载场景）。"""
    with _LOCK:
        _LOGGERS.clear()
    # 重置 root handler 由调用方负责


def is_required_field(field_name: str) -> bool:
    """对外暴露的字段白名单查询接口（测试断言用）。"""
    return field_name in REQUIRED_FIELDS


__all__ = [
    "REQUIRED_FIELDS",
    "MissingFieldMarker",
    "JsonFormatter",
    "configure_root",
    "get_logger",
    "is_required_field",
    "reset_for_test",
]
