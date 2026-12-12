"""HL7 v2 over MLLP 入站服务器。

**核心职责**

1. **MLLP 帧封装**：0x0B（VT）起 / 0x1C0D（FS+CR）止，按 HL7 v2 over MLLP
   工业惯例（参见 HL7 v2.5 §4.2 传输层封装）。
2. **多段强结构切分**：仿 ``mimic-code/mimic-iv-cxr/txt/section_parser.py``
   的正则切分思路，对 HL7 报文按 ``MSH|PID|OBR|OBX|RXA|AL1|PV1|NTE`` 等
   段头做 ``re.split``，再 ``normalize_segment_name`` 归一化大小写/空白，
   便于下游按段名访问。
3. **ACK 关联** —— 每个入站消息配一个 ``control_id``（MSH-10），
   服务端解析完异步调 ``on_message`` 回调后回 ACK（AA = 应用接受），
   解析失败回 ACK（AE = 应用错误）；ACK 的 MSH-10 = 入站 MSH-10，
   便于对端用 control_id 做请求-响应匹配。
4. **解析失败显式记 parsing_failed** —— ``parse_hl7_message()`` 永远
   返回 ``ParsedHL7Message``（含 ``parsing_failed=True`` + ``error_code``），
   不静默丢弃；上层（``db.insert_raw_event``）用 ``parsing_failed=True``
   写一条入 raw_event 留痕。

**多类消息支持**

- ``OMI^Z73``（Laboratory Observation / 实验室观察）
- ``RAS^O17``（Pharmacy Administration / 给药管理；RXA 段主药事件）
- ``ORU^R40``（Observation Result / 观察结果；OBR + OBX）

三类的差异在 ``_parse_payload_by_type`` 内通过 ``message_type`` 字段
做分发；返回统一 schema ``ParsedHL7Message``。
"""

from __future__ import annotations

import asyncio
from icu_polypharmacy_timeline.log import get_logger
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from hl7apy.exceptions import ChildNotFound
from hl7apy.parser import parse_message as hl7apy_parse_message


# ---------------------------------------------------------------------------
# 模块常量
# ---------------------------------------------------------------------------

logger = get_logger(__name__)

# MLLP 帧定界符
MLLP_START = b"\x0b"          # VT
MLLP_END   = b"\x1c\x0d"      # FS + CR

# 段名白名单（按 HL7 v2.5 常见段；按需扩展）
SEGMENT_NAMES = (
    "MSH", "PID", "OBR", "OBX", "RXA", "AL1", "PV1", "NTE", "MSA", "ERR",
    "ORC", "TQ1", "RXE", "RXR", "CSP", "CSR", "CSS",
)

# HL7 v2 段分隔符为 \r（CR）。兼容 \n。仿 section_parser.py 思路：
# 多段切分以便下游按段名访问；但本轮不直接用复杂正则匹配段头（避免误
# 匹配 MSH 编码字符），用纯 \r 切分后归一化段名更稳。
_SECTION_SPLIT_RE = re.compile(r"\r+|\n+")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class MLLPFrame:
    """MLLP 帧：MSH..<CR> 段序列，外层 VT / FS+CR 包裹。"""

    payload: str
    control_id: Optional[str] = None
    received_at: float = field(default_factory=time.time)

    def encode(self) -> bytes:
        """输出 MLLP 包裹后的字节（VT + payload + FS + CR）。"""
        return MLLP_START + self.payload.encode("utf-8", errors="replace") + MLLP_END


