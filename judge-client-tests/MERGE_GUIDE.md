# 《客户端模块合并交付说明》

| 项目 | 内容 |
| --- | --- |
| 模块 | YogduOJ 判题机接单层 · 虚拟 HTTP 客户端与验收测试 |
| 目录 | `judge-client-tests/`（独立目录，可整体平移） |
| 对应契约 | `CONTRACT.md v1.1` |
| 联调对象 | 成员 A 的判题机服务端（`YogduOJ-Judge`，`python app.py`） |
| 交付日期 | 2026-12-28 |
| 本阶段改动 | 仅新增本说明文档；**未修改客户端代码、未改 CONTRACT、未碰服务端代码** |

## 1. 模块定位与边界

- 只在网站尚未完成时模拟网站，通过 HTTP 调用判题机 `PUT/GET /judge_api/jobs/{job_id}`，提供交互菜单、自动轮询与一键验收。
- 仅依赖 Python 标准库与 `requests`；不导入服务端代码、不访问 `judge.db`、不依赖网站前端。
- 不做真实编译/执行/沙箱、题包下载、任务取消、前端、AI 分析。
- 整个目录可独立运行、独立删除，不影响服务端与主项目其他部分。

## 2. 目录与文件职责

```
judge-client-tests/
├── config.py                    集中配置（地址/Token/超时/轮询/退避）；Token 仅从环境变量或显式参数读取
├── requirements.txt             唯一第三方依赖：requests>=2.31.0
├── README.md                    完整使用说明（结构/环境/配置/启动/示例/契约/验收/排错/未完成）
├── MERGE_GUIDE.md               本交付说明
├── acceptance.py                一键端到端验收（auto / mock / live 三模式，退出码 0/1/2）
├── client/
│   ├── __init__.py              包标记（仅声明包与版本）
│   ├── contract.py              契约常量与校验（路径、四字段、状态码语义、状态/verdict、metadata 校验、result 解析）
│   ├── api.py                   HTTP 传输层（PUT/GET、Bearer Token、超时/连接/网络异常统一归一化为响应对象）
│   ├── poller.py                自动轮询（QUEUED/RUNNING 等待、FINISHED 停止、503/超时保留已知状态并指数退避、手动停止）
│   └── judge_client.py          JudgeClient 门面 + 7 项命令行菜单入口（`python client/judge_client.py`）
├── samples/
│   ├── hello_py3.py             CLI 菜单 1 默认示例源码
│   └── hello_cpp17.cpp          CLI 菜单 2 默认示例源码
├── testdata/
│   ├── cases.json               语言 → 源码/ metadata / 题包 ZIP / bundle_url 映射
│   ├── python3/a_plus_b.py      验收用 Python3 源码
│   ├── cpp17/a_plus_b.cpp       验收用 C++17 源码
│   └── bundles/aplusb-1.zip     验收用题包（用于计算真实 bundle_sha256）
└── tests/
    ├── mock_judge_server.py     本地契约测试桩（仅测试替身，不是判题机服务端实现）
    └── test_client.py           30 项单元/集成/CLI/验收脚本模式测试
```

## 3. 安装、配置、启动、测试命令（已与代码核对一致）

**环境**：Python 3.9+（已在 Windows + Python 3.13 实测）；依赖 `requests>=2.31.0`。

```bash
cd judge-client-tests
python -m pip install -r requirements.txt
```

**配置**（优先级：启动参数 > 环境变量 > `config.py` 默认值）：

| 配置 | 默认值 | 环境变量 | 启动参数 |
| --- | --- | --- | --- |
| 服务地址 | `http://127.0.0.1:5001` | `JUDGE_API_BASE_URL` | `--base-url` |
| 服务 Token | 空（不硬编码） | `JUDGE_API_TOKEN` | 无（避免进入命令历史） |
| 单次请求超时 | `5.0` 秒 | `JUDGE_API_TIMEOUT` | `--timeout` |
| 轮询间隔 | `2.0` 秒（下限 `0.2`） | `JUDGE_API_POLL_INTERVAL` | `--poll-interval` |
| 失败退避上限 | `30.0` 秒 | `JUDGE_API_POLL_MAX_INTERVAL` | 无 |
| 单次轮询最长等待 | 不限 | `JUDGE_API_POLL_MAX_WAIT` | `--poll-max-wait` |

