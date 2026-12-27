# 架构说明

一个能直接操作 ComfyUI 画布的自主 agent。零第三方依赖，纯 Python 3.10+ 标准库，
19 个工具，前端为原生 ESM（无构建步骤）。

本文只写**设计事实**：为什么这样分层、状态怎么流转、成功与失败如何判定。

---

## 目录

| 章 | 内容 |
|---|---|
| 1 | 功能范围 |
| 2 | 运行形态与接入方式 |
| 3 | 能力清单 |
| 4 | 模块职责 |
| 5 | 状态流转与成功/失败判定 |
| 6 | 输入输出契约 |
| 7 | 异常处理 |
| 8 | 反馈与修正闭环 |
| 9 | 配置与运行 |
| 10 | 性能与资源 |
| 11 | 已知限制 |

---

## 1. 功能范围

### 1.1 这是什么

接收自然语言目标，自主完成：

```
任务理解 → 能力调用 → 输入到执行 → 校验 → 反馈与修正 → 收敛
```

不依赖任何 LLM SDK，所有 ComfyUI 能力通过公开 REST API 实现。

### 1.2 明确边界

| 做 | 不做 |
|---|---|
| 读写画布图结构（增删节点、连线、设参） | 操作 ComfyUI 前端 DOM |
| 查询节点类的完整签名 | 修改 ComfyUI 源码 |
| 提交并等待工作流执行 | 管理云端工作流 / 资产库 |
| 下载输出文件到本地 | 训练模型、改模型权重 |
| 保存 / 载入工作流 JSON | 多智能体协同 |
| 强制刷新节点目录、探查已装扩展 | 内置模型推理 |
| 任意 Anthropic / OpenAI 协议 LLM 接入 | 外发遥测 |

---

## 2. 运行形态与接入方式

### 2.1 两种形态，同一份代码

- **CLI**：`python -m myagent "..."`，跑完退出，不常驻
- **插件**：ComfyUI 进程内的独立线程池，通过 `/myagent/*` 路由触发

### 2.2 为什么不把 agent 做成节点

ComfyUI 执行队列默认 `--max-concurrent-workflows=1`，严格串行。若 agent 是一个
执行节点：

```
agent 节点占用唯一执行槽位
  → agent 内部提交的工作流只能进 pending
  → 槽位要等 agent 节点返回才释放
  → 互等，直到超时
```

所以插件**不在任何节点执行路径里工作**，也不注册任何节点类
（`NODE_CLASS_MAPPINGS = {}`）。它注册 HTTP 路由到 ComfyUI 现有的 aiohttp 服务，
agent 用自己的 HTTP 客户端调官方 REST API，提交的工作流走正常队列 —— 此时没有
节点占槽位，不会死锁。

同源的风险在 HTTP 层也存在：handler 里绝不能同步请求 ComfyUI 自己。aiohttp 跑在
单个 event loop 上，同步调用会把 loop 卡死，而响应又必须由同一个 loop 产出，
结果是 10~30 秒超时。需要节点/模型清单时直接读进程内的注册表，零 I/O。

### 2.3 画布同步

ComfyUI 后端没有「当前打开的工作流」这个概念 —— 画布只存在于浏览器内存里的
`app.graph`（litegraph UI 格式）。agent 用 HTTP 调后端时看见的永远是空图，
于是「检查当前工作流」会退化成「从零新建一个」。

桥接方式：

```
浏览器 ──POST /myagent/graph──► 后端快照 ──► agent 开工前载入
                                      │
agent 改图 ──► 回写帧队列 ─────────────┘
                    │
浏览器 ◄─GET /myagent/graph/apply?since=N─ 按帧重放
```

三个设计要点：

**回写是帧队列，不是单格覆盖。** agent 一轮常返回 5-10 个 tool_call，几十毫秒内
跑完。若只保留最新一帧，中间那些「节点一个个出现、线一条条连上」的帧全被吞掉，
用户看到的是「突然整张图出现」。每帧都是全量快照，前端按 version 升序逐帧重放 ——
效果正好是逐条连线，不需要写增量协议。

**节流 + trailing 补偿。** 回写有最小间隔（0.45s）与内容指纹去重。密集建图时
多个改动落在同一窗口内，前几个被挡掉，如果之后没有触发点，整个搭建期就只推出
第一帧。所以被挡掉时置 `pending` 并预约一次补推，保证最后一帧一定出去。

