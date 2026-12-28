# YogduOJ 判题机 · 接口契约 v1.4

> 上位依据：《YodguOJ 判题机接口文档 v0.1》（`api文档.docx`）。
> 本文件是判题机组的下位开发契约，只能细化原始接口规定，**不得改变原始规定**；冲突时以原始接口文档为准。
> 文中标注「实现建议」的条目属于本期实现方案，不是原始接口规定；标注「待确认」的条目需网站组或项目负责人确认。
> 改字段、状态码、状态名：**先对齐原始接口文档，再改本文件，最后才改代码**。

---

## 0. 本期范围

本期只做**接单层**：PUT 发单、GET 查单、状态管理、幂等处理、请求校验、鉴权、SQLite 持久化、假 Worker、HTTP 接口验收测试。

**本期不碰**：真实编译 / 执行 / 结果比对 / 题包下载 / 沙箱 / Docker / 前端 / AI 分析。

---

## 1. 名词

| 名词 | 含义 |
|---|---|
| `job_id` | 任务单号。**由网站为每次评测生成**，使用小写连字符格式的 UUID；判题机不得自行生成或替换 |
| `status` | 任务进度：`QUEUED` / `RUNNING` / `FINISHED` |
| `verdict` | 评测结论：`AC` / `WA` / `CE` / `RE` / `TLE` / `MLE` / `SYSTEM_ERROR` |
| `result` | 任务结束后的结果对象，未结束为 `null` |
| `diagnostics` | `result` 内的诊断块：`compile_log` 与 `runtime_error` |

**`status` 和 `verdict` 是两个字段**，不许合并。

---

## 2. 接口

基础地址（本地）：`http://127.0.0.1:5001`
跨机联调：服务默认监听 `0.0.0.0:5001`（`config.json` 的 `host` / `port` 可配置，环境变量 `HOST` / `PORT` 可覆盖），同一局域网内其他机器用 `http://<服务端本机局域网 IP>:5001` 访问；当前联调地址为 `http://10.31.25.3:5001`（服务端 IP 重连网络后可能变化，联调前先确认）。
所有请求/响应体均为 UTF-8 JSON，请求带 `Content-Type: application/json`。

### 2.1 鉴权（所有接口）

```http
Authorization: Bearer <服务令牌>
```

原始文档首版建议使用 Bearer 服务令牌；服务凭据缺失或无效 → `401`。

实现建议：服务端 token 从 `config.json` 的 `service_token` 读取（环境变量 `JUDGE_TOKEN` 可覆盖）；默认 `dev-token`（待确认，不作为对外接口规定）。

### 2.2 `PUT /judge_api/jobs/{job_id}` —— 发单

`job_id` 由网站为每次评测生成，使用**小写连字符格式的 UUID**（如 `4d2142c9-4e21-4b48-9d7a-f97582585cc9`，格式 `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`）；不满足 → `400`。

- 首次派单前，网站保存 `submission_id` 与 `job_id` 的对应关系以及原请求内容。
- 派单超时后，网站使用原 ID 和原请求内容重试。
- 主动重判使用新的 ID。
- 任务改派或内部重试时，`job_id` 保持不变。

请求体四个字段（全部必填，字段名不得改动）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `source_code` | string | 完整的 UTF-8 程序源码 |
| `metadata` | object | 本次提交的执行参数。首版要求 `metadata.language`，建议枚举为 `cpp17`、`python3` |
| `bundle_sha256` | string | 题包 ZIP 完整字节的 SHA-256，小写十六进制，共 64 位 |
| `bundle_url` | string | 网站提供的、指向固定题目版本的题包下载地址 |

请求示例（哈希为格式占位，联调时使用实际 ZIP 的摘要）：

```json
{
  "source_code": "a, b = map(int, input().split())\nprint(a + b)\n",
  "metadata": {"language": "python3"},
  "bundle_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "bundle_url": "https://web.example.test/judge-bundles/aplusb/1.zip"
}
```

说明：

- 原始文档未规定 `source_code`、`bundle_url` 等字段的长度上限；请求长度上限属于待定事项（见第 10 节），不得写成正式接口限制。实现可暂设保护性上限（实现建议，待确认）。
- 首版语言枚举保持 `cpp17`、`python3`。
- 请求中的未知字段：忽略、不算错、不参与内容比较（实现建议，待确认）。

响应：

