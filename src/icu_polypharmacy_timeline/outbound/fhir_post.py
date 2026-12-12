"""FHIR R4 MedicationAdministration 出站 POST + 失败不静默改数据。

**主路径**

1. 调 ``db._find_confirmed_by_idempotency_key(idempotency_key)`` 查
   ``confirmed_event``：若命中 → 直接返回旧 ``fhir_resource_id``，**不发 POST**。
2. 从 ``TokenCache`` 取 OAuth2 Bearer token。
3. ``POST {base_url}/MedicationAdministration``，
   ``Content-Type: application/fhir+json``，body = ``to_json(resource)``。
4. 状态机判定：
   - **2xx** → 解析响应 ``id`` 字段作 ``fhir_resource_id`` → 调
     ``db.mark_confirmed``；返回 ``fhir_resource_id``。
   - **401 / 403** → ``error_code = FHIR_AUTH_FAILED`` → 调 ``db.mark_failed``。
   - **4xx（非 401/403）** → ``error_code = FHIR_4XX`` → 调 ``db.mark_failed``。
   - **5xx** → ``error_code = FHIR_5XX`` → 调 ``db.mark_failed``；**不静默重试**。
   - **超时 / 网络错误** → ``error_code = FHIR_TIMEOUT`` → 调 ``db.mark_failed``。

**失败不静默改数据**：

- 任何非 2xx / 超时 / 网络异常 **不 raise**，统一走 ``db.mark_failed``
  写 ``failed_event``（保留 ``request_payload`` 全文 + ``http_status_code`` +
  ``error_code`` + 截断 500 字符的 ``error_body``）。
- ``mark_failed`` 内部把 ``merged_event.state`` 推到 ``WRITE_FAILED`` 并写
  ``audit_log``，调用方无需再管状态机。
- **禁止** 自动重试：重复 POST 会被服务端按 ``idempotency_key`` 拒绝，
  本端 ``confirmed_event.idempotency_key`` 唯一约束亦不允许多写。
- 401/403 触发 ``TokenCache.invalidate()``，下次 ``get_token`` 必刷新；
  但**不重发**当前请求（避免「配置错误被无限重试」）。

**凭据零硬编码**：所有凭据从 ``config.FHIRConfig`` 读入；本模块内
不出现 ``client_id`` / ``client_secret`` / ``base_url`` 的硬编码字面量。
"""
from __future__ import annotations

import asyncio
import json
from icu_polypharmacy_timeline.log import get_logger
import sqlite3
from typing import Any, Dict, Optional

import aiohttp

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.config import FHIRConfig
from icu_polypharmacy_timeline.draft.fhir_resource import to_json
from icu_polypharmacy_timeline.draft.fhir_validate import (
    FHIRValidationError,
    validate_medication_administration,
)
from icu_polypharmacy_timeline.outbound.token_cache import TokenCache

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 错误码常量
# ---------------------------------------------------------------------------


