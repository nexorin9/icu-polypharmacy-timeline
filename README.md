# ICU 多药联合时序工作台

> ICU 主治医师床旁打开浏览器 1.5 秒看到过去 24h 多药并行时序；剂量连续两次医嘱变化 ≥30% 自动打警示色；临床药师一键生成 FHIR R4 MedicationAdministration 草稿，确认后真实 POST 出站到院内 FHIR 服务端，失败落库不静默改数据。

把 HL7 v2 over MLLP 入站（OMI^Z73 / RAS^O17 / ORU^R40）与 HIS 视图（his_view.vital_drug_order）按 `patient_id + order_id` 多源 UNION 汇聚 + LEAD/LAG 窗口配对，连续两次变化 ≥30% 触发警示色；临床药师在面板一键生成 FHIR R4 MedicationAdministration 草稿，确认后走 OAuth2 client-credentials POST 出站，失败落 failed_event 不静默改数据。常驻服务形态：Python 3.11 + aiohttp / FastAPI + WebSocket + SQLite，HTML + CSS Grid + 原生 JS，禁 React / Vue。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| ICU 主治医师 | 床旁查房，需要看清过去 24h 升压药 / 抗心律失常药 / 镇静 / 抗凝 联合节律与剂量变化 | 同一时间轴上多药并行面板，突变（≥30%）自动打警示色 |
| ICU 临床药师 | 每日上午 10:00 药学查房，需要把护理执行、医嘱变更、检验回报同时对齐 | 跨源合并后的「执行—医嘱—化验」三轨时间轴 + 异常节律提示 |
| 信息科接口工程师 | HL7 MLLP 入站挂了新 RAS^O17，要确认是否被时序合并正确吸收 | 接收日志、归一化日志、合并日志三段结构化日志 + 重放入口 |

> **表格纪律**：本表只写**岗位口语 + 业务时刻 + 可核对产出**；HL7 / ASTM / REST 路径、状态枚举、webhook 参数等**一律放到**「命令 / API / 配置说明」。

## 能力要点

- **HL7 MLLP + HIS 视图双轨实时合并**：OMI^Z73 / RAS^O17 / ORU^R40 三类 HL7 v2 消息与 `his_view.vital_drug_order` 视图按 `patient_id + order_id` UNION 汇聚，按 `effective_at` + `arrival_at` 排定 sequence_no，时间轴毫秒级刷新。
- **剂量突变自动警示**：连续两次医嘱变化 ≥30% 触发警示色 `#E74C3C`，按 `patient_id + drug_code_atc` 分组按时间排序窗口计算，不串扰不同患者、不同药品。
- **FHIR R4 MedicationAdministration 一键草稿**：临床药师在浏览器内一键生成符合 FHIR R4 必填字段的资源草稿（status / medicationCodeableConcept / subject.reference / effectiveDateTime / dosage.dose + doseUnit / request），草稿底色 `#FFF8E1`。
- **OAuth2 client-credentials 真实出站**：确认后 POST 到院内 FHIR 服务端，2xx 写 `confirmed_event`（带 `fhir_resource_id`），非 2xx 写 `failed_event`（保留原始 payload + HTTP 状态码 + error_code），不静默重试。
- **SHA-256 幂等键去重**：同一 `order_id + effective_at + dose_value` 组合的 `MedicationAdministration.identifier` 在 32 字符前缀内唯一，重复 POST 自动短路返回已有资源 ID。
- **5 态状态机集中定义**：`COLLECTED → MERGED → PENDING_CONFIRM → CONFIRMED` / `WRITE_FAILED`，非法转换抛 `InvalidTransition`，每步迁移写 `audit_log`（含 `payload_sha256`）。
- **设计令牌 + 三态 UI**：颜色全部走 CSS 变量（`--primary #2C5F8D` / `--alert #E74C3C` / `--confirmed #4CAF50` / `--draft-bg #FFF8E1` / `--failed #9E9E9E`），起始 / 空 / 错误 三态互斥展示。
- **失败不静默改数据**：MLLP 断流 / JDBC 视图不可用 / FHIR token 过期 / 5xx / 网络超时 五类失败各自有结构化错误码 + 降级路径，浏览器可看到降级提示但不丢失已合并数据。