| 状态码 | 含义 | 响应体 |
|---|---|---|
| `202` | 首次接单：持久化任务并登记为 `QUEUED` | `{job_id, status:"QUEUED", result:null}` |
| `200` | 相同 ID、相同请求内容：返回已有任务当前状态，沿用原任务（**不新建**） | `{job_id, status, result}` |
| `409` | 相同 ID、不同请求内容：不覆盖原任务 | 错误体 |
| `400` | 任务 ID 格式无效、JSON 无效、字段缺失或字段值不受支持 | 错误体 |
| `401` | 服务凭据缺失或无效 | 错误体 |
| `503` | 服务暂时无法接单，网站可稍后重试 | 错误体 |

首次接单与重复下单的响应结构均与查询接口一致。

### 2.3 `GET /judge_api/jobs/{job_id}` —— 查单

使用同一服务凭据。

| 状态码 | 含义 | 响应体 |
|---|---|---|
| `200` | 已知任务查询成功 | `{job_id, status, result}` |
| `400` | 任务 ID 格式无效 | 错误体 |
| `401` | 服务凭据缺失或无效 | 错误体 |
| `404` | 查询的任务 ID 不存在 | 错误体 |
| `503` | 服务暂时无法查询，网站可稍后重试 | 错误体 |

- 网站应在查询到终态（`FINISHED`）后保存结果并停止轮询。
- 单次查询超时或返回 `503` 时，网站保留已知状态并稍后再查。
- 已经完成的评测即使判为 `SYSTEM_ERROR`，查询接口仍返回 `200`。

### 2.4 `result` 结构

终态响应示例：

```json
{
  "job_id": "4d2142c9-4e21-4b48-9d7a-f97582585cc9",
  "status": "FINISHED",
  "result": {
    "verdict": "WA",
    "diagnostics": {
      "compile_log": null,
      "runtime_error": null
    }
  }
}
```

`verdict` 枚举：

| verdict | 含义 |
|---|---|
| `AC` | 通过 |
| `WA` | 输出错误 |
| `CE` | 编译失败 |
| `RE` | 运行错误 |
| `TLE` | 超时 |
| `MLE` | 超出内存限制 |
| `SYSTEM_ERROR` | 题包获取、校验或评测基础设施故障，服务侧重试结束后给出 |

`diagnostics`：

- `compile_log`：经过清理和长度限制的编译诊断；没有对应信息时为 `null`。
- `runtime_error`：服务归类的运行错误类型字符串；没有对应信息时为 `null`。
- 诊断字段只提供适合向提交者公开的信息；**不得向外返回隐藏输入、标准答案和程序输出**。

`QUEUED` / `RUNNING` 时 `result` 为 `null`；`FINISHED` 时 `result` 为上述结果对象。
**不得新增 `time_ms`、`memory_kb`、`message` 字段**，除非原始文档后续正式增加。

### 2.5 HTTP 状态码与错误响应

| 状态码 | 含义 |
|---|---|
| `200` | 已知任务查询成功，或相同 ID、相同请求内容重复提交 |
| `202` | 首次接单成功，任务进入 `QUEUED` |
| `400` | 任务 ID 格式无效、JSON 无效、字段缺失或字段值不受支持 |
| `401` | 服务凭据缺失或无效 |
| `404` | 查询的任务 ID 不存在 |
| `409` | 相同任务 ID 已绑定不同请求内容 |
| `503` | 服务暂时无法接单或查询，网站可稍后重试 |

- `503` 必须保留；不得因本期暂不实现队列背压而删除。原始文档未规定 `Retry-After` 为必填响应头，不要求返回。
- 实现约定（2026-12-28 落地）：SQLite 被锁、数据库暂不可用、内部未捕获异常时，PUT / GET 返回 `503` 统一错误体，不返回 HTML 或空 body；正常 `200`/`202`/`400`/`401`/`404`/`409` 行为不变。不实现队列背压 / 限流。
- `SYSTEM_ERROR` 是评测结果（`verdict`），不是 HTTP 状态码。
- 错误响应统一 JSON 结构：

```json
{"error": {"code": "INVALID_REQUEST", "message": "Unsupported language"}}
```

