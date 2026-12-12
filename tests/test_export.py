"""CSV / JSON 24h 时间轴导出端点单测。

覆盖：
- ``test_csv_export_has_required_columns`` —— CSV 表头必含 8 列中文别名 + 字段名
- ``test_json_export_structure``         —— JSON 顶层 4 字段 + rows 非 list 报错
- ``test_24h_window_boundary``           —— 24h 窗口严格（24h59m 之外不出，< 24h 内必出）
- ``test_utf8_bom_for_excel``            —— 首字节 ``\\ufeff`` 且能 utf-8-sig 正确解码
- ``test_content_disposition_attachment``—— Content-Disposition: attachment + filename

不在本测覆盖：
- 真实 FHIR POST 外发（其它任务）
- 真实 HL7 流入 / HIS 直连（其它任务）
- 模型调用（其它任务）
"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件，避免污染真实 data/ 目录
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_export_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import config as cfg_mod
from icu_polypharmacy_timeline import db
from icu_polypharmacy_timeline.merge.align import merge_sources, persist_merged
from icu_polypharmacy_timeline.web.export import (
    _CSV_COLUMNS,
    _export_filename,
    export_csv,
    export_json,
)
from icu_polypharmacy_timeline.web.server import create_app


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一个干净的 db。"""
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    cfg_mod.reset_for_tests()
    db._reset_for_tests(_TMP_DB.name)
    db.init_db(db_path=_TMP_DB.name)
    yield
    db._reset_for_tests(_TMP_DB.name)


@pytest.fixture
def client() -> TestClient:
    app = create_app(db_path=_TMP_DB.name)
    return TestClient(app)


def _seed_merged_event(
    patient_id: str = "ICU-001",
    order_id: str = "ORD-1",
    *,
    drug_name: str = "Dopamine",
    atc: str = "C01CA04",
    dose: float = 5.0,
    unit: str = "mg/kg/min",
    route: str = "IV",
    source: str = "HL7",
    effective_at: str | None = None,
) -> int:
    """种一条 merged_event 进去，返回 row id。"""
    effective = effective_at or datetime.now(timezone.utc).isoformat()
    hl7 = [
        {
            "patient_id": patient_id,
            "order_id": order_id,
            "effective_at": effective,
            "drug_code_atc": atc,
            "drug_name": drug_name,
            "dose_value": dose,
            "dose_unit": unit,
            "route_code": route,
            "source_type": source,
        }
    ]
    df = merge_sources(hl7, [])
    return persist_merged(df)[0]


# ---------------------------------------------------------------------------
# 列名 / 表头
# ---------------------------------------------------------------------------


def test_csv_export_has_required_columns(client: TestClient) -> None:
    """GET /timeline/ICU-001/export.csv 表头必含 8 列中文别名 + 字段名。"""
    _seed_merged_event("ICU-001")

    r = client.get("/timeline/ICU-001/export.csv")
    assert r.status_code == 200

    # 用 utf-8-sig 解码（BOM 自动剥掉）
    text = r.content.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    header = next(reader)

    # 8 列严格必填（task.json 描述列）
    required_zh = {"给药时刻", "ATC编码", "剂量值", "剂量单位", "给药途径", "来源", "警示", "状态"}
    seen_zh = set(header)
    missing = required_zh - seen_zh
    assert not missing, f"CSV 表头缺列：{missing}；实际={header}"

    # 表头长度应等于 _CSV_COLUMNS 的长度（确保一一对齐）
    assert len(header) == len(_CSV_COLUMNS), (
        f"表头列数={len(header)}，期望={len(_CSV_COLUMNS)}；header={header}"
    )

    # 数据行：第 1 行 = Dopamine 5 mg/kg/min IV HL7
    rows = list(reader)
    assert len(rows) == 1
    assert rows[0][0]  # effective_at 非空
    assert rows[0][1] == "C01CA04"  # ATC
    assert rows[0][2] == "5"        # dose（int 显示，因为 5.0 is_integer）
    assert rows[0][3] == "mg/kg/min"
    assert rows[0][4] == "IV"
    assert rows[0][5] == "HL7"


# ---------------------------------------------------------------------------
# JSON 结构
# ---------------------------------------------------------------------------