ERROR_FHIR_AUTH_FAILED: str = "FHIR_AUTH_FAILED"  # 401 / 403
ERROR_FHIR_4XX: str = "FHIR_4XX"  # 400 / 404 / 422 等
ERROR_FHIR_5XX: str = "FHIR_5XX"  # 500 / 502 / 503 / 504
ERROR_FHIR_TIMEOUT: str = "FHIR_TIMEOUT"  # asyncio.TimeoutError
ERROR_FHIR_NETWORK: str = "FHIR_NETWORK"  # aiohttp.ClientError
ERROR_FHIR_MISSING_RESOURCE_ID: str = "FHIR_MISSING_RESOURCE_ID"  # 2xx 但 body 无 id
ERROR_FHIR_VALIDATION_FAILED: str = "FHIR_VALIDATION_FAILED"  # 本地 jsonschema 校验未过


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class FHIRPostError(RuntimeError):
    """FHIR POST 出站失败。

    注意：本模块在主路径内对所有非 2xx / 超时 **不 raise**，而是落
    ``failed_event``；本异常仅在显式 ``raise_on_failure=True`` 时抛出，
    或在「POST 前发现 schema 严重错误」等罕见路径抛出。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        error_code: Optional[str] = None,
        error_body: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_body = error_body


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------


async def post_medication_administration(
    *,
    resource: Dict[str, Any],
    idempotency_key: str,
    merged_event_id: int,
    patient_id: str,
    order_id: str,
    config: FHIRConfig,
    token_cache: TokenCache,
    session: Optional[aiohttp.ClientSession] = None,
    raise_on_failure: bool = False,
) -> Dict[str, Any]:
    """POST FHIR MedicationAdministration。

    返回
    ----
    dict：含 ``status``（"confirmed" | "duplicate" | "failed"）、
    ``fhir_resource_id``（成功时非空；duplicate 时是旧 id）、``http_status_code``、
    ``error_code``（失败时非空）。

    主路径里所有非 2xx / 超时 **不 raise**（除非 ``raise_on_failure=True``）。
    """
    if not config.base_url:
        raise FHIRPostError("FHIR_BASE_URL 未配置")

    # 1) 幂等键短路：confirmed_event 已存在则直接返回旧资源 id，不发 POST
    existing_id = _find_confirmed_resource_id(idempotency_key)
    if existing_id:
        logger.info(
            "fhir_post_skipped_idempotency_key",
            extra={"idempotency_key": idempotency_key},
        )
        return {
            "status": "duplicate",
            "fhir_resource_id": existing_id,
            "http_status_code": 200,
            "error_code": None,
        }

    # 1.5) 本地 schema 校验（避免把明显错误的请求丢到服务端产生无意义 4xx）
    try:
        validate_medication_administration(resource)
    except FHIRValidationError as ve:
        # 把诊断写进 failed_event（带字段路径 + jsonschema 错误清单），
        # 推进 merged_event → WRITE_FAILED；**不发 HTTP**。
        try:
            body = to_json(resource)
        except Exception:  # pragma: no cover - 序列化失败兜底
            body = repr(resource)[:500]
        diag = ve.to_dict()
        logger.warning(
            "fhir_post_validation_failed",
            extra={
                "idempotency_key": idempotency_key,
                "field_path": ve.field_path,
                "error_count": len(ve.errors),
            },
        )
        fail_event(
            merged_event_id=merged_event_id,
            patient_id=patient_id,
            order_id=order_id,
            error_code=ERROR_FHIR_VALIDATION_FAILED,
            request_payload=body,
            http_status_code=None,
            error_body=json.dumps(diag, ensure_ascii=False)[:500],
            idempotency_key=idempotency_key,
        )
        if raise_on_failure:
            raise FHIRPostError(
                f"FHIR schema validation failed: {ve}",
                error_code=ERROR_FHIR_VALIDATION_FAILED,
                error_body=json.dumps(diag, ensure_ascii=False)[:500],
            )
        return {
            "status": "failed",
            "fhir_resource_id": None,
            "http_status_code": None,
            "error_code": ERROR_FHIR_VALIDATION_FAILED,
        }

    # 2) 取 token（自动按 expires_at - skew 提前刷新）
    access_token = await token_cache.get_token()

    # 3) 序列化资源
    body = to_json(resource)

    # 4) POST
    url = config.base_url.rstrip("/") + "/MedicationAdministration"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/fhir+json",
        "Accept": "application/fhir+json",
        "X-Idempotency-Key": idempotency_key,
    }
    timeout = aiohttp.ClientTimeout(total=config.timeout_seconds)
    sess = session
    if sess is None:
        sess = aiohttp.ClientSession()
        close_sess = True
    else:
        close_sess = False

    try:
        try:
            async with sess.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout) as resp:
                status = resp.status
                resp_text = await resp.text()
                resp_json: Optional[Dict[str, Any]] = None
                if resp_text:
                    try:
                        resp_json = json.loads(resp_text)
                    except json.JSONDecodeError:
                        resp_json = None
                if 200 <= status < 300:
                    fhir_resource_id = (resp_json or {}).get("id")
                    if not fhir_resource_id:
                        # 2xx 但服务端没回 id —— 也算失败（违反 FHIR 规范）
                        fail_event(
                            merged_event_id=merged_event_id,
                            patient_id=patient_id,
                            order_id=order_id,
                            error_code=ERROR_FHIR_MISSING_RESOURCE_ID,
                            request_payload=body,
                            http_status_code=status,
                            error_body=resp_text[:500],
                            idempotency_key=idempotency_key,
                        )
                        if raise_on_failure:
                            raise FHIRPostError(
                                "2xx response missing resource.id",
                                status_code=status,
                                error_code=ERROR_FHIR_MISSING_RESOURCE_ID,
                                error_body=resp_text[:500],
                            )
                        return {
                            "status": "failed",
                            "fhir_resource_id": None,
                            "http_status_code": status,
                            "error_code": ERROR_FHIR_MISSING_RESOURCE_ID,
                        }
                    confirm_event(
                        merged_event_id=merged_event_id,
                        patient_id=patient_id,
                        order_id=order_id,
                        fhir_resource_id=fhir_resource_id,
                        http_status_code=status,
                        request_body=body,
                        idempotency_key=idempotency_key,
                    )
                    return {
                        "status": "confirmed",
                        "fhir_resource_id": fhir_resource_id,
                        "http_status_code": status,
                        "error_code": None,
                    }
                # 非 2xx —— 分类
                if status in (401, 403):
                    error_code = ERROR_FHIR_AUTH_FAILED
                    # 配置错误：作废 token，避免下次继续用失效的；不重发
                    await token_cache.invalidate()
                elif 400 <= status < 500:
                    error_code = ERROR_FHIR_4XX
                else:  # 5xx
                    error_code = ERROR_FHIR_5XX
                fail_event(
                    merged_event_id=merged_event_id,
                    patient_id=patient_id,
                    order_id=order_id,
                    error_code=error_code,
                    request_payload=body,
                    http_status_code=status,
                    error_body=resp_text[:500],
                    idempotency_key=idempotency_key,
                )
                if raise_on_failure:
                    raise FHIRPostError(
                        f"FHIR POST failed with {status}",
                        status_code=status,
                        error_code=error_code,
                        error_body=resp_text[:500],
                    )
                return {
                    "status": "failed",
                    "fhir_resource_id": None,
                    "http_status_code": status,
                    "error_code": error_code,
                }
        except asyncio.TimeoutError:
            fail_event(
                merged_event_id=merged_event_id,
                patient_id=patient_id,
                order_id=order_id,
                error_code=ERROR_FHIR_TIMEOUT,
                request_payload=body,
                http_status_code=None,
                error_body=f"timeout after {config.timeout_seconds}s",
                idempotency_key=idempotency_key,
            )
            if raise_on_failure:
                raise FHIRPostError(
                    f"FHIR POST timeout after {config.timeout_seconds}s",
                    error_code=ERROR_FHIR_TIMEOUT,
                )
            return {
                "status": "failed",
                "fhir_resource_id": None,
                "http_status_code": None,
                "error_code": ERROR_FHIR_TIMEOUT,
            }
        except aiohttp.ClientResponseError as e:
            # aiohttp 内部 raise_for_status / resp.raise_for_status() 触发的
            # 异常（防御性：当前主路径不显式调用 raise_for_status，但若服务端
            # 在收到非 2xx 后提前关闭连接、或 aiohttp 自动校验开启时会触发）。
            # 从异常对象里取出 HTTP 状态码 + reason，按 4xx/5xx/401 分类。
            status = int(getattr(e, "status", 0) or 0)
            msg = f"{status} {getattr(e, 'message', '')}".strip()
            if status in (401, 403):
                error_code = ERROR_FHIR_AUTH_FAILED
                # 401/403 视为配置错误：作废 token，避免下次继续用失效的；不重发
                await token_cache.invalidate()
            elif 400 <= status < 500:
                error_code = ERROR_FHIR_4XX
            else:
                error_code = ERROR_FHIR_5XX
            fail_event(
                merged_event_id=merged_event_id,
                patient_id=patient_id,
                order_id=order_id,
                error_code=error_code,
                request_payload=body,
                http_status_code=status,
                error_body=msg[:500],
                idempotency_key=idempotency_key,
            )
            if raise_on_failure:
                raise FHIRPostError(
                    f"FHIR POST failed with {status}",
                    status_code=status,
                    error_code=error_code,
                    error_body=msg[:500],
                )
            return {
                "status": "failed",
                "fhir_resource_id": None,
                "http_status_code": status,
                "error_code": error_code,
            }
        except aiohttp.ClientError as e:
            fail_event(
                merged_event_id=merged_event_id,
                patient_id=patient_id,
                order_id=order_id,
                error_code=ERROR_FHIR_NETWORK,
                request_payload=body,
                http_status_code=None,
                error_body=str(e)[:500],
                idempotency_key=idempotency_key,
            )
            if raise_on_failure:
                raise FHIRPostError(
                    f"FHIR POST network error: {e}",
                    error_code=ERROR_FHIR_NETWORK,
                )
            return {
                "status": "failed",
                "fhir_resource_id": None,
                "http_status_code": None,
                "error_code": ERROR_FHIR_NETWORK,
            }
    finally:
        if close_sess:
            await sess.close()


def confirm_event(
    *,
    merged_event_id: int,
    patient_id: str,
    order_id: str,
    fhir_resource_id: str,
    http_status_code: int,
    request_body: str,
    idempotency_key: str,
    actor: str = "pharmacist",
) -> int:
    """写 confirmed_event + 推进 merged_event 到 CONFIRMED。薄包装。"""
    return db_mod.mark_confirmed(
        merged_event_id=merged_event_id,
        patient_id=patient_id,
        order_id=order_id,
        fhir_resource_id=fhir_resource_id,
        http_status_code=http_status_code,
        request_body=request_body,
        idempotency_key=idempotency_key,
        actor=actor,
    )


def fail_event(
    *,
    merged_event_id: int,
    patient_id: str,
    order_id: str,
    error_code: str,
    request_payload: str,
    http_status_code: Optional[int] = None,
    error_body: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    retry_count: int = 0,
) -> int:
    """写 failed_event + 推进 merged_event 到 WRITE_FAILED。薄包装。"""
    return db_mod.mark_failed(
        merged_event_id=merged_event_id,
        patient_id=patient_id,
        order_id=order_id,
        error_code=error_code,
        request_payload=request_payload,
        http_status_code=http_status_code,
        error_body=error_body,
        idempotency_key=idempotency_key,
        retry_count=retry_count,
    )


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _find_confirmed_resource_id(idempotency_key: str) -> Optional[str]:
    """查 ``confirmed_event.idempotency_key``；命中返回 ``fhir_resource_id``。"""
    if not idempotency_key:
        return None
    with db_mod.db_connection() as conn:
        row = conn.execute(
            "SELECT fhir_resource_id FROM confirmed_event WHERE idempotency_key = ? LIMIT 1",
            (idempotency_key,),
        ).fetchone()
    if row is None:
        return None
    val = row[0]
    return str(val) if val is not None else None


__all__ = [
    "post_medication_administration",
    "confirm_event",
    "fail_event",
    "FHIRPostError",
    "ERROR_FHIR_AUTH_FAILED",
    "ERROR_FHIR_4XX",
    "ERROR_FHIR_5XX",
    "ERROR_FHIR_TIMEOUT",
    "ERROR_FHIR_NETWORK",
    "ERROR_FHIR_MISSING_RESOURCE_ID",
    "ERROR_FHIR_VALIDATION_FAILED",
]