@dataclass
class ParsedHL7Message:
    """HL7 解析结果统一 schema。

    不论 OMI^Z73 / RAS^O17 / ORU^R40，解析失败亦返回该结构（``parsing_failed=True``）。
    """

    message_type: str            # "OMI^Z73" | "RAS^O17" | "ORU^R40" | "UNKNOWN"
    control_id: Optional[str]    # MSH-10
    patient_id: Optional[str]    # PID-3 CX.1
    order_id: Optional[str]      # OBR-2 / ORC-3 / RXA-1 placer
    drug_code_atc: Optional[str]
    drug_name: Optional[str]
    dose_value: Optional[float]
    dose_unit: Optional[str]
    route_code: Optional[str]
    effective_at: Optional[str]  # ISO 8601 UTC

    raw_payload: str
    sections: List[Dict[str, Any]] = field(default_factory=list)

    parsing_failed: bool = False
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    def to_event_dict(self) -> Dict[str, Any]:
        """转 ``db.insert_raw_event`` 的入参 dict（不含 source_type/state）。"""
        return {
            "message_type": self.message_type,
            "control_id": self.control_id,
            "patient_id": self.patient_id,
            "order_id": self.order_id,
            "drug_code_atc": self.drug_code_atc,
            "drug_name": self.drug_name,
            "dose_value": self.dose_value,
            "dose_unit": self.dose_unit,
            "route_code": self.route_code,
            "effective_at": self.effective_at,
            "raw_payload": self.raw_payload,
            "parsing_failed": self.parsing_failed,
            "parsing_error": self.error_code,
        }


# ---------------------------------------------------------------------------
# 段切分与归一化（仿 section_parser）
# ---------------------------------------------------------------------------


def split_sections(raw: str) -> List[str]:
    """按段分隔符（HL7 v2 用 \\r；兼容 \\n）切分 HL7 报文。

    返回段字符串列表（每项以段头开始，且已 ``strip``）。
    仿 ``section_parser.py`` 的 ``p_section = re.compile(...)`` 思路：
    同样按固定分隔符先切，再用 ``normalize_segment_name`` 归一化段名。
    """
    if not raw:
        return []
    parts = _SECTION_SPLIT_RE.split(raw)
    return [p.strip() for p in parts if p and p.strip()]


def normalize_segment_name(segment: str) -> str:
    """归一化段名（去前后空白、统一大写、剥离字段分隔符）。

    >>> normalize_segment_name("msh|^~\\&|...")
    'MSH'
    >>> normalize_segment_name(" PID|...")
    'PID'
    """
    if not segment:
        return ""
    seg = segment.strip().split("|", 1)[0].strip().upper()
    return seg


# ---------------------------------------------------------------------------
# 解析器：按消息类型分发
# ---------------------------------------------------------------------------


def _safe_get(msg: Any, path: str) -> Optional[str]:
    """hl7apy 取值：节点不存在返回 None 而不抛异常。

    路径支持两种写法：

    - ``"msh.msh_10"`` —— 段名.字段名（常用于从根 Message 进入某段）
    - ``"obx_3"``      —— 直接写字段名（常用于已拿到某个 Segment 时再下钻）

    当 path 的首段与 node 自身的段名一致（例如在 OBX Segment 上调用并
    传入 ``"obx.obx_3"``），自动跳过冗余首段，避免 hl7apy 抛
    ``ChildNotFound: No child named OBX``。
    """
    try:
        node = msg
        parts = path.split(".")
        # 自动去重：若 node 是 Message/Segment 且首段 = node.name，跳过它
        if parts:
            try:
                node_name_lower = str(getattr(node, "name", "")).lower()
            except Exception:
                node_name_lower = ""
            if node_name_lower and parts[0].lower() == node_name_lower:
                parts = parts[1:]
        for part in parts:
            node = getattr(node, part.lower())
        val = node.value
        if val is None:
            return None
        return str(val).strip() or None
    except (AttributeError, IndexError, ChildNotFound):
        return None


def _extract_dose(value: Optional[str], unit: Optional[str]):
    """从 OBX/RXA 量值字符串里拆 (number, unit)。

    例：'5.5 ug/kg/min' → (5.5, 'ug/kg/min')
        '5.5'           → (5.5, None)
        None            → (None, None)
    """
    if not value:
        return None, unit
    # 拆第一个空白前为数字、其后为 unit
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)\s*(.*)", value)
    if not m:
        return None, unit
    num = float(m.group(1))
    rest = (m.group(2) or "").strip() or unit
    return num, rest