**版本号只用内容指纹推进。** 多个标签页同时推图会把 version 互相顶高，形成推送
死循环。指纹相同则不递增。任务运行期前端停止推图，服务端对空推也做兜底拒收 ——
否则运行中的回写会被前端旧图顶掉。

### 2.4 借用浏览器的 clientId

执行事件不是广播：ComfyUI 用 `send_sync(..., server.client_id)` 只发给提交该
prompt 的那一个 socket。agent 用自己的 id 提交时，浏览器收不到任何事件 ——
「点运行 → 一片死寂 → 突然出图」。

反过来，同一个 clientId 再连一次会把旧 socket 顶掉，所以后端**绝不能**用浏览器
的 clientId 自己开 ws 去抢。正解是前端把 `api.clientId` 随画布一起推上来，
agent 提交时用它作为 `client_id`。事件于是直达浏览器，ComfyUI 原生就会高亮当前
节点、画进度条、更新预览图 —— 不自绘，也就不和官方视觉打架。

clientId 要等 ws 收到第一个 `status` 事件才会被赋值，因此前端需要**常驻守望**：
晚到就自愈、换 sid 就重推，不能只等一次超时就放弃。

### 2.5 后端改图用 `app.loadApiJson()`

API 格式没有坐标（`pos`/`size`），直接 `loadGraphData` 会让所有节点叠在原点。
官方 `app.loadApiJson(prompt)` 会 createNode、写 widget、建连线、最后自动排版 ——
这是唯一能保证 widget 值与 agent 实际执行参数一致的路径。手写的 UI 合并只作为
老前端兜底。

---

## 3. 能力清单

### 3.1 画布图编辑

```json
{"op": "add_node",   "class_type": "KSampler", "as": "sampler"}
{"op": "connect",    "from": "$loader.MODEL", "to": "$sampler.model"}
{"op": "set_widget", "node": "$sampler", "widget": "steps", "value": 25}
{"op": "remove_node","node": "$sampler"}
```

| 工具 | 签名 | 特点 |
|---|---|---|
| `add_node` | `add_node(class_type, as, widgets)` | 提前校验 widgets 键名，未声明的键直接报错而非静默丢弃 |
| `connect` | `connect(from, to, slot)` | 立即校验端口类型，不兼容当场拒绝 |
| `set_widget` | `set_widget(node, widget, value)` | 校验值域 / 枚举，超范围给出允许值 |
| `remove_node` | `remove_node(node)` | 自动断开入边，不留悬空连线 |

端口解析支持三种写法：`"1.MODEL"`（id + 端口名）、`"$loader.MODEL"`（别名 + 端口名）、
`"1.0"`（id + 索引）。

### 3.2 节点目录

| 项 | 实现 |
|---|---|
| 启动读取 | `object_info` → `NodeSpec`（frozen dataclass） |
| 缓存 | 磁盘缓存 6h TTL，含版本号防格式漂移 |
| 冷启动 | 约 3.5 s（4.5 MB JSON） |
| 热启动 | 读缓存，百毫秒内 |
| 刷新 | `refresh_catalog` 工具，安装节点包后无需重启 |
| 写入 | 原子替换（`.tmp` + `os.replace`），防半截文件 |

### 3.3 工作流执行

| 能力 | 实现 |
|---|---|
| 提交 | `POST /prompt`，捕获逐节点 `node_errors` |
| 等待 | 轮询 `/history/{id}`，以 `status.completed` 判定结束 |
| 成功判定 | `completed == True` **且** `status_str ∉ {error, interrupted}` **且** 确实有产物文件 |
| 失败判定 | 分别返回 `execution_interrupted` / `no_outputs` / `execution_failed` |
| 中断 | `POST /interrupt` + `/queue delete` |
| 产物 | 归一化 filename/subfolder/type |

成功判定三条必须同时满足。只用 `status_str != "error"` 是不够的：被中断时
`status_str` 是 `"interrupted"`，会被误判成功。

### 3.4 自定义节点开发支撑

不写文件（安全边界），但提供等价的信息基座：

| 工具 | 作用 |
|---|---|
| `search_nodes` / `show_node` | 查任意节点类的完整输入输出契约 |
| `list_extensions` | 列出已装自定义节点包 + 分类分布 |
| `refresh_catalog` | 节点包安装后刷新目录 |

`INPUT_TYPES` 结构、`RETURN_TYPES`、`RETURN_NAMES` 三要素可直接从 `show_node`
输出反推。

### 3.5 故意不做