## 快速开始

### 依赖

- Python ≥ 3.11
- 可访问院内 HL7 MLLP 端口（默认测试用 `localhost:6661`）、HIS 只读 JDBC、以及院内 FHIR R4 服务端（OAuth2 client-credentials）
- 测试环境可无真实对接，全部走 SQLite + 本地 mock

### 安装

```bash
# 克隆后进入项目目录
cd icu-polypharmacy-timeline

# 创建虚拟环境
python -m venv .venv
source .venv/bin/activate          # Linux / macOS
# .venv\Scripts\activate            # Windows PowerShell

# 安装主清单（宽松版本，CI 默认）
pip install -r requirements.txt

# 可复现构建：使用锁文件（pip freeze 产出的精确版本）
# 用于生产环境部署 / 验收回归 —— 同样的 lock 保证同样的依赖图
pip install -r requirements.lock
```

> **主清单 vs 锁文件**：`requirements.txt` 用 `>=` 下限 + `<` 上限（如 `aiohttp>=3.9,<4`），
> 便于日常升级与依赖兼容；`requirements.lock` 用 `==` 精确版本（如 `aiohttp==3.14.1`），
> 保证可复现构建。本地装漂移时跑 `pip freeze > requirements.lock` 重新对齐锁文件。

### 配置

复制示例配置文件并按需修改：

```bash
cp .env.example .env
# 编辑 .env，填入真实凭据位（MLLP / HIS / FHIR / OpenAI）
```

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `MLLP_BIND_HOST` | `0.0.0.0` | HL7 MLLP 入站绑定地址 |
| `MLLP_BIND_PORT` | `6661` | HL7 MLLP 入站端口 |
| `HIS_DB_URL` | `postgresql://readonly@localhost:5432/his` | HIS 直连 JDBC URL |
| `HIS_DB_READONLY_USER` | `readonly` | HIS 只读账号 |
| `HIS_DB_READONLY_PASS` | （留空） | HIS 只读密码 |
| `FHIR_BASE_URL` | `https://fhir.local/fhir` | FHIR R4 服务端基地址 |
| `FHIR_TOKEN_URL` | `https://auth.local/oauth/token` | OAuth2 token 端点 |
| `FHIR_CLIENT_ID` | （留空） | FHIR client_id |
| `FHIR_CLIENT_SECRET` | （留空） | FHIR client_secret |
| `BIND_HOST` | `0.0.0.0` | FastAPI / Web UI 监听地址 |
| `BIND_PORT` | `8080` | FastAPI / Web UI 监听端口 |
| `DB_PATH` | `data/icu_polypharmacy.db` | SQLite 持久化路径 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | ModelGateway base_url |
| `OPENAI_API_KEY` | （留空） | OpenAI-compatible API key |
| `OPENAI_MODEL` | `gpt-4o-mini` | 模型名 |
| `OPENAI_TIMEOUT` | `10` | 模型调用超时（秒） |
| `FHIR_TIMEOUT` | `15` | FHIR POST 超时（秒） |
| `ADMIN_TOKEN` | （留空） | 管理员接口 token |

> 真实凭据**绝不**写入代码或本 README，全部从 `.env` 读，源码零硬编码。

### 构建与验证

```bash
# 启动服务（后台）
python -m icu_polypharmacy_timeline.run &

# 注入脱敏样例数据
curl -X POST http://127.0.0.1:8080/inject/hl7 \
     -H 'Content-Type: text/plain' \
     --data-binary @sample.ras_o17.hl7

curl -X POST http://127.0.0.1:8080/inject/his-view \
     -H 'Content-Type: application/json' \
     -d @sample.his_view.json

# 打开浏览器访问 http://127.0.0.1:8080/
# 应看到 ICU 在床患者列表 + 24h 多药联合时序面板

# 跑测试套件
pytest -q
```

### 主命令速查