def _parse_msh_for_control_and_type(msg: Any) -> tuple[Optional[str], str]:
    """从 MSH 段读 control_id (MSH-10) 与 message_type (MSH-9)。"""
    control_id = _safe_get(msg, "msh.msh_10")
    mt_field = _safe_get(msg, "msh.msh_9")
    if mt_field is None:
        return control_id, "UNKNOWN"
    # MSH-9 是 CE：message_code^trigger_event
    if "^" in mt_field:
        code, _, trigger = mt_field.partition("^")
        return control_id, f"{code}^{trigger}".strip("^")
    return control_id, mt_field


def _parse_omi_z73(msg: Any, parsed: ParsedHL7Message) -> None:
    """OMI^Z73（实验室观察）：OBR/OBX 给药品 + 数值。

    hl7apy 1.3 OBX 段字段映射（v2.3.1 numbering）：

    - obx_3 = Observation Identifier (CE)
    - obx_4 = Observation Value        (v2.5 的 OBX-5)
    - obx_5 = Units                    (v2.5 的 OBX-6)
    """
    # OBR-2 placer order number
    parsed.order_id = _safe_get(msg, "obr.obr_2") or parsed.order_id
    obx_list = _iter_segments(msg, "OBX")
    for obx in obx_list:
        ident = _safe_get(obx, "obx.obx_3")
        val = _safe_get(obx, "obx.obx_4")
        unit = _safe_get(obx, "obx.obx_5")
        value_type = _safe_get(obx, "obx.obx_2")  # NM=数值 / ST=字符串
        if not ident:
            continue
        ident_norm = ident.upper()
        # CE 编码取第一组件作为 drug_code_atc（兼容 AT-/ATC-/DRUG/含 DOSE 字段）
        if (
            ident_norm.startswith("ATC")
            or ident_norm.startswith("AT-")
            or "DRUG" in ident_norm
        ):
            code = ident.split("^")[0]
            if code and not parsed.drug_code_atc:
                parsed.drug_code_atc = code
        # 量值识别 —— 三选一即算 dose：
        #   1) OBX value type = NM（数值型）
        #   2) identifier 含 DOSE / AMOUNT / RATE 关键字
        #   3) identifier 以 DOSE 开头
        is_dose_candidate = (
            (val is not None and (value_type or "").upper() == "NM")
            or (val is not None and "DOSE" in ident_norm)
            or (val is not None and "AMOUNT" in ident_norm)
            or (val is not None and "RATE" in ident_norm)
            or (val is not None and ident_norm.startswith("DOSE"))
        )
        if is_dose_candidate:
            num, u = _extract_dose(val, unit)
            if num is not None:
                parsed.dose_value = num
                parsed.dose_unit = u or parsed.dose_unit
        if "ROUTE" in ident_norm and val is not None:
            parsed.route_code = val.split("^")[0] or val