| 能力 | 原因 |
|---|---|
| 云工作流同步 | 依赖第三方账号体系，与「独立可跑」的定位冲突 |
| 多用户 / 权限体系 | 定位是单人本机工具 |
| 遥测 / 统计上报 | 本机工具没有上报必要 |
| 模型市场 / 一键下载 | 涉及账号、额度、版权，各来源差异大 |
| 内嵌 Web UI 框架 | 会引入构建步骤和依赖 |
| 沙箱内 shell 执行 | 安全面过大 |
| CRDT 协同 / skills 加载 | 与图编辑无关，纯增复杂度 |

---

## 4. 模块职责

```
myagent/
├── __init__.py        版本声明
├── __main__.py        python -m 入口
├── errors.py          统一错误类型与错误码
├── comfy.py           HTTP 客户端 + 节点目录 + 图模型
├── tools.py           19 个工具 + 参数校验 + 注册表
├── llm.py             LLM 抽象层（Anthropic / OpenAI 双协议）
├── core.py            闭环引擎（状态机 + 修复预算 + 上下文压缩）
├── prompt.py          提示词优化（改写 / 补全 / 格式化）
├── mock_llm.py        确定性脚本 provider（验证用）
├── selftest.py        自验套件
├── run.py             CLI
├── plugin.py          插件装配层：注册路由 + 前端目录
├── graph_state.py     画布快照 + 回写帧队列 + 节流发布器
├── jobs.py            任务池：submit / 事件流 / 对外视图
├── routes_jobs.py     /status /run /jobs /jobs/{id}
├── routes_graph.py    /graph /graph/apply
├── routes_prompt.py   /improve_prompt
├── routes_meta.py     /models /selftest
└── web/               侧边栏前端
    ├── myagent.js     面板主体
    ├── render.mjs     DOM 构造 + Markdown 渲染
    ├── convs.mjs      会话存储层
    └── css.mjs        样式
```

**依赖方向是一条无环直线**：

```
plugin ──► routes_* ──► jobs ──► graph_state
   └──────────────────────────────────┘
```

`graph_state` 是叶子，不 import 上层。`routes_*` 不 import `plugin`（否则成环）：
需要的 `_PREFIX` 各自定义常量，需要 `WEB_DIRECTORY` 就在 handler 内延迟导入。

**跨模块调用纪律**：`_publish_graph_if_changed`、`_GraphPublisher` 这类会在测试里
被 monkeypatch 的函数，调用方必须走模块属性（`graph_state.xxx(...)`）。写成
`from .graph_state import xxx` 后直调，拿到的是绑定时的函数对象，补丁打不上 ——
功能没问题，但测试会静默失效。`recheck/verify_structure.py` 守着这条。

**前端必须用 `.mjs` 而不是 `.js`**。ComfyUI 的 `/extensions` 端点对
`WEB_DIRECTORY` 递归 `glob('**/*.js')`，每个命中文件都当**独立扩展**注入页面执行。
若内部模块叫 `.js`，它们会各自注册一次，面板出现 N 份。`.mjs` 不在 glob 内，
但 aiohttp 静态路由照样取得到。

### 4.1 `errors.py` —— 错误契约

单一根类 `AgentError`，携带五个字段：

```python
{"code": str, "message": str, "hint": str, "retryable": bool, "detail": Any}
```

`hint` 是**可执行的修正指令**，原样回灌给 LLM —— 这是修复闭环的信息载体。
`retryable` 区分瞬时故障（5xx/429/超时）与契约错误（4xx/参数非法）。

错误码按层分组：

| 层 | 错误码 |
|---|---|
| 连接 | `comfy_unavailable`, `comfy_http_error` |
| 图 | `graph_error`, `unknown_node`, `unknown_class`, `unknown_widget`, `type_mismatch`, `missing_input`, `graph_validation_error` |
| 执行 | `node_execution_error`, `execution_timeout`, `execution_failed` |
| 工具 | `tool_not_found`, `tool_argument_error` |
| 模型 | `provider_error`, `provider_not_configured` |
| 闭环 | `turn_budget_exceeded`, `validation_exhausted`, `no_progress` |
| 目录/配置 | `catalog_stale`, `extension_error`, `config_error` |

### 4.2 `comfy.py` —— 能力底座

**`ComfyClient`** —— 唯一出网口
- 指数退避重试（默认 3 次，0.5s 起）
- 4xx 不重试，5xx/429 重试
- 二进制响应原样返回（`parse_json=False` 时零解码）
- 错误归一化：把 `node_errors` 压成「节点 X(Class): 原因」