```bash
# 启动常驻服务（HL7 入站 + HIS 轮询 + FastAPI + WebSocket）
python -m icu_polypharmacy_timeline.run

# 单元 / 集成测试
pytest -q                                        # 全部测试
pytest tests/test_change_detect.py -q            # 仅突变阈值测试
pytest tests/test_state_machine.py -q            # 仅状态机测试

# 导出某患者 24h 时间轴
curl -OJ http://127.0.0.1:8080/timeline/<patient_id>/export.csv
curl -OJ http://127.0.0.1:8080/timeline/<patient_id>/export.json

# 查询审计日志
curl 'http://127.0.0.1:8080/audit?order_id=<id>' \
     -H "Authorization: Bearer $ADMIN_TOKEN"

# 状态统计
curl http://127.0.0.1:8080/stats
```

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `MLLP_BIND_HOST` | `0.0.0.0` | HL7 MLLP 入站绑定网卡 |
| `MLLP_BIND_PORT` | `6661` | HL7 MLLP 入站 TCP 端口 |
| `HIS_DB_URL` | `postgresql://readonly@localhost:5432/his` | HIS 直连 JDBC |
| `HIS_DB_READONLY_USER` | `readonly` | HIS 只读账号 |
| `HIS_DB_READONLY_PASS` | （环境变量） | HIS 只读密码 |
| `FHIR_BASE_URL` | `https://fhir.local/fhir` | FHIR R4 基地址 |
| `FHIR_TOKEN_URL` | `https://auth.local/oauth/token` | OAuth2 token 端点 |
| `FHIR_CLIENT_ID` | （环境变量） | FHIR client_id |
| `FHIR_CLIENT_SECRET` | （环境变量） | FHIR client_secret |
| `BIND_HOST` | `0.0.0.0` | FastAPI 监听地址 |
| `BIND_PORT` | `8080` | FastAPI 监听端口 |
| `DB_PATH` | `data/icu_polypharmacy.db` | SQLite 文件路径 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | ModelGateway base_url |
| `OPENAI_API_KEY` | （环境变量） | OpenAI-compatible API key |
| `OPENAI_MODEL` | `gpt-4o-mini` | 模型名 |
| `OPENAI_TIMEOUT` | `10` | 模型超时（秒） |
| `FHIR_TIMEOUT` | `15` | FHIR POST 超时（秒） |
| `ADMIN_TOKEN` | （环境变量） | 管理员接口鉴权 token |

### CLI 子命令 / 接口端点

| 端点 / 命令 | 用途 | 关键参数 |
|-------------|------|----------|
| `GET /` | 浏览器首页（患者列表 + 时间轴） | — |
| `GET /patients` | 当前 ICU 在床患者 JSON 列表 | — |
| `GET /timeline/{patient_id}` | 该患者 24h 时间轴 HTML | `patient_id` |
| `GET /ws/timeline/{patient_id}` | 该患者时间轴 WebSocket 实时推送 | `patient_id` |
| `POST /inject/hl7` | 注入 HL7 v2 测试报文（调试用） | 请求体：原始 HL7 |
| `POST /inject/his-view` | 注入 HIS 视图测试行（调试用） | 请求体：JSON 行 |
| `POST /confirm` | 临床药师确认 FHIR 草稿，触发 POST 出站 | `event_id` |
| `GET /timeline/{patient_id}/export.csv` | 导出 24h CSV（utf-8-sig） | `patient_id` |
| `GET /timeline/{patient_id}/export.json` | 导出 24h JSON | `patient_id` |
| `GET /audit` | 审计日志查询 | `order_id` / `from_state` / `to_state` / `since` |
| `GET /stats` | 5 态计数（COLLECTED / MERGED / PENDING_CONFIRM / CONFIRMED / WRITE_FAILED） | — |
| `GET /admin/stuck` | 卡住事件列表（PENDING_CONFIRM 超阈值） | `threshold_minutes` |
| `POST /admin/reset/{event_id}` | 手动重置事件状态（写 audit_log） | `event_id` |
| `GET /docs` | FastAPI 自动生成的 OpenAPI Swagger UI | — |
| `GET /openapi.json` | OpenAPI JSON Schema | — |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| MLLP 端口占用 / 权限不足 | 启动日志 `error_code=MLLP_BIND_FAILED` | 指数退避重试 3 次（1s / 2s / 4s），最终失败降级到「无 MLLP 入站」模式，服务不崩溃 |
| HL7 报文解析失败 | `parsing_failed` 状态 + 结构化日志 | 显式记失败，不静默丢弃 |
| HIS 视图连接失败 | UI 灰条「HIS 视图不可用」 | 30s 间隔重连，恢复后自动标 `is_available=True` |
| FHIR token 过期 | 401 响应 | 自动刷新 token 后重试一次 |
| FHIR POST 5xx | UI 灰色 `#9E9E9E` + `error_code=FHIR_5XX` | 落 `failed_event`，不静默重试 |
| FHIR POST 超时 | UI 灰色 + `error_code=FHIR_TIMEOUT` | 落 `failed_event`，可由管理员手动重试 |
| FHIR POST 401/403 | `error_code=FHIR_AUTH_CONFIG_ERROR` | 不重试，需运维核查凭据 |
| 模型不可达 / 超时 / 解析失败 | UI 不变 | 走 `deterministic_fallback` 基于规则生成 FHIR 草稿 |
| 重复 idempotency_key POST | UI 绿色（已成功过） | 短路返回已有 `fhir_resource_id` |

