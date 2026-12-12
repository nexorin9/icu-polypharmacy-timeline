"""HL7 v2 over MLLP 入站层。

当前模块职责：

- ``mllp``           —— MLLP 帧读写（0x0B 起 / 0x1C0D 止）+ async TCP 服务端
- ``mllp_resilience`` —— 连接失败恢复与指数退避重试（见 task 17）
- ``his_view``        —— HIS 视图只读直连（见 task 6）
- ``his_degrade``     —— JDBC 不可用降级（见 task 18）

本子包只在 ``__init__`` 处声明存在；具体解析器按消息类型分发。
"""

from icu_polypharmacy_timeline.ingest.mllp import (
    MLLPFrame,
    MLLPServer,
    ParsedHL7Message,
    parse_hl7_message,
    start_mllp_server,
    stop_mllp_server,
    split_sections,
    normalize_segment_name,
    build_ack,
)
from icu_polypharmacy_timeline.ingest.mllp_resilience import (
    BindResult,
    DEFAULT_BACKOFF_SCHEDULE,
    DisconnectResult,
    ERROR_MLLP_BIND_FAILED,
    ERROR_MLLP_BIND_RETRYING,
    ERROR_MLLP_CLIENT_DISCONNECTED,
    ERROR_MLLP_FIN_TIMEOUT,
    ERROR_MLLP_SOCKET_LEAK_FIXED,
    bind_with_retry,
    client_disconnect_handler,
    count_active_sockets,
    structured_log,
)
from icu_polypharmacy_timeline.ingest.his_view import (
    DEFAULT_HIS_VIEW,
    ERROR_HIS_VIEW_SCHEMA,
    ERROR_HIS_VIEW_UNAVAILABLE,
    HISViewClient,
    HISViewStatus,
    REQUIRED_VIEW_FIELDS,
    rows_to_events,
    start_his_poller,
    stop_his_poller,
)
from icu_polypharmacy_timeline.ingest.his_degrade import (
    DEFAULT_RECONNECT_INTERVAL_SECONDS,
    ERROR_HIS_RECOVERED,
    ERROR_JDBC_UNREACHABLE,
    ERROR_VIEW_MISSING,
    GRAY_BAR_COLOR,
    HISDegradeManager,
    HISDegradeStatus,
    REASON_AUTH_FAILED,
    REASON_JDBC_UNREACHABLE,
    REASON_VIEW_MISSING,
    classify_connect_error,
    try_connect_with_classification,
)

__all__ = [
    "MLLPFrame",
    "MLLPServer",
    "ParsedHL7Message",
    "parse_hl7_message",
    "start_mllp_server",
    "stop_mllp_server",
    "split_sections",
    "normalize_segment_name",
    "build_ack",
    # mllp_resilience
    "bind_with_retry",
    "client_disconnect_handler",
    "BindResult",
    "DisconnectResult",
    "DEFAULT_BACKOFF_SCHEDULE",
    "ERROR_MLLP_BIND_FAILED",
    "ERROR_MLLP_BIND_RETRYING",
    "ERROR_MLLP_CLIENT_DISCONNECTED",
    "ERROR_MLLP_FIN_TIMEOUT",
    "ERROR_MLLP_SOCKET_LEAK_FIXED",
    "structured_log",
    "count_active_sockets",
    # his_view
    "HISViewClient",
    "HISViewStatus",
    "rows_to_events",
    "start_his_poller",
    "stop_his_poller",
    "DEFAULT_HIS_VIEW",
    "ERROR_HIS_VIEW_SCHEMA",
    "ERROR_HIS_VIEW_UNAVAILABLE",
    "REQUIRED_VIEW_FIELDS",
    # his_degrade
    "HISDegradeManager",
    "HISDegradeStatus",
    "classify_connect_error",
    "try_connect_with_classification",
    "REASON_JDBC_UNREACHABLE",
    "REASON_VIEW_MISSING",
    "REASON_AUTH_FAILED",
    "ERROR_JDBC_UNREACHABLE",
    "ERROR_VIEW_MISSING",
    "ERROR_HIS_RECOVERED",
    "GRAY_BAR_COLOR",
    "DEFAULT_RECONNECT_INTERVAL_SECONDS",
]