**启动客户端菜单**：

```bash
export JUDGE_API_BASE_URL=http://10.31.25.3:5001
export JUDGE_API_TOKEN=dev-token
python client/judge_client.py            # 或 python -m client.judge_client
# 可选：--base-url --timeout --poll-interval --poll-max-wait
```

**验收与测试**：

```bash
python acceptance.py --mode mock                                   # 强制本地测试桩（不连外部）
python acceptance.py --mode live --base-url http://127.0.0.1:5001  # 只连真实指定服务，连不上退出码 2
python acceptance.py                                               # auto：探测不到服务才回退 Mock 并明确提示
python tests/test_client.py -v                                     # 30 项单元/集成测试
```

`acceptance.py` 另有 `--poll-timeout`（默认 120 秒）。手工体验可用 `python tests/mock_judge_server.py --port 5001 --token test-token`（可选 `--running-after`、`--finish-after`、`--fail-next`、`--latency`、`--verbose`）。以上命令、参数名与默认值均已对照 `config.py`、`judge_client.py`、`acceptance.py`、`mock_judge_server.py` 核实。

## 4. 客户端与服务端的接口依赖

| 依赖项 | 契约规定 | 客户端实现 |
| --- | --- | --- |
| 地址 | `http(s)://host:port` | `JUDGE_API_BASE_URL` / `--base-url`，自动去末尾 `/`；HTTP 会话不读系统代理 |
| 鉴权 | `Authorization: Bearer <服务令牌>`（所有接口） | Token 仅放请求头，不打印完整值；未配置时不带该头 |
| `PUT /judge_api/jobs/{job_id}` | 请求体恰为 4 字段：`source_code`、`metadata`、`bundle_sha256`、`bundle_url` | 本地构造并校验后才发送；`metadata` 仅发 `{"language": "python3"｜"cpp17"}` |
| `job_id` | 小写连字符 UUID | 自动生成 UUID v4 或接收用户输入，本地正则校验 |
| PUT 响应 | `202`/`200` → `{job_id,status,result}`；`400`/`401`/`409`/`503` → 错误体 | 按状态码分类展示中文说明与服务器响应原文 |
| `GET /judge_api/jobs/{job_id}` | `200` → `{job_id,status,result}`；`400`/`401`/`404`/`503` → 错误体 | 解析 status/result，未知字段不依赖 |
| 错误体 | `{"error":{"code":"...","message":"..."}}` | 只校验并展示该结构，不依赖具体 `code` 取值 |
| 状态与轮询 | `QUEUED` / `RUNNING` / `FINISHED`；终态停止 | 仅 `FINISHED` 视为终态；`503`/超时/5xx/429 保留已知状态并指数退避；手动停止保留最后状态 |
| `result` | 仅 `verdict` + `diagnostics{compile_log, runtime_error}`；未结束为 `null` | 结构校验与展示；不含 `time_ms`/`memory_kb`/`message` |
| 时序假设 | 假 Worker 约 1 秒完成 | 轮询下限 0.2 秒；测试用 `--poll-timeout` 控制上限 |

客户端不依赖服务端内部路由、数据库结构、进程模型或测试开关；唯一外部依赖是上表的 HTTP 接口。

## 5. 需要成员 A 提供/确认的配置

| 项目 | 当前约定 | 客户端对应 |
| --- | --- | --- |
| 启动方式 | 在 `YogduOJ-Judge` 目录执行 `python app.py`（Python 3 + Flask；首次自动建 `judge.db`） | 无需配置，仅用于启动服务 |
| 访问地址 | `http://10.31.25.3:5001`（服务端可用 `HOST`/`PORT` 覆盖） | `JUDGE_API_BASE_URL` 或 `--base-url` |
| Token | 默认 `dev-token`；服务端 `JUDGE_TOKEN` 可覆盖 | `JUDGE_API_TOKEN` 必须与服务端一致 |
| 其他服务端环境变量 | `JUDGE_DB`、`PORT`、`HOST` | 客户端无需关心 |
| 行为变更通知 | 地址/端口/Token/接口行为变更前告知 | 重新执行 live 验收确认 |