def _parse_ras_o17(msg: Any, parsed: ParsedHL7Message) -> None:
    """RAS^O17（给药管理）：RXE 编码 + RXR 路径 + RXA 实际给药事件。

    hl7apy 1.3 字段映射：

    - RXE-1 = Give Code (CE, ATC 编码)  → drug_code_atc
    - RXE-2 = Give Amount               → 给药计划量
    - RXR-1 = Route (CE)                → route_code
    - RXA-3 = Date/Time Start of Admin  → effective_at
    - RXA-5 = Administered Amount       → dose_value
    - RXA-6 = Administered Units        → dose_unit
    - RXA-9 = Administration Notes      → drug_name
    """
    # drug code 来自 RXE-1（药物主编码），不是 RXA-2（admin sub-id counter）
    rxe_code = _safe_get(msg, "rxe.rxe_1")
    if rxe_code:
        parsed.drug_code_atc = rxe_code.split("^")[0] or parsed.drug_code_atc
    # route 来自 RXR-1
    rxe_route = _safe_get(msg, "rxr.rxr_1")
    if rxe_route:
        parsed.route_code = rxe_route.split("^")[0] or parsed.route_code
    # 给药计划量（RXE-2/RXE-3）作 dose 默认值
    rxe_amt = _safe_get(msg, "rxe.rxe_2")
    rxe_unit = _safe_get(msg, "rxe.rxe_3")
    if rxe_amt is not None:
        try:
            parsed.dose_value = float(rxe_amt)
            parsed.dose_unit = rxe_unit or parsed.dose_unit
        except ValueError:
            pass
    # order id 来自 ORC-2（placer） / ORC-3（filler） / OBR-2 / RXA-2
    parsed.order_id = (
        _safe_get(msg, "orc.orc_2")
        or _safe_get(msg, "orc.orc_3")
        or _safe_get(msg, "obr.obr_2")
        or _safe_get(msg, "rxa.rxa_2")
        or parsed.order_id
    )
    # 遍历 RXA 段（多次给药 = 多个 RXA）；取第一条
    rxa_list = _iter_segments(msg, "RXA")
    if not rxa_list:
        return
    rxa = rxa_list[0]
    # RXA-3 给药开始时间
    dt = _safe_get(rxa, "rxa.rxa_3")
    if dt:
        parsed.effective_at = _hl7_datetime_to_iso(dt)
    # RXA-5 给药量 / RXA-6 单位（覆盖 RXE 计划量）
    amt = _safe_get(rxa, "rxa.rxa_5")
    unit = _safe_get(rxa, "rxa.rxa_6")
    if amt is not None:
        num, u = _extract_dose(amt, unit)
        if num is not None:
            parsed.dose_value = num
            parsed.dose_unit = u
    # RXA-9 administration note → drug_name
    note = _safe_get(rxa, "rxa.rxa_9")
    if note:
        parsed.drug_name = note


def _parse_oru_r40(msg: Any, parsed: ParsedHL7Message) -> None:
    """ORU^R40（观察结果）：OBR + OBX 集合。

    hl7apy 1.3 OBX 字段映射：obx_4 = value, obx_5 = units（同 v2.3.1 numbering）。
    """
    parsed.order_id = _safe_get(msg, "obr.obr_2") or parsed.order_id
    # 观察时间 OBR-7 → ISO（若空，靠主入口 MSH-7 兜底）
    dt = _safe_get(msg, "obr.obr_7")
    if dt:
        parsed.effective_at = _hl7_datetime_to_iso(dt)
    obx_list = _iter_segments(msg, "OBX")
    for obx in obx_list:
        ident = _safe_get(obx, "obx.obx_3")
        val = _safe_get(obx, "obx.obx_4")
        unit = _safe_get(obx, "obx.obx_5")
        value_type = _safe_get(obx, "obx.obx_2")
        if not ident:
            continue
        ident_norm = ident.upper()
        if (
            ident_norm.startswith("ATC")
            or ident_norm.startswith("AT-")
            or "DRUG" in ident_norm
        ):
            code = ident.split("^")[0]
            if code and not parsed.drug_code_atc:
                parsed.drug_code_atc = code
        # 量值识别 —— NM 类型 / DOSE 关键字 / AMOUNT 关键字
        is_dose_candidate = (
            (val is not None and (value_type or "").upper() == "NM")
            or (val is not None and "DOSE" in ident_norm)
            or (val is not None and "AMOUNT" in ident_norm)
            or (val is not None and "RATE" in ident_norm)
            or (val is not None and ident_norm.startswith("DOSE"))
        )
        if is_dose_candidate:
            num, u = _extract_dose(val, unit)
            if num is not None:
                parsed.dose_value = num
                parsed.dose_unit = u or parsed.dose_unit
        if "ROUTE" in ident_norm and val is not None:
            parsed.route_code = val.split("^")[0] or val