### 对接现有系统

| 集成面 | 协议 | 读写 | 凭据位 |
|--------|------|------|--------|
| HL7 MLLP 入站 | TCP + MLLP 帧（0x0B 起 / 0x1C0D 止） | 读 | `MLLP_BIND_HOST` / `MLLP_BIND_PORT` |
| HIS 视图 | JDBC（psycopg2）+ 只读账号 | 读 | `HIS_DB_URL` / `HIS_DB_READONLY_USER` / `HIS_DB_READONLY_PASS` |
| FHIR R4 出站 | HTTPS + OAuth2 client-credentials | 写 | `FHIR_BASE_URL` / `FHIR_TOKEN_URL` / `FHIR_CLIENT_ID` / `FHIR_CLIENT_SECRET` |
| OpenAI-compatible 模型 | HTTPS + JSON | 读 | `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` |

> 本地开发无真实对接时，全部走 SQLite + 本地 mock；生产配置默认直连真实端点，凭据从环境变量读。

## 典型场景

### 场景 1：ICU 主治医师床旁查房（多药突变发现）

1. 医生走到床旁，打开浏览器访问 `http://<host>:<port>/`
2. 患者列表点选某 ICU 在床患者，自动进入该患者 24h 时间轴面板
3. 浏览器毫秒级渲染 HL7 给药事件 + HIS 视图医嘱变更的合并时序
4. 同一药品连续两次医嘱剂量变化 ≥30% 自动打警示色 `#E74C3C`，节律突变区间高亮
5. 医生据此判断是否调整泵速或换药

```bash
# 浏览器操作；无需 CLI
# 若需导出当天时序给主任查房：
curl -OJ http://127.0.0.1:8080/timeline/<patient_id>/export.csv
```

### 场景 2：ICU 临床药师上午药学查房（FHIR 草稿确认回写）

1. 药师 10:00 打开时间轴面板，从患者列表选定本次查房对象
2. 点击「生成药学查房草稿」，浏览器在右侧弹出 FHIR R4 MedicationAdministration 资源预览
3. 草稿底色 `#FFF8E1`（待确认）；查看 ATC 编码 / 剂量 / 时间无误后点击「确认回写」
4. 系统走 OAuth2 client-credentials 拿 token，POST 到院内 FHIR 服务端
5. 2xx → 状态变绿 `#4CAF50`，`confirmed_event` 表写入 `fhir_resource_id`；非 2xx → 状态变灰 `#9E9E9E`，`failed_event` 表保留原始 payload + HTTP 状态码

```bash
# 浏览器操作；等价的 CLI 重放入口：
curl -X POST http://127.0.0.1:8080/confirm \
     -H 'Content-Type: application/json' \
     -d '{"event_id": "<event_id>"}'
```

### 场景 3：信息科接口工程师联调 RAS^O17（重放 + 日志排查）

1. 信息科接好 MLLP 客户端，向 `MLLP_BIND_HOST:MLLP_BIND_PORT` 发送一条 RAS^O17 报文
2. 系统接收 → hl7apy 解析 → 按 `MSH/PID/OBR/OBX/RXA` 强结构切分 → 归一化写 `raw_event`
3. HIS 视图轮询拉到对应 `order_id` 的医嘱 → UNION 汇聚 → `merged_event` 写入
4. 信息科查看结构化日志（`message_type` / `order_id` / `state` 字段齐备）确认吸收正确
5. 若异常，可走重放入口重新投递并观察 sequence_no 是否一致

