"""HL7 v2 over MLLP 入站解析与服务端测试。

覆盖（按 task 5 steps）：

- ``test_parse_omi_z73_sample``         OMI^Z73（实验室观察）解析
- ``test_parse_ras_o17_sample``         RAS^O17（给药管理）解析
- ``test_parse_oru_r40_sample``         ORU^R40（观察结果）解析
- ``test_ack_correlation_by_control_id`` ACK 通过 MSH-10 关联
- ``test_section_split_normalizes_segment_names`` 段切分 + 归一化
- ``test_malformed_message_does_not_silently_drop`` 解析失败不静默

外加：

- ``test_mllp_server_round_trip``         服务端起停 + 收发
- ``test_mllp_frame_encode_decode``       MLLP 帧字节级封装
- ``test_parsed_to_event_dict``           ParsedHL7Message → db 入参
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

# 让 src/ 可导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from icu_polypharmacy_timeline.ingest.mllp import (  # noqa: E402
    MLLPFrame,
    MLLP_START,
    MLLP_END,
    MLLPServer,
    ParsedHL7Message,
    build_ack,
    normalize_segment_name,
    parse_hl7_message,
    split_sections,
    start_mllp_server,
    stop_mllp_server,
)


# ---------------------------------------------------------------------------
# 样例 HL7 报文（脱敏 —— 不含真实患者/订单）
# ---------------------------------------------------------------------------

RAS_O17_SAMPLE = (
    "MSH|^~\\&|PHARM|HOSP|RCV|HOSP|20261016093000||RAS^O17|RAS00001|P|2.5\r"
    "PID|1||PT-ICU-001^^^HOSP^MR||测试^A^B\r"
    "ORC|NW|ORDER-ICU-0001|||||1^once\r"
    "RXE|C01G079NORE^Norepinephrine^TST|5.5|mg\r"
    "RXR|IV^Intravenous^HL70162\r"
    "RXA|0|1|20261016093000||5.5|mg|20261016093500||Norepinephrine drip"
)

OMI_Z73_SAMPLE = (
    "MSH|^~\\&|LAB|HOSP|RCV|HOSP|20261016100000||OMI^Z73|OMI00001|P|2.5\r"
    "PID|1||PT-ICU-002^^^HOSP^MR\r"
    "OBR|1|ORDER-ICU-0002||LAB-PANEL^综合代谢\r"
    "OBX|1|NM|AT-CARDOSE^DOSE Card^NOR|7.5|ug/kg/min|||||F\r"
    "OBX|2|ST|ROUTE^Route^NOR|IV||||||F\r"
)

ORU_R40_SAMPLE = (
    "MSH|^~\\&|OBS|HOSP|RCV|HOSP|20261016103000||ORU^R40|ORU00001|P|2.5\r"
    "PID|1||PT-ICU-003^^^HOSP^MR\r"
    "OBR|1|ORDER-ICU-0003||VITAL^生命体征\r"
    "OBX|1|NM|AT-DOSE^DOSE^NOR|8.5|mg|||||F\r"
)

# 故意构造的坏报文
MALFORMED_NO_MSH = "PID|1||PT-ICU-099^^^HOSP^MR\r"
EMPTY_MSG = ""


# ---------------------------------------------------------------------------
# 1) parse_omi_z73_sample
# ---------------------------------------------------------------------------


def test_parse_omi_z73_sample():
    p = parse_hl7_message(OMI_Z73_SAMPLE)
    assert p.parsing_failed is False
    assert p.message_type == "OMI^Z73"
    assert p.control_id == "OMI00001"
    assert p.patient_id == "PT-ICU-002"
    assert p.order_id == "ORDER-ICU-0002"
    assert p.drug_code_atc == "AT-CARDOSE"   # 取 OBX-3 CE 第一个组件
    assert p.dose_value == 7.5
    assert p.dose_unit == "ug/kg/min"
    assert p.route_code == "IV"


# ---------------------------------------------------------------------------
# 2) parse_ras_o17_sample
# ---------------------------------------------------------------------------


def test_parse_ras_o17_sample():
    p = parse_hl7_message(RAS_O17_SAMPLE)
    assert p.parsing_failed is False
    assert p.message_type == "RAS^O17"
    assert p.control_id == "RAS00001"
    assert p.patient_id == "PT-ICU-001"
    assert p.order_id == "ORDER-ICU-0001"
    assert p.drug_code_atc == "C01G079NORE"   # RXA-2 第一个组件
    assert p.drug_name is not None and "Norepinephrine" in p.drug_name
    assert p.dose_value == 5.5
    assert p.dose_unit == "mg"
    assert p.route_code == "IV"
    # RXA-7 时间 → ISO 8601
    assert p.effective_at is not None
    assert p.effective_at.startswith("2026-10-16T09:30:00")


# ---------------------------------------------------------------------------
# 3) parse_oru_r40_sample
# ---------------------------------------------------------------------------


def test_parse_oru_r40_sample():
    p = parse_hl7_message(ORU_R40_SAMPLE)
    assert p.parsing_failed is False
    assert p.message_type == "ORU^R40"
    assert p.control_id == "ORU00001"
    assert p.patient_id == "PT-ICU-003"
    assert p.order_id == "ORDER-ICU-0003"
    assert p.drug_code_atc == "AT-DOSE"
    assert p.dose_value == 8.5
    assert p.dose_unit == "mg"
    # OBR-7 → ISO
    assert p.effective_at is not None
    assert p.effective_at.startswith("2026-10-16T10:30:00")


# ---------------------------------------------------------------------------
# 4) ack_correlation_by_control_id
# ---------------------------------------------------------------------------


def test_ack_correlation_by_control_id():
    p = parse_hl7_message(RAS_O17_SAMPLE)
    assert p.control_id == "RAS00001"
    ack = build_ack(p, ack_code="AA")
    # ACK 报文里 MSH-10 必须等于入站 control_id
    assert "RAS00001" in ack
    # MSA-1 == "AA"，MSA-2 == control_id
    assert "MSA|AA|RAS00001" in ack
    # 失败 ACK
    ack_ae = build_ack(p, ack_code="AE")
    assert "MSA|AE|RAS00001" in ack_ae


# ---------------------------------------------------------------------------
# 5) section_split_normalizes_segment_names
# ---------------------------------------------------------------------------


def test_section_split_normalizes_segment_names():
    sections = split_sections(RAS_O17_SAMPLE)
    # 至少 MSH/PID/ORC/RXA 四段
    names = [normalize_segment_name(s) for s in sections]
    assert "MSH" in names
    assert "PID" in names
    assert "ORC" in names
    assert "RXA" in names
    # 归一化：大小写无关、前导空白忽略
    assert normalize_segment_name("msh|^~\\&|...") == "MSH"
    assert normalize_segment_name("  pid|...") == "PID"
    # sections 内每项 raw 都以对应段头开始（大小写归一）
    for raw in sections:
        first_seg = raw.lstrip().split("|", 1)[0]
        assert normalize_segment_name(first_seg + "|") == normalize_segment_name(raw[:6])


# ---------------------------------------------------------------------------
# 6) malformed_message_does_not_silently_drop
# ---------------------------------------------------------------------------


def test_malformed_message_does_not_silently_drop():
    # 6a) 没有 MSH 段
    p1 = parse_hl7_message(MALFORMED_NO_MSH)
    assert p1.parsing_failed is True
    assert p1.error_code == "HL7_MSH_MISSING"
    # sections 仍保留（不静默丢）
    assert len(p1.sections) >= 1
    # 6b) 完全空
    p2 = parse_hl7_message(EMPTY_MSG)
    assert p2.parsing_failed is True
    assert p2.error_code == "HL7_EMPTY"
    # 6c) HL7 语法完全坏但有 MSH
    p3 = parse_hl7_message(
        "MSH|^~\\&|SND|FAC|RCV|FAC|20261016||OMI^Z73|BAD001|P|2.5"
        "\rPID|||garbage"
    )
    # 不会抛异常；可能解析失败或字段缺失
    assert isinstance(p3, ParsedHL7Message)
    assert p3.control_id == "BAD001"
    # to_event_dict 仍可用
    d = p3.to_event_dict()
    assert d["control_id"] == "BAD001"
    assert "parsing_failed" in d
    assert "parsing_error" in d


# ---------------------------------------------------------------------------
# 7) MLLP 帧字节级封装
# ---------------------------------------------------------------------------


def test_mllp_frame_encode_decode():
    f = MLLPFrame(payload="MSH|^~\\&|...")
    enc = f.encode()
    assert enc.startswith(MLLP_START)
    assert enc.endswith(MLLP_END)


# ---------------------------------------------------------------------------
# 8) to_event_dict 字段对齐 db.insert_raw_event 入参
# ---------------------------------------------------------------------------


def test_parsed_to_event_dict():
    p = parse_hl7_message(RAS_O17_SAMPLE)
    d = p.to_event_dict()
    # 字段名 == db.insert_raw_event kwargs
    expected_keys = {
        "message_type", "control_id", "patient_id", "order_id",
        "drug_code_atc", "drug_name", "dose_value", "dose_unit",
        "route_code", "effective_at", "raw_payload",
        "parsing_failed", "parsing_error",
    }
    assert expected_keys.issubset(set(d.keys()))
    assert d["message_type"] == "RAS^O17"
    assert d["drug_code_atc"] == "C01G079NORE"
    assert d["parsing_failed"] is False


# ---------------------------------------------------------------------------
# 9) MLLP 服务端 round-trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mllp_server_round_trip():
    """起一个本地 MLLP 服务端 → 客户端发 RAS^O17 → 收 ACK。"""
    received: list[ParsedHL7Message] = []
    ack_seen = asyncio.Event()

    async def on_msg(p: ParsedHL7Message) -> None:
        received.append(p)
        ack_seen.set()

    server = MLLPServer(host="127.0.0.1", port=0, on_message=on_msg)
    # 用端口 0 让 OS 分配；改用 asyncio.start_server 拿真实端口
    import socket as _socket

    sock = _socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = MLLPServer(host="127.0.0.1", port=port, on_message=on_msg)
    await server.start()
    try:
        # 客户端
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # 发一个 MLLP 包裹的 RAS^O17
        frame = MLLPFrame(payload=RAS_O17_SAMPLE)
        writer.write(frame.encode())
        await writer.drain()

        # 服务端解析 + 回 ACK
        await asyncio.wait_for(ack_seen.wait(), timeout=3.0)

        # 读 ACK 帧（直到 FS+CR 终止符）
        ack_payload = await asyncio.wait_for(reader.readuntil(MLLP_END), timeout=3.0)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

        # ACK 校验
        assert len(received) == 1
        p = received[0]
        assert p.message_type == "RAS^O17"
        assert "MSA|AA|RAS00001" in ack_payload.decode("utf-8", errors="replace")
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 10) start_mllp_server / stop_mllp_server 全局入口幂等
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_start_stop_mllp_server():
    """进程级便捷入口：start_mllp_server 二次调用前先 stop 旧实例。"""
    received: list[ParsedHL7Message] = []

    async def on_msg(p: ParsedHL7Message) -> None:
        received.append(p)

    import socket as _socket

    sock = _socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    s1 = await start_mllp_server("127.0.0.1", port, on_msg)
    s2 = await start_mllp_server("127.0.0.1", port, on_msg)
    # 第二次启动应替换第一份
    assert s1 is not s2
    await stop_mllp_server()


# ---------------------------------------------------------------------------
# 11) parse_hl7_message 兜底段数
# ---------------------------------------------------------------------------


def test_parse_no_segment_split_falls_back_to_whole():
    """一整段无段头 → 不报错，按单段处理。"""
    weird = "just one line without any segment header"
    p = parse_hl7_message(weird)
    # 解析失败（MSH 缺失）
    assert p.parsing_failed is True
    assert p.error_code == "HL7_MSH_MISSING"


# ---------------------------------------------------------------------------
# 12) HL7 时间 → ISO 8601
# ---------------------------------------------------------------------------


def test_hl7_datetime_conversion():
    from icu_polypharmacy_timeline.ingest.mllp import _hl7_datetime_to_iso
    # 含时区
    assert _hl7_datetime_to_iso("20261016093000+0800") == "2026-10-16T09:30:00+08:00"
    # 仅日期
    assert _hl7_datetime_to_iso("20261016") == "2026-10-16T00:00:00+00:00"
    # 含秒后精度（截断）
    assert _hl7_datetime_to_iso("20261016093000.1234") == "2026-10-16T09:30:00+00:00"
    # 不可解析 → 原样返回
    assert _hl7_datetime_to_iso("garbage") == "garbage"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))