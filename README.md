# ComfyUI Agent Panel

让 LLM 直接在你的 ComfyUI 画布上搭工作流、跑出图。

agent 不是生成一段 JSON 让你导入，而是在你正看着的那张图上增删节点、连线、改参数，
然后提交执行——节点高亮、进度条、预览图都由 ComfyUI 原生渲染。

---

## 它怎么工作

ComfyUI 的队列默认串行，把 agent 做成执行节点会占住唯一槽位，而它提交的工作流又在等
槽位释放 —— 必然互等。所以 agent 不注册节点类，而是作为进程内独立线程池，
通过 `/myagent/*` 路由接进 aiohttp，用官方 REST API 操作画布与队列。

画布靠前端配合同步：浏览器把当前工作流推给后端，agent 开工前载入，改图后按帧回传重放。

---

## 安装

零第三方依赖，只要 Python 3.10+ 标准库。

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/hgq-hub/comfyui-agent-panel.git myagent
```

确认目录是 `ComfyUI/custom_nodes/myagent/__init__.py`，重启 ComfyUI。
启动日志出现这一行即成功：

```
[myagent] 路由已挂载 /myagent/*  （前端 有）
```

看到 `路由未挂载` 说明拿不到 ComfyUI 的 aiohttp 服务，通常是目录层级放错了。

验证：

```bash
curl http://127.0.0.1:8188/myagent/selftest
```

---

## 配置

### 面板里填（推荐）

ComfyUI 侧边栏 agent 图标 → 设置 → 填 Base URL / 模型名 / API Key。
配置存在浏览器 localStorage，支持多套模型档案切换。

### 环境变量

```bash
export AGENT_LLM_BASE_URL=https://api.openai.com/v1
export AGENT_LLM_MODEL=gpt-4o
export AGENT_LLM_API_KEY=sk-...
export AGENT_LLM_PROTOCOL=anthropic   # 可选，默认 anthropic
```

也认 `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_AUTH_TOKEN`。
本地推理（Ollama / vLLM / llama.cpp / LM Studio）填对应的 OpenAI 兼容端点即可。

---

## 用法

侧边栏输入自然语言，例如：

- 「搭一个 SDXL 文生图工作流，用 Illustrious-XL，768x1024，20 步」
- 「把当前工作流的采样器改成 dpmpp_2m，步数降到 12」
- 「这个图为什么报错？」（只读诊断，不动画布）
- 「跑一下，出 4 张」

### 19 个工具

| 用途 | 工具 |
|---|---|
| 探查 | `ls_nodes` `search_nodes` `show_node` `list_models` `list_extensions` `queue_status` `refresh_catalog` |
| 改图 | `add_node` `connect` `set_widget` `remove_node` |
| 校验执行 | `validate_graph` `run_workflow` `get_outputs` `view_image` `cancel_workflow` |
| 存取 | `save_workflow` `load_workflow` `reset_graph` |

---

## 命令行（不装插件也能用）

agent 本身是纯 CLI 客户端，插件只是给它套了个界面。

```bash
python -m myagent "生成一张山间湖泊的写实照片，512x512"
python -m myagent --check                  # 只检查环境与配置
python -m myagent --selftest               # 跑内置验证，不需要 LLM
python -m myagent --script plan            # 用确定性脚本跑通闭环
python -m myagent --tool search_nodes --args '{"query":"ksampler"}'
```

---

## 测试

```bash
# 后端自检（需要 ComfyUI 在 8188 跑着）
python -c "from myagent.selftest import run_selftest; run_selftest()"

# 前端与结构校验（在仓库根目录跑）
node recheck/verify_ui.mjs            # 前端源码静态断言
node recheck/verify_convs.mjs         # 会话存储
node recheck/verify_apply_api.mjs     # 画布应用逻辑
node recheck/verify_convs_dom.mjs     # 真 DOM（需 jsdom）
python recheck/verify_structure.py    # 模块划分与依赖方向
python recheck/verify_prompt.py       # 系统提示词质量
python recheck/verify_esm.py          # 前端 ESM 可解析性
```

`verify_convs_dom.mjs` 需要 jsdom，临时装一下：
`cd recheck && npm install jsdom --no-save`

---

## 已知限制

- **任务串行**：单线程池，并发跑多个只会互相抢显存。
- **不能与其他重显存任务并行**：跑 agent 时别同时开大模型推理。
- **画布快照在进程内**：重启 ComfyUI 后刷新页面即可重新推一次。
- **不支持子图与可视化布局**：只操作 API 格式，节点位置由前端排布。

---

## 许可

MIT，见 [LICENSE](LICENSE)。
