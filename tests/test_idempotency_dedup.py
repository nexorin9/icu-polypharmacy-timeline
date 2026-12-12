"""幂等键去重深度测试：FHIR POST 层的 ``X-Idempotency-Key`` 短路。

覆盖 ``fhir_post.post_medication_administration`` 在 ``confirmed_event``
已有 ``idempotency_key`` 行时的去重行为：

1. ``test_duplicate_idempotency_key_returns_existing``：同一 key 第一次
   POST 成功 → ``confirmed_event`` 落 1 行；第二次 POST 同 key **不发 HTTP**，
   直接返回 ``status='duplicate'`` + 旧 ``fhir_resource_id``。
2. ``test_duplicate_after_failed_retry_does_not_short_circuit``：第一次
   POST 5xx → ``failed_event`` 落 1 行（**不是** ``confirmed_event``）；
   第二次 POST 同 key **不会** 短路（因为 ``_find_confirmed_resource_id``
   只查 ``confirmed_event``），会重新发 HTTP；若重试成功，则 ``confirmed_event``
   落 1 行（之前的那次 5xx 不被「消费」）。

本文件不依赖 ``test_fhir_post.py`` 的 helper（避免跨测试文件耦合）；
本地服务器、临时 DB、合并事件、幂等键等均自包含。
"""
from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import pytest
import pytest_asyncio

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.db import init_db
from icu_polypharmacy_timeline.outbound.fhir_post import (
    ERROR_FHIR_5XX,
    post_medication_administration,
)
from icu_polypharmacy_timeline.outbound.token_cache import (
    DEFAULT_OAUTH_SCOPE,
    TokenCache,
)


# ---------------------------------------------------------------------------
# 本地 FHIR + OAuth2 aiohttp 服务器（先 5xx 后 2xx 的「先失败后成功」场景）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LocalFhirServer:
    """FHIR + OAuth2 端点；通过 ``scenario`` 控制 POST 行为。

    - ``ok``：始终 2xx，返回 ``id="ma-<seq>"``
    - ``server_5xx``：始终 500
    - ``fail_first_then_ok``：第一次 POST 500，后续 2xx
    """

    def __init__(self, *, scenario: str = "ok", expires_in: int = 3600) -> None:
        self.scenario = scenario
        self.expires_in = expires_in
        self.post_calls: List[Dict[str, Any]] = []
        self.token_calls: List[Dict[str, Any]] = []
        self._seq: int = 0
        self._fail_next_post: bool = True  # for fail_first_then_ok
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None
        self.base_url: str = ""
        self.token_url: str = ""

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/token", self._handle_token)
        app.router.add_post("/MedicationAdministration", self._handle_post)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        port = _free_port()
        self._site = web.TCPSite(self._runner, "127.0.0.1", port)
        await self._site.start()
        self.base_url = f"http://127.0.0.1:{port}"
        self.token_url = f"{self.base_url}/token"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_token(self, request):
        from aiohttp import web

        form = dict(await request.post())
        self.token_calls.append({"form": dict(form)})
        return web.json_response(
            {
                "access_token": f"tok-{len(self.token_calls)}",
                "expires_in": self.expires_in,
                "token_type": "Bearer",
                "scope": form.get("scope", DEFAULT_OAUTH_SCOPE),
            }
        )

    async def _handle_post(self, request):
        from aiohttp import web

        body = await request.text()
        headers = dict(request.headers)
        self._seq += 1
        self.post_calls.append(
            {"body": body, "headers": headers, "seq": self._seq}
        )

        if self.scenario == "server_5xx":
            return web.json_response(
                {
                    "resourceType": "OperationOutcome",
                    "issue": [{"severity": "error"}],
                },
                status=500,
            )

        if self.scenario == "fail_first_then_ok" and self._fail_next_post:
            self._fail_next_post = False
            return web.json_response(
                {
                    "resourceType": "OperationOutcome",
                    "issue": [{"severity": "error"}],
                },
                status=500,
            )

        # ok
        return web.json_response(
            {
                "resourceType": "MedicationAdministration",
                "id": f"ma-{self._seq}",
                "status": "completed",
            },
            status=201,
        )