```bash
# 联调注入（调试接口，仅内网可达）：
curl -X POST http://127.0.0.1:8080/inject/hl7 \
     -H 'Content-Type: text/plain' \
     --data-binary @sample.ras_o17.hl7

# 查审计：
curl 'http://127.0.0.1:8080/audit?order_id=<id>' \
     -H "Authorization: Bearer $ADMIN_TOKEN"
```

## 输出样例

### 时间轴 JSON（`GET /timeline/<patient_id>` 部分字段）

```json
{
  "patient_id": "ICU-001",
  "window_hours": 24,
  "events": [
    {
      "order_id": "ORD-20261016-0001",
      "drug_code_atc": "C01CA04",
      "dose_value": 0.20,
      "dose_unit": "mg/kg/min",
      "route_code": "IV",
      "effective_at": "2026-10-16T08:12:00+08:00",
      "source_type": "HL7",
      "alert": false
    },
    {
      "order_id": "ORD-20261016-0001",
      "drug_code_atc": "C01CA04",
      "dose_value": 0.32,
      "dose_unit": "mg/kg/min",
      "route_code": "IV",
      "effective_at": "2026-10-16T11:45:00+08:00",
      "source_type": "HIS",
      "alert": true,
      "alert_reason": "dose_delta_pct=0.60 >= 0.30"
    }
  ]
}
```

### 状态统计（`GET /stats`）

```json
{
  "COLLECTED": 12,
  "MERGED": 248,
  "PENDING_CONFIRM": 6,
  "CONFIRMED": 183,
  "WRITE_FAILED": 2,
  "as_of": "2026-10-16T15:00:00+08:00"
}
```

### 导出 CSV 列（`GET /timeline/<patient_id>/export.csv`）

```
effective_at,drug_code_atc,dose_value,dose_unit,route_code,source_type,alert,state
2026-10-16T08:12:00+08:00,C01CA04,0.20,mg/kg/min,IV,HL7,false,MERGED
2026-10-16T11:45:00+08:00,C01CA04,0.32,mg/kg/min,IV,HIS,true,PENDING_CONFIRM
```

> **截图与终端回显**：见 `docs/screenshots/` 下的三张真实运行截图（Playwright headless Chromium 抓取，1440×900，无后期合成）。

## 概念 / 实测对照

### 视觉目标

起始态：浏览器顶栏导航 + 左栏患者列表（空态：「暂无患者，请确认 HIS 视图已配置」+ 刷新按钮）+ 中栏时间轴骨架（loading 进度条）+ 右栏 FHIR 预览空框。

首个可用瞬间：选中某 ICU 患者后，时间轴在 1.5s 内渲染 24h 多药并行条带（升压药 / 镇静 / 抗凝 各一行），节律突变事件用 `#E74C3C` 高亮，右侧弹出 FHIR R4 MedicationAdministration 资源预览（草稿底色 `#FFF8E1`）。

成形态：药师点击「确认回写」后，对应条带底色变绿 `#4CAF50`，右栏展示 FHIR 服务端返回的 `MedicationAdministration.id`；若失败变灰 `#9E9E9E` 并展示原始 payload + HTTP 状态码。

> 没有图像生成能力时此处只写结构化视觉目标卡，**不要伪造图片**。本工具的视觉目标以结构化卡形式落盘到 [`docs/concepts/visual-target.md`](docs/concepts/visual-target.md)，含三态文本描述、配色色值、字体族与可达性约束，便于实现侧在 Phase 4 末尾对照真实截图。

### 实测证据

真实运行截图见 `docs/screenshots/`，由 Task 37 在 Phase 4 收尾时采集：

- `docs/screenshots/01-patient-list.png` — 起始态（患者列表）
- `docs/screenshots/02-timeline-with-alert.png` — 首个可用瞬间（24h 时序 + 警示色）
- `docs/screenshots/03-fhir-preview-confirmed.png` — 成形态（FHIR 预览 + 确认回写）

![患者列表起始态](docs/screenshots/01-patient-list.png)

![24h 多药时序 + 警示色](docs/screenshots/02-timeline-with-alert.png)