def _iter_segments(msg: Any, seg_name: str) -> List[Any]:
    """遍历 hl7apy 消息中所有指定段名的段。

    hl7apy 1.3 在 ``find_groups=False`` 时把 ``msg.OBX`` 暴露为
    ``ElementProxy``（只代理第一条），多段必须遍历 ``msg.children``。
    本函数按段名大小写无关地在 children 列表里过滤。
    """
    out: List[Any] = []
    target = seg_name.upper()
    children = getattr(msg, "children", None) or []
    for child in children:
        # child.name / type(child).__name__ 都可能为 "OBX"
        cname = (
            getattr(child, "name", None)
            or type(child).__name__
            or ""
        ).upper()
        if cname == target:
            out.append(child)
    return out


def _hl7_datetime_to_iso(dt_str: str) -> Optional[str]:
    """HL7 v2 时间格式 YYYYMMDDHHMMSS[.SSSS][+/-ZZZZ] → ISO 8601 UTC。

    若解析失败返回原始字符串（不静默改数据）。
    """
    if not dt_str:
        return None
    s = dt_str.strip()
    # 时区处理
    tz_offset = "+0000"
    m_tz = re.search(r"([+-]\d{4})$", s)
    if m_tz:
        tz_offset = m_tz.group(1)
        s = s[: m_tz.start()]
    # 取秒后小数（精度可截断）
    if "." in s:
        s = s.split(".")[0]
    try:
        if len(s) >= 14:
            base = s[:14]
            t = time.strptime(base, "%Y%m%d%H%M%S")
            iso = time.strftime("%Y-%m-%dT%H:%M:%S", t)
            return f"{iso}{tz_offset[:3]}:{tz_offset[3:] or '00'}"
        if len(s) >= 8:
            t = time.strptime(s[:8], "%Y%m%d")
            return time.strftime("%Y-%m-%dT00:00:00", t) + "+00:00"
    except ValueError:
        return dt_str  # 原样返回
    return dt_str


# ---------------------------------------------------------------------------
# 主解析入口
# ---------------------------------------------------------------------------