**`NodeCatalog`** —— 只读快照
- `object_info` → `NodeSpec`（frozen dataclass）
- 索引 `_by_output[type] → [class_type]` 支持反查生产者
- 磁盘缓存 6h TTL，原子写入
- 空响应视为错误而非静默接受

**`Graph`** —— 图模型
- `add_node` / `connect` / `set_widget` / `remove_node`
- `validate()` 七项检查（见 §6.2）
- `to_api()` 剥离内部字段
- 别名系统：`$loader` ↔ `"1"`，冲突时显式报错

### 4.3 `tools.py` —— 能力面

每个工具都是纯函数契约：

```python
Tool(
    name="connect",
    description="连接两个端口…",
    params_schema={...},          # JSON Schema 子集
    handler=t_connect,
    arg_alias={"from": "from_"},  # 解决 Python 保留字
    mutates=True,                 # 是否改变状态
)
```

`dispatch()` 统一入口做三件事：参数校验 → 执行 → 异常归一化。
**任何异常都不会中断会话**，都会变成 `(False, {"error": {...}})` 返回。

### 4.4 `llm.py` —— 模型抽象

`BaseProvider` 定义 `chat(messages, tools) -> LLMReply`，两种实现共享重试与错误处理。

```
Agent ──► BaseProvider ──► {base_url} ──► 模型服务
```

`AnthropicProvider._split()` 把 OpenAI 风格的 `role:"tool"` 消息转成 Anthropic
要求的 `tool_result` 块，并合并相邻同角色消息（Anthropic 要求严格交替）。

`base_url` 拼接是幂等的：已经以 `/v1` 结尾时不再重复追加。

### 4.5 `core.py` —— 闭环引擎

`Agent.run(goal)` 是唯一对外方法。维护消息历史、驱动状态机、管控预算、压缩上下文。

---

## 5. 状态流转与成功/失败判定

### 5.1 状态图

```
                    ┌──────────────────────────────────┐
                    │                                  │
                    ▼                                  │
   PENDING ──▶ PLANNING ──▶ ACTING ──▶ VALIDATING ──▶ (DONE)
                  │  ▲          │            │
                  │  │          ▼            │
                  │  │      EXECUTING ───────┘   ← run_workflow 专用
                  │  │          │
                  │  │          ▼
                  │  └──── FEEDBACK ◀── REPAIRING
                  │           │
                  │           ▼
                  └───── 拒绝收敛（no_progress）
                              │
                              ▼
                          ABORTED
```

### 5.2 状态迁移条件

| 状态 | 含义 | 迁出条件 |
|---|---|---|
| `PENDING` | 初始化 | 立即 → `PLANNING` |
| `PLANNING` | 请求模型决策 | 有 tool_calls → `ACTING`；无且**有实质进展** → `DONE`；无且**无进展** → 拒绝收敛 → `PLANNING`；模型报错不可重试 → `ABORTED` |
| `ACTING` | 执行工具 | 全成功 → `VALIDATING`；任一失败 → `REPAIRING` |
| `EXECUTING` | `run_workflow` 执行中 | 成功且有产物 → `VALIDATING`；失败 → `REPAIRING` |
| `VALIDATING` | 结果确认 | → 下一轮 `PLANNING` |
| `FEEDBACK` | 错误已结构化回灌 | → `REPAIRING` |
| `REPAIRING` | 等待模型修正 | → `PLANNING`（带上 error + hint） |
| `DONE` | 成功收敛 | 终态 |
| `FAILED` | 单点失败但可继续 | → `PLANNING`（重试） |
| `ABORTED` | 终态失败 | 终态 |

### 5.3 成功判定

进入 `DONE` 的唯一路径：

```python
if not reply.tool_calls:                          # 模型自然收敛
    if need_progress or need_exec:                 # 拒绝收敛
        → 回灌 no_progress，继续 PLANNING
    else:
        → DONE
```

两条红线是**独立**的，任一成立就拒绝收敛：

| # | 判据 | 含义 | 未满足时 |
|---|---|---|---|
| 1 | `mutations == 0 and executions_ok == 0`（且非纯只读任务） | 什么都没干 | 注入 `no_progress` |
| 2 | `_must_execute() and executions_ok == 0` | 该跑却没跑通 | 注入 `no_progress` |

**为什么条件 1 必须存在**：模型会「空手收工」—— 直接回一句「任务已完成」，
不调用任何工具。若不拦截，这会记为 `ok=true, state=done`，是假成功。

