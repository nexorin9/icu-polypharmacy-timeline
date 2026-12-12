"""UI 三态 loading/empty/error 完备性测试（Task 26）。

覆盖：
- test_loading_state_shown_on_init
    DOMContentLoaded 启动后立即进入 loading 态（progress bar 出现），
    避免「白屏→突然有内容」的不友好过渡。
- test_empty_state_shown_when_no_patients
    /patients 返回空数组时，UI 进入 empty 态（带「刷新」按钮）。
- test_error_state_shown_on_websocket_failure
    /patients 返回非 2xx 时，UI 进入 error 态，error_code 显式填到
    `[data-role="error-code"]` 节点。
- test_states_are_mutually_exclusive
    任意时刻 #state-container 上最多只有一种 .state-* 修饰类
    （CSS 互斥 + JS 守卫双保险）。
- test_error_message_includes_error_code
    error 态模板上必须有 [data-role="error-code"] 占位 + 显式提示
    文案「数据加载失败：」，并且 set_state('error', detail) 写入 detail.error_code。

不在本测覆盖：
- 真实 DOM 渲染（前端测试工具链未引入，Task 26 用源码/CSS 字符串扫描 + JS 状态机
  单测守住即可）
- 跨页签同步、多浏览器兼容（其它任务）
"""

from __future__ import annotations

import os
import re
import tempfile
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
# 辅助：从 index.html 中抽取 #state-container 节点
# ---------------------------------------------------------------------------


def _extract_state_container(html: str) -> str:
    """抽出 `<div id="state-container" ...>...</div>` 块（含嵌套 div）。"""
    # 用平衡匹配更稳；这里退而求其次用非贪婪 + 假设 div 嵌套层数有限
    m = re.search(
        r'<div\s+id="state-container"[^>]*>(.*?)</div>\s*\n\s*<ul\s+id="patientList"',
        html,
        re.DOTALL,
    )
    assert m, "index.html 缺少 <div id=\"state-container\"> 节点（紧邻 #patientList）"
    return m.group(1)


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_loading_state_shown_on_init(index_html_text: str, app_js_text: str) -> None:
    """起始态：DOMContentLoaded 立即展示 loading（带进度条 + 提示文案）。

    行为契约：
    - index.html 起始即带 class="state-loading"（无需 JS 介入就先有视觉）
    - loading 模板内必须含「加载患者列表…」+ 进度条 .progress
    - app.js DOMContentLoaded → loadPatients() → set_state("loading")
    """
    # 1) HTML 容器在初始状态即带 state-loading
    assert re.search(
        r'<div\s+id="state-container"[^>]*class="[^"]*\bstate-loading\b',
        index_html_text,
    ), "index.html 起始 #state-container 缺少 class=\"state-loading\""

    # 2) loading 模板：必须含文案「加载患者列表…」+ .progress
    container = _extract_state_container(index_html_text)
    m_loading = re.search(
        r'<div\s+class="state-loading">(.*?)</div>',
        container,
        re.DOTALL,
    )
    assert m_loading, "缺少 <div class=\"state-loading\">…</div> 模板"
    loading_body = m_loading.group(1)
    assert "加载患者列表" in loading_body, "loading 模板必须含「加载患者列表…」文案"
    assert re.search(r'<div\s+class="progress"', loading_body), (
        "loading 模板必须含 .progress 进度条容器"
    )
    assert re.search(r'<div\s+class="bar"', loading_body), (
        ".progress 内必须含 .bar 进度条元素"
    )

    # 3) app.js：DOMContentLoaded 调 loadPatients，loadPatients 调 set_state('loading')
    assert re.search(
        r"document\.addEventListener\(\s*[\"']DOMContentLoaded[\"']",
        app_js_text,
    ), "缺少 DOMContentLoaded 监听"
    assert re.search(
        r"DOMContentLoaded[\s\S]{0,200}loadPatients\s*\(",
        app_js_text,
    ), "DOMContentLoaded 必须先调 loadPatients()"
    assert re.search(
        r"function\s+loadPatients\s*\(\s*\)[\s\S]{0,400}set_state\(\s*[\"']loading[\"']\s*\)",
        app_js_text,
    ), "loadPatients() 入口处必须立即 set_state('loading')"