![FHIR 资源预览 + 确认回写](docs/screenshots/03-fhir-preview-confirmed.png)

> **诚实标注**：左/上为视觉目标，右/下为真实实测。目标与实现在视觉上**必然有差距**，写清差在哪，**不要**声称两者完全一致，也**不要**生成「事后效果图」来抹平差距。

## 架构与数据流

```
┌────────────────────────────────────────────────────────────────────────┐
│                          HL7 v2 over MLLP 入站                          │
│  (OMI^Z73 / RAS^O17 / ORU^R40)                                         │
│  TCP :6661  MLLP 帧 (0x0B 起 / 0x1C0D 止)                             │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ 强结构切分 MSH/PID/OBR/OBX/RXA
              ▼
┌────────────────────────────────────────────────────────────────────────┐
│                       raw_event (SQLite · 采集)                          │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ UNION 汇聚 (patient_id + order_id)
              ▼
┌────────────────────────────────────────────────────────────────────────┐
│                    HIS 视图 JDBC 只读直连                               │
│         his_view.vital_drug_order                                       │
│         (psycopg2 + readonly 账号)                                      │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ rows_to_events 归一化
              ▼
┌────────────────────────────────────────────────────────────────────────┐
│             merged_event (SQLite · 合并 + LEAD/LAG 窗口)                │
│  prev_effective_at / prev_dose_value / time_delta_min / dose_delta_pct │
│  sequence_no + source_type                                              │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ detect_dose_changes (>=30%)
              ▼
┌────────────────────────────────────────────────────────────────────────┐
│            alert=True → PENDING_CONFIRM (草稿底色 #FFF8E1)              │
│            OpenAI-compatible ModelGateway → deterministic_fallback     │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ build_medication_administration + idempotency_key (SHA-256)
              ▼
┌────────────────────────────────────────────────────────────────────────┐
│   OAuth2 client-credentials → POST [base]/MedicationAdministration     │
│   Content-Type: application/fhir+json                                   │
└─────────────┬──────────────────────────────────────────────────────────┘
              │ 2xx                                        │ 非 2xx
              ▼                                            ▼
┌─────────────────────────────┐    ┌──────────────────────────────────────┐
│  confirmed_event            │    │  failed_event (原始 payload + 状态码) │
│  fhir_resource_id           │    │  不静默重试                          │
│  状态变绿 #4CAF50           │    │  状态变灰 #9E9E9E                    │
└─────────────┬───────────────┘    └────────────┬─────────────────────────┘
              │                                 │
              └─────────────┬───────────────────┘
                            ▼
            ┌───────────────────────────────────┐
            │  FastAPI + WebSocket 实时推送到浏览器 │
            │  /ws/timeline/{patient_id}        │
            └───────────────────────────────────┘
```

### 关键不变量

- **幂等键唯一性**：同一 `order_id + effectiveDateTime + dose_value` 的 SHA-256 前 32 字符完全一致，重复 POST 自动短路返回已有资源 ID，不写新 `confirmed_event` 行。
- **5 态状态机不可绕过**：所有状态迁移走 `state.transition()`，非法转换立即抛 `InvalidTransition`，无静默兜底。
- **失败不静默改数据**：FHIR POST 5xx / 超时 / 401 / 403 均落 `failed_event`（保留原始 payload + HTTP 状态码 + error_code），UI 灰色提示。
- **凭据零硬编码**：所有 MLPP / HIS / FHIR / OpenAI 凭据从环境变量读，源码 grep 不到明文。
- **结构化日志强制字段**：每条日志含 `timestamp / level / module / message_type / order_id / state / latency_ms`，缺失字段显式记 `_missing_field_<name>`。

## 安全与合规边界