- 网站主要根据 HTTP 状态码处理错误，`message` 用于排查问题。
- 原始文档仅给出 `INVALID_REQUEST` 示例，未定义正式错误码枚举。实现可自行给出便于排查的 `code`（如实现建议：`INVALID_JOB_ID`、`INVALID_BODY`、`INVALID_FIELD`、`UNAUTHORIZED`、`NOT_FOUND`、`METHOD_NOT_ALLOWED`、`JOB_CONFLICT`、`SERVICE_UNAVAILABLE`），但**不得将其视为双方已确认的正式约定**（待确认）。

---

### 2.6 服务端配置（实现建议）

服务端运行参数存放在仓库根目录 `config.json`，由 `config.py` 读取并校验；优先级（高 → 低）：环境变量 > `config.json` > 内置默认值。

| 配置项（JSON） | 默认值 | 环境变量覆盖 | 说明 |
|---|---|---|---|
| `host` | `0.0.0.0` | `HOST` | 监听地址 |
| `port` | `5001` | `PORT` | 监听端口（1–65535） |
| `database_path` | `judge.db` | `JUDGE_DB` | SQLite 文件路径 |
| `service_token` | `dev-token` | `JUDGE_TOKEN` | Bearer 服务令牌 |
| `worker.work_seconds` | `1.0` | `JUDGE_WORKER_WORK_SECONDS` | 假 Worker 每条任务耗时（秒，> 0） |
| `worker.idle_seconds` | `0.05` | `JUDGE_WORKER_IDLE_SECONDS` | 队列为空时的轮询间隔（秒，>= 0） |

- 配置文件路径默认仓库根目录 `config.json`，可用 `JUDGE_CONFIG` 指向其他文件；JSON 格式错误、字段类型/取值不合法或出现未知字段时启动失败并抛出 `ConfigError`。
- 修改配置只需改 `config.json` 或环境变量，无需改代码；本契约第 2–4 节的接口语义不变。
- 自动化测试位于 `tests/` 目录，使用 Python `unittest` 组织，运行方式：`python -m unittest discover -s tests -t . -v`。
- 客户端与验收模块位于 `judge-client-tests/` 目录（zght 提供，独立目录，不改服务端代码）：含客户端库、交互式 CLI、30 项客户端单元测试与 `acceptance.py`（mock / live 两种模式）。用法见 `judge-client-tests/README.md` 与 `judge-client-tests/MERGE_GUIDE.md`。其 `config.py` 是客户端配置，只在 `judge-client-tests/` 内运行，与服务端根目录的 `config.py` 同名不冲突。
- 仓库根目录 `README.md` 汇总目录结构、启动方式、配置项与全部测试命令。

---

## 3. 幂等

原始规则：

1. **首次接单**：持久化任务，登记为 `QUEUED`，返回 `202`。
2. **相同 ID、相同请求内容**：返回 `200` 和已有任务当前状态，不创建新任务（沿用原任务）。
3. **相同 ID、不同请求内容**：返回 `409`，不覆盖原任务。

比较规则：

- 按解析后的四个请求字段比较：`source_code`、`metadata`、`bundle_sha256`、`bundle_url`。
- JSON 对象键顺序和格式空白不影响比较。
- `source_code` 和 `bundle_url` 按字符串比较。
- 创建与查重必须原子完成。
- 网站超时重试必须使用相同 ID 和相同请求内容。

指纹算法（实现建议，仅作为实现四字段比较的手段，不得改变接口语义）：

```python
canonical = {
    "source_code": source_code,
    "metadata": metadata,  # 解析后的整个 metadata 对象；序列化时 sort_keys
    "bundle_sha256": bundle_sha256,
    "bundle_url": bundle_url,
}
text = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
```

验收时用 20 个相同 `job_id`、相同内容的并发 PUT 验证幂等与原子性：恰好 1 个 `202`、19 个 `200`、0 个 `409`，数据库中恰好 1 条记录（这是对原始“创建和查重原子完成”的验收方法，不是新增接口规则）。

---

## 4. 状态机

| status | 含义 | result |
|---|---|---|
| `QUEUED` | 服务已经接单，等待调度 | `null` |
| `RUNNING` | 服务已经开始评测，可能正在下载题包、编译、运行或进行内部重试 | `null` |
| `FINISHED` | 已经生成最终结果 | 结果对象 |

状态含义以原始文档为准，不得改变。

规则：

