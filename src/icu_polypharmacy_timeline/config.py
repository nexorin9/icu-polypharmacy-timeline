"""凭据与运行参数集中加载（仅环境变量，不读 .env 文件 —— .env 由运维自行 source）。

设计原则：
1. 全部凭据位（host/port/url/user/pass/token/key/timeout）从环境变量读，不在源码硬编码。
2. dataclass 封装 + 单例 ``get_config()``，便于模块间引用同一对象。
3. ``reload_from_env()`` 供配置热重载（参见 ``config_watcher.py``）调用。
4. 缺失必填项时返回默认值（明示「未配置」而非抛错），由各使用方决定如何告警。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Optional


# ---------------------------------------------------------------------------
# MLLP 入站（HL7 v2 over MLLP，OMI^Z73 / RAS^O17 / ORU^R40）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MLLPConfig:
    host: str = "0.0.0.0"  # MLLP_BIND_HOST
    port: int = 2575  # MLLP_BIND_PORT（HL7 v2 over MLLP 默认端口）
    max_frame_bytes: int = 65536  # 单帧最大字节数
    bind_retry_max: int = 3  # bind 失败重试次数
    bind_retry_initial_seconds: float = 1.0


def _build_mllp_config() -> MLLPConfig:
    return MLLPConfig(
        host=os.getenv("MLLP_BIND_HOST", "0.0.0.0"),
        port=int(os.getenv("MLLP_BIND_PORT", "2575")),
        max_frame_bytes=int(os.getenv("MLLP_MAX_FRAME_BYTES", "65536")),
        bind_retry_max=int(os.getenv("MLLP_BIND_RETRY_MAX", "3")),
        bind_retry_initial_seconds=float(
            os.getenv("MLLP_BIND_RETRY_INITIAL_SECONDS", "1.0")
        ),
    )


# ---------------------------------------------------------------------------
# HIS 视图只读直连（his_view.vital_drug_order）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HISConfig:
    db_url: str = ""  # HIS_DB_URL（如 postgresql://host:5432/his）
    readonly_user: str = ""  # HIS_DB_READONLY_USER
    readonly_pass: str = ""  # HIS_DB_READONLY_PASS
    view_name: str = "his_view.vital_drug_order"
    poll_interval_seconds: float = 5.0  # 心跳 / 轮询间隔
    reconnect_interval_seconds: float = 30.0  # 断线重连间隔


def _build_his_config() -> HISConfig:
    return HISConfig(
        db_url=os.getenv("HIS_DB_URL", ""),
        readonly_user=os.getenv("HIS_DB_READONLY_USER", ""),
        readonly_pass=os.getenv("HIS_DB_READONLY_PASS", ""),
        view_name=os.getenv("HIS_VIEW_NAME", "his_view.vital_drug_order"),
        poll_interval_seconds=float(os.getenv("HIS_POLL_INTERVAL_SECONDS", "5.0")),
        reconnect_interval_seconds=float(
            os.getenv("HIS_RECONNECT_INTERVAL_SECONDS", "30.0")
        ),
    )


# ---------------------------------------------------------------------------
# FHIR R4 出站（MedicationAdministration）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FHIRConfig:
    base_url: str = ""  # FHIR_BASE_URL
    token_url: str = ""  # FHIR_TOKEN_URL
    client_id: str = ""  # FHIR_CLIENT_ID
    client_secret: str = ""  # FHIR_CLIENT_SECRET
    scope: str = "fhir.write"  # OAuth2 scope
    timeout_seconds: float = 10.0  # FHIR_TIMEOUT
    token_refresh_skew_seconds: int = 60  # 过期前提前刷新的秒数
    mock_port: int = 0  # FHIR_MOCK_PORT（仅 dev 替身）


def _build_fhir_config() -> FHIRConfig:
    return FHIRConfig(
        base_url=os.getenv("FHIR_BASE_URL", ""),
        token_url=os.getenv("FHIR_TOKEN_URL", ""),
        client_id=os.getenv("FHIR_CLIENT_ID", ""),
        client_secret=os.getenv("FHIR_CLIENT_SECRET", ""),
        scope=os.getenv("FHIR_SCOPE", "fhir.write"),
        timeout_seconds=float(os.getenv("FHIR_TIMEOUT", "10.0")),
        token_refresh_skew_seconds=int(
            os.getenv("FHIR_TOKEN_REFRESH_SKEW_SECONDS", "60")
        ),
        mock_port=int(os.getenv("FHIR_MOCK_PORT", "0")),
    )


# ---------------------------------------------------------------------------
# Web（FastAPI + WebSocket）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WebConfig:
    bind_host: str = "0.0.0.0"  # BIND_HOST
    bind_port: int = 8080  # BIND_PORT
    static_dir: str = "src/icu_polypharmacy_timeline/web/static"
    db_path: str = "data/icu_polypharmacy.db"  # DB_PATH
    timeline_window_hours: int = 24
    admin_token: str = ""  # ADMIN_TOKEN


def _build_web_config() -> WebConfig:
    return WebConfig(
        bind_host=os.getenv("BIND_HOST", "0.0.0.0"),
        bind_port=int(os.getenv("BIND_PORT", "8080")),
        static_dir=os.getenv(
            "WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static"
        ),
        db_path=os.getenv("DB_PATH", "data/icu_polypharmacy.db"),
        timeline_window_hours=int(os.getenv("TIMELINE_WINDOW_HOURS", "24")),
        admin_token=os.getenv("ADMIN_TOKEN", ""),
    )


# ---------------------------------------------------------------------------
# OpenAI-compatible ModelGateway（仅 core 角色启用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenAIConfig:
    base_url: str = ""  # OPENAI_BASE_URL
    api_key: str = ""  # OPENAI_API_KEY
    model: str = "gpt-4o-mini"  # OPENAI_MODEL
    timeout_seconds: float = 15.0  # OPENAI_TIMEOUT
    use_when_available: bool = True  # False 时强制走 deterministic fallback


def _build_openai_config() -> OpenAIConfig:
    raw = os.getenv("OPENAI_USE_WHEN_AVAILABLE", "true").strip().lower()
    use_when = raw not in ("false", "0", "no", "off")
    return OpenAIConfig(
        base_url=os.getenv("OPENAI_BASE_URL", ""),
        api_key=os.getenv("OPENAI_API_KEY", ""),
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        timeout_seconds=float(os.getenv("OPENAI_TIMEOUT", "15.0")),
        use_when_available=use_when,
    )


# ---------------------------------------------------------------------------
# 顶层 Config（含全部子配置）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    mllp: MLLPConfig = field(default_factory=_build_mllp_config)
    his: HISConfig = field(default_factory=_build_his_config)
    fhir: FHIRConfig = field(default_factory=_build_fhir_config)
    web: WebConfig = field(default_factory=_build_web_config)
    openai: OpenAIConfig = field(default_factory=_build_openai_config)


_config_singleton: Optional[Config] = None


def get_config() -> Config:
    """获取当前进程内的 Config 单例。首次调用时初始化，之后返回缓存。

    ``reload_from_env()`` 已调用时返回最新值。
    """
    global _config_singleton
    if _config_singleton is None:
        _config_singleton = Config()
    return _config_singleton


def reload_from_env() -> Config:
    """强制从环境变量重读并替换单例；返回新 Config。

    用于 ``config_watcher.py`` 检测到 .env 变化时调用，亦可被测试显式刷新。
    """
    global _config_singleton
    _config_singleton = Config()
    return _config_singleton


def reset_for_tests() -> None:
    """清空单例（仅测试用）。下一次 ``get_config()`` 会重建。"""
    global _config_singleton
    _config_singleton = None


__all__ = [
    "Config",
    "MLLPConfig",
    "HISConfig",
    "FHIRConfig",
    "WebConfig",
    "OpenAIConfig",
    "get_config",
    "reload_from_env",
    "reset_for_tests",
]


# ---------------------------------------------------------------------------
# self-check（模块被直接 ``python -m icu_polypharmacy_timeline.config`` 时）
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - self-check
    cfg = get_config()
    print(f"MLLP bind: {cfg.mllp.host}:{cfg.mllp.port}")
    print(f"HIS view:  {cfg.his.view_name}")
    print(f"FHIR base: {cfg.fhir.base_url or '<unset>'}")
    print(f"Web bind:  {cfg.web.bind_host}:{cfg.web.bind_port}")
    print(f"OpenAI:    {cfg.openai.model} @ {cfg.openai.base_url or '<unset>'}")
