"""config.py 测试：默认值 + 环境变量覆盖 + reload + 无明文凭据。

只读 ``icu_polypharmacy_timeline.config`` 公开 API。
"""

from __future__ import annotations

import os
import pytest

from icu_polypharmacy_timeline import config as cfg_mod
from icu_polypharmacy_timeline.config import (
    Config,
    MLLPConfig,
    HISConfig,
    FHIRConfig,
    WebConfig,
    OpenAIConfig,
    get_config,
    reload_from_env,
    reset_for_tests,
)


# 测试隔离：每个 case 前后清理模块内单例 + 临时环境变量
@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    reset_for_tests()
    # 清理可能干扰的环境变量（只清这些前缀，全清会破坏开发环境）
    for var in list(os.environ.keys()):
        if any(
            var.startswith(p)
            for p in ("MLLP_", "HIS_", "FHIR_", "OPENAI_", "BIND_", "DB_PATH", "ADMIN_")
        ):
            monkeypatch.delenv(var, raising=False)
    reset_for_tests()
    yield
    reset_for_tests()


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------


def test_defaults_when_no_env_vars():
    cfg = get_config()
    assert isinstance(cfg, Config)
    assert isinstance(cfg.mllp, MLLPConfig)
    assert isinstance(cfg.his, HISConfig)
    assert isinstance(cfg.fhir, FHIRConfig)
    assert isinstance(cfg.web, WebConfig)
    assert isinstance(cfg.openai, OpenAIConfig)

    # 各类默认值
    assert cfg.mllp.host == "0.0.0.0"
    assert cfg.mllp.port == 2575
    assert cfg.mllp.bind_retry_max == 3

    assert cfg.his.view_name == "his_view.vital_drug_order"
    assert cfg.his.poll_interval_seconds == 5.0
    assert cfg.his.db_url == ""  # 未配置返回空串

    assert cfg.fhir.base_url == ""
    assert cfg.fhir.client_id == ""
    assert cfg.fhir.scope == "fhir.write"
    assert cfg.fhir.token_refresh_skew_seconds == 60

    assert cfg.web.bind_host == "0.0.0.0"
    assert cfg.web.bind_port == 8080
    assert cfg.web.db_path == "data/icu_polypharmacy.db"
    assert cfg.web.timeline_window_hours == 24

    assert cfg.openai.model == "gpt-4o-mini"
    assert cfg.openai.timeout_seconds == 15.0
    assert cfg.openai.use_when_available is True


# ---------------------------------------------------------------------------
# 环境变量覆盖
# ---------------------------------------------------------------------------