- 终态后 `GET`：仍 `200`，结果不变。
- 终态后同内容 `PUT`：仍 `200`，结果不变。
- 任务改派或内部重试时，`job_id` 保持不变。
- 任何异常都必须落到某个终态，不能让任务永远停在 `RUNNING`；最终无法评测时返回 `FINISHED` + `SYSTEM_ERROR`。
- 实现建议（非原始接口规定）：合法迁移为 `QUEUED → RUNNING → FINISHED`，禁止跳级，`FINISHED` 不可迁出；服务启动时将残留的 `RUNNING` 恢复为 `QUEUED`。
- 实现建议（非原始接口规定）：本期假 Worker 不制造异常；枚举先按原始定义保留。

---

## 5. 持久化

- 存储：SQLite，文件 `judge.db`（`config.json` 的 `database_path` 可配置，环境变量 `JUDGE_DB` 可覆盖路径）。**不进 Git**。
- `job_id` 为主键 / 唯一键。
- 保存任务所需的请求字段或原始请求体、状态、结果、内容指纹及时间/尝试次数等内部信息。
- 进程重启后任务不丢；启动恢复策略见第 4 节实现建议。

---

## 6. 题包与缓存（未来执行层约定，本期不实现）

本期不实现下载，但以下原始接口约束必须保留：

- `metadata` 描述本次提交；ZIP 内的 JSON 元数据定义测试用例、资源限制和评测规则。
- 网站在创建提交时绑定题目版本。
- 执行器以 `bundle_sha256` 查找缓存；相同哈希的已校验 ZIP 可以直接复用；题包链接变化时，相同哈希仍可命中。
- 缓存未命中时，执行器从网站提供的题包地址下载到临时文件；SHA-256 校验通过后再原子放入缓存（首版可用执行器本地磁盘）。
- 下载来源限制为配置中的网站题包来源；题包下载使用服务间授权；隐藏数据只交给评测服务。
- 下载失败、摘要不符或题包无效时允许内部重试；最终无法评测时返回 `FINISHED` + `SYSTEM_ERROR`。
- 题包地址有效期应覆盖派单重试和任务等待窗口。

---

## 7. 接缝：`judge(job) -> Result`

接单层与执行层之间的唯一接口：

```python
def judge(job) -> dict:
    """返回 {"verdict": str, "diagnostics": {"compile_log": str | None, "runtime_error": str | None}}"""
```

- 接单层只负责调用 `judge()`，不实现执行。
- 本期假 Worker（实现建议）：取 `QUEUED` → 改 `RUNNING` → 等待约 1 秒（`config.json` 的 `worker.work_seconds` 可配置）→ 改 `FINISHED`，结果固定为 `{"verdict": "AC", "diagnostics": {"compile_log": null, "runtime_error": null}}`。
- 真实执行器后续按同签名实现，对外接口语义不变。

---

## 8. 验收清单（`acceptance.py` 至少覆盖）

验收脚本位于 `judge-client-tests/acceptance.py`，支持 `--mode mock`（内置测试桩，不依赖服务端）与 `--mode live --base-url <地址>`（对真实服务端发请求）两种模式；命令见 `judge-client-tests/README.md`。

通过 = 绿，失败 = 红。全部绿且退出码 0，才算本期完成。

| 编号 | 场景 | 期望 |
|---|---|---|
| A1 | 首次 PUT 合法请求（合法小写连字符 UUID） | `202`，`status=QUEUED`，`result=null` |
| A2 | 立刻 GET 同一 ID | `200`，`status=QUEUED` |
| B1 | 同 ID、同内容再 PUT | `200`（不是 `202`） |
| B2 | 同 ID、`source_code` 改一个字符再 PUT | `409` |
| B3 | 同 ID，键序打乱 / 加空白，四字段值不变（未知字段忽略为实现建议） | `200` |
| B4 | B2 之后 GET 原任务 | `200`，原内容与状态未被覆盖，库里仍只有 1 条 |
| C1 | GET 不存在的 `job_id` | `404` |
| C2 | 不带 `Authorization` / 令牌错误 | `401` |
| C3 | 非法 `job_id`（如 `a`、大写、无连字符、带空格） | `400` |
| C4 | JSON 无效 / 缺字段 / 非法 `language` / 非法 `bundle_sha256` / 字段类型不符 | 均为 `400` |
| D1 | 发单后轮询 GET 至 `FINISHED` | 经过 `RUNNING`，`verdict=AC`，`result` 仅含 `verdict` 与 `diagnostics.compile_log`、`diagnostics.runtime_error` |
| D2 | `FINISHED` 后再 GET | `200`，结果与 D1 相同 |
| D3 | `FINISHED` 后同内容再 PUT | `200`，结果不变，不回到 `QUEUED` |
| E1 | 20 个并发 PUT，同 ID 同内容 | 恰好 1 个 `202`、19 个 `200`、0 个 `409` |
| E2 | E1 之后查询数据库 | 该 `job_id` 恰好 1 条记录 |
| F1 | （实现建议）手动造一条 `RUNNING`，重启服务 | 该任务变回 `QUEUED`，随后能正常到 `FINISHED` |