- **临床辅助定位**：本工具**仅**做给药事件的合并、节律突变提示与 FHIR 草稿生成；**不**输出诊断、不**输出**治疗建议、不**自动签名**或代签；最终决策与回写确认由 ICU 主治医师与临床药师完成。
- **只读 HIS 直连**：HIS 视图使用只读账号直连，**禁止**任何写回；如需调整数据须经正式接口申请。
- **FHIR 出站授权**：FHIR POST 出站走 OAuth2 client-credentials，凭据从环境变量读；token 提前 60s 刷新；401/403 视为配置错误不重试。
- **本地 mock 仅用于开发**：本地开发可用 `FHIR_MOCK_PORT` 启用内置 mock；生产配置默认直连真实 FHIR 服务端。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 服务启动 | `python -m icu_polypharmacy_timeline.run &` | 监听 `BIND_HOST:BIND_PORT`，日志含 `module=run state=LISTENING` |
| 注入 HL7 | `curl -X POST http://127.0.0.1:8080/inject/hl7 --data-binary @sample.ras_o17.hl7` | HTTP 200，日志含 `message_type=RAS^O17 order_id=...` |
| 注入 HIS 视图 | `curl -X POST http://127.0.0.1:8080/inject/his-view -d @sample.his_view.json` | HTTP 200，日志含 `source_type=HIS order_id=...` |
| 患者列表 | `curl http://127.0.0.1:8080/patients` | 非空 JSON 数组 |
| 时间轴 | `curl http://127.0.0.1:8080/timeline/<patient_id>` | 24h 内事件 JSON，含 `alert` 字段 |
| 突变警示 | 注入两次剂量变化 ≥30% 的样例 | 该事件 `alert=true`，浏览器 CSS 类 `alert` 渲染 `#E74C3C` |
| 草稿生成 | 点击「生成药学查房草稿」 | 右栏出现 FHIR R4 MedicationAdministration JSON |
| 确认回写 2xx | mock FHIR 返回 200 | 状态 `#4CAF50`，`confirmed_event` 写入 `fhir_resource_id` |
| 失败落库 | mock FHIR 返回 500 | 状态 `#9E9E9E`，`failed_event` 保留 payload + status_code=500 |
| 幂等键去重 | 同一草稿确认两次 | 第二次短路返回已有 `fhir_resource_id`，不写新行 |
| 状态统计 | `curl http://127.0.0.1:8080/stats` | 5 态计数 + `as_of` 时间戳 |
| 审计日志 | `curl 'http://127.0.0.1:8080/audit?order_id=<id>' -H "Authorization: Bearer $ADMIN_TOKEN"` | 含 `actor / from_state / to_state / at / payload_sha256` |
| 单元测试 | `pytest -q` | 全部通过 |
| 突变阈值边界 | `pytest tests/test_change_detect.py -q` | 29.9% 不触发、30.0% 触发、30.1% 触发 |

## 项目结构