**为什么条件 2 必须独立**：只拦「什么都没干」不够。模型可能建了 7 个节点、
连了 9 条线、`run_workflow` 因 `missing_input` 失败，然后说「图已生成」。
此时 `mutations > 0`，若与条件 1 用 `and` 连接就会短路放行。
**图改过 ≠ 活儿干完了。**

`_must_execute()` 的判据是「图里有输出节点（SaveImage/PreviewImage 等）」——
一旦图建到能产出东西，用户要的就是那个产物。

**条件 1 必须排除纯只读任务**，否则必然误杀：用户问「有什么模型可用」时，
agent 正确调几次 `list_models` 并给出完整清单，`mutations` 天然是 0。
判定「只读任务完成」需同时满足：至少成功执行过只读工具、一次图都没改、
没试过 `run_workflow`。

被拦截时注入的提示会区分四种情况，避免误导模型：

| 情况 | 提示措辞 |
|---|---|
| 一次都没调工具 | 「你一次工具都没有调用。」 |
| 调了但全失败 | 「你调用了 N 次工具，其中有 M 次失败……」 |
| 只调了只读工具 | 「……都是只读查询（如 search_nodes/ls_nodes/list_models），没有真正改变图。」 |
| 改过图但没跑通 | 「你改了 N 次图，构建了 M 个节点，但从来没有跑通一次执行、拿到任何产物。」 |

### 5.4 失败判定

| 触发条件 | 终态 | 错误码 |
|---|---|---|
| 模型返回不可重试错误 | `ABORTED` | `provider_error` / `provider_not_configured` |
| 同一错误指纹连续 3 次 | `ABORTED` | 原错误码 |
| 同一错误指纹累计修复 4 次 | `ABORTED` | 原错误码 |
| 往返轮数达 24 | `ABORTED` | `turn_budget_exceeded` |
| 连续空转 3 次（拒绝收敛后仍不动手） | `ABORTED` | `no_progress` |
| 工具返回 `retryable:false` 且是配置/工具缺失 | `ABORTED` | 原错误码 |

**错误指纹** = `f"{tool_name}:{error_code}"`。用它而非完整消息，避免措辞差异绕过预算。

失败时必须报**根因**。若最后一轮是 LLM 连接失败且轮数刚好跑满，`while-else`
只会追加一条 `turn_budget_exceeded`，根因就没了，用户看到的是「轮数用完了」
而不是「端点拒绝连接」。所以重试成功但曾失败的瞬时错误会先存在待定区，最终若为
失败态，它们被排到 `errors` 最前面。

### 5.5 预算参数

```python
MAX_TURNS              = 24        # 模型往返上限
MAX_CONSECUTIVE_ERRORS = 3         # 同一错误连续出现上限
MAX_REPAIRS            = 4         # 同一错误累计修复上限
MAX_CONTEXT_CHARS      = 240_000   # 消息历史字符上限
KEEP_RECENT_MESSAGES   = 24        # 压缩时保留的最近消息条数
```

依据：真实模型完成一个 7 节点 SDXL 图需 9-11 轮 / 21-24 次工具调用，留出约 2 倍
余量，足够复杂图又能及时止损。

### 5.6 上下文压缩

长任务里 `tool_result` 会持续累积。本地小模型的上下文常见 64K tokens，
不压缩会在中途撑爆。`_compact()` 在每轮 PLANNING 前执行：

```
触发条件  字符串总量 > 240,000
保留     全部 system 消息 + 原始 goal + 最近 24 条
丢弃     更早的消息，替换为一条摘要（含当前节点数、成功执行次数）
兜底     若保留区仍超 70% 阈值，继续裁掉最旧的消息
```

---

## 6. 输入输出契约

### 6.1 工具参数契约

| 规则 | 违反时 |
|---|---|
| 未声明字段 | `tool_argument_error`：`未知参数 x` |
| 类型不符 | `tool_argument_error`：`需要 integer，收到 string` |
| 缺必填 | `tool_argument_error`：`缺少必填参数 x`，hint 列出全部必填 |
| 枚举越界 | `tool_argument_error`：`值 x 不在 [...]` |

**布尔陷阱已处理**：Python 中 `bool` 是 `int` 子类，`isinstance(True, int)` 为真，
故显式排除 `expected in ("integer","number") and isinstance(v, bool)`。

参数里含联合类型（如 `value` 可为多种标量）时，`validate_args` 支持类型列表，
否则会因不可哈希而报 `internal_error`。