错误响应验收只检查统一结构 `{"error": {"code", "message"}}` 与对应 HTTP 状态码，不把具体 `code` 值作为正式断言。

脚本要求：

- 一条命令：`python acceptance.py`
- 自动清测试库、起服务、等端口、逐条跑、关服务
- 每条输出 `[绿] A1 ...` 或 `[红] A1 ...`，失败时打印“期望 vs 实际”
- 全绿退出码 `0`；有任何红退出码 `1`
- 除 F1 外不得读数据库做断言（只通过 HTTP 验证行为）；E2/F1 允许查库条数或造数

---

## 9. 本期明确不做（避免范围膨胀）

- 真实编译、执行、结果比对、题包下载、沙箱、Docker、前端
- AI 分析（由网站负责；判题接口响应只包含评测信息）
- 队列背压 / 限流实现（**但 `503` 保留在契约中**；不要求 `Retry-After`）
- 预签名 `bundle_url` 与令牌传递方式（待确认，不阻塞本期）
- 题包内部格式冲突（`cases` vs `tests`、`answer` vs `output`）：另行登记，本期不涉及

---

## 10. 待定事项与待确认

原始文档列出的联调前待定事项（必须保留）：

- 实际编译器与解释器版本
- 题包内部 JSON 规范
- 请求和诊断长度上限
- 网站轮询间隔
- 服务重试时限
- 任务记录和结果的保留期限（任务记录至少覆盖网站约定的派单重试和结果查询窗口）

当前契约中标记为待确认/实现建议的事项：

- 错误响应 `code` 枚举（原始仅给出 `INVALID_REQUEST` 示例）
- 请求中未知字段的处理方式（当前实现建议：忽略）
- `metadata` 额外字段的处理方式
- `JUDGE_TOKEN` 默认值与本地开发鉴权方式、服务令牌发放方式
- `503` 的具体触发条件（如数据库暂不可用）；当前实现按 §2.5 的实现约定落地（SQLite 被锁 / 数据库不可用 / 内部异常兜底），待联调确认
- 服务重启时将 `RUNNING` 恢复为 `QUEUED` 的恢复策略
- 请求保护性长度上限（暂不写入正式接口）

---

## 11. 变更记录

| 日期 | 版本 | 改动 | 谁 |
|---|---|---|---|
| 2026-12-15 | v1.0 | 初稿：四字段、三状态、幂等三码、校验、16 条验收 | lhx |
| 2026-12-15 | v1.1 | 按《YodguOJ 判题机接口文档 v0.1》修订：恢复小写连字符 UUID、原始四字段、`diagnostics` 结果结构与全部 verdict、完整 HTTP 状态码（含 503）、原始幂等规则、题包与缓存约定、原始待定事项；移除 `time_ms`/`memory_kb`/`message` 及擅自新增的正式限制，新增内容改标实现建议/待确认 | zght |
| 2026-12-28 | v1.2 | 补充 503 实现约定（SQLite 被锁 / 数据库不可用 / 内部异常兜底 → 503 统一错误体，正常路径不变）、错误码示例与跨机联调访问地址说明（默认监听 `0.0.0.0:5001`）；不改动接口语义、状态码表与幂等规则 | lhx |
| 2026-12-28 | v1.3 | 服务端配置抽出为 `config.json` + `config.py`（host / port / database_path / service_token / worker 参数，环境变量可覆盖），新增 §2.6；`app.py` 的测试拆分到 `tests/` 并改用 `unittest`；接口语义、状态码表与幂等规则不变 | lhx |
| 2026-12-28 | v1.4 | 合入 zght 的客户端测试模块 `judge-client-tests/`（客户端库、交互式 CLI、30 项单测与 `acceptance.py` mock/live 验收），§2.6 / §8 补充其位置与运行方式；新增根目录 `README.md`；接口语义、状态码表与幂等规则不变 | lhx |