# ---------------------------------------------------------------------------
# Fixture：临时 DB
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> str:
    p = str(tmp_path / "icu_test.db")
    db_mod._pool = None
    init_db(p)
    yield p
    if db_mod._pool is not None:
        db_mod._pool.close_all()
        db_mod._pool = None
    try:
        Path(p).unlink()
    except FileNotFoundError:
        pass


def _make_merged_event(
    tmp_db_path: str, *, patient_id: str, order_id: str
) -> int:
    """在 merged_event 表里塞一行，返回 rowid。"""
    from icu_polypharmacy_timeline.db import upsert_merged_event, STATE_MERGED

    rid = upsert_merged_event(
        patient_id=patient_id,
        order_id=order_id,
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T08:00:01Z",
        effective_at="2026-10-16T08:00:00Z",
        drug_code_atc="C01CA04",
        drug_name="多巴胺",
        dose_value=5.0,
        dose_unit="mg/h",
        route_code="IV",
        prev_effective_at=None,
        prev_dose_value=None,
        time_delta_min=None,
        dose_delta_pct=None,
        alert=False,
        alert_reason=None,
        validation_status="ok",
        state=STATE_MERGED,
    )
    return int(rid)


def _sample_resource() -> Dict[str, Any]:
    return {
        "resourceType": "MedicationAdministration",
        "id": None,
        "status": "completed",
        "medicationCodeableConcept": {
            "coding": [
                {
                    "system": "http://www.whocc.no/atc",
                    "code": "C01CA04",
                    "display": "多巴胺",
                }
            ]
        },
        "subject": {"reference": "Patient/P-001"},
        "effectiveDateTime": "2026-10-16T08:00:00Z",
        "dosage": {
            "dose": {"value": 5.0, "unit": "mg/h"},
            "doseUnit": {"coding": [{"code": "mg/h"}]},
            "route": {"coding": [{"code": "IV"}]},
        },
        "request": {"reference": "MedicationRequest/ORD-001"},
    }


def _sample_idempotency_key() -> str:
    return "0123456789abcdef0123456789abcdef"


def _build_config(server: _LocalFhirServer, **overrides: Any) -> Any:
    base = dict(
        base_url=server.base_url,
        token_url=server.token_url,
        client_id="test-client-id",
        client_secret="test-client-secret",
        scope=DEFAULT_OAUTH_SCOPE,
        timeout_seconds=2.0,
        token_refresh_skew_seconds=60,
    )
    base.update(overrides)
    from icu_polypharmacy_timeline.config import FHIRConfig
    return FHIRConfig(**base)