```
icu-polypharmacy-timeline/
├── README.md                                 # 中文产品说明书（本文件）
├── LICENSE                                   # MIT 许可
├── qrcode.jpg                                # 公众号关注二维码（README 引用）
├── requirements.txt                          # 主依赖清单（宽松版本）
├── requirements.lock                         # 锁定版本（pip freeze 产出）
├── .env.example                              # 环境变量示例（真实凭据从 .env 读）
├── .gitignore                                # Git 忽略规则
├── docs/
│   ├── concepts/                             # 视觉目标（结构化卡或概念图）
│   └── screenshots/                          # 真实运行截图（Phase 4 收尾采集）
├── data/                                     # SQLite 运行时持久化（运行时生成）
├── logs/                                     # 结构化 JSON 日志（运行时生成）
├── migrations/                               # 数据库 schema 版本化迁移脚本
│   ├── 0001_init.sql                         # 4 张表 + audit_log + 索引 + 触发器
│   └── 0002_add_event_order.sql              # sequence_no + source_type
├── src/
│   └── icu_polypharmacy_timeline/
│       ├── __init__.py                       # 包初始化
│       ├── config.py                         # 环境变量集中加载（凭据零硬编码）
│       ├── run.py                            # 入口：启动 MLLP + HIS 轮询 + FastAPI
│       ├── db.py                             # SQLite 4 表 + audit_log + CRUD
│       ├── state.py                          # 5 态状态机 + 转换守卫
│       ├── log.py                            # 结构化 JSON 日志格式器
│       ├── migrate.py                        # 数据库 schema 版本管理
│       ├── config_watcher.py                 # 配置文件热重载
│       ├── ingest/
│       │   ├── mllp.py                       # HL7 v2 over MLLP 入站解析
│       │   ├── mllp_resilience.py            # 端口绑定重试 + 断流清理
│       │   ├── his_view.py                   # HIS 视图只读直连 + 心跳
│       │   └── his_degrade.py                # JDBC 不可用降级
│       ├── merge/
│       │   ├── align.py                      # UNION 汇聚 + LEAD/LAG 窗口配对
│       │   ├── event_order.py                # 多源到达时间排序
│       │   ├── change_detect.py              # 剂量突变 ≥30% 检测
│       │   └── validate.py                   # UNION 视图行数 / 字段 / 状态机校验
│       ├── draft/
│       │   ├── fhir_resource.py              # FHIR R4 MedicationAdministration 构建
│       │   ├── fhir_validate.py              # jsonschema 校验
│       │   └── idempotency.py                # SHA-256 幂等键
│       ├── outbound/
│       │   ├── token_cache.py                # OAuth2 token 缓存 + 提前 60s 刷新
│       │   └── fhir_post.py                  # FHIR POST 出站 + 失败落库
│       ├── gateway/
│       │   └── model_gateway.py              # OpenAI-compatible ModelGateway + 降级
│       └── web/
│           ├── server.py                     # FastAPI 路由 + OpenAPI 元数据
│           ├── ws_resilience.py              # WebSocket 广播 + ping/pong
│           ├── export.py                     # CSV / JSON 导出端点
│           ├── audit_api.py                  # /audit + /stats 端点
│           ├── admin.py                      # /admin/stuck + /admin/reset
│           └── static/
│               ├── index.html                # 三栏布局 + 设计令牌 + 三态
│               └── app.js                    # WebSocket + 时间轴渲染 + 警示色
└── tests/                                    # 单元 / 集成 / 端到端测试
    ├── conftest.py                           # pytest fixtures
    ├── test_config.py                        # 配置加载
    ├── test_db.py                            # schema 与 CRUD
    ├── test_state_machine.py                 # 5 态状态机迁移
    ├── test_mllp_parser.py                   # HL7 三类消息解析
    ├── test_mllp_resilience.py               # MLLP 绑定重试 + 断流
    ├── test_his_view.py                      # HIS 视图只读直连
    ├── test_his_degrade.py                   # JDBC 不可用降级
    ├── test_align.py                         # UNION + LEAD/LAG 配对
    ├── test_event_order.py                   # 多源到达时间排序
    ├── test_change_detect.py                 # 突变阈值边界参数化
    ├── test_validate.py                      # UNION 视图行数 / 字段 / 状态机校验
    ├── test_fhir_resource.py                 # FHIR R4 必填字段
    ├── test_fhir_validate.py                 # jsonschema 校验
    ├── test_idempotency.py                   # SHA-256 幂等键
    ├── test_idempotency_dedup.py             # 重复 POST 去重深测
    ├── test_fhir_post.py                     # FHIR POST 出站 + 失败落库
    ├── test_fhir_failure_modes.py            # 5xx / 超时 / 401 分类
    ├── test_token_refresh.py                 # token 过期前 60s 刷新
    ├── test_model_gateway.py                 # ModelGateway 协议兼容性
    ├── test_model_gateway_fallback.py        # 不可达 / 超时 / 解析失败降级
    ├── test_web_server.py                    # FastAPI 路由 + WebSocket
    ├── test_websocket_reconnect.py           # WebSocket 断线重连
    ├── test_alert_rendering.py               # 警示色 #E74C3C CSS 类断言
    ├── test_ui_three_states.py               # loading / empty / error 互斥
    ├── test_design_tokens.py                 # CSS 变量合规性
    ├── test_export.py                        # CSV / JSON 24h 导出
    ├── test_audit_api.py                     # /audit + /stats 端点
    ├── test_log_format.py                    # 结构化 JSON 日志
    ├── test_config_watcher.py                # 配置文件热重载
    ├── test_migrate.py                       # 数据库迁移
    ├── test_dependencies.py                  # requirements.lock 一致性
    ├── test_admin_endpoints.py               # 管理员接口鉴权
    ├── test_openapi.py                       # OpenAPI Schema 自动生成
    ├── test_invariants.py                    # 幂等 / 状态机 / 突变阈值不变量
    ├── test_protocol_compat.py               # OpenAI-compatible 协议兼容性
    └── test_e2e.py                           # 端到端主路径
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)