def parse_hl7_message(raw: str) -> ParsedHL7Message:
    """解析 HL7 v2 报文 → 统一 ParsedHL7Message。

    解析失败 **不抛异常**；返回 ``parsing_failed=True`` 对象让上游
    写 raw_event 留痕（避免静默丢失给药事件）。

    错误码约定（便于结构化日志）：

    - ``HL7_EMPTY``           入站报文为空
    - ``HL7_MSH_MISSING``     MSH 段缺失
    - ``HL7_PARSE_ERROR``     hl7apy 抛出解析异常
    - ``HL7_UNKNOWN_TYPE``     message_type 不在白名单（仍正常解析）
    """
    if not raw or not raw.strip():
        return ParsedHL7Message(
            message_type="UNKNOWN",
            control_id=None,
            patient_id=None,
            order_id=None,
            drug_code_atc=None,
            drug_name=None,
            dose_value=None,
            dose_unit=None,
            route_code=None,
            effective_at=None,
            raw_payload=raw or "",
            sections=[],
            parsing_failed=True,
            error_code="HL7_EMPTY",
            error_message="HL7 payload is empty",
        )

    # 段切分 + 归一化（仿 section_parser）
    section_strs = split_sections(raw)

    # 兜底：若一个段都没切出来，把整段视为单段
    if not section_strs:
        section_strs = [raw.strip()]

    # 找 MSH 段
    msh_found = any(normalize_segment_name(s) == "MSH" for s in section_strs)
    if not msh_found:
        return ParsedHL7Message(
            message_type="UNKNOWN",
            control_id=None,
            patient_id=None,
            order_id=None,
            drug_code_atc=None,
            drug_name=None,
            dose_value=None,
            dose_unit=None,
            route_code=None,
            effective_at=None,
            raw_payload=raw,
            sections=[{"name": normalize_segment_name(s), "raw": s} for s in section_strs],
            parsing_failed=True,
            error_code="HL7_MSH_MISSING",
            error_message="MSH segment not found",
        )

    # hl7apy 解析（整段解析，让其处理 MSH 编码字符与转义）
    try:
        msg = hl7apy_parse_message(raw, find_groups=False, force_validation=False)
    except Exception as e:  # noqa: BLE001
        return ParsedHL7Message(
            message_type="UNKNOWN",
            control_id=None,
            patient_id=None,
            order_id=None,
            drug_code_atc=None,
            drug_name=None,
            dose_value=None,
            dose_unit=None,
            route_code=None,
            effective_at=None,
            raw_payload=raw,
            sections=[{"name": normalize_segment_name(s), "raw": s} for s in section_strs],
            parsing_failed=True,
            error_code="HL7_PARSE_ERROR",
            error_message=f"{type(e).__name__}: {e}",
        )

    control_id, message_type = _parse_msh_for_control_and_type(msg)
    patient_id = _safe_get(msg, "pid.pid_3")
    if patient_id:
        patient_id = patient_id.split("^")[0] or None

    parsed = ParsedHL7Message(
        message_type=message_type,
        control_id=control_id,
        patient_id=patient_id,
        order_id=None,
        drug_code_atc=None,
        drug_name=None,
        dose_value=None,
        dose_unit=None,
        route_code=None,
        effective_at=None,
        raw_payload=raw,
        sections=[{"name": normalize_segment_name(s), "raw": s} for s in section_strs],
        parsing_failed=False,
        error_code=None,
        error_message=None,
    )

    # 按消息类型分发到子解析器（每个解析器直接修改 parsed）
    try:
        if message_type.startswith("OMI"):
            _parse_omi_z73(msg, parsed)
        elif message_type.startswith("RAS"):
            _parse_ras_o17(msg, parsed)
        elif message_type.startswith("ORU"):
            _parse_oru_r40(msg, parsed)
        else:
            # 未知类型仍标记为 unknown，但不失败；走 raw 入库即可
            parsed.parsing_failed = False
            parsed.error_code = "HL7_UNKNOWN_TYPE"
    except Exception as e:  # noqa: BLE001
        parsed.parsing_failed = True
        parsed.error_code = parsed.error_code or "HL7_DISPATCH_ERROR"
        parsed.error_message = f"{type(e).__name__}: {e}"

    # effective_at 兜底：子解析器未拿到时间 → 用 MSH-7（消息时间戳）
    if not parsed.effective_at:
        msh7 = _safe_get(msg, "msh.msh_7")
        if msh7:
            parsed.effective_at = _hl7_datetime_to_iso(msh7)

    return parsed


# ---------------------------------------------------------------------------
# ACK 构造
# ---------------------------------------------------------------------------


def build_ack(parsed: ParsedHL7Message, ack_code: str = "AA") -> str:
    """构造 HL7 v2 ACK（应用层回应）。

    - ack_code = "AA" 应用接受
    - ack_code = "AE" 应用错误
    - ack_code = "AR" 应用拒绝

    ACK 的 MSH-10 = 入站 MSH-10（control_id 关联），
    MSA-1 = ack_code，MSA-2 = 入站 MSH-10（关联）。
    """
    cid = parsed.control_id or "NO_CONTROL_ID"
    msg_type = parsed.message_type or "UNKNOWN"
    # MSH-9 是触发字段，ACK 也用 "ACK" 作为 message_code
    ack_msg_type = "ACK"
    if "^" in msg_type:
        # 把原 message_code 换成 ACK
        _, trigger = msg_type.split("^", 1)
        ack_msg_type = f"ACK^{trigger}"
    return (
        f"MSH|^~\\&|ICURX|FAC|RCV|FAC|{time.strftime('%Y%m%d%H%M%S')}"
        f"||{ack_msg_type}|{cid}|P|2.5\r"
        f"MSA|{ack_code}|{cid}\r"
    )