def test_env_overrides_mllp(monkeypatch):
    monkeypatch.setenv("MLLP_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("MLLP_BIND_PORT", "6677")
    monkeypatch.setenv("MLLP_MAX_FRAME_BYTES", "131072")
    cfg = get_config()
    assert cfg.mllp.host == "127.0.0.1"
    assert cfg.mllp.port == 6677
    assert cfg.mllp.max_frame_bytes == 131072


def test_env_overrides_his(monkeypatch):
    monkeypatch.setenv("HIS_DB_URL", "postgresql://example:5432/his")
    monkeypatch.setenv("HIS_DB_READONLY_USER", "readonly")
    monkeypatch.setenv("HIS_DB_READONLY_PASS", "secret")
    monkeypatch.setenv("HIS_POLL_INTERVAL_SECONDS", "12.5")
    cfg = get_config()
    assert cfg.his.db_url == "postgresql://example:5432/his"
    assert cfg.his.readonly_user == "readonly"
    assert cfg.his.readonly_pass == "secret"
    assert cfg.his.poll_interval_seconds == 12.5


def test_env_overrides_fhir(monkeypatch):
    monkeypatch.setenv("FHIR_BASE_URL", "https://fhir.example.org/r4")
    monkeypatch.setenv("FHIR_CLIENT_ID", "client-xyz")
    monkeypatch.setenv("FHIR_CLIENT_SECRET", "shh")
    monkeypatch.setenv("FHIR_TIMEOUT", "3.5")
    monkeypatch.setenv("FHIR_TOKEN_REFRESH_SKEW_SECONDS", "30")
    cfg = get_config()
    assert cfg.fhir.base_url == "https://fhir.example.org/r4"
    assert cfg.fhir.client_id == "client-xyz"
    assert cfg.fhir.client_secret == "shh"
    assert cfg.fhir.timeout_seconds == 3.5
    assert cfg.fhir.token_refresh_skew_seconds == 30


def test_env_overrides_openai(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-xyz")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")
    monkeypatch.setenv("OPENAI_USE_WHEN_AVAILABLE", "false")
    cfg = get_config()
    assert cfg.openai.base_url == "https://api.example.com/v1"
    assert cfg.openai.api_key == "sk-xyz"
    assert cfg.openai.model == "gpt-4o"
    assert cfg.openai.use_when_available is False


# ---------------------------------------------------------------------------
# reload / 单例
# ---------------------------------------------------------------------------


def test_get_config_returns_singleton():
    a = get_config()
    b = get_config()
    assert a is b


def test_reload_from_env_picks_up_changes(monkeypatch):
    monkeypatch.setenv("MLLP_BIND_PORT", "1234")
    cfg1 = reload_from_env()
    assert cfg1.mllp.port == 1234

    monkeypatch.setenv("MLLP_BIND_PORT", "5678")
    cfg2 = reload_from_env()
    assert cfg2 is get_config()
    assert cfg2.mllp.port == 5678


def test_config_is_frozen(monkeypatch):
    cfg = get_config()
    with pytest.raises((AttributeError, Exception)):
        # frozen dataclass 不允许赋值
        cfg.mllp = MLLPConfig()  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 异常路径
# ---------------------------------------------------------------------------


def test_invalid_int_env_var_raises(monkeypatch):
    monkeypatch.setenv("MLLP_BIND_PORT", "not-a-number")
    with pytest.raises(ValueError):
        get_config()


# ---------------------------------------------------------------------------
# 源码内无明文凭据（除环境变量名引用外）
# ---------------------------------------------------------------------------


def test_no_hardcoded_credentials_in_config_py():
    import inspect
    from pathlib import Path

    src = Path(inspect.getsourcefile(cfg_mod)).read_text(encoding="utf-8")

    # 允许出现的「密码」相关 token：仅作为环境变量名（如 "HIS_DB_READONLY_PASS"）
    suspicious = []
    for token in ("password=", "api_key=", "secret="):
        for line in src.splitlines():
            stripped = line.strip()
            if token in stripped and "os.getenv" in line:
                continue  # 通过环境变量读取是允许的
            if token in stripped and "env.example" in line:
                continue  # 自动写入的 .env.example 文件
            if token in stripped:
                suspicious.append(stripped)
    assert suspicious == [], f"可能的明文凭据: {suspicious}"


def test_env_example_lists_all_required_vars():
    from pathlib import Path

    # .env.example 位于项目根（与 README.md/requirements.txt 同级），不在 src 内
    env = Path(cfg_mod.__file__).resolve().parent.parent.parent / ".env.example"
    assert env.exists(), ".env.example 缺失"
    text = env.read_text(encoding="utf-8")
    required = [
        "MLLP_BIND_HOST",
        "MLLP_BIND_PORT",
        "HIS_DB_URL",
        "HIS_DB_READONLY_USER",
        "HIS_DB_READONLY_PASS",
        "FHIR_BASE_URL",
        "FHIR_TOKEN_URL",
        "FHIR_CLIENT_ID",
        "FHIR_CLIENT_SECRET",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "ADMIN_TOKEN",
        "BIND_HOST",
        "BIND_PORT",
        "DB_PATH",
    ]
    for var in required:
        assert var in text, f"缺少环境变量声明: {var}"
