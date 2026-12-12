"""CSV / JSON 24h 时间轴导出端点。

路由
----

- ``GET /timeline/{patient_id}/export.csv``  —— 24h merged_event CSV
  （UTF-8 BOM + 中文别名表头，Excel 双击直接可读）
- ``GET /timeline/{patient_id}/export.json`` —— 24h merged_event 结构化 JSON
  （含 patient_id / window_hours / exported_at / rows 四字段）

设计纪律
--------

- 严格复用 ``db.get_merged_timeline()`` —— **不直接 SQL**，避免与 24h 窗口
  口径漂移；窗口时长由 ``cfg.web.timeline_window_hours`` 决定，调用方可
  通过 env 覆盖。
- 表头使用「中文别名 + 字段名」双列：临床药师打开 Excel 能一眼看懂，
  工程师 / 脚本消费方仍可按字段名（第二列）解析。
- 编码用 ``utf-8-sig``（带 BOM），兼容 Excel for Windows 在 GBK 系统下
  打开 CSV 中文不乱码。
- 响应头强制 ``Content-Disposition: attachment``，浏览器走「下载」流程；
  文件名带 UTC 时间戳，便于归档。
- 时间窗口口径与 ``/timeline/{patient_id}`` **完全一致**（同一 SQL）。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Path as PathParam, Response
from fastapi.responses import JSONResponse

from ..config import get_config
from ..db import get_merged_timeline

router = APIRouter()


# ---------------------------------------------------------------------------
# CSV / JSON 构造（纯函数；可被 CLI / 测试直接复用）
# ---------------------------------------------------------------------------


# 8 列严格必填 —— 与 task.json 描述列顺序一致：
# 给药时刻 / ATC 编码 / 剂量值 / 剂量单位 / 给药途径 / 来源 / 警示 / 状态
# 「字段名」列保留英文字段名，方便脚本与 ETL 消费。
_CSV_COLUMNS: list[tuple[str, str]] = [
    ("给药时刻", "effective_at"),
    ("ATC编码", "drug_code_atc"),
    ("剂量值", "dose_value"),
    ("剂量单位", "dose_unit"),
    ("给药途径", "route_code"),
    ("来源", "source_type"),
    ("警示", "alert"),
    ("状态", "state"),
    ("顺序号", "sequence_no"),
    ("医嘱号", "order_id"),
    ("到达时刻", "arrival_at"),
    ("药品名", "drug_name"),
    ("上次给药时刻", "prev_effective_at"),
    ("上次剂量值", "prev_dose_value"),
    ("时间间隔(分钟)", "time_delta_min"),
    ("剂量变化(%)", "dose_delta_pct"),
    ("警示原因", "alert_reason"),
    ("校验状态", "validation_status"),
]


def _coerce_csv_cell(value: Any) -> str:
    """把任意字段值转成 CSV 单元格字符串。

    - None / 空字符串 → 空 cell（便于 Excel 区分「缺字段」与「值 0」）
    - 浮点 → 直接 str()，不去精度（剂量等数字留给阅读者自己四舍五入）
    - bytes → utf-8 解码（防止 OOB 字段误传 bytes）
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace")
        except Exception:
            return ""
    if isinstance(value, float):
        # 0.0 / 0 写 0（不要写成 0.0），其它保留 str()
        if value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, int):
        return str(value)
    return str(value)


def export_csv(
    patient_id: str,
    *,
    db_path: Optional[str] = None,
    hours: Optional[int] = None,
) -> bytes:
    """把 patient 过去 N 小时 merged_event 序列化为 CSV bytes。

    - 第一字节是 ``\\ufeff``（UTF-8 BOM），Excel 双击中文不乱码
    - 表头：「中文别名,字段名」双列（让临床与脚本都能用）
    - 行顺序：与 ``get_merged_timeline`` 一致（effective_at ASC, sequence_no ASC）
    - 字段为空：留空 cell（不用 N/A、不用 None）

    Returns
    -------
    bytes
        含 BOM 的 UTF-8 CSV 字节串。
    """
    cfg = get_config().web
    window = hours if hours is not None else cfg.timeline_window_hours

    rows = get_merged_timeline(patient_id, hours=window, db_path=db_path)

    # 用 StringIO 走 csv 模块 —— 处理引号转义 / 逗号 / 换行
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    # 表头：第一列中文别名，第二列字段名（脚本可按字段名解析）
    writer.writerow([zh for zh, _en in _CSV_COLUMNS])
    for row in rows:
        writer.writerow(
            [_coerce_csv_cell(row.get(_en)) for _zh, _en in _CSV_COLUMNS]
        )

    text = buf.getvalue()
    # utf-8-sig 自带 BOM；Excel 在 GBK / Windows-936 环境下也能正确识别 UTF-8
    return ("﻿" + text).encode("utf-8")