### 6.2 图校验契约

`validate()` 七项，按序执行，遇致命项即抛：

| # | 检查 | 错误码 | hint 内容 |
|---|---|---|---|
| 1 | 所有 `class_type` 存在 | `unknown_class` | 相近类名 |
| 2 | 必填 link 输入已连 | `missing_input` | 能产出该类型的节点列表 |
| 3 | 必填 widget 已设 | `missing_input` | 参数类型 + 可选值 |
| 4 | 连线源节点存在、索引合法 | `unknown_node` / `type_mismatch` | 该节点全部输出端口 |
| 5 | 连线类型匹配 | `type_mismatch` | 源节点输出 + 目标类型生产者 |
| 6 | widget 值域/枚举 | `type_mismatch` | 可选值列表 / min-max |
| 7 | 至少一个 output_node | `graph_validation_error` | 提示加 SaveImage |

**双层提前拦截**：`connect()` 自身在第 5 项上做立即校验，不等 `validate_graph`；
`add_node()` 在入口校验 `widgets` 键名。第二条很关键 —— 静默丢弃未声明的键会让
模型以为「设了」，`validate_graph` 却是 `ok=true`，形成假成功。

### 6.3 工具返回契约

统一两元组 `(ok: bool, payload: dict)`。

成功：

```json
{"ok": true, "result": { ... }}
```

失败：

```json
{
  "ok": false,
  "result": {
    "error": {
      "code": "type_mismatch",
      "message": "类型不匹配：KSampler.latent_image 需要 LATENT，但 CheckpointLoaderSimple[2] 输出 VAE",
      "hint": "CheckpointLoaderSimple 的输出: 0:MODEL, 1:CLIP, 2:VAE；能产出 LATENT 的节点: EmptyLatentImage, VAEEncode, ...",
      "retryable": false,
      "detail": null
    }
  }
}
```

`dispatch()` 保证任何异常都转成上述结构，包括意料外的 `TypeError`
（归为 `internal_error`）。闭环永不因工具 bug 断裂。

### 6.4 19 个工具 IO

| # | 工具 | 入参 | 出参要点 |
|---|---|---|---|
| 1 | `search_nodes` | `query?`, `category?`, `limit?` | `results[]`: class_type, category, outputs, is_output_node |
| 2 | `show_node` | `class_type` | `widgets[]`(default/choices/min/max), `link_inputs[]`, `outputs[]` |
| 3 | `ls_nodes` | — | `nodes[]`: id, class_type, widgets_set, links, outputs |
| 4 | `add_node` | `class_type`, `as?`, `node_id?`, `widgets?` | `node_id`, `inputs_needed[]` |
| 5 | `remove_node` | `node` | `removed`, `remaining` |
| 6 | `connect` | `from`, `to`, `slot?` | `link_value: [id, idx]`, `type` |
| 7 | `set_widget` | `node`, `widget`, `value` | 回显 `class_type` |
| 8 | `validate_graph` | `strict?` | `warnings[]`, `output_nodes[]`, `api_format_preview` |
| 9 | `run_workflow` | `timeout?`, `wait?` | `prompt_id`, `status`, `completed`, `outputs{}` |
| 10 | `get_outputs` | `prompt_id?` | `outputs{}`: `{node_id: [{kind, filename, subfolder, type}]}` |
| 11 | `view_image` | `filename`, `subfolder?`, `folder_type?` | `saved`, `bytes`, `format` |
| 12 | `cancel_workflow` | `prompt_id?` | `cancelled` |
| 13 | `queue_status` | — | `running[]`, `pending` |
| 14 | `list_models` | `kind?` | `items[]`（checkpoint/lora/vae/upscale/controlnet/clip/unet） |
| 15 | `save_workflow` | `name?` | `saved`, `nodes` |
| 16 | `load_workflow` | `path` | `loaded`, `nodes` |
| 17 | `reset_graph` | — | `reset: true` |
| 18 | `refresh_catalog` | — | `before`, `after`, `delta`, `changed`, `note` |
| 19 | `list_extensions` | — | `pack_count`, `packs[]`, `category_hints`, `note` |

### 6.5 LLM 消息契约

```python
Msg(role="user"|"assistant"|"tool"|"system",
    content=str,
    tool_calls=[{"id","name","arguments"}],
    tool_call_id=str)
```

