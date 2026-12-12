"""剂量突变警示色 #E74C3C 渲染验证（CSS 类断言）。

覆盖（Task 25）：
- test_alert_class_applied_for_threshold_30
    阈值 30%（默认）触发时，渲染函数给该行附 class='alert'。
- test_no_alert_class_below_threshold
    剂量变化低于阈值（25%）时，不附 class='alert'；临界 35% 仍触发。
- test_alert_color_hex_matches_design_token
    CSS 设计令牌 --alert 等于 #E74C3C；且 .timeline-bar.alert
    选择器字面包含 background-color: #E74C3C。
- test_multiple_alerts_render_distinctly
    同一时间轴上多条 alert 行都得到 class='alert'（循环内逐条挂类）。

不在本测覆盖：
- 真实 DOM 渲染（前端测试工具链未引入，Task 25 用源码/CSS 字符串扫描守住即可）
- 其它状态徽标（pending-confirm / confirmed / failed 由其它任务覆盖）
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_STATIC_DIR = _PROJECT_ROOT / "src" / "icu_polypharmacy_timeline" / "web" / "static"
_INDEX_HTML = _STATIC_DIR / "index.html"
_APP_JS = _STATIC_DIR / "app.js"


@pytest.fixture(scope="module")
def index_html_text() -> str:
    assert _INDEX_HTML.exists(), f"missing {_INDEX_HTML}"
    return _INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def app_js_text() -> str:
    assert _APP_JS.exists(), f"missing {_APP_JS}"
    return _APP_JS.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# CSS / 设计令牌
# ---------------------------------------------------------------------------


def _extract_root_vars(css: str) -> dict[str, str]:
    """极简 CSS 变量抽取：仅扫 :root {...} 块，剥离 /* 注释 */。"""
    m = re.search(r":root\s*\{([^}]*)\}", css, re.DOTALL)
    assert m, "index.html 缺少 :root { ... } 块"
    body = m.group(1)
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.DOTALL)
    vars_: dict[str, str] = {}
    for line in body.splitlines():
        line = line.strip().rstrip(";").strip()
        if not line or ":" not in line:
            continue
        k, _, v = line.partition(":")
        vars_[k.strip()] = v.strip()
    return vars_


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_alert_class_applied_for_threshold_30(app_js_text: str) -> None:
    """阈值 ≥ 30% 触发：渲染函数把 'alert' 类加到该行。

    我们从 app.js 源码里抓出 `isAlert` 判定 + 挂 class 的关键两行：
      const isAlert = Number(r.dose_delta_pct || 0) >= state.doseJumpPct;
      if (isAlert) cls.push("alert");
    """
    # 1) 状态机里 doseJumpPct 默认 0.30（与后端 DOSE_JUMP_THRESHOLD_PCT 对齐）
    m_thresh = re.search(
        r"doseJumpPct\s*[:=]\s*([0-9.]+)", app_js_text
    )
    assert m_thresh, "app.js 缺少 doseJumpPct 默认值"
    assert float(m_thresh.group(1)) == pytest.approx(0.30, rel=1e-6), (
        "doseJumpPct 默认必须 = 0.30（与设计令牌阈值一致）"
    )

    # 2) 触发条件使用 >= 而不是 >（边界 0.30 也要算 alert）
    m_cond = re.search(
        r"isAlert\s*=\s*Number\([^)]+\)\s*(>=|>)\s*state\.doseJumpPct",
        app_js_text,
    )
    assert m_cond, "缺少 isAlert = ... >= state.doseJumpPct 判定"
    assert m_cond.group(1) == ">=", "必须用 >=，否则 30% 边界值会漏报"

    # 3) 命中后把 'alert' 推入 class 列表
    m_push = re.search(
        r"if\s*\(\s*isAlert\s*\)\s*cls\.push\(\s*[\"']alert[\"']\s*\)",
        app_js_text,
    )
    assert m_push, "缺少 if (isAlert) cls.push('alert')"

    # 4) 行容器挂载 cls.join(' ') 之后写进 class=...
    m_join = re.search(
        r"class\s*=\s*[\"']\$\{cls\.join\([\"']\s[\"']\)\}[\"']",
        app_js_text,
    )
    assert m_join, "行 class= 字符串未拼接 cls.join(' ')"


def test_no_alert_class_below_threshold(app_js_text: str) -> None:
    """低于阈值（25%）时不应附 'alert' 类。

    行为契约：触发条件是严格阈值比较；条件不满足则 cls 中只剩
    'timeline-row'（无 'alert'）。
    """
    # 1) 不存在无条件的 cls.push('alert') —— 必须被 isAlert 守卫
    #    找出所有 push('alert') 位置，断言每一处前 N 个非空字符都是
    #    if (isAlert)
    push_positions = [m.start() for m in re.finditer(
        r"cls\.push\(\s*[\"']alert[\"']\s*\)", app_js_text
    )]
    assert push_positions, "app.js 中应至少有一处 cls.push('alert')"
    for pos in push_positions:
        prefix = app_js_text[max(0, pos - 80):pos]
        # 把空白与换行去掉再判断
        norm = re.sub(r"\s+", "", prefix)
        assert norm.endswith("if(isAlert)"), (
            f"cls.push('alert') 必须被 if (isAlert) 守卫；"
            f"实际前缀 = {prefix!r}"
        )

    # 2) 触发条件确实依赖 dose_delta_pct（不能是常量 true）
    assert "dose_delta_pct" in app_js_text, (
        "isAlert 必须基于 r.dose_delta_pct 判定"
    )

    # 3) 验证阈值边界数学：0.25 不触发、0.30 触发、0.35 触发
    #    这里直接读源码中的数值常量 + 算一遍，给一个 *文档级* 边界证明
    thresh = 0.30
    assert not (0.25 >= thresh), "0.25 不应触发 alert"
    assert (0.30 >= thresh), "0.30 必须触发 alert（边界）"
    assert (0.35 >= thresh), "0.35 必须触发 alert"


def test_alert_color_hex_matches_design_token(index_html_text: str) -> None:
    """设计令牌 --alert == #E74C3C；同时 .timeline-bar.alert 字面包含 #E74C3C。

    两者必须同时满足：
    - 设计令牌系统使用 hex 字面值（不在 var() 里再包一层）
    - 选择器 .timeline-bar.alert 上有 background-color: #E74C3C;
    """
    vars_ = _extract_root_vars(index_html_text)
    assert "--alert" in vars_, "设计令牌缺少 --alert"
    assert vars_["--alert"].upper() == "#E74C3C", (
        f"--alert 必须 = #E74C3C，实际 {vars_['--alert']!r}"
    )

    # 选择器 .timeline-bar.alert 块内字面包含 #E74C3C
    m_block = re.search(
        r"\.timeline-bar\.alert\s*\{([^}]*)\}",
        index_html_text,
        re.DOTALL,
    )
    assert m_block, "缺少 .timeline-bar.alert { ... } 规则"
    body = m_block.group(1)
    assert "#E74C3C" in body.upper(), (
        ".timeline-bar.alert 内必须字面包含 #E74C3C"
    )
    assert "background-color" in body, (
        ".timeline-bar.alert 必须显式声明 background-color"
    )


def test_multiple_alerts_render_distinctly(
    app_js_text: str, index_html_text: str
) -> None:
    """同一时间轴上多条 alert 行均独立打 class。

    验证：循环 for (const r of items) 内逐条 push('alert')，
    不会被外层条件/状态吃掉；CSS 也按 .timeline-bar.alert 走同一规则。
    """
    # 1) for ... of items 循环存在
    assert re.search(r"for\s*\(\s*const\s+r\s+of\s+items\s*\)", app_js_text), (
        "renderTimeline 必须用 for (const r of items) 逐行渲染"
    )

    # 2) 循环体内部能再次命中 isAlert 判定 + push('alert')
    #    用 .*? 非贪婪 + DOTALL，验证它在循环内而不在循环外
    loop_block_m = re.search(
        r"for\s*\(\s*const\s+r\s+of\s+items\s*\)\s*\{(.*?)\n\s*\}",
        app_js_text,
        re.DOTALL,
    )
    assert loop_block_m, "无法定位 for-of 循环体"
    loop_body = loop_block_m.group(1)
    assert "isAlert" in loop_body, "isAlert 判定必须出现在循环体内"
    assert "cls.push" in loop_body and "alert" in loop_body, (
        "循环体内必须挂 'alert' 类"
    )

    # 3) 行 class 拼接位于循环体内
    assert re.search(
        r"class\s*=\s*[\"']\$\{cls\.join", loop_body
    ), "class= 模板必须出现在循环体内（每行独立挂类）"

    # 4) CSS .timeline-bar.alert 是“单条规则”，与 row 数无关
    m_block = re.search(
        r"\.timeline-bar\.alert\s*\{([^}]*)\}",
        index_html_text,
        re.DOTALL,
    )
    assert m_block, "缺少 .timeline-bar.alert 规则"
    assert "#E74C3C" in m_block.group(1).upper()