# ---------------------------------------------------------------------------
# MLLP 服务端
# ---------------------------------------------------------------------------


async def _read_mllp_frame(
    reader: asyncio.StreamReader,
) -> Optional[bytes]:
    """从 async stream 读一个 MLLP 帧。"""
    # 找 VT
    try:
        start = await reader.readuntil(MLLP_START)
    except asyncio.IncompleteReadError:
        return None
    # 找 FS+CR
    try:
        payload = await reader.readuntil(MLLP_END)
    except asyncio.IncompleteReadError:
        return None
    # payload 包含终止符
    if payload.endswith(MLLP_END):
        payload = payload[: -len(MLLP_END)]
    return payload


OnMessageType = Callable[[ParsedHL7Message], Awaitable[None]]


class MLLPServer:
    """HL7 v2 over MLLP async TCP 服务端。

    用法::

        server = MLLPServer(host="127.0.0.1", port=2575, on_message=on_msg)
        await server.start()
        ...
        await server.stop()

    - 收到完整 MLLP 帧 → 调 ``parse_hl7_message`` → 调 ``on_message``（异步）
      → 回 ACK（AA = ok / AE = 解析失败）
    - ``on_message`` 抛异常 → 服务端不崩，记日志，回 ACK=AE
    - 服务端支持多客户端并发（asyncio.start_server）
    """

    def __init__(
        self,
        host: str,
        port: int,
        on_message: OnMessageType,
        *,
        server_name: str = "ICURX",
    ) -> None:
        self.host = host
        self.port = port
        self.on_message = on_message
        self.server_name = server_name
        self._server: Optional[asyncio.base_events.Server] = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client, host=self.host, port=self.port
        )
        logger.info("MLLPServer listening on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("MLLPServer stopped")

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        try:
            while True:
                payload = await _read_mllp_frame(reader)
                if payload is None:
                    break
                raw = payload.decode("utf-8", errors="replace")
                parsed = parse_hl7_message(raw)
                ack_code = "AA" if not parsed.parsing_failed else "AE"
                # 业务回调
                try:
                    await self.on_message(parsed)
                except Exception as e:  # noqa: BLE001
                    logger.exception("on_message raised: %s", e)
                    ack_code = "AE"
                # 回 ACK
                ack = build_ack(parsed, ack_code=ack_code)
                writer.write(MLLP_START + ack.encode("utf-8") + MLLP_END)
                await writer.drain()
        except (ConnectionResetError, asyncio.IncompleteReadError):
            logger.warning("MLLP client disconnected: %s", peer)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, OSError):
                pass


# ---------------------------------------------------------------------------
# 进程级便捷入口（start_mllp_server / stop_mllp_server）
# ---------------------------------------------------------------------------

_GLOBAL_SERVER: Optional[MLLPServer] = None


async def start_mllp_server(
    host: str,
    port: int,
    on_message: OnMessageType,
) -> MLLPServer:
    """启动全局 MLLP 服务端（仅持一份实例）。"""
    global _GLOBAL_SERVER
    if _GLOBAL_SERVER is not None:
        await _GLOBAL_SERVER.stop()
    _GLOBAL_SERVER = MLLPServer(host=host, port=port, on_message=on_message)
    await _GLOBAL_SERVER.start()
    return _GLOBAL_SERVER


async def stop_mllp_server() -> None:
    """停止全局 MLLP 服务端。"""
    global _GLOBAL_SERVER
    if _GLOBAL_SERVER is not None:
        await _GLOBAL_SERVER.stop()
        _GLOBAL_SERVER = None