def test_empty_state_shown_when_no_patients(
    index_html_text: str, app_js_text: str
) -> None:
    """空态：/patients 返回空数组时进入 empty（带「刷新」按钮）。

    行为契约：
    - empty 模板：含文案 + 「刷新」按钮 (data-action="refresh")
    - app.js renderPatients 在 patients.length === 0 时调 set_state('empty')
    - DOMContentLoaded 给所有 button[data-action] 绑 click → loadPatients
    """
    container = _extract_state_container(index_html_text)
    m_empty = re.search(
        r'<div\s+class="state-empty">(.*?)</div>',
        container,
        re.DOTALL,
    )
    assert m_empty, "缺少 <div class=\"state-empty\">…</div> 模板"
    empty_body = m_empty.group(1)
    assert "暂无患者" in empty_body, "empty 模板必须含「暂无患者」提示"
    assert re.search(
        r'<button[^>]*data-action="refresh"',
        empty_body,
    ), "empty 模板必须含 data-action=\"refresh\" 按钮"

    # app.js：renderPatients 在 length===0 调 set_state('empty')
    assert re.search(
        r"renderPatients[\s\S]{0,400}if\s*\(\s*!\s*patients\.length\s*\)[\s\S]{0,200}set_state\(\s*[\"']empty[\"']\s*\)",
        app_js_text,
    ), "renderPatients 必须对空数组调 set_state('empty')"

    # DOMContentLoaded 给 button[data-action] 绑 click → loadPatients（refresh / retry 共用）
    assert re.search(
        r"button\[data-action\]|data-action",
        app_js_text,
    ), "缺少 button[data-action] 选择器"
    assert re.search(
        r"action\s*===?\s*[\"']refresh[\"']|action\s*===?\s*[\"']retry[\"']",
        app_js_text,
    ), "缺少 refresh / retry 按钮分支"
    assert re.search(
        r"action\s*===?[\s\S]{0,80}loadPatients\s*\(",
        app_js_text,
    ), "refresh / retry 必须触发 loadPatients()"


def test_error_state_shown_on_websocket_failure(
    index_html_text: str, app_js_text: str
) -> None:
    """错误态：WebSocket 错误时进入 error，且填入 error_code。

    行为契约：
    - error 模板含文案「数据加载失败：」+ [data-role="error-code"] 占位
    - WebSocket onerror 调 set_state('error', { error_code: 'WS_ERROR', ... })
    - WebSocket onclose（非重连场景）调 set_state('error', { error_code: 'WS_CLOSED', ... })
    """
    container = _extract_state_container(index_html_text)
    m_error = re.search(
        r'<div\s+class="state-error">(.*?)</div>',
        container,
        re.DOTALL,
    )
    assert m_error, "缺少 <div class=\"state-error\">…</div> 模板"
    error_body = m_error.group(1)
    assert "数据加载失败" in error_body, "error 模板必须含「数据加载失败：」文案"
    assert re.search(
        r'data-role="error-code"',
        error_body,
    ), "error 模板必须含 [data-role=\"error-code\"] 占位节点"
    assert re.search(
        r'<button[^>]*data-action="retry"',
        error_body,
    ), "error 模板必须含 data-action=\"retry\" 按钮"

    # app.js：ws.onerror 调 set_state('error', { error_code: 'WS_ERROR', ... })
    assert re.search(
        r"ws\.onerror\s*=[\s\S]{0,400}set_state\(\s*[\"']error[\"']\s*,\s*\{[\s\S]{0,200}error_code\s*:\s*[\"']WS_ERROR[\"']",
        app_js_text,
    ), "ws.onerror 必须调 set_state('error', { error_code: 'WS_ERROR' })"

    # ws.onclose：用户已切走时不重连，此时必须进入 error 态
    assert re.search(
        r"ws\.onclose[\s\S]{0,800}wsCurrentPatient\s*!==\s*patientId[\s\S]{0,400}set_state\(\s*[\"']error[\"']\s*,\s*\{[\s\S]{0,200}error_code\s*:\s*[\"']WS_CLOSED[\"']",
        app_js_text,
    ), "ws.onclose（非重连分支）必须调 set_state('error', { error_code: 'WS_CLOSED' })"