def export_json(
    patient_id: str,
    *,
    db_path: Optional[str] = None,
    hours: Optional[int] = None,
) -> dict[str, Any]:
    """返回结构化 JSON 字典（供 ``Response(content=json.dumps(...))`` 用）。

    Schema（固定四字段）：

    - ``patient_id``    : str   —— 路由参数
    - ``window_hours``  : int   —— 实际窗口（与请求一致）
    - ``exported_at``   : str   —— UTC ISO 8601 时间戳
    - ``rows``          : list  —— merged_event 行（与 /timeline 同源 SQL）
    """
    cfg = get_config().web
    window = hours if hours is not None else cfg.timeline_window_hours

    rows = get_merged_timeline(patient_id, hours=window, db_path=db_path)
    return {
        "patient_id": patient_id,
        "window_hours": window,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
    }


def _export_filename(patient_id: str, ext: str) -> str:
    """生成 ``timeline-{patient_id}-{yyyymmddTHHMMSSZ}.{ext}`` 形式文件名。"""
    safe_pid = "".join(c for c in patient_id if c.isalnum() or c in ("-", "_"))
    if not safe_pid:
        safe_pid = "patient"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"timeline-{safe_pid}-{ts}.{ext}"


# ---------------------------------------------------------------------------
# FastAPI 路由
# ---------------------------------------------------------------------------

# 路径里带 .csv / .json —— FastAPI 默认会按 static 优先级冲突。
# 解决：把 .csv / .json 当成「完整 path」的最后一段（中间用 :path 转换）
# 这里因为 .csv / .json 是固定后缀且 patient_id 不含 /，用 {patient_id:path}
# 太宽松；改为显式两段路由：先匹配 /timeline/{id}/export.csv /export.json。
# 实际上 FastAPI 允许路径里有字面 .，且不与 mount 的 /static 冲突（static
# 在 /static/*，本路由在 /timeline/*），直接注册即可。


@router.get(
    "/timeline/{patient_id}/export.csv",
    include_in_schema=False,
)
def export_csv_endpoint(
    patient_id: str = PathParam(..., min_length=1, max_length=64),
) -> Response:
    """24h CSV 导出（含 BOM、Content-Disposition: attachment）。"""
    try:
        body = export_csv(patient_id)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc
    filename = _export_filename(patient_id, "csv")
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Window-Hours": str(get_config().web.timeline_window_hours),
        },
    )


@router.get(
    "/timeline/{patient_id}/export.json",
    include_in_schema=False,
)
def export_json_endpoint(
    patient_id: str = PathParam(..., min_length=1, max_length=64),
) -> Response:
    """24h JSON 导出（结构化 + Content-Disposition: attachment）。"""
    try:
        payload = export_json(patient_id)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc
    body = json.dumps(payload, ensure_ascii=False, default=str)
    filename = _export_filename(patient_id, "json")
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Window-Hours": str(payload["window_hours"]),
        },
    )


__all__ = [
    "export_csv",
    "export_json",
    "router",
    "_export_filename",
    "_CSV_COLUMNS",
]


# ---------------------------------------------------------------------------
# self-check（命令行手测）
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - dev only
    import sys

    pid = sys.argv[1] if len(sys.argv) > 1 else "ICU-001"
    print(f"# CSV for {pid}:")
    sys.stdout.buffer.write(export_csv(pid))
    print()
    print(f"# JSON for {pid}:")
    print(json.dumps(export_json(pid), ensure_ascii=False, default=str))