def test_json_export_structure(client: TestClient) -> None:
    """GET /timeline/ICU-001/export.json 顶层 4 字段（patient_id / window_hours / exported_at / rows）。"""
    _seed_merged_event("ICU-001")
    _seed_merged_event("ICU-001", order_id="ORD-2", drug_name="Norepinephrine", atc="C01CA03")

    r = client.get("/timeline/ICU-001/export.json")
    assert r.status_code == 200
    data = r.json()

    # 顶层 4 字段
    for k in ("patient_id", "window_hours", "exported_at", "rows"):
        assert k in data, f"JSON 顶层缺字段：{k}"

    assert data["patient_id"] == "ICU-001"
    assert data["window_hours"] == 24
    assert isinstance(data["exported_at"], str)
    assert data["exported_at"].endswith("+00:00") or "Z" in data["exported_at"]
    assert isinstance(data["rows"], list)
    assert len(data["rows"]) == 2

    # 第一行应当有 drug_name 字段（与 SQL 输出一致）
    names = {row["drug_name"] for row in data["rows"]}
    assert "Dopamine" in names
    assert "Norepinephrine" in names

    # 函数式 export_json() 也应直接可用
    direct = export_json("ICU-001", db_path=_TMP_DB.name)
    assert direct["patient_id"] == "ICU-001"
    assert direct["window_hours"] == 24
    assert isinstance(direct["rows"], list)


# ---------------------------------------------------------------------------
# 24h 窗口边界
# ---------------------------------------------------------------------------


def test_24h_window_boundary(client: TestClient) -> None:
    """24h 窗口：23h59m 内必出，25h 之外必出。"""
    now = datetime.now(timezone.utc)
    in_window = (now - timedelta(hours=23, minutes=59)).isoformat()
    out_window = (now - timedelta(hours=25)).isoformat()

    _seed_merged_event("ICU-BND", order_id="ORD-IN", effective_at=in_window)
    _seed_merged_event("ICU-BND", order_id="ORD-OUT", effective_at=out_window)

    r = client.get("/timeline/ICU-BND/export.json")
    assert r.status_code == 200
    rows = r.json()["rows"]
    order_ids = {row["order_id"] for row in rows}
    assert "ORD-IN" in order_ids, "窗口内的行必须导出"
    assert "ORD-OUT" not in order_ids, "窗口外的行不得导出"


# ---------------------------------------------------------------------------
# UTF-8 BOM（兼容 Excel）
# ---------------------------------------------------------------------------


def test_utf8_bom_for_excel(client: TestClient) -> None:
    """CSV 首字节必须是 ``\\xef\\xbb\\xbf``（UTF-8 BOM），utf-8-sig 正确解码。"""
    _seed_merged_event("ICU-001")

    r = client.get("/timeline/ICU-001/export.csv")
    assert r.status_code == 200
    raw = r.content

    # 首三字节 = UTF-8 BOM
    assert raw[:3] == b"\xef\xbb\xbf", f"缺 BOM；首三字节={raw[:3]!r}"

    # 用 utf-8-sig 正确解码（Excel 双击会按 BOM 自动识别 UTF-8）
    text = raw.decode("utf-8-sig")
    assert "给药时刻" in text  # 中文不乱码
    assert "Dopamine" in text

    # media_type 应声明 utf-8
    assert r.headers["content-type"].startswith("text/csv")
    assert "utf-8" in r.headers["content-type"].lower()

    # 函数式 export_csv() 也应带 BOM
    direct = export_csv("ICU-001", db_path=_TMP_DB.name)
    assert direct[:3] == b"\xef\xbb\xbf"


# ---------------------------------------------------------------------------
# Content-Disposition: attachment
# ---------------------------------------------------------------------------


def test_content_disposition_attachment(client: TestClient) -> None:
    """Content-Disposition 必须是 attachment + filename 含 patient_id 与时间戳。"""
    _seed_merged_event("ICU-EXPORT")

    r_csv = client.get("/timeline/ICU-EXPORT/export.csv")
    assert r_csv.status_code == 200
    cd = r_csv.headers.get("content-disposition", "")
    assert cd.startswith("attachment;"), f"Content-Disposition 应为 attachment，实际={cd!r}"
    assert "filename=" in cd
    # 文件名应含 patient_id（清字符过滤后）
    assert "ICU-EXPORT" in cd
    # 扩展名
    assert ".csv" in cd.lower()

    r_json = client.get("/timeline/ICU-EXPORT/export.json")
    assert r_json.status_code == 200
    cd2 = r_json.headers.get("content-disposition", "")
    assert cd2.startswith("attachment;")
    assert "ICU-EXPORT" in cd2
    assert ".json" in cd2.lower()

    # 自定义工具函数也应给出可下载文件名
    fn = _export_filename("ICU-EXPORT", "csv")
    assert fn.startswith("timeline-ICU-EXPORT-")
    assert fn.endswith(".csv")

    # 不合规 patient_id（仅特殊字符）应回退到 "patient"
    fn_safe = _export_filename("@@@", "json")
    assert fn_safe.startswith("timeline-patient-")
    assert fn_safe.endswith(".json")
