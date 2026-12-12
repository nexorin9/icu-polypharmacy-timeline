"""设计令牌（CSS 变量）合规性 + 颜色一致性测试（Task 27）。

设计稿硬约束：5 个设计令牌 + 5 字号。
- --primary:   #2C5F8D  主色：导航/标题/链接
- --alert:     #E74C3C  警示：剂量突变 ≥30%
- --confirmed: #4CAF50  已确认：状态徽标
- --draft-bg:  #FFF8E1  待确认：行底色
- --failed:    #9E9E9E  写入失败：状态徽标

覆盖：
- test_root_defines_5_tokens
    :root 必须定义全部 5 个设计令牌（缺一不可），保证前端颜色语义统一。
- test_no_hardcoded_hex_in_css_classes
    5 个设计令牌色值除 :root 定义外不得在 CSS 规则体内出现硬编码，
    否则后续改色需要全文搜替换 + 重新截图，违反单一真源原则。
- test_token_values_match_spec
    5 个 token 的色值与 spec 严格一致（防止手工改色引入漂移）。
- test_css_uses_var_for_design_tokens
    主要修饰类（.timeline-row.alert / .timeline-bar.alert / .pending-confirm /
    .confirmed / .failed / #state-container.state-error 等）都通过 var(--token)
    引用 5 个设计令牌，保证与设计稿视觉一致。

不在本测覆盖：
- :root 之外的辅助色（#fff、#0E1726 等）—— 属于工具色，不进入设计令牌体系。
- 真实 DOM 渲染 / 浏览器视觉差异（前端视觉对比留 Phase 4 截图）。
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


# ---------------------------------------------------------------------------
# 设计令牌真源
# ---------------------------------------------------------------------------

DESIGN_TOKENS = {
    "--primary":   "#2C5F8D",
    "--alert":     "#E74C3C",
    "--confirmed": "#4CAF50",
    "--draft-bg":  "#FFF8E1",
    "--failed":    "#9E9E9E",
}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _read_index_html() -> str:
    assert _INDEX_HTML.exists(), f"index.html 缺失：{_INDEX_HTML}"
    return _INDEX_HTML.read_text(encoding="utf-8")


def _extract_root_block(html: str) -> str:
    """提取 :root { ... } 块内容（允许块内嵌套大括号匹配简化版）。"""
    m = re.search(r":root\s*\{([^}]*)\}", html, flags=re.DOTALL)
    assert m, ":root 块缺失"
    return m.group(1)


def _strip_root_block(html: str) -> str:
    """返回移除 :root { ... } 块后的 HTML 文本（用于检测 :root 外的硬编码）。"""
    return re.sub(r":root\s*\{[^}]*\}", "", html, flags=re.DOTALL)


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------

class TestRootDefinesFiveTokens:
    """:root 块必须定义全部 5 个设计令牌。"""

    def test_root_defines_5_tokens(self):
        html = _read_index_html()
        root_block = _extract_root_block(html)
        for token in DESIGN_TOKENS:
            pattern = rf"{re.escape(token)}\s*:"
            assert re.search(pattern, root_block), (
                f":root 中缺少设计令牌 {token}（应至少包含：{list(DESIGN_TOKENS)}）"
            )

    def test_root_block_present_in_index_html(self):
        html = _read_index_html()
        assert ":root" in html, "index.html 必须包含 :root 块"


class TestTokenValuesMatchSpec:
    """5 个 token 的色值与 spec 严格一致（大小写不敏感）。"""

    def test_token_values_match_spec(self):
        html = _read_index_html()
        root_block = _extract_root_block(html)
        for token, expected_hex in DESIGN_TOKENS.items():
            # 形如：  --primary:    #2C5F8D;
            pattern = rf"{re.escape(token)}\s*:\s*([#A-Fa-f0-9]{{3,8}})\s*;"
            m = re.search(pattern, root_block)
            assert m, f":root 中 {token} 缺少色值声明"
            actual = m.group(1).upper()
            assert actual == expected_hex.upper(), (
                f"{token} 色值不匹配 spec：实际 {actual}，期望 {expected_hex}"
            )


class TestNoHardcodedHexInCssClasses:
    """5 个设计令牌色值除 :root 定义外不得在 CSS 规则体内出现硬编码。"""

    def test_no_hardcoded_hex_in_css_classes(self):
        html = _read_index_html()
        outside_root = _strip_root_block(html)
        for token, hex_value in DESIGN_TOKENS.items():
            # 大小写都查
            for variant in {hex_value, hex_value.lower()}:
                occurrences = [
                    m.start() for m in re.finditer(re.escape(variant), outside_root)
                ]
                assert not occurrences, (
                    f"{token} 色值 {variant} 出现在 :root 之外的位置共 {len(occurrences)} 次，"
                    f"首处偏移 {occurrences[0]}; 应改用 var({token})"
                )

    def test_no_hardcoded_hex_in_app_js(self):
        """app.js 内若引用色值应使用 var(--token) 或保持无硬编码。"""
        if not _APP_JS.exists():
            pytest.skip("app.js 不存在（未创建）")
        js = _APP_JS.read_text(encoding="utf-8")
        # 允许 var(--xxx) 形式；不允许裸的色值字符串（除注释）
        no_comment = re.sub(r"//.*?$|/\*.*?\*/", "", js, flags=re.MULTILINE | re.DOTALL)
        for token, hex_value in DESIGN_TOKENS.items():
            for variant in {hex_value, hex_value.lower()}:
                assert variant not in no_comment, (
                    f"app.js 内出现硬编码 {variant}（{token}），应改用 var({token})"
                )


class TestCssUsesVarForDesignTokens:
    """关键 CSS 类必须通过 var(--token) 引用 5 个设计令牌。"""

    @pytest.mark.parametrize("selector_token", [
        # 警示行底色 + 警示条应走 var(--alert) / var(--draft-bg)
        (".timeline-row.alert", "var(--draft-bg)"),
        (".timeline-row.alert", "var(--alert)"),
        # 警示进度条
        (".timeline-bar.alert", "var(--alert)"),
        # 待确认行底色
        (".timeline-row.pending-confirm", "var(--draft-bg)"),
        # 状态徽标
        (".timeline-row.confirmed .state", "var(--confirmed)"),
        (".timeline-row.failed .state", "var(--failed)"),
        # 错误态边框 / 文案色
        ("#state-container.state-error", "var(--alert)"),
    ])
    def test_css_uses_var_for_design_tokens(self, selector_token):
        selector, expected_var = selector_token
        html = _read_index_html()
        # 在 {selector} { ... } 块内查 var() 引用
        m = re.search(
            rf"{re.escape(selector)}\s*\{{([^}}]*)\}}",
            html,
            flags=re.DOTALL,
        )
        assert m, f"未找到 {selector} CSS 规则"
        body = m.group(1)
        assert expected_var in body, (
            f"{selector} 块内未使用 {expected_var}（实际内容片段：{body[:120]}）"
        )