**协议转换关键点**：Anthropic 要求 `tool_result` 必须包在 `user` 消息内，
且 user/assistant 严格交替。`AnthropicProvider._split()` 负责这两件事。
每个 `tool_use` 都必须有对应的 `tool_result`，否则协议层直接 400。

**openai 协议** 的 `tool_calls[].function.arguments` 是 JSON 字符串，解析失败时
保留为 `{"__raw__": raw}` 而非抛错，让模型有机会自己修正。

---

## 7. 异常处理

### 7.1 分层防御

```
第 1 层  工具参数校验      validate_args()        → tool_argument_error
第 2 层  业务语义校验      handler 内              → graph_error 族
第 3 层  工具执行兜底      dispatch()              → internal_error
第 4 层  闭环预算          Agent._bump_error()     → ABORTED
第 5 层  模型层重试        BaseProvider._post()    → 3 次指数退避
第 6 层  传输层重试        ComfyClient._request()  → 3 次指数退避
```

每层只处理自己该处理的，向上抛归一化错误。任何一层都不会让进程崩溃。

### 7.2 重试策略

| 错误类型 | 重试 | 间隔 | 依据 |
|---|---|---|---|
| HTTP 5xx | 是，3 次 | 0.5/1/2 s | 服务端瞬时故障 |
| HTTP 429 | 是，3 次 | 同上 | 限流 |
| HTTP 4xx（其他） | 否 | — | 契约错误，重试无意义 |
| 连接失败 | 是，3 次 | 同上 | 服务未起 / 网络抖动 |
| 执行超时 | 否（由 `timeout` 控制） | — | 调用方决定 |
| 图校验失败 | 否 | — | 必须改图 |
| 节点执行错误 | 标记 `retryable=True` | — | 由闭环决定 |
| `no_progress` | 是，最多 3 次 | — | 回灌后可能动手 |

### 7.3 不可恢复错误快速失败

```python
if error.get("retryable") is False and error.get("code") in (
    "provider_not_configured", "tool_not_found"
):
    fatal = True      # 立即 ABORTED，不浪费预算
```

### 7.4 批内失败

同一轮返回多个 `tool_calls` 时，**全部执行**，不因中途失败而跳过后续。

若失败即 `break`，模型在同一轮内安排的「犯错 → 修正」序列会被截断（修正调用被
当作「后续调用」跳过），导致永远修不好。全部执行后，批内的修正能立即生效，
同时每个错误仍被完整回灌供下一轮决策。

---

## 8. 反馈与修正闭环

### 8.1 信息流

```
模型决策 ──▶ tool_calls
                │
                ▼
          dispatch() 执行
                │
        ┌───────┴───────┐
        ▼               ▼
     成功             失败
        │               │
        │               ├─▶ errors.py 归一化 {code, message, hint, retryable}
        │               ├─▶ 指纹 f"{tool}:{code}"
        │               │   ├─ 连续 3 次 → ABORTED
        │               │   └─ 累计 4 次 → ABORTED
        │               ▼
        │          role:"tool" 回灌
        │          {ok:false, result:{error:{...}}}
        │               │
        └───────────────┴──▶ 下一轮 PLANNING → 模型读 hint → 换路径
                                 │
                                 ▼
                        若模型空手收工 → no_progress 拦截 → 逼它动手
```

### 8.2 hint 的质量决定修复成功率

`hint` 不是安慰话，是给模型的动作指令。

| 错误 | 差的 hint | 本实现的 hint |
|---|---|---|
| `type_mismatch` | 「类型不对」 | 「CheckpointLoaderSimple 的输出: 0:MODEL, 1:CLIP, 2:VAE；能产出 LATENT 的节点: EmptyLatentImage, VAEEncode」 |
| `unknown_class` | 「节点不存在」 | 「相近的类名: KSampler, KSamplerAdvanced, KSamplerSelect」 |
| `missing_input` | 「缺参数」 | 「需要一个 LATENT 类型的输出接入。可用: EmptyLatentImage, VAEEncode」 |
| `tool_argument_error` | 「参数错误」 | 「允许的参数: class_type, as, node_id, widgets」 |
| `no_progress` | 「没进展」 | 区分四种情况 + 「必须真正动手：add_node → connect → ...」 |

### 8.3 防死循环

| 机制 | 作用 |
|---|---|
| 错误指纹计数 | 同一 `tool:code` 连续 3 次 → 中止 |
| 修复预算 | 同一 `tool:code` 累计 4 次 → 中止 |
| 往返上限 | 总轮数 24 |
| 空转拦截 | 连续 3 次拒绝收敛 → 中止 |
| 系统提示约束 | 「同一错误连续出现两次，换一条路径」 |