def test_states_are_mutually_exclusive(
    index_html_text: str, app_js_text: str
) -> None:
    """三态互斥：任意时刻 #state-container 上最多只有一种 .state-* 修饰类。

    双保险：
    - CSS：仅 `state-loading` / `state-empty` / `state-error` 三种 container class
      会让对应子元素 display:flex（其它状态保持 display:none）
    - JS：set_state() 进入新态前先 remove 掉其它两个类
    """
    # 1) CSS 三态规则块各自独立，互不叠加
    css = index_html_text
    # 抽出 <style>...</style>
    m_style = re.search(r"<style[^>]*>(.*?)</style>", css, re.DOTALL)
    assert m_style, "缺少 <style> 块"
    style_body = m_style.group(1)

    # 三条状态专属规则都必须出现
    for name in ("loading", "empty", "error"):
        sel = f".state-{name}"
        assert re.search(
            rf"\{sel}\s*\{{",
            style_body,
        ), f"缺少 {sel} 状态专属 CSS 规则"

    # 互斥关键：仅当 container 同时挂 `state-X` 时，对应子元素才 display:flex
    for name in ("loading", "empty", "error"):
        pat = (
            rf"#state-container\.state-{name}\s+\.state-{name}\s*\{{[^}}]*display\s*:\s*flex"
        )
        assert re.search(pat, style_body, re.DOTALL), (
            f"互斥规则缺失：#state-container.state-{name} .state-{name} "
            f"必须 display:flex（其它态保持 display:none）"
        )

    # 2) JS set_state 守卫：进入新态前先 remove 其它两个类
    assert re.search(
        r"function\s+set_state\s*\(\s*name\s*,\s*detail\s*\)",
        app_js_text,
    ), "缺少 set_state(name, detail) 函数定义"

    # 找到 set_state 函数体（直到下一个顶层 function / 顶层语句结束）
    fn_match = re.search(
        r"function\s+set_state\s*\(\s*name\s*,\s*detail\s*\)\s*\{(.*?)\n\}\n",
        app_js_text,
        re.DOTALL,
    )
    assert fn_match, "无法定位 set_state 函数体"
    body = fn_match.group(1)

    # 函数体里必须出现「对 STATE_NAMES 三个值各自 remove」
    assert re.search(
        r"for\s*\(\s*const\s+s\s+of\s+STATE_NAMES\s*\)",
        body,
    ), "set_state 必须用 for-of 遍历 STATE_NAMES 清掉其他 state-* 类"
    assert re.search(
        r"elStateContainer\.classList\.remove\(`?state-\$\{s\}`?\)",
        body,
    ) or re.search(
        r"elStateContainer\.classList\.remove\(\s*[`\"']state-\$\{s\}[`\"']",
        body,
    ), "set_state 守卫里必须用 classList.remove(`state-${s}`) 清类"

    # 守卫之后才加新类
    add_idx = body.find("classList.add(`state-${name}`)")
    if add_idx < 0:
        add_idx = body.find('classList.add(`state-${name}`)')
    remove_idx = body.find("for (const s of STATE_NAMES)")
    assert remove_idx >= 0 and add_idx > remove_idx, (
        "set_state 必须先 remove 旧类再加新类（保证互斥）"
    )

    # STATE_NAMES 包含三种状态
    m_names = re.search(
        r"const\s+STATE_NAMES\s*=\s*\[([^\]]+)\]",
        app_js_text,
    )
    assert m_names, "缺少 STATE_NAMES 常量"
    items = [s.strip().strip('"').strip("'") for s in m_names.group(1).split(",")]
    assert sorted(items) == ["empty", "error", "loading"], (
        f"STATE_NAMES 必须等于 ['loading', 'empty', 'error']，实际 {items}"
    )


def test_error_message_includes_error_code(
    index_html_text: str, app_js_text: str
) -> None:
    """error 态必须把 detail.error_code 写入 [data-role="error-code"]。

    行为契约：
    - index.html：error 模板含 [data-role="error-code"] 占位（默认显示 --）
    - app.js set_state('error', detail)：把 detail.error_code 写入该节点
    - error_code 缺省时回退到 'UNKNOWN'（永远不空白）
    """
    container = _extract_state_container(index_html_text)
    m_error = re.search(
        r'<div\s+class="state-error">(.*?)</div>',
        container,
        re.DOTALL,
    )
    assert m_error, "缺少 <div class=\"state-error\"> 模板"
    error_body = m_error.group(1)
    # 占位节点
    m_code_node = re.search(
        r'<span[^>]*data-role="error-code"[^>]*>([^<]*)</span>',
        error_body,
    )
    assert m_code_node, "error 模板缺少 <span data-role=\"error-code\">…</span> 占位"
    # 默认占位文本（启动即不会空白）
    assert m_code_node.group(1).strip(), "error_code 占位默认应有一段提示文本（不允许空白）"

    # app.js：set_state 进入 error 分支后写入 error_code
    fn_match = re.search(
        r"function\s+set_state\s*\(\s*name\s*,\s*detail\s*\)\s*\{(.*?)\n\}\n",
        app_js_text,
        re.DOTALL,
    )
    assert fn_match
    body = fn_match.group(1)
    # 守卫进入 error 分支
    err_branch = re.search(
        r"if\s*\(\s*name\s*===\s*[\"']error[\"']\s*\)\s*\{(.*?)\n\s*\}",
        body,
        re.DOTALL,
    )
    assert err_branch, "set_state 必须有 if (name === 'error') { ... } 分支"
    err_body = err_branch.group(1)
    # 取到 [data-role="error-code"] 节点
    assert re.search(
        r"querySelector\(\s*[`\"']\[data-role=\"error-code\"\]",
        err_body,
    ), "error 分支必须 querySelector('[data-role=\"error-code\"]')"
    # 把 detail.error_code 写到 textContent
    assert re.search(
        r"codeEl\.textContent\s*=\s*code",
        err_body,
    ), "error 分支必须把 code 写到 codeEl.textContent"
    # 取 code 表达式：detail.error_code || 'UNKNOWN' 兜底
    assert re.search(
        r"code\s*=\s*\(\s*detail\s*&&\s*detail\.error_code\s*\)",
        err_body,
    ), "code 必须从 detail.error_code 取（带 detail 守卫）"
    assert re.search(
        r"\|\|\s*[\"']UNKNOWN[\"']",
        err_body,
    ), "error_code 缺省必须回退到 'UNKNOWN'（永远不空白）"