# ---------------------------------------------------------------------------
# 1) 同 idempotency_key 二次 POST → 短路返回旧 fhir_resource_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_idempotency_key_returns_existing(
    tmp_db_path: str,
) -> None:
    """首次 POST 2xx 落 confirmed_event；二次同 key POST 直接 short-circuit。

    关键断言：
    - 二次 POST 返回 ``status='duplicate'``，``fhir_resource_id`` 与首次一致
    - 二次 **没发** HTTP（``len(server.post_calls) == 1``）
    - ``confirmed_event`` 表里同 key 只 1 行（不写重复行）
    """
    server = _LocalFhirServer(scenario="ok")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            me_id_1 = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            me_id_2 = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-002"
            )
            idem = _sample_idempotency_key()

            # 第一次：成功落 confirmed_event + 推 merged_event → CONFIRMED
            r1 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=me_id_1,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert r1["status"] == "confirmed"
            assert r1["fhir_resource_id"] == "ma-1"
            assert r1["http_status_code"] == 201
            assert len(server.post_calls) == 1

            # 第二次：同 key + 不同的 merged_event_id → 短路
            r2 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=me_id_2,
                patient_id="P-001",
                order_id="ORD-002",
                config=config,
                token_cache=cache,
            )
            assert r2["status"] == "duplicate"
            assert r2["fhir_resource_id"] == "ma-1"  # 旧的 id
            assert r2["http_status_code"] == 200
            assert r2["error_code"] is None

            # 关键：第二次没发 HTTP，token 也没重拉
            assert len(server.post_calls) == 1
            assert len(server.token_calls) == 1

            # confirmed_event 只有 1 行（与首次对应）
            with db_mod.db_connection() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM confirmed_event WHERE idempotency_key = ?",
                    (idem,),
                ).fetchone()[0]
                assert count == 1
                # failed_event 没新增
                failed_count = conn.execute(
                    "SELECT COUNT(*) FROM failed_event WHERE idempotency_key = ?",
                    (idem,),
                ).fetchone()[0]
                assert failed_count == 0
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 2) 失败后重试：first → failed_event；second → 不短路，重发 HTTP，
#    若第二次成功则 confirmed_event 落 1 行
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_after_failed_retry_does_not_short_circuit(
    tmp_db_path: str,
) -> None:
    """首次 5xx → failed_event（**不**写 confirmed_event）；二次同 key 不短路。

    关键断言（与 task 标题命名不同 —— 实际行为更精确）：
    - 第一次 POST 5xx → ``failed_event`` 1 行，``error_code='FHIR_5XX'``，
      ``merged_event.state='WRITE_FAILED'``。
    - 第二次 POST 同 key → 因 ``confirmed_event`` 没该 key，**不**短路；
      重新发 HTTP 拿到 2xx → ``confirmed_event`` 1 行（用同一个 fhir_resource_id
      ``ma-2``，因为服务端计数器 ``_seq`` 已被首次 POST 推到 1）。
    - 净效果：2 次 HTTP 调用、``failed_event`` 1 行 + ``confirmed_event`` 1 行。
    """
    server = _LocalFhirServer(scenario="fail_first_then_ok")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            me_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            idem = _sample_idempotency_key()

            # 第一次：5xx → failed_event
            r1 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=me_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert r1["status"] == "failed"
            assert r1["http_status_code"] == 500
            assert r1["error_code"] == ERROR_FHIR_5XX
            assert len(server.post_calls) == 1

            # 第一次写入的失败行
            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code, idempotency_key, state "
                    "FROM failed_event WHERE merged_event_id = ?",
                    (me_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_5XX
                assert f_row[1] == 500
                assert f_row[2] == idem
                assert f_row[3] == "WRITE_FAILED"
                # confirmed_event **无**该 key
                c_count = conn.execute(
                    "SELECT COUNT(*) FROM confirmed_event WHERE idempotency_key = ?",
                    (idem,),
                ).fetchone()[0]
                assert c_count == 0

            # 第二次：同 key → 因 confirmed_event 无该 key，必须重发 HTTP
            r2 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=me_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            # 第二次成功（服务端 fail_first_then_ok 已切换到 ok）
            assert r2["status"] == "confirmed"
            assert r2["fhir_resource_id"] == "ma-2"
            assert r2["http_status_code"] == 201

            # 关键：第二次真的发 HTTP 了（post_calls 从 1 涨到 2）
            assert len(server.post_calls) == 2

            # 最终状态：failed_event 1 行 + confirmed_event 1 行
            with db_mod.db_connection() as conn:
                c_row = conn.execute(
                    "SELECT fhir_resource_id, http_status_code, idempotency_key, state "
                    "FROM confirmed_event WHERE merged_event_id = ?",
                    (me_id,),
                ).fetchone()
                assert c_row is not None
                assert c_row[0] == "ma-2"
                assert c_row[1] == 201
                assert c_row[2] == idem
                assert c_row[3] == "CONFIRMED"

                # failed_event 仍只有首次那 1 行
                f_count = conn.execute(
                    "SELECT COUNT(*) FROM failed_event WHERE merged_event_id = ?",
                    (me_id,),
                ).fetchone()[0]
                assert f_count == 1

                # merged_event.state 被二次回写推到 CONFIRMED
                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (me_id,)
                ).fetchone()[0]
                assert m_state == "CONFIRMED"
        finally:
            await cache.close()
    finally:
        await server.stop()