---

## 9. 配置与运行

### 9.1 环境要求

- Python 3.10+（无需任何 pip 包）
- ComfyUI 运行中（任意端口）
- 一个 LLM 端点（本地推理服务或云端 API）

### 9.2 三层配置，环境变量优先

| 层级 | 位置 | 用途 |
|---|---|---|
| 1 | 环境变量 `AGENT_LLM_*` | CI / 容器 / 临时覆盖 |
| 2 | `agent.config.json` | 本机长期配置，不入版本库 |
| 3 | 面板设置（localStorage） | 图形界面里填，支持多套档案切换 |

环境变量优先是刻意的：CI 里一份 env 就能压过所有本机配置，不会出现「本机能跑、
CI 连到别的端点」这类问题。数值型参数（`max_tokens` / `temperature` / `timeout`）
一律做范围收敛，填错了退回默认而不是崩掉。

```bash
export AGENT_LLM_BASE_URL=http://127.0.0.1:8080
export AGENT_LLM_MODEL=qwen4
export AGENT_LLM_PROTOCOL=anthropic

# 也兼容官方变量名
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_API_KEY=sk-xxx        # 可选
```

`require_ready()` 只检查 `base_url` 与 `model` 非空。本地推理服务
（Ollama / vLLM / llama.cpp / LM Studio）开箱可用，公司内部网关也只是换个
`base_url`。

### 9.3 运行

```bash
python -m myagent --check                       # 环境自检
python -m myagent "一只橘猫坐在窗台上，写实风格"   # 真实生成
python -m myagent --script plan                 # 闭环验证（不需 LLM）
python -m myagent --tool list_models --args '{"kind":"checkpoint"}'
python -m myagent --selftest                    # 完整自验
```

### 9.4 输出

```
out/
├── selftest_result.json     自验结果
└── <filename>.png            下载的产物（同名自动加序号，不覆盖）
```

二进制产物直通落盘，不做 base64 中转，也不做二次编码。

---

## 10. 性能与资源

### 10.1 资源占用

| 指标 | 典型值 |
|---|---|
| 第三方依赖 | 0 |
| 常驻进程 | 0（用完即退） |
| 端口占用 | 0 |
| 空闲请求 | 0 |
| 遥测外发 | 0 |
| 加载节点目录后 RSS | 约 50 MB（峰值 52 MB） |
| 目录净增（private） | 约 24 MB |

### 10.2 时间开销

| 操作 | 典型耗时 |
|---|---|
| 冷启动（读 object_info，4.5 MB） | 约 3.5 s |
| 热启动（读缓存） | 数十毫秒 |
| 图校验（7 节点） | < 5 ms |
| 512×512 / 8 步出图 | 约 20 s |
| 1024×1024 / 25 步出图 | 约 42 s |
| 真实 LLM 完整任务 | 约 45-75 s（9-11 轮 / 21-24 调用） |

### 10.3 优化点

- **节点目录缓存**：6h TTL，避免每次启动拉 4.5 MB JSON
- **原子缓存写入**：`.tmp` + `os.replace`，防半截文件
- **批量工具调用**：一轮内执行多个，把 27 步从 27 轮压到 6 轮
- **错误立即失败**：不可重试错误直接 `ABORTED`，不浪费调用
- **指纹去重**：措辞差异不会绕过预算
- **二进制零解码**：图片直通落盘
- **上下文压缩**：超 240K 字符才触发，正常任务零开销
- **提示词优化单独线程池**：不排在几小时的出图任务后面

---

## 11. 已知限制

| 限制 | 说明 | 影响 |
|---|---|---|
| 任务串行 | 单线程池，单 worker | 并发提交只会互相抢显存，8GB 卡上直接 OOM |
| 不能与其他重显存任务并行 | 同机大模型推理会争内存 | 跑 agent 时别同时开别的推理 |
| 不支持子图（subgraph） | 新特性未覆盖 | 复杂图需展开 |
| 不支持可视化布局 | 只操作 API 格式，不写前端坐标 | 节点位置由前端排布 |
| 单轮无并行执行 | tool_calls 串行 | 大量独立操作较慢 |
| 无本地模型推理 | 只做编排 | 需外部 LLM |
| 自定义节点开发不落盘 | 提供签名查询但不写文件 | 需人工写入 |
| 画布快照在进程内 | 重启后需前端重推 | 刷新页面即可 |