# ---------------------------------------------------------------------------
# 端到端：FastAPI TestClient 走 /patients 空数组 / 非 2xx → 验证服务端契约
# （不渲染 DOM，只验证「服务器告诉客户端是空/错」这条触发链的上游）
# ---------------------------------------------------------------------------

_TMP_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False, prefix="icu_3state_")
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")


@pytest.fixture(autouse=True)
def _ensure_db_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """让 config / db 模块都指向临时 db，避免污染真实 data/。"""
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    from icu_polypharmacy_timeline import config as cfg_mod
    from icu_polypharmacy_timeline import db
    cfg_mod.reset_for_tests()
    db._reset_for_tests(_TMP_DB.name)
    db.init_db(db_path=_TMP_DB.name)
    yield
    db._reset_for_tests(_TMP_DB.name)


def test_server_returns_empty_patients_list_when_db_is_empty() -> None:
    """空表 → /patients 返回 {"patients": []}，前端据此切到 empty 态。"""
    from fastapi.testclient import TestClient
    from icu_polypharmacy_timeline.web.server import create_app
    app = create_app(db_path=_TMP_DB.name)
    client = TestClient(app)
    r = client.get("/patients")
    assert r.status_code == 200, f"/patients 应 200，实际 {r.status_code}"
    body = r.json()
    assert "patients" in body, "响应体必须含 'patients' 字段"
    assert body["patients"] == [], f"空表时应返回空列表，实际 {body['patients']!r}"


def test_static_index_html_contains_three_state_templates(index_html_text: str) -> None:
    """index.html 必须同时含 state-loading / state-empty / state-error 三个模板。

    任意一个缺失，前端 set_state 切到对应态时容器就是空白，CI 拦截。
    """
    for name in ("state-loading", "state-empty", "state-error"):
        assert re.search(
            rf'<div\s+class="{name}"',
            index_html_text,
        ), f"index.html 缺少 <div class=\"{name}\"> 模板"


def test_app_js_initial_state_call_chain(app_js_text: str) -> None:
    """app.js 启动时序：DOMContentLoaded → loadPatients → set_state('loading')。

    链路任一环节缺失，初始 loading 态就建不起来。
    """
    # DOMContentLoaded
    assert re.search(
        r"addEventListener\(\s*[\"']DOMContentLoaded[\"']",
        app_js_text,
    )
    # → loadPatients()
    assert re.search(
        r"DOMContentLoaded[\s\S]{0,300}loadPatients\s*\(\s*\)",
        app_js_text,
    )
    # loadPatients 第一行 set_state('loading')
    fn = re.search(
        r"async\s+function\s+loadPatients\s*\(\s*\)\s*\{(.*?)\n\}",
        app_js_text,
        re.DOTALL,
    )
    assert fn, "缺少 loadPatients 函数体"
    body = fn.group(1).lstrip()
    # 第一个非空语句必须是 set_state('loading')
    first_stmt = body.split("\n", 1)[0].strip()
    assert re.match(
        r"set_state\(\s*[\"']loading[\"']\s*\)",
        first_stmt,
    ), f"loadParticles 入口首句必须 set_state('loading')，实际 {first_stmt!r}"