变更地址或 Token 时，只需同步环境变量，无需改代码；若接口字段或状态码变化，按契约规则先改 `CONTRACT.md`，再改 `client/contract.py` 与对应断言。

## 6. 两个待确认事项

| 事项 | 契约状态 | 客户端现状 | 影响与处理 |
| --- | --- | --- | --- |
| `metadata` 是否允许额外字段 | §10 待确认（服务端当前口径：整个 `metadata` 参与内容比较，多一个字段也算内容不同） | 只发送 `{"language":"python3"｜"cpp17"}`，不发送其他字段；不依赖服务端是否接受额外字段 | 若后续允许并启用额外字段，客户端库接口可传自定义 `metadata`，但需同步确认比较规则与测试断言；CLI 暂不提供额外字段输入 |
| 服务端错误码枚举是否固定 | §10 待确认；§8 仅要求 `{"error":{"code","message"}}` 结构 | 只校验结构与非空字符串，不校验具体 `code` | 服务端已使用 `UNAUTHORIZED`、`INVALID_JOB_ID`、`INVALID_BODY`、`INVALID_FIELD`、`JOB_CONFLICT`、`NOT_FOUND`、`SERVICE_UNAVAILABLE`、`METHOD_NOT_ALLOWED`、`INTERNAL_ERROR`；如团队确认固定，写入 README 即可，客户端无需改动 |

## 7. 推荐合并目录结构

推荐将 `judge-client-tests/` **原样**放置在主项目根目录下，与服务端目录并列，不做代码拆分：

```
YogduOJ-Judge/                     # 主项目根（名称以实际仓库为准）
├── app.py / server/ ...           # 成员 A 的服务端（保持现状，不覆盖）
├── judge.db                       # 服务端运行生成（不进 Git）
├── CONTRACT.md                    # 接口契约（保持现状）
├── requirements.txt               # 主项目依赖（若已有，由负责人决定是否并入 requests）
└── judge-client-tests/            # 本模块，整体复制，不改代码
    ├── client/
    ├── config.py
    ├── acceptance.py
    ├── requirements.txt           # 本模块独立依赖（requests>=2.31.0）
    ├── tests/
    ├── testdata/
    ├── samples/
    ├── README.md
    └── MERGE_GUIDE.md
```

注意事项：
- 不覆盖主项目已有 `app.py`、`judge.db`、`CONTRACT.md`、`requirements.txt`；本模块的 `config.py` 为顶层通用文件名，**只在 `judge-client-tests/` 内运行**，不要拷到主项目根目录。
- 主项目 `.gitignore` 建议忽略 `__pycache__/`、`*.pyc`、`judge.db`；`judge-client-tests/` 内部无持久化文件。
- 若主项目要求工具目录集中，可整体移到 `tools/judge-client-tests/`，命令中的 `cd` 路径相应调整，模块内部代码不受影响。

## 8. 合并后需要执行的测试命令

```bash
# 1) 独立冒烟：不依赖服务端
cd judge-client-tests
python -m pip install -r requirements.txt
python acceptance.py --mode mock          # 期望 PASS=21 FAIL=0 SKIP=0，退出码 0
python tests/test_client.py               # 期望 Ran 30 tests ... OK

# 2) 真实服务端联调（先启动成员 A 的 `python app.py`）
export JUDGE_API_TOKEN=dev-token
python acceptance.py --mode live --base-url http://127.0.0.1:5001 --poll-timeout 60
# 期望 PASS=18 FAIL=0 SKIP=2（503 两项默认 SKIP），退出码 0

# 3) 交互菜单冒烟（可选）
python client/judge_client.py --base-url http://127.0.0.1:5001 --poll-interval 0.5
# 菜单 1 提交 → 菜单 4 轮询到 FINISHED → 菜单 7 退出
```

联调实测记录（2026-12-28，`http://10.31.25.3:5001`）：live 18 PASS / 0 FAIL / 2 SKIP；mock 21 PASS；单测 30 项 OK；503 已用服务端临时开关在真实服务上单独验证（轮询保留 `RUNNING` 并 0.2s→0.4s 退避后恢复至 `FINISHED`+`AC`），开关已移除。
