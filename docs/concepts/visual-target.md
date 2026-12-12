# 视觉目标卡（结构化版）

> 本工具不依赖任何图像生成能力，视觉目标以**结构化文本卡**落盘，便于实现侧在 Phase 4 末尾对照真实截图。三个状态按"画面有什么"的客观描述写，禁止写"震撼""高级感"等形容词。

## 1. 起始态（`empty` / `loading`）

**画面类型**：浏览器桌面窗口（1440×900，FastAPI 服务端渲染，HTML + CSS Grid + 原生 JS）。

**画面元素**：

- 顶栏：`ICU 多药联合时序工作台` 标题（24px，`#2C5F8D`）+ 右下角当前时间戳（`#666`，12px）。
- 左栏（300px 宽）：患者列表骨架 —— 表头 `在床患者 / 床位` 两列，下方是 8 行灰色骨架条（`#E0E0E0` 高 48px，圆角 4px，1.2s 线性闪烁）。
- 中栏（680px 宽）：时间轴骨架 —— 顶部药名占位条 4 行（`#F5F5F5`），下方 24h 时间网格灰线（`#EEE`），中央 loading 旋转图标（CSS `@keyframes`，0.8s/转）+ 文案「正在拉取在床患者与 24h 多药时序…」`#999`。
- 右栏（300px 宽）：FHIR 资源预览空框 —— 标题「药学查房草稿」+ 占位文字「请先选中患者并点击生成草稿」`#BBB`。
- 状态徽章：右上角 `service_status=PENDING_DATA`，圆点 `#FFC107` 黄色。

## 2. 首个可用瞬间（`first-useful`）

**触发条件**：HL7 / HIS 视图任一源成功入站后，WebSocket `/ws/timeline/{patient_id}` 推送首条 MERGED 事件。

**画面元素**：

- 左栏：患者列表显示 1 行实际患者（`<EXAMPLE_PATIENT_ID>` 脱敏位、ICU-床号、姓名拼音首字母），选中态底色 `#E3F2FD`。
- 中栏：时间轴渲染出 24h 4 条药轨（升压药 / 镇静 / 抗凝 / 抗心律失常），每条药轨是一行横向 swimlane；事件用 8px 圆点 + 8px 短线段表示。
- 警示高亮：出现 `alert=true` 的事件时，圆点与前后 30s 短线段填充 `#E74C3C` 红，事件卡片左侧 4px 边条 `#E74C3C`。
- 鼠标 hover 单点事件：弹出 tooltip 卡片，显示 `drug_code_atc / dose_value+unit / effective_at / source_type / alert_reason`。
- 右栏：FHIR R4 MedicationAdministration JSON 预览（草稿底色 `#FFF8E1`），必填字段 `status / medicationCodeableConcept / subject.reference / effectiveDateTime / dosage.dose` 高亮。
- 状态徽章：`service_status=READY`，圆点 `#4CAF50` 绿。

## 3. 成形态（`confirmed` / `write-failed`）

**触发条件**：临床药师点击「确认回写」后，OAuth2 + FHIR POST 出站完成。

**画面元素（成功路径）**：

- 中栏对应事件：圆点从警示色 `#E74C3C` 切到确认色 `#4CAF50` 绿，0.5s 过渡动画（`transition: background-color 0.5s ease`）。
- 右栏：FHIR 资源预览从草稿态（`#FFF8E1`）切到已提交态，顶部新增绿色徽章「✓ 已写入 FHIR R4」+ `MedicationAdministration.id`（FHIR 服务端返回的逻辑 ID）。
- 状态栏：底部状态条从 `PENDING_CONFIRM` 切到 `CONFIRMED`（`#4CAF50`），写入 `confirmed_event` 表（带 `fhir_resource_id`）。
- 审计：每一步迁移产生一条 `audit_log` 行，浏览器顶部黄色小提示「已写入审计：`<payload_sha256 前 12 字符>`」3s 后淡出。

**画面元素（失败路径）**：

- 中栏对应事件：圆点切到灰色 `#9E9E9E`，右侧出现红色「×」图标。
- 右栏：FHIR 资源预览保留原 JSON 草稿（不消失），顶部新增灰色徽章「✗ 写入失败：HTTP 500 / FHIR_5XX」+ 「重试」按钮（点击后走 `POST /confirm` 重放）。
- 状态栏：`PENDING_CONFIRM → WRITE_FAILED`，落 `failed_event` 表（带原始 payload + HTTP 状态码 + error_code），UI 灰条 `#9E9E9E` 提示运维核查。

## 视觉语言总览

| 元素 | 规格 |
|------|------|
| 主色 | `#2C5F8D`（顶栏 / 标题 / 选中态底色） |
| 警示色 | `#E74C3C`（≥30% 剂量突变、错误徽章） |
| 确认色 | `#4CAF50`（FHIR POST 成功、状态徽章 READY） |
| 草稿底色 | `#FFF8E1`（FHIR 资源预览待确认） |
| 失败色 | `#9E9E9E`（FHIR POST 失败、灰色徽章） |
| 中性灰 | `#F5F5F5`（骨架占位）、`#EEE`（网格线）、`#999`（loading 文字） |
| 字体族 | `system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif` |
| 信息层级 | 顶栏 24px > 中栏事件卡片 16px > 副信息 12px，层级差 ≥6px |
| 留白密度 | 卡片间距 12px、内边距 16px、行高 1.5 |

## 可达性约束

- **仅使用当前依赖可达的渲染能力**：HTML + CSS Grid + 原生 JS（无 React / Vue / WebGL / 3D 库）。
- **状态互斥**：起始态 / 首个可用瞬间 / 成形态 三态在同一时刻**只能展示一种**，避免骨架与实际事件同屏。
- **CSS 变量集中管理**：所有颜色 / 间距 / 字号 走 `--primary / --alert / --confirmed / --draft-bg / --failed` 等设计令牌，禁在 JS 里硬编码色值。
- **可访问性**：警示色 `#E74C3C` 配文字 label「剂量突变 ≥30%」双重提示，不依赖颜色单独传递信息；灰态 `#9E9E9E` 同时配「×」图标与「写入失败」文字。
- **可核对产物**：三态均落到 `docs/screenshots/`（真实 Playwright headless Chromium 抓取），README 「概念 / 实测对照」小节诚实标注左/上为目标、右/下为实测，**禁止**生成事后效果图来抹平差距。
