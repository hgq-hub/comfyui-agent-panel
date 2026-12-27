/**
 * myagent 前端侧边栏
 *
 * 用 ComfyUI 前端扩展 API 注册一个侧边栏面板，不依赖任何构建工具。
 * 目标：让 agent 在界面里可用，而不是只能 curl。
 *
 * 布局原则（改了三次才想明白）：
 *   1. 主页面只放「干活需要的东西」——目标、运行、状态、执行过程。
 *      配置项全部塞进设置页，否则一进去满屏输入框，目标框被挤到角落。
 *   2. 高度必须收敛。flex 子项默认 min-height:auto，内容一多就撑破容器，
 *      面板会无限拉长、把整个侧边栏顶出屏幕。所以每一层都要 min-height:0，
 *      并且给时间线一个上限，做双保险。
 *   3. 思考文本默认折叠。模型一次思考就是几百字，十几轮下来时间线全是字，
 *      真正的工具调用被淹没。折叠成一行摘要，想看再点开。
 */
import { app } from "../../scripts/app.js";
import { CSS } from "./css.mjs";
import {
  CONV_KEY, CONV_MAX, CONV_EVENTS_MAX,
  emptyConvStore, loadConvs, saveConvs, newConv, titleFrom,
} from "./convs.mjs";
import { el, renderInline, renderMarkdown } from "./render.mjs";

// ⚠️ 不要用 `import { api } from "../../scripts/api.js"`。
//
// 踩过（现象是「Agent 面板突然不见了」）：
// scripts/api.js 是个 shim，内容就一行
//     export const api = window.comfyAPI.api.api;
// 它是**在模块求值时立刻读 window.comfyAPI.api**。
// 一旦扩展脚本的执行时机早于主包挂载 window.comfyAPI.api（或该字段
// 在某些加载顺序下还不存在），这一行就抛 TypeError。
// 而 ESM 的顶层抛错会让**整个模块**加载失败 —— app.registerExtension
// 根本没执行 → 侧边栏没有 Agent 标签 → 界面上一片正常，只是 tab 没了，
// 控制台之外看不出任何线索。这个失效比"功能不对"严重得多。
//
// 改成运行时按需取：拿不到就降级（进度条不可用，但面板还在）。
// 安全性 > 便利性，面板消失是不可接受的失败模式。
function getApi() {
  try {
    const g = window.comfyAPI && window.comfyAPI.api;
    return (g && g.api) || null;
  } catch (e) {
    return null;
  }
}

const PREFIX = "/myagent";

const styleEl = document.createElement("style");
styleEl.textContent = CSS;
document.head.appendChild(styleEl);

// ---------- 持久化 ----------

const STATE_KEY = "myagent.panel.state";

function loadState() {
  try {
    const d = JSON.parse(localStorage.getItem(STATE_KEY) || "{}");
    // 清洗历史脏数据：goal 曾经被当成 DOM 元素塞进来，落盘成了字符串
    // "[object Object]"。用户重开面板会在输入框里看到这句话，
    // 既莫名其妙又会真的被当成输入发出去。读到就丢掉。
    if (typeof d.goal === "string" && d.goal.trim() === "[object Object]") {
      delete d.goal;
    }
    return d;
  } catch {
    return {};
  }
}

/**
 * 写配置。**合并语义**，不是覆盖。
 *
 * 为什么必须合并：面板里有多个独立的保存点（设置页保存、切换优化模式），
 * 如果整体覆盖，切一次模式就会把 base_url / model 全冲掉 —— 用户下次开
 * 面板发现配置没了，还以为是自己没保存。
 *
 * 唯一的例外是 apiKey：它需要「显式删除」的能力（取消勾选「记住密钥」后
 * 必须能把它从 localStorage 抹掉）。所以约定传 `apiKey: ""` 时是真的清除，
 * 而传其他空值时不清。
 */
function saveState(patch) {
  try {
    const prev = loadState();
    const next = { ...prev, ...patch };
    if ("models" in next) {
      // 多模型结构一旦落盘，老的扁平字段就没有意义了。它们里面可能还存着
      // 明文 apiKey —— 留着等于「用户取消了记住密钥，密钥却还在盘上」，
      // 是实打实的泄露口子，必须一并清掉。
      for (const k of [
        "baseUrl", "model", "apiKey", "protocol",
        "maxTokens", "temperature", "timeout", "maxTurns",
      ]) {
        delete next[k];
      }
    } else if (!("apiKey" in patch) && "apiKey" in prev) {
      // 老路径：patch 里显式给了 apiKey 才采纳（含清除场景），没给就保留原值
      next.apiKey = prev.apiKey;
    }
    localStorage.setItem(STATE_KEY, JSON.stringify(next));
  } catch {
    /* 隐私模式忽略 */
  }
}

// ---------- 多模型配置 ----------

// 所有默认参数集中在这里。**只允许这一处**定义数值默认值 ——
// 之前 normalizeOne 和面板里各写了一份 4096/0.2/180/24，改一处就会漂移，
// 出现「设置页显示 4096、实际请求发的是另一个数」这种难查的怪现象。
const DEFAULTS = {
  protocol: "anthropic",
  max_tokens: 4096,
  temperature: 0.2,
  timeout: 180,
  max_turns: 24,
};

const DEFAULT_TIMEOUT = DEFAULTS.timeout;

/**
 * 读一个数值型配置，非法时回退默认值。
 *
 * 为什么不能直接用 `Number(v)`：`Number(null)` 和 `Number("")` 都是 **0**，
 * 而 `Number.isFinite(0)` 是 true —— 于是 localStorage 里一个 `null`
 * 会被当成「用户明确要 0」。这在实际里非常糟：
 *   - temperature=0      → 输出完全确定，用户以为还是 0.2
 *   - timeout=0          → 请求立刻超时
 *   - max_tokens=0       → 模型什么都不输出
 * 所以这里显式把 null / undefined / 空串 当成「未设置」。
 * temperature 的 0 是合法值，用 min=0 放行；其余参数 0 都无意义，min=1。
 */
function numOr(v, def, min, max) {
  if (v === null || v === undefined) return def;
  if (typeof v === "string" && v.trim() === "") return def;
  const n = Number(v);
  if (!Number.isFinite(n)) return def;
  if (min !== undefined && n < min) return def;
  if (max !== undefined && n > max) return def;
  return n;
}

/** 单条档案的规范化（迁移路径与常规路径共用，避免两处逻辑漂移） */
function normalizeOne(m, fallbackId) {
  return {
    id: fallbackId,
    name: String(m.name || m.model || "未命名").trim() || "未命名",
    protocol: m.protocol === "openai" ? "openai" : "anthropic",
    baseUrl: String(m.baseUrl || "").trim(),
    model: String(m.model || "").trim(),
    apiKey: String(m.apiKey || ""),
    maxTokens: numOr(m.maxTokens, DEFAULTS.max_tokens, 1),
    temperature: numOr(m.temperature, DEFAULTS.temperature, 0, 2),
    timeout: numOr(m.timeout, DEFAULTS.timeout, 1),
    maxTurns: numOr(m.maxTurns, DEFAULTS.max_turns, 1),
  };
}

/**
 * 把 localStorage 里的模型列表规范化成可用形状。
 *
 * 为什么需要它：老版本只存单个 baseUrl/model/apiKey/protocol。用户升级后
 * 那些字段还在，如果直接丢掉，他会以为「配置全没了」——这是最伤信任的
 * 体验。所以这里做一次**迁移**：没有 models 数组时，用老的扁平字段造一条。
 *
 * 返回 { models: [...], activeId: string }。保证 activeId 一定指向存在的模型
 * （列表为空时返回空串），否则面板会显示一个不存在的"当前模型"。
 */
function normalizeProfiles(st) {
  const out = [];
  const raw = Array.isArray(st.models) ? st.models : [];

  for (const m of raw) {
    if (!m || typeof m !== "object") continue;
    const id = String(m.id || "").trim();
    if (!id) continue;
    out.push(normalizeOne(m, id));
  }

  // 迁移：老的单模型配置
  if (!out.length && (st.baseUrl || st.model)) {
    out.push(normalizeOne(st, "migrated"));
  }

  const wantId = String(st.activeId || "").trim();
  const activeId = out.some((m) => m.id === wantId) ? wantId : (out[0] ? out[0].id : "");
  return { models: out, activeId };
}

/** 生成一个不与已有冲突的模型 id */
function newModelId(models) {
  const used = new Set((models || []).map((m) => m.id));
  let i = 1;
  while (used.has("m" + i)) i += 1;
  return "m" + i;
}


// ---------- 画布同步（核心） ----------
//
// 为什么需要它
// ------------
// ComfyUI 后端**没有「当前打开的工作流」这个概念**。用户画布上的图只活在
// 浏览器内存里的 app.graph 里（litegraph UI 格式：nodes[] + links[]）。
// agent 走 HTTP 调后端，只看得到自己的空图 —— 于是「检查当前工作流」会变成
// 「从零新建一个」，完全答非所问。
//
// 桥接办法：
//   1. 前端定期 graphToPrompt()，把结果 POST 到 /myagent/graph
//   2. 后端存快照，agent 开工前 load 进 ctx.graph
//   3. 后端改完图，前端轮询 /myagent/graph/apply 拿回来重绘
//
// 为什么不在后端主动拉：后端没有任何办法让浏览器执行代码。只能前端推/前端拉。

// 静置时：3 秒拉/推一次足够（用户手动拖节点不会漏，代价也低）。
const GRAPH_SYNC_MS = 3000;

// 任务运行期：**必须**快得多。
//
// 为什么：后端 `_GraphPublisher` 的节流间隔是 0.45s（见 plugin.py）。
// 如果前端还按 3 秒拉一次，agent 4 秒内建完的 8 个节点 × 12 条连线
// 就只会被拉到 1 次 —— 用户看到的是「突然整张图出现」，
// 也就是反馈里的「没有实时连线」。
//
// 200ms 而不是 450ms：留一点余量，保证后端的每一刀都能被及时取走，
// 又不会把 aiohttp 压垮（一次 GET 只有几百字节的 JSON，本地回环）。
// 这个值不能小于后端的最小间隔，否则会白拉几十次空响应。
const GRAPH_SYNC_FAST_MS = 200;

// 运行期标记：由 startCanvasSync / poll 里的任务状态维护。
// 独立出来是因为 canvasSync 对象里有大量字段，加个布尔混在里面不好读。
let canvasBusy = false;
// 后端告诉我们「有任务在跑」。与 canvasBusy 分开存的原因见
// pullAppliedGraph 里的注释：外部发起的任务在本页等不到 poll 的终态，
// 所以必须靠后端每次回传的值自己回落，不能永久置 true。
let serverBusy = false;

// 运行期**推图要停**：agent 正在改图，前端此刻把旧图推上去会把
// 后端刚写的 apply_payload 和版本号覆盖掉（推图的 same 判定用的是
// 前端内容指纹，agent 改完图后指纹对不上 → version 被顶高 →
// 下一次 tick 的版本校验 cur_ver != consumed_ver → 回写被丢弃）。
// 所以运行期只拉不推，任务结束再推一次对齐。

const canvasSync = {
  lastSent: "",       // 上次推送的序列化结果，相同就不再推
  // ⚠️ 两个版本号必须分开存，它们由后端两个独立计数器维护：
  //   pushVersion  前端每次推图 +1（POST /graph 返回的 version）
  //   applyVersion 后端每次改图 +1（GET /graph/apply 返回的 version）
  // 混用会永久失效：用户只要动一下图，pushVersion 涨到 10，
  // 而 applyVersion 还停在 3，since=10 永远 ≥ 3 → 后端判定「没有新图」
  // → 回写静默失效，界面看不出任何异常。（踩过）
  lastPushVersion: 0,
  lastApplyVersion: 0,
  // 后端此刻记着的「前端推图版本」。仅用于调试/显示。
  serverVersion: 0,
  // 内容指纹方案（多标签页安全的去重依据）：
  //   myDigest      —— 我上次推送成功后，后端算给我的内容 sha256 前 32 位
  //   serverDigest  —— 后端当前快照的指纹（由 /graph/apply 的 push_digest 刷新）
  // 两者相等 ⇒ 后端存的就是我的图，可以安全跳过推送。
  // 不用版本号比是因为多标签页会互相顶高版本号形成死循环（踩过）。
  myDigest: "",
  serverDigest: "",
  applying: false,    // 正在把后端改的图往画布上装，期间停止推送（避免打架）
  timer: null,        // 自适应节拍的定时器句柄
  // ★ 帧队列：后端一次回写可能产出多帧（agent 一轮里做好几个改图动作）。
  // 不能一口气全 apply —— 那样视觉上还是「一瞬间整张图」。
  // 这里存下来由 pumpFrameQueue 按 ~180ms 一帧的节奏重放，
  // 用户才能看到「节点一个个出现、线一条条连上」。
  frameQueue: [],
  pumping: false,     // 帧泵是否在跑（防止重复起泵）
  ok: false,
  nodeCount: 0,
  err: "",
};

// 把 app.graph 转成 API 格式。优先用官方 graphToPrompt —— 它处理了
// 各种自定义节点的特殊序列化逻辑，自己写必然漏。
async function grabGraph() {
  const g = app.graph;
  if (!g) return null;

  // 官方实现挂在 app 上，返回值形如 {workflow:{...}, output:{...}}
  // output 才是 API 格式（/prompt 的 prompt 字段）
  if (typeof app.graphToPrompt === "function") {
    try {
      const r = await app.graphToPrompt();
      if (r && r.output) {
        return { prompt: r.output, ui: r.workflow || null };
      }
      if (r && typeof r === "object") return { prompt: r, ui: null };
    } catch (e) {
      // 图里有节点缺输入时 graphToPrompt 会抛（这是正常的，用户还没填完），
      // 不能当成致命错误，只是这次不同步。
      canvasSync.err = "graphToPrompt 失败：" + (e && e.message ? e.message : e);
      return null;
    }
  }

  // 兜底：老版本把序列化放在 graph 自己身上
  if (typeof g.serialize === "function") {
    return { prompt: g.serialize(), ui: null };
  }
  return null;
}

async function pushGraphOnce(force = false) {
  if (canvasSync.applying) return;      // 正在重绘，别推半成品
  const got = await grabGraph();
  if (!got || !got.prompt) return;

  // prompt 里可能有不可枚举/循环引用，序列化一次既用于去重也用于发送
  let body;
  try {
    body = JSON.stringify({
      prompt: got.prompt,
      ui: got.ui || undefined,
      // 带上浏览器的 /ws clientId。
      // 后端会用它作为 agent 提交时的 client_id，于是 executing / progress /
      // executed 事件定向发到**这个页面**，ComfyUI 原生节点高亮与进度条直接
      // 生效 —— 用户能在画布内看到 agent 的每一步执行。
      // 拿不到（首次加载还没握手）就先不传，后端会降级。
      // 注意用 getApi() 而不是裸 api —— 见文件顶部注释，裸引用会让整个
      // 模块抛 ReferenceError，面板直接消失。
      client_id: ((getApi() || {}).clientId) || undefined,
    });
  } catch (e) {
    canvasSync.err = "序列化失败：" + (e && e.message ? e.message : e);
    return;
  }

  const n = Object.keys(got.prompt).filter(
    (k) => got.prompt[k] && got.prompt[k].class_type
  ).length;
  canvasSync.nodeCount = n;

  // 内容没变就不重复推（3 秒一次，长任务时会白推几百次）
  //
  // 但**出错状态下不能走缓存**：否则一次瞬时断连（比如 ComfyUI 重启那一刻
  // 正好轮询到）会把 err 写进去，之后内容一直没变 → 永远走这个分支 →
  // 永远不清 err → 徽标永久停在 `画布 ✗`，即使链路早就恢复了。
  // 踩过：后端明明 200，面板一直报 "Failed to fetch"。
  // 所以只要当前有错误，就强制真推一次，让链路有机会自愈。
  //
  // 还有一个更隐蔽的坑：**后端快照被别人改过**也不能走缓存。
  //   如果后端存的图不是我的图（比如测试脚本 POST 了别的图，或另一个标签页
  //   切了工作流），我就必须重推一次，否则 agent 会一直读到别人的图。
  //   判断依据必须是**内容指纹**而不是版本号：
  //     版本号方案在多标签页下会死循环 ——
  //     A 推 → 47，B 推 → 48，A 见 48≠47 以为被覆盖 → 重推 → 49，
  //     B 见 49≠48 → 重推 → 50 …… 永远停不下来（version 每 4 秒 +2）。
  //   后端现在「内容相同就不递增 version」并回传 digest，
  //   只要 push_digest === myDigest 就说明后端存的就是我的图，可以安心跳过。
  const sameContent = (canvasSync.myDigest &&
    canvasSync.serverDigest &&
    canvasSync.myDigest === canvasSync.serverDigest);
  if (!force && !canvasSync.err && body === canvasSync.lastSent && sameContent) {
    canvasSync.ok = true;
    return;
  }

  try {
    const r = await fetch(PREFIX + "/graph", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || "推送失败");
    canvasSync.lastSent = body;
    canvasSync.lastPushVersion = d.version || 0;
    canvasSync.serverVersion = d.version || 0;
    if (typeof d.digest === "string") canvasSync.myDigest = d.digest;
    canvasSync.ok = true;
    canvasSync.err = "";
  } catch (e) {
    canvasSync.ok = false;
    canvasSync.err = "推送画布失败：" + (e && e.message ? e.message : e);
  }
}

// 拉取后端改过的图并重绘画布。
// 只在 agent 真的改了图时才触发（version 变了）。
//
// ★ 帧队列重放（「实时连线」的关键）
//
// 后端一次任务会在几十毫秒内产出十几帧（节点一个个加、线一条条连）。
// 前半段修复（trailing 补偿）保证这些帧不会被节流吞掉，但如果前端
// 一次性把 10 帧全部 apply 完，视觉上仍然是「一瞬间整张图」——
// 每帧都只是一个 microtask 里的 mutating 调用，浏览器只画最后一帧。
//
// 所以要**按节奏重放**：把帧塞进 canvasSync.frameQueue，由一个泵每
// ~180ms 取一帧应用。10 帧 = 1.8 秒，用户就能真的看到线在一条条长。
// 队列积压太多时（比如页面被切到后台又切回来）自适应加快到 30ms，
// 追平后再降回正常节奏 —— 不能为了好看让画布永远落后于实际状态。
async function pullAppliedGraph() {
  if (canvasSync.applying) return;
  try {
    const r = await fetch(
      `${PREFIX}/graph/apply?since=${canvasSync.lastApplyVersion}`
    );
    // 不能静默 return —— 之前后端只挂了 POST、这里被 404 静默吞掉，
    // 界面一切正常但回写链路其实整条断了，排查了很久。
    if (!r.ok) {
      canvasSync.err = `拉取画布回写失败：HTTP ${r.status}`;
      return;
    }
    const d = await r.json();
    // 请求成功本身就该清掉错误 —— 之前这里不清，导致「拉取」这一路
    // 出过一次错后，即使后续每次都 200，徽标依然停在 ✗。
    if (canvasSync.err && canvasSync.err.indexOf("拉取") >= 0) {
      canvasSync.err = "";
    }
    // 记下后端当前的推图版本/指纹，供 pushGraphOnce 判断「快照是不是我的图」
    if (typeof d.push_version === "number") {
      canvasSync.serverVersion = d.push_version;
    }
    if (typeof d.push_digest === "string") {
      canvasSync.serverDigest = d.push_digest;
    }
    // 后端有任务在跑 → 不管是谁发起的（面板 / 别的标签页 / 脚本），
    // 这页都必须停止推图，否则会把 agent 的半成品顶掉。
    // 见 plugin.py 里 busy 字段的长注释（实测开着页面时 25 帧变 5 帧）。
    //
    // ⚠️ 必须存成**独立字段**而不是直接给 canvasBusy 置 true：
    //   canvasBusy 是「本页发起的任务」的标记，由 poll() 在终态时清掉；
    //   外部发起的任务本页永远等不到 poll 的终态分支 —— 直接置 true 会
    //   永久卡在「只拉不推」。
    //   serverBusy 每次拉取都被后端的新值覆盖，任务一结束自然回到 false。
    if (typeof d.busy === "boolean") {
      // 直接**覆盖**而不是 ||=：后端每次回的都是当下真实状态，
      // 用 || 会让它一旦变 true 就永远下不来（本页等不到外部任务的终态）。
      serverBusy = d.busy;
    }
    if (!d.changed) return;

    // 新后端会回 frames（按 version 升序的多帧）。
    // 老后端只回单帧 ui —— 兜底塞进同一队列，走同一条消费路径。
    let frames = d.frames;
    if (!Array.isArray(frames) || !frames.length) {
      frames = (d.ui && d.ui.format === "api" && d.ui.prompt)
        ? [{ version: d.version, prompt: d.ui.prompt }]
        : [];
    }
    if (!frames.length) return;

    // 只接受比水位线新的（理论上后端已经过滤过，这里防御一下）
    for (const f of frames) {
      if (f && typeof f.version === "number"
          && f.version > canvasSync.lastApplyVersion) {
        canvasSync.frameQueue.push(f);
      }
    }
    // 水位线立刻推到「已入队的最新一帧」，**不是**「已应用的最新一帧」。
    // 否则同一个 since 会被反复拉回同一批帧，队列越堆越长。
    const newest = frames[frames.length - 1];
    if (newest && typeof newest.version === "number"
        && newest.version > canvasSync.lastApplyVersion) {
      canvasSync.lastApplyVersion = newest.version;
    }
    pumpFrameQueue();
  } catch (e) {
    canvasSync.err = "拉取画布回写异常：" + (e && e.message ? e.message : e);
  }
}

// 把一帧（或一帧的 prompt）应用到画布。抽出来是因为
// 「重放队列」和「同步兜底」两条路径都要用。
async function applyFramePayload(payload) {
  if (payload && payload.format === "api" && payload.prompt) {
    // 就地改当前图 —— 不走 loadApiJson / loadGraphData。
    //
    // 为什么不用官方那两个：
    //   app.loadApiJson(prompt) 内部是 rootGraphForLoad(null, true)，
    //   当当前图已属于某个工作流时会 createRootGraph() **新建一个标签页**。
    //   每次回写都多出一个 "Unsaved Workflow (2)"，回写三次就三个
    //   标签页，完全不能接受。
    //   loadGraphData(data) 同理（第二个参数默认 true）。
    //   官方自己「就地替换」用的正是 loadGraphData(data, false, false, wf)，
    //   但那条路吃的是 ui 格式、会丢掉新参数值。
    //
    // 所以直接在当前 graph 上按 API 格式的 inputs 就地改：
    //   标量输入 → 按 widget 名称写 value（不依赖位置顺序）
    //   数组输入 → 重建连线
    //   多出来的节点 → 删掉；缺的 → 新增
    applyApiInPlace(payload.prompt);
    return;
  }
  // 兜底：老后端给的是合并好的 ui（没有 format=api）
  const data = (payload && (payload.workflow || payload.nodes))
    ? (payload.workflow || payload) : null;
  if (data && typeof app.loadGraphData === "function") {
    // 传 false 避免新建标签页（官方就地替换用的就是这个签名）
    await app.loadGraphData(data, false, false, null);
  }
}

// 帧队列的泵：按节奏一帧一帧应用。
// 用 async 循环 + sleep 而不是 setInterval —— 可以按队列深度动态改延时，
// 而且「上一帧 apply 完再等 gap」的语义用 await 表达最直接。
function pumpFrameQueue() {
  if (canvasSync.pumping) return;      // 已经在泵了，不用再起
  canvasSync.pumping = true;
  (async () => {
    try {
      while (canvasSync.frameQueue.length) {
        const f = canvasSync.frameQueue.shift();
        // 队列越深越快，避免积压时画布长时间落后于真实状态
        const gap = canvasSync.frameQueue.length > 20 ? 30 : 180;
        canvasSync.applying = true;
        try {
          await applyFramePayload({ format: "api", prompt: f.prompt });
        } catch (e) {
          /* 单帧失败不中断重放，下一帧通常就修正了 */
        } finally {
          canvasSync.applying = false;
        }
        if (canvasSync.frameQueue.length) await sleepMs(gap);
      }
    } finally {
      canvasSync.pumping = false;
      // 重放结束后画布内容必然变了，清掉 lastSent 让下一次 push 真的推
      // （否则 pushGraphOnce 会认为「内容没变」而跳过，后端拿到的是旧图）。
      canvasSync.lastSent = "";
    }
  })();
}

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// 给新节点找一块不与现有节点重叠的位置。
//
// 背景：agent 每次回写调用 applyApiInPlace，新节点原来固定按
// `[80+(i%4)*320, 80+floor(i/4)*220]` 网格摆放 —— 这个网格完全不看画布上
// 已有的东西。用户手动排好的布局里插进一个网格坐标，多半正好盖住某个既有
// 节点，看起来就像"我的布局被打乱了"。
//
// 策略：以网格坐标为起点，从「已有所有节点的包围盒」左上角开始向右/下扫描，
// 找到第一块放得下的矩形（节点尺寸按 LiteGraph 的默认估计）。找不到就
// 放在最下面那一行，保证一定有一个位置。
function findFreeSpot(g, node, opt) {
  const w = (opt && opt.w) || 340;   // 节点占位宽（含间距）
  const h = (opt && opt.h) || 240;   // 节点占位高（含间距）
  const nodes = g._nodes || g.nodes || [];

  // 已占矩形（各自留一点边，避免贴边）
  const rects = [];
  let maxX = 0, maxY = 0;
  for (const n of nodes) {
    if (n === node) continue;
    const px = n.pos ? n.pos[0] : 0;
    const py = n.pos ? n.pos[1] : 0;
    const sx = n.size ? n.size[0] : 240;
    const sy = n.size ? n.size[1] : 120;
    rects.push([px - 20, py - 20, px + sx + 20, py + sy + 20]);
    maxX = Math.max(maxX, px + sx);
    maxY = Math.max(maxY, py + sy);
  }
  if (rects.length === 0) return [80, 80];

  const hit = (x, y) => {
    const x2 = x + w, y2 = y + h;
    for (const r of rects) {
      // 矩形相交判断
      if (x < r[2] && x2 > r[0] && y < r[3] && y2 > r[1]) return true;
    }
    return false;
  };

  // 从左上角扫，行列步长就是节点占位大小
  for (let y = 60; y < maxY + h; y += h) {
    for (let x = 60; x < maxX + w; x += w) {
      if (!hit(x, y)) return [x, y];
    }
  }
  // 兜底：放到所有节点的最下方
  return [80, Math.round(maxY + 120)];
}

// 取一个画布节点的「类名」，用于和 API 的 class_type 比对。
//
// 为什么要两个来源：
//   · ComfyUI 的节点（Core / 自定义）会把原始类名写在 `comfyClass` 上，
//     而 `type` 可能被加上 "ComfyUI//" 之类的命名空间前缀；
//   · 反过来有些老节点只有 `type`。
// 所以两边都取，剥掉命名空间后比。
function nodeClassOf(node) {
  if (!node) return "";
  const raw = node.comfyClass || node.type || "";
  const s = String(raw);
  // "xxx//ClassName" → "ClassName"
  const i = s.lastIndexOf("//");
  return i >= 0 ? s.slice(i + 2) : s;
}

// API 里的 class_type 归一化（后端偶尔会带命名空间）
function normClassType(cls) {
  const s = String(cls || "");
  const i = s.lastIndexOf("//");
  return i >= 0 ? s.slice(i + 2) : s;
}

// 把 API 格式的图**就地**应用到当前 app.graph（不新建标签页、不整体重建）。
//
// 只做三件事：改已有节点的参数、删掉后端已移除的节点、补上新增的节点。
// 连线按 API 的 inputs 重建（旧连线全部清掉重连，简单且不会残留幽灵线）。
function applyApiInPlace(api) {
  const g = app.graph;
  if (!g || typeof g.getNodeById !== "function") return;

  const wantIds = new Set(Object.keys(api || {}).filter(
    (k) => api[k] && api[k].class_type));

  // ---- 1. 删掉后端已经没有的节点 ----
  const toRemove = (g._nodes || g.nodes || []).filter(
    (n) => !wantIds.has(String(n.id)));
  for (const n of toRemove) {
    try { g.remove(n); } catch (e) { /* 单个节点删失败不影响整体 */ }
  }

  // ---- 2. 改参数 / 补节点 ----
  //
  // ⚠️ id 冲突（踩出来的，代价是「连线凭空消失」）：
  // API 里的 id 是**语义身份**，但画布上同一个 id 可能挂着另一个类的节点
  // （典型场景：用户画布上本来就有 1..N 号节点，agent 用 1..N 重新建图）。
  // 旧实现无条件复用 `g.getNodeById(idStr)`，于是：
  //   · widget 按**名字**写值 —— 名字对不上就静默跳过（参数根本没生效）
  //   · 连线按 `target.inputs` 的**槽位**去接 —— 槽位含义完全不同，
  //     源节点有对应输出就硬接上去（连到错的输入口），没有就 continue
  // 表现：后端事件日志里 12 次 connect 全 ok、link_value 全正确，
  // 画布上却有 4 条从 Checkpoint 出发的边凭空消失，面板报
  // 「连线重建不完整：API 需要 6 条，画布实际 3 条」。
  // 所以复用前必须校验类名；不一致就**先删后建**。
  const LG = window.LiteGraph;
  const canCreate = !!(LG && typeof LG.createNode === "function");
  const rebuild = new Map();          // idStr -> { pos }  旧节点坐标（重建时沿用）

  for (const idStr of wantIds) {
    const spec = api[idStr];
    const wantCls = normClassType(spec.class_type);
    if (!wantCls) continue;
    const old = g.getNodeById(Number(idStr))
      || (/^\d+$/.test(idStr) ? g.getNodeById(idStr) : null);
    if (!old) continue;                       // 本来就没有 → 走「新建」分支
    if (nodeClassOf(old) === wantCls) continue;  // 类一致 → 正常复用
    if (!canCreate) continue;                 // 没有注册表就没法重建，只能将就
    rebuild.set(idStr, old.pos ? [old.pos[0], old.pos[1]] : null);
  }

  // 先统一删，再统一建 —— 不能边删边建：新建时我们手动写 `node.id`，
  // 若旧节点还没腾出这个 id，graph 里会同时存在两个同 id 节点，
  // getNodeById 取到哪个不确定，后面所有连线都可能连到幽灵节点上。
  for (const idStr of rebuild.keys()) {
    const old = g.getNodeById(Number(idStr))
      || (/^\d+$/.test(idStr) ? g.getNodeById(idStr) : null);
    if (old) {
      try { g.remove(old); } catch (e) { /* 删失败下次同步还会再来一遍 */ }
    }
  }

  for (const idStr of wantIds) {
    const spec = api[idStr];
    let node = g.getNodeById(Number(idStr));
    if (!node && /^\d+$/.test(idStr)) node = g.getNodeById(idStr);
    if (!node) {
      // 后端新增的节点（或类不符刚被删掉的节点）：用 LiteGraph 全局注册表建
      if (!canCreate) continue;
      node = LG.createNode(spec.class_type);
      if (!node) continue;                       // 节点类不存在（缺自定义节点）
      node.id = Number(idStr);
      g.add(node);
      // 给新节点找一块**没人占**的位置。
      //
      // 原来直接用 `80 + (i%4)*320` 网格 —— 问题是它不看画布上已经有什么：
      //   用户手动把节点排得满满当当，新节点一插进去就正好叠在某个已有节点上，
      //   用户还以为"我的布局被打乱了"。
      // 现在按「已有节点的包围盒」算一块空白区：先试网格，撞了就往下让。
      //
      // 因类不符而重建的节点例外：沿用旧坐标，避免布局整体跳一下。
      const kept = rebuild.get(idStr);
      if (kept) node.pos = [kept[0], kept[1]];
      else node.pos = findFreeSpot(g, node);
    }
    // 按 widget 名称写值：widgets 数组里每个都有 name，
    // 比按位置下标对齐可靠（顺序可能因版本而变）。
    const inputs = spec.inputs || {};
    const widgets = node.widgets || [];
    for (const key of Object.keys(inputs)) {
      const val = inputs[key];
      if (Array.isArray(val)) continue;          // 连线，后面统一处理
      const w = widgets.find((x) => x && x.name === key);
      if (!w) continue;
      try {
        w.value = val;
        if (typeof w.callback === "function") w.callback(val);
      } catch (e) { /* 单个 widget 回调抛错不该中断整轮同步 */ }
    }
  }

  // ---- 3. 连线：**只动有差异的那几条** ----
  //
  // ⚠️ 两个必须保留的注释，都是踩出来的：
  //
  // (1) 绝不能碰 g.links。
  // 新版 litegraph 的 g.links 是 `new Proxy(Map)`（源码里就是
  // `this.links=new Proxy(n,i)`），不是普通对象。
  // 之前为了「清空后重建」写了 `g.links = {}` + `out.links = null`，
  // 结果把 Proxy 换成了空普通对象：
  //   · 画布上所有连线视觉上全部消失（节点全成孤儿）
  //   · getLink/removeLink 内部都是 this.links.get(...) → 全返回 undefined
  //   · 紧接着 graphToPrompt() 抛错 → 推送循环整个停摆（版本号卡住不动）
  //   · 但节点参数（seed=777）却写成功了 —— 极容易误判成「同步成功」
  // 正确姿势：调 node.disconnectInput(slot)，让官方自己去维护 links 索引。
  //
  // (2) 不能"全部断开再全部重连"。
  // 旧实现就是这么干的，功能上没错，但**视觉上会闪**：
  // 一次回写里所有线先消失再出现，画布哆嗦一下。
  // 搭建期 0.45 秒回写一次时，这个哆嗦会连成一片，看起来像在抽搐。
  // 用户明确要求「不闪烁」，所以改成增量：
  //   · 期望连 A：实际已连 A → 跳过（绝大多数情况走这里）
  //   · 期望连 A：实际连的是 B → 只重连这一个槽位
  //   · 期望空：实际有连 → 断开
  // 只有真正变化的连线才产生视觉变化，静置时画布完全不动。
  const liveNodes = g._nodes || g.nodes || [];
  for (const idStr of wantIds) {
    const spec = api[idStr];
    const target = g.getNodeById(Number(idStr)) || g.getNodeById(idStr);
    if (!target) continue;
    const inputs = spec.inputs || {};
    const tInputs = Array.isArray(target.inputs) ? target.inputs : [];

    for (let slot = 0; slot < tInputs.length; slot++) {
      const inp = tInputs[slot];
      if (!inp || !inp.name) continue;
      const want = inputs[inp.name];
      const wantLink = (Array.isArray(want) && want.length === 2) ? want : null;

      // 当前这个槽位实际连到谁
      let curSrcId = null, curSrcSlot = null;
      if (inp.link != null) {
        try {
          const lk = g.links ? g.links.get(inp.link) : null;
          if (lk) {
            // 两种形态都要兼容：
            //   新版 litegraph → 对象 {origin_id, origin_slot, ...}
            //   老版            → 数组 [id, origin_id, origin_slot, target_id, ...]
            // 只认对象会在老版本上把「已连对」误判成「未连」，于是每次都重连，
            // 又退化成会闪的旧行为。
            if (Array.isArray(lk)) {
              curSrcId = lk[1]; curSrcSlot = lk[2];
            } else {
              curSrcId = lk.origin_id; curSrcSlot = lk.origin_slot;
            }
          }
        } catch (e) { /* 索引偶尔失效，当作未连处理 */ }
      }

      if (!wantLink) {
        // 期望不连，实际有连 → 断开
        if (inp.link != null && typeof target.disconnectInput === "function") {
          try { target.disconnectInput(slot, true); } catch (e) { /* 跳过 */ }
        }
        continue;
      }

      const wantSrcId = String(wantLink[0]);
      const wantSrcSlot = wantLink[1];

      // 已经连对了 → 什么都不做（这条分支让静置时画布纹丝不动）
      if (inp.link != null
          && String(curSrcId) === wantSrcId
          && Number(curSrcSlot) === Number(wantSrcSlot)) {
        continue;
      }

      // 连错或没连 → 先断后连（只动这一个槽位）
      if (inp.link != null && typeof target.disconnectInput === "function") {
        try { target.disconnectInput(slot, true); } catch (e) { /* 跳过 */ }
      }
      const src = g.getNodeById(Number(wantSrcId)) || g.getNodeById(wantSrcId);
      if (!src || !src.outputs || !src.outputs[wantSrcSlot]) continue;
      try { src.connect(wantSrcSlot, target, slot); } catch (e) { /* 连不上跳过 */ }
    }
  }

  // 目标节点之外的多余连线（比如某节点已从 API 里消失但线还挂着）也要清掉。
  // 上面只遍历了 wantIds 里的节点；已被删除的节点由第 1 步 remove 处理，
  // 这里补一遍"存活但不该有输入"的槽位。
  for (const n of liveNodes) {
    if (!wantIds.has(String(n.id))) continue;
    if (!Array.isArray(n.inputs)) continue;
    const spec = api[String(n.id)];
    if (!spec) continue;
    const inputs = spec.inputs || {};
    for (let i = 0; i < n.inputs.length; i++) {
      const inp = n.inputs[i];
      if (!inp || inp.link == null) continue;
      const want = inputs[inp.name];
      if (Array.isArray(want) && want.length === 2) continue;  // 该连的
      try {
        if (typeof n.disconnectInput === "function") n.disconnectInput(i, true);
      } catch (e) { /* 跳过 */ }
    }
  }

  // ---- 3b. 连线自检 ----
  //
  // 上一次「g.links = {} 把画布连线全干掉」的故障，界面上完全看不出来
  // （节点参数都改对了，只有线没了），是靠人工截图才发现的。
  // 这里主动数一遍：API 里要求连的边 vs 实际连上的边。
  // 差值 > 0 就记进 canvasSync.err，面板会亮红并显示详情，不再靠肉眼。
  //
  // 除了总数，还把**具体缺哪几条**带上（`节点名.输入 ← 源节点`）。
  // 只报「需要 6 条实际 3 条」等于让人重新排查一遍；带上明细才能一眼定位
  // 是类不符、缺节点类、还是槽位对不上。
  let wantEdges = 0, gotEdges = 0;
  const missing = [];
  for (const idStr of wantIds) {
    const inputs = api[idStr].inputs || {};
    for (const key of Object.keys(inputs)) {
      if (!(Array.isArray(inputs[key]) && inputs[key].length === 2)) continue;
      wantEdges++;
      const t = g.getNodeById(Number(idStr)) || g.getNodeById(idStr);
      if (!t) { missing.push(`${idStr}.${key}（节点不存在）`); continue; }
      const slot = (t.inputs || []).findIndex((x) => x && x.name === key);
      if (slot < 0) { missing.push(`${idStr}.${key}（无此输入槽）`); continue; }
      const inp = t.inputs[slot];
      if (inp.link == null) { missing.push(`${idStr}.${key}（未连）`); continue; }
      const wantSrc = String(inputs[key][0]);
      const wantSlot = Number(inputs[key][1]);
      let curSrc = null, curSlot = null;
      try {
        const lk = g.links ? g.links.get(inp.link) : null;
        if (lk) {
          if (Array.isArray(lk)) { curSrc = lk[1]; curSlot = lk[2]; }
          else { curSrc = lk.origin_id; curSlot = lk.origin_slot; }
        }
      } catch (e) { /* 索引失效当作未连 */ }
      if (String(curSrc) !== wantSrc || Number(curSlot) !== wantSlot) {
        missing.push(`${idStr}.${key}（本应←${wantSrc}:${wantSlot}，实际←${curSrc}:${curSlot}）`);
      }
    }
  }
  for (const n of liveNodes) {
    if (!Array.isArray(n.outputs)) continue;
    for (const out of n.outputs) {
      if (!out) continue;
      // links 可能是数组（老版）或 slot 上的 link 计数（新版）
      if (Array.isArray(out.links)) gotEdges += out.links.length;
    }
  }
  if (missing.length > 0) {
    const head = missing.slice(0, 4).join("；");
    const more = missing.length > 4 ? ` 等 ${missing.length} 条` : "";
    canvasSync.err =
      `连线重建不完整：API 需要 ${wantEdges} 条，画布实际 ${gotEdges} 条 —— ${head}${more}`;
  } else if (wantEdges > 0 && gotEdges < wantEdges) {
    canvasSync.err =
      `连线重建不完整：API 需要 ${wantEdges} 条，画布实际 ${gotEdges} 条`;
  } else if (canvasSync.err.indexOf("连线重建") >= 0) {
    canvasSync.err = "";
  }

  // ---- 4. 让画布重画 ----
  try {
    if (g.setDirtyCanvas) g.setDirtyCanvas(true, true);
    if (app.canvas && app.canvas.draw) app.canvas.draw(true, true);
  } catch (e) { /* 重画失败无所谓，下次交互会刷 */ }
}

// ============================================================
// 执行事件 → 面板时间线
// ============================================================
//
// 分工（重要，别改错）：
//   · **画布高亮**：不归我们管。agent 提交时带的是浏览器的 clientId
//     （见 pushGraphOnce 里的 client_id），ComfyUI 的 executionStore 收到
//     executing / progress 就会自己高亮节点、画进度条、更新预览图。
//     我们一旦自绘 bgcolor 去"帮忙"，就会和官方视觉打架、还原时还会闪烁。
//   · **面板文字**：归这里。把同批事件转成时间线的一行，用户不盯画布也能
//     看到「跑到第几步、哪个节点、多少百分比」。刷新页面后历史也在（因为是
//     写进 job 事件流之外的 UI 层……不，这层是本地的，刷新即失，可接受）。
//
// 只在「面板发起的那次任务」期间转发。否则用户自己点 ComfyUI 的 Queue
// 也会往面板里灌事件，把对话记录冲乱。

const execWatch = {
  on: false,          // 是否处于「面板发起的任务」期间
  lastPct: -1,        // 上次写过的百分比，避免 1% 一条刷屏
  lastNode: "",       // 上次写过的节点，节点切换时强制写一条
  lastAt: 0,          // 上次写入时间，做最小间隔节流
  seen: 0,            // 共转发多少条（诊断用）
  startedAt: 0,       // execution_start 时间，用于算总耗时

  // ---- 画布内可视反馈（「可视运行」）----
  //
  // 为什么不只靠 ComfyUI 原生高亮：
  //   原生高亮有两个隐含前提，任一不满足用户就什么都看不见：
  //     ① 节点在**当前视口内** —— agent 刚建好的节点常常在画布外
  //        （findFreeSpot 会往右下找空位），用户面前是空白的
  //     ② 用户得知道「那个淡淡的描边就是正在跑」
  //   「事件到了浏览器但画布毫无反应」八成是①。
  //
  // 所以补两件事：
  //   · activeNode  → 记当前执行节点，配合 followExec 自动平移画布
  //   · execPct     → 自带百分比，画在节点右上角，不依赖官方样式
  // 两者都只是**叠加**，不改节点自身属性，任务结束立刻清空，
  // 不会和官方视觉打架、也不会把用户的工作流改脏。
  activeNode: "",     // 当前执行节点 id（字符串）
  execPct: -1,        // 当前节点进度百分比（-1 = 无进度）
  followExec: true,   // 是否自动把画布平移到正在执行的节点
  nodeStates: new Map(),  // nodeId -> "running" | "done" | "error"
  hooksInstalled: false,
};

// 事件频率可能很高（progress 每步都发）。节流规则：
//   · 节点切换 → 立刻写（这是用户最需要的信息）
//   · 同节点进度 → 百分比变化 ≥5 或距上次 ≥400ms 才写
//   · 完成/错误 → 立刻写
const EXEC_MIN_GAP_MS = 400;
const EXEC_PCT_STEP = 5;

function execPush(sink, ev) {
  if (!sink) return;
  try { sink(ev); } catch (e) { /* 渲染失败不能影响画布 */ }
}

// ============================================================
// 画布内可视反馈：高亮 + 自动跟随 + 进度环
// ============================================================
//
// 目标：用户不点任何东西，也能**在画布上看见** agent 正在指定的工作流执行到哪。
//
// 三层视觉，按「不打扰程度」从低到高：
//   1. 节点描边 + 进度环 —— 画在 onDrawForeground 里，纯叠加
//   2. 自动平移画布到当前节点 —— 解决「节点在视口外看不见」
//   3. 完成/失败的角标 —— 让用户回看时知道哪些跑过、哪些失败
//
// 为什么必须包一层而不是直接赋 canvas.onDrawForeground：
//   官方自己也用了这个钩子（core-C3ubBc12.js 里是
//   `onDrawForeground = function(t,n){ e?.call(this,t,n); drawSelectionBorder(...) }`），
//   直接覆盖会**干掉官方的选中框绘制**。必须像官方一样链式调用。

const EXEC_COLOR_RUN = "#4a9eff";     // 正在跑：蓝
const EXEC_COLOR_DONE = "#3fbf5f";    // 成功：绿
const EXEC_COLOR_ERR = "#e05a4f";     // 失败：红

// 取节点在画布坐标系里的包围盒。不同 litegraph 版本的字段名略有差异，
// 所以按 getBounding / boundingRect / pos+size 依次兜底。
function nodeBox(node) {
  if (!node) return null;
  try {
    if (typeof node.getBounding === "function") {
      const b = node.getBounding();
      if (b && typeof b[0] === "number") {
        return [b[0], b[1], b[2], b[3]];
      }
    }
  } catch (e) { /* 继续兜底 */ }
  const p = node.pos || [0, 0];
  const s = node.size || [200, 100];
  return [p[0], p[1], s[0], s[1]];
}

// 在画布上叠加执行视觉。ctx 已是画布坐标系，直接画即可。
function drawExecOverlay(ctx) {
  const g = app.graph;
  if (!g || !execWatch.on) return;
  if (!execWatch.activeNode && execWatch.nodeStates.size === 0) return;

  for (const [idStr, st] of execWatch.nodeStates) {
    let node = null;
    try {
      node = g.getNodeById(Number(idStr)) || g.getNodeById(idStr);
    } catch (e) { continue; }
    if (!node) continue;
    const box = nodeBox(node);
    if (!box) continue;
    const [x, y, w, h] = box;

    let color = EXEC_COLOR_DONE;
    if (st === "running") color = EXEC_COLOR_RUN;
    else if (st === "error") color = EXEC_COLOR_ERR;

    ctx.save();
    // 描边：3px 亮色外框，比官方的淡描边明显得多
    ctx.lineWidth = 3;
    ctx.strokeStyle = color;
    ctx.setLineDash(st === "running" ? [] : [6, 4]);
    if (typeof ctx.roundRect === "function") {
      ctx.beginPath();
      ctx.roundRect(x - 3, y - 3, w + 6, h + 6, 8);
      ctx.stroke();
    } else {
      ctx.strokeRect(x - 3, y - 3, w + 6, h + 6);
    }

    // 进度环：只给 running 且有百分比的节点画
    if (st === "running" && execWatch.execPct >= 0) {
      const cx = x + w;          // 右上角
      const cy = y;
      const r = 15;
      ctx.setLineDash([]);
      ctx.lineWidth = 4;
      // 底环（暗）
      ctx.beginPath();
      ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(0,0,0,.45)";
      ctx.stroke();
      // 进度弧（亮），从 12 点方向顺时针
      const end = -Math.PI / 2 + (Math.PI * 2) * (execWatch.execPct / 100);
      ctx.beginPath();
      ctx.arc(cx, cy, r, -Math.PI / 2, end);
      ctx.strokeStyle = EXEC_COLOR_RUN;
      ctx.stroke();
      // 百分比数字
      ctx.setLineDash([]);
      ctx.fillStyle = "#fff";
      ctx.font = "bold 11px sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(`${execWatch.execPct}%`, cx, cy);
    }
    ctx.restore();
  }
}

// 装上画布绘制钩子（只装一次，且必须链式保留官方实现）
function installCanvasOverlay() {
  if (execWatch.hooksInstalled) return true;
  const cv = app.canvas;
  if (!cv) return false;
  const prev = cv.onDrawForeground;
  cv.onDrawForeground = function (ctx, area) {
    // 先跑官方/先前的实现。用 try 包住：别人的实现抛错不能让我们也不画。
    try {
      if (typeof prev === "function") prev.call(this, ctx, area);
    } catch (e) { /* 忽略上游异常 */ }
    try {
      drawExecOverlay.call(this, ctx);
    } catch (e) { /* 叠加层出错绝不能影响画布 */ }
  };
  execWatch.hooksInstalled = true;
  return true;
}

// 把画布平移到正在执行的节点。
//
// 只在「节点确实不在视口内」时才动，而且有节流 —— 用户自己拖画布时
// 不能被我们抢走控制权（那比看不见更烦人）。
const FOLLOW_MIN_GAP_MS = 700;
let lastFollowAt = 0;

function followActiveNode() {
  if (!execWatch.followExec || !execWatch.activeNode) return;
  const now = Date.now();
  if (now - lastFollowAt < FOLLOW_MIN_GAP_MS) return;
  const g = app.graph;
  const cv = app.canvas;
  if (!g || !cv) return;
  let node = null;
  try {
    node = g.getNodeById(Number(execWatch.activeNode))
      || g.getNodeById(execWatch.activeNode);
  } catch (e) { return; }
  if (!node) return;

  const box = nodeBox(node);
  if (!box) return;
  // 视口矩形（画布坐标系）
  const va = cv.visible_area;
  if (va && typeof va[0] === "number") {
    const [vx, vy, vw, vh] = va;
    const cx = box[0] + box[2] / 2;
    const cy = box[1] + box[3] / 2;
    // 中心点已在视口内就完全不动 —— 绝大多数情况走这里，
    // 用户的手动布局不会被打断。
    if (cx >= vx && cx <= vx + vw && cy >= vy && cy <= vy + vh) return;
  }
  try {
    if (typeof cv.centerOnNode === "function") {
      cv.centerOnNode(node);
      lastFollowAt = now;
    }
  } catch (e) { /* 跟随失败无所谓 */ }
}

// 清空所有执行视觉。任务结束 / 出错 / 用户中止时都要调，
// 否则画布上会留下一堆假的高亮框，看起来像工作流坏了。
function clearExecVisual() {
  execWatch.activeNode = "";
  execWatch.execPct = -1;
  execWatch.nodeStates.clear();
  try {
    const g = app.graph;
    if (g && g.setDirtyCanvas) g.setDirtyCanvas(true, true);
    else if (app.canvas && app.canvas.setDirty) app.canvas.setDirty(true, true);
  } catch (e) { /* 重绘失败无所谓 */ }
}

// 延迟清空视觉。留一小段时间让用户看到「全绿/哪个红了」，
// 否则执行一结束就抹掉，用户根本来不及确认。
// 用 timer 字段存句柄，连续触发时以最后一次为准（避免多次执行叠加）。
let clearVisualTimer = 0;
function clearExecVisualLater(ms) {
  if (clearVisualTimer) clearTimeout(clearVisualTimer);
  clearVisualTimer = setTimeout(() => {
    clearVisualTimer = 0;
    clearExecVisual();
  }, ms);
}

// 标某个节点的状态并触发重绘
function markNode(idStr, st) {
  if (!idStr) return;
  const id = String(idStr);
  if (st) execWatch.nodeStates.set(id, st);
  else execWatch.nodeStates.delete(id);
  try {
    const g = app.graph;
    if (g && g.setDirtyCanvas) g.setDirtyCanvas(true, true);
  } catch (e) { /* 忽略 */ }
}

function initExecutionBridge(getSink) {
  const api = getApi();
  if (!api || typeof api.addEventListener !== "function") return false;

  const handleStart = (e) => {
    if (!execWatch.on) return;
    const d = (e && e.detail) || {};
    execWatch.startedAt = Date.now();
    execWatch.lastPct = -1;
    execWatch.lastNode = "";
    execPush(getSink(), {
      kind: "note", state: "executing",
      message: `开始执行（prompt ${String(d.prompt_id || "").slice(0, 8)}）`,
      t: Date.now() / 1000,
    });
  };

  const handleExecuting = (e) => {
    if (!execWatch.on) return;
    const node = (e && e.detail && e.detail.node);
    if (node == null) return;      // null = 本轮结束，由 execution_success 收尾
    const id = String(node);
    if (id === execWatch.lastNode) return;
    execWatch.lastNode = id;
    execWatch.lastPct = -1;
    execWatch.lastAt = Date.now();
    // 顺手把节点标题带上，比裸 id 有用得多
    let label = "";
    try {
      const n = app.graph && app.graph.getNodeById
        ? (app.graph.getNodeById(Number(id)) || app.graph.getNodeById(id)) : null;
      if (n) label = n.title || (n.type || "");
    } catch (err) { /* 节点可能已被删 */ }

    // ---- 画布内可视反馈 ----
    // 上一个节点标记为完成（能走到"下一个 executing"说明它跑完了）
    if (execWatch.activeNode && execWatch.activeNode !== id) {
      markNode(execWatch.activeNode, "done");
    }
    execWatch.activeNode = id;
    execWatch.execPct = -1;      // 换节点，进度归零
    markNode(id, "running");
    installCanvasOverlay();      // 首次执行时才装钩子（避免影响页面启动）
    followActiveNode();          // 节点在视口外就平移过去

    execPush(getSink(), {
      kind: "note", state: "executing",
      message: `执行节点 #${id}` + (label ? ` · ${label}` : ""),
      node: id, t: Date.now() / 1000,
    });
  };

  const handleProgress = (e) => {
    if (!execWatch.on) return;
    const d = (e && e.detail) || {};
    const v = d.value, mx = d.max;
    if (typeof v !== "number" || typeof mx !== "number" || mx <= 0) return;
    const pct = Math.floor((v * 100) / mx);
    const now = Date.now();
    if (pct === execWatch.lastPct) return;
    if (pct - execWatch.lastPct < EXEC_PCT_STEP && now - execWatch.lastAt < EXEC_MIN_GAP_MS) return;
    execWatch.lastPct = pct;
    execWatch.lastAt = now;
    // 进度写进 execWatch，由 onDrawForeground 画成节点右上角的进度环
    execWatch.execPct = pct;
    try {
      const g = app.graph;
      if (g && g.setDirtyCanvas) g.setDirtyCanvas(true, true);
    } catch (e) { /* 忽略 */ }
    execPush(getSink(), {
      kind: "note", state: "executing",
      message: `进度 ${v}/${mx}（${pct}%）`,
      progress: pct, t: now / 1000,
    });
  };

  const handleExecuted = (e) => {
    if (!execWatch.on) return;
    const d = (e && e.detail) || {};
    const out = d.output || {};
    const files = [];
    for (const k of Object.keys(out)) {
      const items = out[k];
      if (Array.isArray(items)) {
        for (const it of items) {
          if (it && it.filename) files.push(String(it.filename));
        }
      }
    }
    if (!files.length) return;    // 没有产物的节点不用单独报一行
    execPush(getSink(), {
      kind: "note", state: "executing",
      message: `节点 #${d.node} 产出 ${files.slice(0, 3).join(", ")}`,
      t: Date.now() / 1000,
    });
  };

  /**
   * progress_state：**这个版本真正用来推进度的事件**。
   *
   * 实测发现：
   *   本机 ComfyUI 0.48.2 执行小图时只发 progress_state，**完全不发 progress**。
   *   只订阅 progress 的话，面板上永远看不到百分比。
   *   （官方 executionStore 两个都订阅，就是为兼容不同版本。）
   *
   * 负载结构（progress.py:174-197）：
   *   { prompt_id, nodes: { node_id: { value, max, state,
   *                                    node_id, display_node_id, ... } } }
   * 它的信息比 progress 更全：一次能拿到所有活跃节点的状态。
   *
   * 这里只挑「state===running 且有 max>0」的那个节点来显示百分比，
   * 避免同一瞬间多个节点状态一起抖动。
   */
  const handleProgressState = (e) => {
    if (!execWatch.on) return;
    const d = (e && e.detail) || {};
    const nodes = d.nodes || {};
    let best = null;
    for (const id of Object.keys(nodes)) {
      const st = nodes[id] || {};
      const v = st.value, mx = st.max;
      if (typeof v !== "number" || typeof mx !== "number" || mx <= 0) continue;
      const state = String(st.state || "");
      // 只关心正在跑或刚跑完的；pending 的 value 是 0，没意义
      if (state !== "running" && state !== "finished") continue;
      // 多个的时候取进度最靠后的，视觉上更贴近"现在到哪了"
      if (!best || v / mx > best.v / best.mx) {
        best = { id: String(st.node_id ?? id), v, mx, state };
      }
    }
    if (!best) return;
    const pct = Math.floor((best.v * 100) / best.mx);
    const now = Date.now();
    // 与 handleProgress 共用同一套节流状态，避免两个事件源互相刷屏
    if (pct === execWatch.lastPct && best.id === execWatch.lastNode) return;
    if (pct - execWatch.lastPct < EXEC_PCT_STEP
        && now - execWatch.lastAt < EXEC_MIN_GAP_MS
        && best.id === execWatch.lastNode) return;
    execWatch.lastPct = pct;
    execWatch.lastAt = now;
    // progress_state 是本机 0.48.2 唯一给的进度源，所以画布进度环也在这里更新。
    // 顺手把「谁在跑」也对齐 —— 有些版本只发 progress_state 不发 executing，
    // 那时候 activeNode 会是空的，进度环就没有落点（踩过）。
    if (best.id) {
      if (execWatch.activeNode && execWatch.activeNode !== best.id) {
        markNode(execWatch.activeNode, "done");
      }
      if (execWatch.activeNode !== best.id) {
        execWatch.activeNode = best.id;
        markNode(best.id, "running");
        installCanvasOverlay();
        followActiveNode();
      }
    }
    if (best.state === "running") {
      execWatch.execPct = pct;
    }
    try {
      const g = app.graph;
      if (g && g.setDirtyCanvas) g.setDirtyCanvas(true, true);
    } catch (e) { /* 忽略 */ }
    execPush(getSink(), {
      kind: "note", state: "executing",
      message: `节点 #${best.id} 进度 ${best.v}/${best.mx}（${pct}%）`,
      progress: pct, t: now / 1000,
    });
  };

  const handleDone = (e) => {
    if (!execWatch.on) return;
    const ms = execWatch.startedAt ? Date.now() - execWatch.startedAt : 0;
    // 收尾：当前节点算完成，其他 running 一并收成 done，
    // 然后 1.2 秒后整体清空（留一眼绿色，让用户看到"全绿了"）。
    if (execWatch.activeNode) markNode(execWatch.activeNode, "done");
    for (const [id, st] of Array.from(execWatch.nodeStates)) {
      if (st === "running") execWatch.nodeStates.set(id, "done");
    }
    clearExecVisualLater(1200);
    execPush(getSink(), {
      kind: "note", state: "done",
      message: "执行完成" + (ms ? `，用时 ${(ms / 1000).toFixed(1)}s` : ""),
      t: Date.now() / 1000,
    });
  };

  const handleErr = (e) => {
    if (!execWatch.on) return;
    const d = (e && e.detail) || {};
    const msg = d.exception_message || d.message || "执行出错";
    // 把出错节点标红留在画布上 —— 这是最有价值的定位信息，
    // 用户一眼就知道是哪一步炸的，不用回面板翻日志。
    const badId = d.node_id != null ? String(d.node_id) : execWatch.activeNode;
    if (badId) markNode(badId, "error");
    for (const [id, st] of Array.from(execWatch.nodeStates)) {
      if (st === "running" && id !== badId) execWatch.nodeStates.set(id, "done");
    }
    clearExecVisualLater(6000);   // 红色留久一点，方便截图/排查
    execPush(getSink(), {
      kind: "result", state: "executing", ok: false,
      message: `执行出错：${String(msg).slice(0, 200)}`,
      t: Date.now() / 1000,
    });
  };

  try {
    api.addEventListener("execution_start", handleStart);
    api.addEventListener("executing", handleExecuting);
    api.addEventListener("progress", handleProgress);
    // 本机 0.48.2 实测只发 progress_state、不发 progress，
    // 两个都订阅才在各版本上都能看到百分比（官方前端也是这么做的）。
    api.addEventListener("progress_state", handleProgressState);
    api.addEventListener("executed", handleExecuted);
    api.addEventListener("execution_success", handleDone);
    api.addEventListener("execution_error", handleErr);
    api.addEventListener("execution_interrupted", handleErr);
    return true;
  } catch (e) {
    return false;
  }
}

function startCanvasSync() {
  if (canvasSync.timer) return;

  // 自适应节拍：静置慢（3s），任务运行期快（200ms）。
  //
  // 不能用单一 setInterval —— 那样运行期还是 3 秒一拉，实时性无从谈起；
  // 也不能全程 200ms —— 空闲时每秒 5 次请求纯属浪费。
  // 用「每次跑完按当前状态决定下一次延时」的方式最直接。
  const tick = async () => {
    try {
      // 「还不能推」的三种情况，缺一不可：
      //   canvasBusy —— **本页**发起的任务正在改图，推上去会顶高后端 version →
      //                 publisher 的版本校验判「图被换了」→ 所有回写被丢
      //   serverBusy —— **别人**（curl / 另一个标签页）发起的任务在跑，
      //                 后果同上。本页等不到那次的终态，只能靠后端回传回落。
      //   frameQueue / pumping —— 任务刚结束、帧队列还在按 180ms 重放。
      //                 这时画布是**半成品**（比如只有 3 个节点），
      //                 推上去等于把半成品当成最终状态，后端记下后
      //                 下一帧对比又判「变了」→ 版本乱跳。
      const midReplay = canvasSync.pumping || canvasSync.frameQueue.length > 0;
      if (canvasBusy || serverBusy || midReplay) {
        await pullAppliedGraph();
      } else {
        await pullAppliedGraph();
        await pushGraphOnce();
      }
    } catch (e) {
      /* 轮询失败不打断节拍，下次再试 */
    } finally {
      const fast = canvasBusy || serverBusy;
      canvasSync.timer = setTimeout(tick, fast ? GRAPH_SYNC_FAST_MS : GRAPH_SYNC_MS);
    }
  };
  // 启动就跑一次，别等 3 秒
  tick();

  // 等 api.clientId 就绪后立刻重推一次；之后**持续守望**，id 变了再推。
  //
  // 为什么需要这一步：
  //   api.clientId 不是页面加载就有，它要等 ws 收到第一个 status 事件
  //   才被赋值（api.js 里 `case "status": if (t.data.sid) this.clientId = sid`）。
  //   启动那一次 tick() 很可能早于这个时刻 → client_id 是 undefined →
  //   后端 bound_canvas=False → agent 提交时借不到浏览器的 id →
  //   画布上就又看不到执行进度了。
  //   这是一个"只在刷新后第一次任务出现"的隐蔽失效，必须显式等。
  //
  // ★ 为什么不能只等一次超时就放弃
  //   旧实现是 `waitForClientId(8000).then(...)` —— 一次性超时。但 clientId
  //   的到达时机完全取决于 ws 握手与 ComfyUI 的启动速度：
  //     · 页面在 ComfyUI 刚起来时打开 → ws 重连要几轮，status 事件可能
  //       十几秒后才到 → 8 秒早就放弃了 → 这一整次会话都借不到 id
  //     · 笔记本合盖/切网/ComfyUI 重启 → ws 重连会拿到**新的 sid**，
  //       旧 id 永久失效 → 后端还拿着旧 id，事件发不到任何人
  //   两种情况的共同点是「放弃之后再也不回头」。所以改成常驻守望：
  //   每 500ms 看一眼，值变了就强制重推（带新 id 顶掉后端的旧值）。
  //   代价是一次 localStorage 级别的读取 + 每 500ms 一个字段比较，可忽略。
  watchClientId((cid) => {
    canvasSync.ok = true;
    // 清掉 lastSent，强制真推一次（否则内容没变会被去重跳过）
    canvasSync.lastSent = "";
    pushGraphOnce(true);
  });
}

/**
 * 常驻守望 api.clientId：一出现就回调一次，之后每次**变化**再回调。
 *
 * 用轮询而不是事件监听：ComfyUI 各个版本派发 status 事件的时机与命名
 * 不完全一致（有的叫 status，有的走 sid 字段），轮询一个字段最稳。
 *
 * 为什么不设超时：见 startCanvasSync 里的长注释 —— 超时放弃会产生
 * 「这一整次会话都借不到 id」的隐蔽失效，而且永远不会自愈。
 * 一个 500ms 的字段比较，成本远低于排查这类问题的代价。
 */
function watchClientId(onChange, intervalMs = 500) {
  let last = "";
  const check = () => {
    // getApi() 每次重新取：clientId 是 ws 握手后才赋到同一个对象上的，
    // 缓存对象没问题，但绝不能在这里裸写 `api.`（模块顶层若没拿到，
    // 求值时就已 ReferenceError，整个扩展注册失败）。
    const a = getApi();
    const cid = (a && a.clientId) || "";
    if (cid && cid !== last) {
      const first = !last;
      last = cid;
      try { onChange(cid, first); } catch (e) { /* 回调失败不能停掉守望 */ }
    }
    setTimeout(check, intervalMs);
  };
  check();
}

// 页面刚加载时，把 lastApplyVersion 对齐到后端当前值（只取版本号，不取图）。
// 不做这一步：刷新页面后 lastApplyVersion=0，而后端 apply_version 可能是 5，
// 于是 `since=0 < 5` 判定为「有新图」→ 把上一次任务改的旧图直接覆盖到用户
// 刚打开的当前工作流上。用户会看到画布自己变了，非常惊悚。
async function primeApplyVersion() {
  try {
    const r = await fetch(`${PREFIX}/graph/apply?since=999999999`);
    if (!r.ok) return;
    const d = await r.json();
    if (typeof d.version === "number") canvasSync.lastApplyVersion = d.version;
  } catch (e) {
    /* 拿不到就保持 0，下次推送会带上真实版本 */
  }
}

// ---------- 面板 ----------

function createPanel() {
  const saved = loadState();

  // ====== 多会话 ======
  //
  // convs 是整份仓库（{activeId, items}），curConv() 拿当前会话对象。
  // 所有会话内容的变化都走 touchConv()，由它统一「更新 updatedAt + 落盘」，
  // 避免十几个地方各自 setItem。
  let convs = loadConvs();
  const curConv = () =>
    convs.items.find((c) => c.id === convs.activeId) || null;

  /**
   * 标脏并存盘。任何对会话内容的修改之后都必须调它。
   *
   * 刻意做成「调用即保存」而不是「关面板时统一保存」：
   *   浏览器可能被直接关掉、ComfyUI 可能被 kill，没有 beforeunload 的
   *   保证。少一次保存就少一段对话，不值得省这点 IO。
   */
  function touchConv() {
    const c = curConv();
    if (!c) return;
    c.updatedAt = Date.now();
    saveConvs(convs);
  }

  /** 确保有一个当前会话。首次打开、或删光了，都走这里造一个。 */
  function ensureConv() {
    let c = curConv();
    if (c) return c;
    if (!convs.items.length) {
      const n = newConv();
      convs.items.push(n);
      convs.activeId = n.id;
      saveConvs(convs);
      return n;
    }
    convs.activeId = convs.items[0].id;
    saveConvs(convs);
    return curConv();
  }

  // ====== 多模型配置 ======
  //
  // 用户要求「可以配置保存多个模型，可以选择不同模型」。所以配置的单位
  // 从「一份全局配置」变成「一个模型档案列表 + 当前选中项」。
  //
  // 主页面只留一个下拉框（选择当前模型），增删改全部进设置页 —— 这样
  // 输入区不会堆一排小按钮，也符合「避免复杂弹窗」的要求。
  const profiles = normalizeProfiles(saved);
  let models = profiles.models;
  let activeId = profiles.activeId;
  let editingId = "";        // 设置页当前正在编辑哪一条（空=新建）
  let enhMode = saved.enhMode || "rewrite";   // 提示词优化模式，已移到设置页

  const activeModel = () => models.find((m) => m.id === activeId) || models[0] || null;

  // 密钥是否落盘由「记住密钥」勾选决定，但它是个 DOM 控件，声明在后面。
  // 用变量中转，persist 就能在控件存在之前安全调用。
  let rememberKeys = models.some((m) => m.apiKey);

  /**
   * 把 models 写到 localStorage。
   *
   * 关键：**不勾「记住密钥」时，密钥必须从落盘数据里剔除**，只在内存里
   * 用于本次请求。否则这个勾选框就是个摆设 —— 用户以为没存，其实存了。
   * 返回值是「实际落盘的那份」，界面上的列表也该按它显示掩码。
   */
  const persist = (patch = {}) => {
    const forDisk = rememberKeys
      ? models
      : models.map((m) => ({ ...m, apiKey: "" }));
    saveState({ models: forDisk, activeId, enhMode, ...patch });
  };

  // ====== 配置控件（全部放进设置页） ======
  //
  // 这些 input 现在是「编辑当前档案」的临时工作区，值由 draftToForm()
  // 填入、formToDraft() 读回。不再直接对应 localStorage 里的单一配置。
  const baseUrl = el("input", { class: "mya-input", placeholder: "http://127.0.0.1:8080" });
  const model = el("input", { class: "mya-input", placeholder: "qwen4 / claude-sonnet-4" });
  const apiKey = el("input", {
    class: "mya-input",
    type: "password",
    placeholder: "sk-... （可选，本地模型留空）",
    autocomplete: "off",
    spellcheck: "false",
  });
  const protocol = el("select", { class: "mya-select" });
  for (const p of ["anthropic", "openai"]) {
    protocol.appendChild(el("option", { value: p, text: p }));
  }

  const num = (v, min, max, step) =>
    el("input", {
      class: "mya-input", type: "number",
      min: String(min), max: String(max), step: String(step),
    });

  const maxTokens = num(0, 256, 32768, 256);
  const temperature = num(0, 0, 2, 0.1);
  const timeout = num(0, 10, 900, 10);
  const maxTurns = num(0, 1, 60, 1);
  // 模型显示名（下拉框里显示什么，便于区分「同一个端点不同模型」）
  const modelName = el("input", { class: "mya-input", placeholder: "显示名，如 本地-快 / 云端-强" });

  const workspace = el("input", { class: "mya-input", placeholder: "./out" });
  const ckpt = el("select", { class: "mya-select" });
  ckpt.appendChild(el("option", { value: "", text: "（不指定，由 agent 自选）" }));
  workspace.value = saved.workspace || "";

  // 显示/隐藏密钥。默认 password，避免肩窥和录屏泄露
  const keyToggle = el("button", {
    class: "mya-btn mya-icon",
    type: "button",
    text: "👁",
    title: "显示 / 隐藏密钥",
    onclick: () => {
      const hidden = apiKey.type === "password";
      apiKey.type = hidden ? "text" : "password";
      keyToggle.textContent = hidden ? "🙈" : "👁";
    },
  });

  // 密钥默认【不落盘】。localStorage 对同源脚本可读，ComfyUI 里装了不少
  // 第三方自定义节点，一旦某个节点有 XSS，存着的密钥就直接泄露。
  // 所以默认只在内存里活到刷新为止，想持久化必须显式勾选。
  const rememberKey = el("input", { type: "checkbox" });
  // 有任意一条档案存了密钥，就认为用户之前选择了「记住」
  rememberKey.checked = rememberKeys;
  rememberKey.addEventListener("change", () => {
    rememberKeys = rememberKey.checked;
    // 立刻落盘：取消勾选时这一步就会把已存的密钥抹掉，不留窗口期。
    persist();
    refreshModelList();
    showErr("");
  });

  // ====== 主页面控件（对话式） ======

  // 目标输入：底部卡片里的无边框 textarea。自动长高（见 autoGrow）。
  const goal = el("textarea", {
    class: "mya-goal",
    rows: "1",
    placeholder: "描述你要做什么… 例：用 SDXL 生成橘猫坐在窗台，阳光，写实，steps=8",
  });
  goal.value = saved.goal || "";

  // 发送键：圆形主按钮。
  // 图标用 ↑（向上箭头）而不是 ➤ —— 向上箭头是当前 AI 对话界面的
  // 通行语义（ChatGPT / Claude 都是），➤ 更像"发送邮件"或"播放"。
  const runBtn = el("button", {
    class: "mya-send", type: "button", text: "↑", title: "发送（Enter），换行用 Shift+Enter",
  });
  // 「增强提示词」：主推能力，独立入口，一键就地改写。
  // 优化模式（改写/补全/格式化）移到设置页 —— 输入区只留这一个按钮，
  // 用哪个模式由设置决定，不必每次填提示词都重新选一遍。
  const enhanceBtn = el("button", {
    class: "mya-tool mya-enhance", type: "button", text: "✨ 增强提示词",
    title: "按设置页选定的模式优化当前提示词（不会自动发送）",
  });

  // 模型选择：主页面唯一的模型相关控件。
  // 配置本身（增删改）都在设置页，这里只做「用哪个」。
  const modelPicker = el("select", {
    class: "mya-select mya-model-pick",
    title: "选择要使用的模型（在设置页管理模型列表）",
  });

  // 「清空」不再占用输入区的一整行文字按钮 —— 移进顶栏做成图标，
  // 输入区只保留「增强 + 模型选择 + 发送」这一行，视觉焦点不被一堆
  // 次级操作抢走（用户明确要求去掉这三个按钮）。
  const refreshBtn = el("button", { class: "mya-btn mya-icon", text: "⟳", title: "刷新 checkpoint 列表" });

  const badge = el("span", { class: "mya-badge idle", text: "空闲" });
  const cfgSum = el("span", { class: "mya-cfgsum" });
  // 画布同步状态：用户必须能看到「agent 到底看不看得到我的图」，
  // 否则又会出现「它为什么不知道我在做什么」的困惑。
  const canvasTag = el("span", {
    class: "mya-badge idle",
    text: "画布 —",
    title: "正在检测当前画布",
  });

  // 对话流容器 + 当前 agent 回合的各个插槽
  const chat = el("div", { class: "mya-chat" });
  // 画布同步出错时的可见提示行（不是只藏在 title 里）
  const canvasErr = el("div", { class: "mya-canv-err" });
  canvasErr.style.display = "none";
  const log = el("div", { class: "mya-log", text: "" });
  const errBox = el("div", { class: "mya-err" });
  errBox.style.display = "none";

  // 提示词优化结果面板（内联，不做 modal）
  const enhPanel = el("div", { class: "mya-enh" });

  // ---- 会话侧栏（多对话 / 历史对话）----
  //
  // 抽屉形态：默认移出屏幕，点顶栏「☰」滑进来。不做常驻第二列，
  // 因为面板只有 ~360px 宽，两列会把每条消息压得没法读。
  const convList = el("div", { class: "mya-conv-list" });
  const convPanel = el("div", { class: "mya-conv" });
  const convMask = el("div", { class: "mya-conv-mask" });
  const convTitleEl = el("span", { class: "mya-conv-title", text: "对话" });

  function openConvs(open) {
    convPanel.classList.toggle("open", !!open);
    convMask.classList.toggle("open", !!open);
    if (open) renderConvList();
  }
  convMask.addEventListener("click", () => openConvs(false));

  /**
   * 重画会话列表。
   *
   * 按 updatedAt 倒序 —— 最近聊过的在最上面，符合「翻历史」的直觉。
   * 每条显示：标题、消息数、相对时间。删除按钮只在悬停时出现，
   * 避免满屏 ✕ 让列表看起来像垃圾箱。
   */
  function renderConvList() {
    convList.innerHTML = "";
    const items = convs.items.slice().sort(
      (a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)
    );
    if (!items.length) {
      convList.appendChild(el("div", { class: "mya-conv-empty", text: "还没有对话" }));
      return;
    }
    for (const c of items) {
      const cur = c.id === convs.activeId;
      const row = el("div", { class: "mya-conv-item" + (cur ? " cur" : ""),
        title: c.title || "新对话" });
      row.appendChild(el("span", { class: "mya-conv-item-tx",
        text: c.title || "新对话" }));
      row.appendChild(el("span", { class: "mya-conv-item-meta",
        text: `${c.messages.length} · ${relTime(c.updatedAt)}` }));
      const del = el("button", { class: "mya-conv-del", type: "button",
        text: "✕", title: "删除这个对话" });
      del.addEventListener("click", (e) => {
        e.stopPropagation();       // 别让点击冒泡成「切换会话」
        deleteConv(c.id);
      });
      row.appendChild(del);
      row.addEventListener("click", () => switchConv(c.id));
      convList.appendChild(row);
    }
  }

  /** 相对时间：刚刚 / N 分钟前 / N 小时前 / N 天前 / 日期 */
  function relTime(t) {
    if (!t) return "";
    const d = Date.now() - t;
    if (d < 60e3) return "刚刚";
    if (d < 3600e3) return Math.floor(d / 60e3) + "分前";
    if (d < 86400e3) return Math.floor(d / 3600e3) + "时前";
    if (d < 7 * 86400e3) return Math.floor(d / 86400e3) + "天前";
    return new Date(t).toLocaleDateString();
  }

  /**
   * 切到另一个会话。
   *
   * 关键：切换前必须**停掉正在跑的轮询**并把当前回合引用清掉，
   * 否则上一个会话的 poll 回调会继续往新会话的 DOM 里写事件 ——
   * 表现为「切过去以后，别人的执行过程往这里灌」。这个 bug 在
   * 「清空对话」里也踩过（turnRefs 没置空）。
   */
  function switchConv(id) {
    if (!id || id === convs.activeId) { openConvs(false); return; }
    stopPoll();
    jobId = null;
    canvasBusy = false;
    execWatch.on = false;
    turnRefs = null;
    convs.activeId = id;
    saveConvs(convs);
    openConvs(false);
    paintConv();
  }

  /** 删除会话。删的是当前会话时，自动落到下一个（没有就建新的）。 */
  function deleteConv(id) {
    const i = convs.items.findIndex((c) => c.id === id);
    if (i < 0) return;
    convs.items.splice(i, 1);
    if (convs.activeId === id) {
      stopPoll();
      jobId = null;
      canvasBusy = false;
      execWatch.on = false;
      turnRefs = null;
      convs.activeId = convs.items[0]?.id || "";
      paintConv();
    }
    saveConvs(convs);
    renderConvList();
  }

  /** 新建会话并切过去（输入框内容和草稿保留，方便「同一句话另开一路」）。 */
  function startNewConv() {
    stopPoll();
    jobId = null;
    canvasBusy = false;
    execWatch.on = false;
    turnRefs = null;
    const c = newConv();
    convs.items.unshift(c);
    convs.activeId = c.id;
    saveConvs(convs);
    openConvs(false);
    paintConv();
    renderConvList();
  }

  // 底部输入卡片本体。留成变量是因为组装时要用，
  // 且聚焦高亮要 toggle 它的 .focus 类。
  const compose = el("div", { class: "mya-compose" });

  // 上沿拖拽手柄：用户可拉动它调节输入框高度。
  // 0 表示"没手动调过"，此时高度完全由内容自动决定。
  const grip = el("div", {
    class: "mya-grip",
    title: "拖动调节输入框高度（也可聚焦后按 ↑/↓）",
    role: "separator",
    "aria-label": "调节输入框高度",
  });
  let goalUserH = 0;
  if (typeof saved.goalH === "number" && saved.goalH > 0) {
    goalUserH = saved.goalH;
  }

  // 执行过程折叠：默认展开让用户看到 agent 在动，一键收起只看结论。
  // 每个回合各有一条，所以「全部展开思考」这种全局按钮就不再需要。

  let jobId = null;
  let timer = null;
  let lastSeq = 0;          // 已渲染到的事件序号，用于增量拉取
  let tlCount = 0;          // 时间线里已有的条目数（用于空态提示）
  let resultShown = false;  // 结果汇总只打印一次

  const showErr = (msg) => {
    errBox.textContent = msg;
    errBox.style.display = msg ? "block" : "none";
  };

  // 运行诊断信息。
  //
  // 原来它写在面板底部一个可展开的 <div> 里，配一个「日志」按钮。用户要求
  // 去掉输入区下方的这一行控件，而这个日志本来就是纯调试信息、默认不可见
  // —— 所以直接重定向到 console：界面更干净，要排查时 F12 一样能看。
  // 用 debug 级别，正常情况下不刷屏。
  const pushLog = (line) => {
    try {
      console.debug("[myagent]", line);
    } catch {
      /* 极端环境下 console 不可用，忽略 */
    }
  };

  // 提示词优化模式已在上面声明（enhMode），此处只负责读写。

  // ====== 设置页 ======

  const settings = el("div", { class: "mya-set" });

  /** 把当前编辑中的档案读到表单控件里（editingId 为空 = 新建空档案） */
  function draftToForm() {
    const m = editingId ? models.find((x) => x.id === editingId) : null;
    baseUrl.value = m ? m.baseUrl : "";
    model.value = m ? m.model : "";
    apiKey.value = m ? m.apiKey : "";
    modelName.value = m ? m.name : "";
    protocol.value = m ? m.protocol : DEFAULTS.protocol;
    maxTokens.value = String(m ? m.maxTokens : DEFAULTS.max_tokens);
    temperature.value = String(m ? m.temperature : DEFAULTS.temperature);
    timeout.value = String(m ? m.timeout : DEFAULTS.timeout);
    maxTurns.value = String(m ? m.maxTurns : DEFAULTS.max_turns);
  }

  /**
   * 从表单读回一条档案（不写 localStorage，由调用方决定何时提交）。
   *
   * 数值全部走 numOr：输入框清空时 `.value` 是 `""`，直接 `Number("")` 得 0，
   * 会把「清空想用默认值」变成「显式设成 0」（timeout=0 就是立刻超时）。
   */
  function formToDraft(id) {
    return {
      id,
      // 显示名留空时退化成模型名，下拉框里至少不是空白
      name: (modelName.value.trim() || model.value.trim() || "未命名模型"),
      protocol: protocol.value === "openai" ? "openai" : "anthropic",
      baseUrl: baseUrl.value.trim(),
      model: model.value.trim(),
      apiKey: apiKey.value,
      maxTokens: numOr(maxTokens.value, 4096, 1),
      temperature: numOr(temperature.value, 0.2, 0, 2),
      timeout: numOr(timeout.value, DEFAULT_TIMEOUT, 1),
      maxTurns: numOr(maxTurns.value, 24, 1),
    };
  }

  /** 档案列表变了之后同步所有相关 UI */
  function refreshProfileUI() {
    refreshModelPicker();
    refreshModelList();
    refreshCfgSum();
  }

  /**
   * 保存当前表单。
   *
   * 这里的规则是「保存」而不是「实时保存」，原因：用户可能只改了一半
   * （比如把 base_url 清空准备重填），实时保存会让模型列表和下拉框
   * 中间状态闪烁，甚至出现「未配置」的误报。
   */
  function saveCurrentProfile() {
    // 空表单不该被存成一条「未命名模型」—— 那会在列表和下拉框里堆垃圾，
    // 而且用户根本分不清哪条是有效的。宁可什么都不做并给出提示。
    if (!baseUrl.value.trim() && !model.value.trim() && !editingId) {
      showErr("端点与模型名都空着，没必要新建一条空档案。");
      return null;
    }
    // editingId 有值时是「改」，空串是「新建」。
    // 注意保存后必须把 editingId 落成 id，否则连点两次保存会生成两条重复档案。
    const id = editingId || newModelId(models);
    const next = formToDraft(id);
    const idx = models.findIndex((x) => x.id === id);
    if (idx >= 0) models[idx] = next;
    else models.push(next);
    editingId = id;
    // 新建的第一条自动成为当前模型，省一步操作
    if (!activeId) activeId = id;
    // 只存模型。workspace / goal 这些界面草稿由 applySettings 统一负责 ——
    // 混进来会导致「只点了保存模型，却顺手把半填的输出目录也写了」。
    persist();
    refreshProfileUI();
    showErr("");
    return next;
  }

  const applySettings = () => {
    // 保存非模型类配置（模型本身由 saveCurrentProfile 负责，
    // 这里只在用户还没点保存时补一次，避免填完直接返回丢配置）。
    // 返回 null（空表单）时不算失败 —— 用户可能只是进来改个模式。
    if (baseUrl.value.trim() || model.value.trim()) saveCurrentProfile();
    saveState({
      goal: goal.value,
      workspace: workspace.value,
      enhMode,
      ckpt: ckpt.value,   // 与读取处的 saved.ckpt 对应
    });
    // saveState 走的是老路径（不带 models），要确保模型也一起落盘
    persist();
    refreshCfgSum();
  };

  const openSettings = (open) => {
    settings.classList.toggle("open", open);
    if (open) {
      // 进设置页默认编辑「当前正在用的那个」，符合直觉
      editingId = activeId || (models[0] ? models[0].id : "");
      draftToForm();
      refreshProfileUI();
      // 进设置页先聚焦端点，省得用户找
      setTimeout(() => baseUrl.focus(), 30);
    } else {
      applySettings();
    }
  };

  // 顶部一行摘要：不开设置页也知道现在连的是哪个模型。
  function refreshCfgSum() {
    const m = activeModel();
    if (!m || !m.baseUrl || !m.model) {
      cfgSum.textContent = "未配置 LLM · 点这里去设置";
      cfgSum.className = "mya-cfgsum mya-warn";
      cfgSum.title = "需要填写端点与模型名才能运行";
      return;
    }
    let host = m.baseUrl;
    try {
      host = new URL(m.baseUrl).host || m.baseUrl;
    } catch {
      /* 手填的半截地址，原样显示 */
    }
    cfgSum.textContent = `${m.protocol} · ${m.model} @ ${host}`;
    cfgSum.className = "mya-cfgsum";
    cfgSum.title = `名称：${m.name}\n端点：${m.baseUrl}\n模型：${m.model}\n协议：${m.protocol}`;
  }
  cfgSum.addEventListener("click", () => openSettings(true));

  /** 主页面的模型下拉框 */
  function refreshModelPicker() {
    modelPicker.innerHTML = "";
    if (!models.length) {
      modelPicker.appendChild(el("option", { value: "", text: "未配置模型" }));
      modelPicker.disabled = true;
      return;
    }
    modelPicker.disabled = false;
    for (const m of models) {
      // 有端点但没模型名的档案是配置到一半的状态，标出来避免误选
      const incomplete = !m.baseUrl || !m.model ? "（未完成）" : "";
      modelPicker.appendChild(
        el("option", { value: m.id, text: `${m.name}${incomplete}` })
      );
    }
    modelPicker.value = activeId;
  }

  // 下拉框是主页面唯一的模型控件，切换必须立刻生效并落盘 ——
  // 用户在下拉框里选了 B，刷新后还回到 A 会让人怀疑是不是没切成功。
  modelPicker.addEventListener("change", () => {
    const id = modelPicker.value;
    if (!id || id === activeId) return;
    const target = models.find((m) => m.id === id);
    if (!target) return;
    activeId = id;
    editingId = id;
    persist({ workspace: workspace.value, goal: goal.value });
    refreshModelList();
    refreshCfgSum();
    // 切到未完成的档案要提醒，否则点了运行才发现端点空着
    if (!target.baseUrl || !target.model) {
      showErr(`「${target.name}」还没填端点或模型名，运行前请先在设置页补齐。`);
    } else {
      showErr("");
    }
  });

  // 画布同步状态刷新。每 3 秒跟着同步循环更新。
  // 这个标签看着小，但它解决的是最要命的问题：用户不知道 agent 有没有
  // 看见自己的图。显示「画布 7 节点」就说明看到了，agent 不会瞎建。
  function refreshCanvasTag() {
    if (canvasSync.err) {
      canvasTag.textContent = "画布 ✗";
      canvasTag.className = "mya-badge failed";
      canvasTag.title = canvasSync.err;
      // 直接显示在面板上：`画布 ✗` 本身没信息量，用户看不懂哪里断了
      canvasErr.textContent = "画布同步失败：" + canvasSync.err;
      canvasErr.style.display = "";
      return;
    }
    canvasErr.style.display = "none";
    if (!canvasSync.ok) {
      canvasTag.textContent = "画布 …";
      canvasTag.className = "mya-badge queued";
      canvasTag.title = "正在同步画布";
      return;
    }
    const n = canvasSync.nodeCount;
    canvasTag.textContent = n > 0 ? `画布 ${n} 节点` : "画布 空";
    canvasTag.className = n > 0 ? "mya-badge done" : "mya-badge idle";
    canvasTag.title =
      n > 0
        ? `已同步当前工作流的 ${n} 个节点，agent 能读到它`
        : "画布上没有节点，或当前工作流是空的";
  }
  const canvasTagTimer = setInterval(refreshCanvasTag, 1000);
  refreshCanvasTag();

  const field = (labelText, input) =>
    el("div", { class: "mya-field" }, [
      el("div", { class: "mya-label", text: labelText }),
      input,
    ]);

  // --- 分组：模型列表（增删切换）---
  //
  // 这是「多模型」的入口。设计上刻意不做成弹窗：列表就在设置页顶部，
  // 点一条即载入表单编辑，另有两个按钮管增删 —— 一步一个动作。
  const modelList = el("div", { class: "mya-mlist" });

  const addModelBtn = el("button", {
    class: "mya-btn", type: "button", text: "+ 新建",
    title: "新建一个空模型档案",
    onclick: () => {
      // 先把当前表单存了，否则改了没保存就切换会丢
      if (editingId) saveCurrentProfile();
      editingId = "";
      draftToForm();
      refreshModelList();
      // 新建时让用户直接填名字，比先填 base_url 更顺
      setTimeout(() => modelName.focus(), 30);
    },
  });

  const delModelBtn = el("button", {
    class: "mya-btn", type: "button", text: "删除",
    title: "删除当前编辑的模型",
    onclick: () => {
      if (!editingId) { showErr("当前没有选中任何模型"); return; }
      // 全删光等于把用户的 Key 一起丢了，至少在界面上问一句
      const gone = models.find((x) => x.id === editingId);
      if (gone && models.length === 1 &&
          !confirm(`这是最后一个模型「${gone.name}」，删除后需要重新配置。确定？`)) {
        return;
      }
      models = models.filter((x) => x.id !== editingId);
      // 删掉的正好是当前在用的 → 顺延到第一条
      if (activeId === editingId) activeId = models[0] ? models[0].id : "";
      editingId = activeId || "";
      persist();
      draftToForm();
      refreshProfileUI();
      showErr(models.length ? "" : "已清空模型列表，点「+ 新建」重新配置。");
    },
  });

  const useModelBtn = el("button", {
    class: "mya-btn", type: "button", text: "设为当前",
    title: "把这条设为面板正在使用的模型",
    onclick: () => {
      // 注意：这里**不能**要求 editingId 非空。新建档案时 editingId 是空串，
      // 如果直接 return 报错，用户会卡在「先保存当前模型」的死路上 ——
      // 因为页面上根本没有单独的「保存」键可以点。正确做法是先无条件存表单，
      // 存完 editingId 就有值了，再设为当前。
      if (!baseUrl.value.trim() && !model.value.trim()) {
        showErr("端点或模型名至少填一个，再设为当前。");
        return;
      }
      const saved = saveCurrentProfile();
      if (!saved) return;   // 空表单，saveCurrentProfile 已给出提示
      activeId = saved.id;
      persist();
      refreshProfileUI();
      showErr("");
    },
  });

  /** 重绘设置页里的模型列表（选中态 + 当前标记） */
  function refreshModelList() {
    modelList.innerHTML = "";
    if (!models.length) {
      modelList.appendChild(el("div", {
        class: "mya-note", text: "还没有模型。点「+ 新建」添加一个。",
      }));
      return;
    }
    for (const m of models) {
      const row = el("div", {
        class: "mya-mrow" + (m.id === editingId ? " editing" : ""),
        title: `${m.protocol} · ${m.baseUrl || "(未填端点)"}\n模型：${m.model || "(未填)"}`,
      });
      row.appendChild(el("span", {
        class: "mya-mrow-name", text: m.name || m.model || "未命名",
      }));
      if (m.id === activeId) {
        row.appendChild(el("span", { class: "mya-mrow-cur", text: "当前" }));
      }
      row.addEventListener("click", () => {
        // 切换前把正在编辑的存了，不然改了半天的配置会丢
        if (editingId && editingId !== m.id) saveCurrentProfile();
        editingId = m.id;
        draftToForm();
        refreshModelList();
      });
      modelList.appendChild(row);
    }
  }

  const gModels = el("div", { class: "mya-group" }, [
    el("div", { class: "mya-group-t", text: "模型列表" }),
    modelList,
    el("div", { class: "mya-row", style: "gap:6px;margin-top:6px" }, [
      addModelBtn, delModelBtn, useModelBtn,
    ]),
    el("div", {
      class: "mya-note",
      text: "点一条载入下方表单编辑，改完按「保存」。主页面用下拉框快速切换当前模型。",
    }),
  ]);

  // --- 分组：LLM 连接 ---
  const gConn = el("div", { class: "mya-group" }, [
    el("div", { class: "mya-group-t", text: "LLM 连接" }),
    field("显示名（下拉框里看到的名字）", modelName),
    field("协议", protocol),
    field("端点 base_url", baseUrl),
    field("模型名", model),
    field("API Key（可选）", el("div", { class: "mya-row" }, [apiKey, keyToggle])),
    el("label", { class: "mya-note", style: "display:flex;gap:6px;align-items:flex-start" }, [
      rememberKey,
      el("span", {
        text: "记住密钥（存浏览器 localStorage，同源脚本可读。公用机器别勾）",
      }),
    ]),
    el("div", {
      class: "mya-note",
      text:
        "base_url 填 https://host/v1 或 https://host 都行，会自动避免双 /v1。" +
        "本地模型（如 Basalt / Ollama）用 anthropic 之外的 openai 协议更稳。",
    }),
  ]);

  // --- 分组：模型参数 ---
  const gGen = el("div", { class: "mya-group" }, [
    el("div", { class: "mya-group-t", text: "模型参数" }),
    el("div", { class: "mya-grid2" }, [
      field("max_tokens", maxTokens),
      field("temperature", temperature),
    ]),
    el("div", { class: "mya-grid2" }, [
      field("超时（秒）", timeout),
      field("最大轮数", maxTurns),
    ]),
    el("div", {
      class: "mya-note",
      text: "最大轮数 = 模型与工具往返的次数上限。复杂任务给 24~40，简单任务 8~12 更快失败也更快。",
    }),
  ]);

  // --- 分组：提示词优化 ---
  //
  // 「改写/补全/格式化」原本是输入区的三颗胶囊，用户要求收进设置页。
  // 这里用原生 select：设置页空间充足，不需要为了省一次点击牺牲一致性，
  // 也不用担心下拉遮住输入区（它是全屏面板）。
  const enhModeSel = el("select", { class: "mya-select" });
  for (const [m, label] of [
    ["rewrite", "改写 —— 把含糊描述改具体，语义不变"],
    ["complete", "补全 —— 在原意上补齐光照/镜头/画质"],
    ["format", "格式化 —— 只做结构化分行，便于复用"],
  ]) {
    enhModeSel.appendChild(el("option", { value: m, text: label }));
  }
  enhModeSel.value = enhMode;
  enhModeSel.addEventListener("change", () => {
    enhMode = enhModeSel.value;
    persist();
  });

  const gPrompt = el("div", { class: "mya-group" }, [
    el("div", { class: "mya-group-t", text: "提示词优化" }),
    field("优化模式", enhModeSel),
    el("div", {
      class: "mya-note",
      text: "点输入区的「✨ 增强提示词」时用这个模式。不会自动发送，采纳后由你决定何时发。",
    }),
  ]);

  // --- 分组：ComfyUI ---
  const gComfy = el("div", { class: "mya-group" }, [
    el("div", { class: "mya-group-t", text: "ComfyUI" }),
    field("首选 checkpoint（可选）", el("div", { class: "mya-row" }, [ckpt, refreshBtn])),
    field("产物输出目录", workspace),
    el("div", {
      class: "mya-note",
      text: "checkpoint 会写进给模型的环境摘要，建图时优先用这个；留空则由模型按任务自选。目录相对于 ComfyUI 进程的工作目录。",
    }),
  ]);

  settings.appendChild(
    el("div", { class: "mya-set-head" }, [
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "←",
        title: "返回", onclick: () => openSettings(false),
      }),
      el("div", { class: "mya-set-title", text: "设置" }),
    ])
  );
  settings.appendChild(
    el("div", { class: "mya-set-body" }, [gModels, gConn, gGen, gPrompt, gComfy])
  );
  settings.appendChild(
    el("div", { class: "mya-set-foot" }, [
      // 「保存」与「保存并返回」都在：只给后者的话，用户想连续配置两三个
      // 模型就必须反复进出设置页（实测很不顺手）。
      el("button", {
        class: "mya-btn", type: "button", text: "保存",
        title: "保存当前模型，留在设置页继续配置",
        onclick: () => saveCurrentProfile(),
      }),
      el("button", {
        class: "mya-btn mya-primary", type: "button", text: "保存并返回",
        style: "flex:1 1 auto",
        onclick: () => openSettings(false),
      }),
    ])
  );

  // ====== 事件渲染 ======

  // 把错误原文翻译成人话。后端也会翻译一遍（_explain_llm_error），
  // 但这里必须再做一次：时间线的错误条目直接取 ev.message，
  // 而它来自 provider 的原始响应体 —— 实测界面上就是这一坨：
  //
  //   HTTP 401: {"error":{"message":"Missing API key","type":
  //   "authentication_error","code":"AUTH_FAILED","param":null}}
  //
  // 用户看到的是「天书」，而且完全看不出问题出在密钥而不是提示词。
  // 翻译规则与后端保持一致（两处都要，因为后端只翻译自己抛的那条路径）。
  function humanizeError(msg) {
    const raw = String(msg || "");
    if (!raw) return "";
    const low = raw.toLowerCase();
    const brief = (s) => (s.length <= 120 ? s : s.slice(0, 117) + "…");

    if (/401/.test(raw) || /missing api key|auth_failed|unauthorized|invalid api key|authentication/.test(low)) {
      return "鉴权失败：API Key 缺失或无效。点左上角 ⚙ 填好密钥再试。";
    }
    if (/403/.test(raw) || /forbidden|permission/.test(low)) {
      return "密钥无权访问该模型。换一个 Key 或换模型。";
    }
    if (/404/.test(raw) || /not found|not_found|resource not found/.test(low)) {
      return "端点或模型名不存在（404）。检查 ⚙ 里的 Base URL 与模型名。";
    }
    if (/429/.test(raw) || /rate limit|too many|quota/.test(low)) {
      return "请求被限流（429）。稍等再试，或换模型。";
    }
    if (/timeout|timed out|超时/.test(low)) {
      return "调用超时。网络慢或端点没响应，重试一次看看。";
    }
    if (/connection|refused|unreachable|resolve|urlopen|10061|10054|无法连接|积极拒绝/.test(low)) {
      return "连不上模型端点。检查 ⚙ 里的 Base URL，以及服务是否在运行。";
    }
    // 认不出来：去掉 JSON 噪音再截断，别把一屏花括号甩给用户
    const noJson = raw.replace(/\{[\s\S]*\}/g, "").replace(/\s+/g, " ").trim();
    return brief(noJson || raw);
  }

  // 把一条事件渲染成时间线条目。不同 kind 用不同图标和配色，
  // 让「模型在想什么」「调了什么工具」「结果如何」一眼可分。
  function renderEvent(ev) {
    const st = ev.state || "";
    const kind = ev.kind || "";
    let cls = "mya-ev";
    let icon = "·";
    let body = ev.message || "";

    if (kind === "thinking") {
      cls += " thinking";
      icon = "💭";
    } else if (kind === "tool") {
      cls += " tool";
      icon = "⚙";
      const a = ev.args ? JSON.stringify(ev.args) : "";
      body = `${ev.tool || ""}(${a.length > 160 ? a.slice(0, 160) + "…" : a})`;
    } else if (kind === "result") {
      if (ev.ok === false) {
        cls += " result-err";
        icon = "✗";
        body = `${ev.tool || ""} — ${ev.code || ""} ${ev.detail || ""}`;
      } else {
        cls += " result-ok";
        icon = "✓";
        body = `${ev.tool || ""} ${ev.summary || ""}`;
      }
      // 工具结果常带整段 JSON（search_nodes 返回 15 个节点之类），
      // 塞成一行会把时间线冲爆。超过 120 字折成摘要 + 可展开详情。
      if (body.length > 120) {
        ev._full = body;
        body = body.slice(0, 120) + " …";
      }
    } else if (kind === "note") {
      cls += " note";
      icon = "·";
    } else if (st === "aborted" || st === "failed" || st === "error") {
      cls += " result-err";
      icon = "✗";
      // 错误条目：正文显示翻译后的人话，原文放进 title 便于排查。
      // 不翻译的话，这里会直接显示 HTTP 401 的裸 JSON（实测过）。
      const friendly = humanizeError(body);
      if (friendly && friendly !== body) {
        ev._full = body;          // 原文留档，hover 可看
        body = friendly;
      }
    } else if (st === "done") {
      cls += " result-ok";
      icon = "✓";
    } else {
      cls += " note";
    }

    // ---- 思考：默认折叠成一行，点击展开 ----
    if (kind === "thinking") {
      const row = el("div", { class: cls + " collapsed" });
      const ic = el("span", { class: "mya-ev-ic", text: "▸" });
      // 折叠态展示：一句话摘要（首行 + 轮次），不把整段思考塞进 DOM 文本节点，
      // 否则文本太长即便有 ellipsis，也会让 hover/选择都变得难受
      const firstLine = body.split("\n")[0].trim();
      const preview =
        (ev.turn ? `第${ev.turn}轮 · ` : "") +
        (firstLine.length > 80 ? firstLine.slice(0, 80) + "…" : firstLine) +
        (body.length > firstLine.length || body.length > 80 ? ` （${body.length} 字）` : "");
      const tx = el("span", { class: "mya-ev-tx", text: preview });
      const ts = el("span", {
        class: "mya-ev-ts",
        text: ev.t ? new Date(ev.t * 1000).toLocaleTimeString() : "",
      });
      row.appendChild(ic);
      row.appendChild(tx);
      row.appendChild(ts);

      let expanded = false;
      const setExpanded = (v) => {
        expanded = v;
        row.classList.toggle("collapsed", !v);
        row.classList.toggle("expanded", v);
        ic.textContent = v ? "▾" : "▸";
        tx.textContent = v ? body : preview;
      };
      const toggle = (e) => {
        e.stopPropagation();
        setExpanded(!expanded);
      };
      ic.addEventListener("click", toggle);
      tx.addEventListener("click", toggle);
      row.title = "点击展开 / 折叠这段思考";
      row._setExpanded = setExpanded;   // 供「全部展开」调用
      return row;
    }

    // ---- 其余类型：普通行 ----
    const row = el("div", { class: cls });
    row.appendChild(el("span", { class: "mya-ev-ic", text: icon }));
    const tx = el("span", { class: "mya-ev-tx", text: body });
    row.appendChild(tx);

    // 长结果可点开看全文
    if (ev._full) {
      tx.style.cursor = "pointer";
      // 错误条目：正文是人话，点开/悬停看的是原始报错
      tx.title = cls.includes("result-err")
        ? "点击查看原始报错"
        : "点击展开 / 收起完整内容";
      let expanded = false;
      tx.addEventListener("click", () => {
        expanded = !expanded;
        tx.textContent = expanded ? ev._full : body;
      });
    }

    // 失败时把 hint 也显示出来，这是排障最有用的信息
    if (kind === "result" && ev.ok === false && ev.hint) {
      tx.appendChild(el("span", { class: "mya-ev-tool", text: "↳ " + ev.hint }));
    }
    row.appendChild(el("span", {
      class: "mya-ev-ts",
      text: ev.t ? new Date(ev.t * 1000).toLocaleTimeString() : "",
    }));
    return row;
  }

  // ====== 对话流 ======

  // 当前这一轮 agent 回合的 DOM 引用。每发一次任务就新建一组。
  //
  // 为什么不用「每次重绘整个对话」：
  //   长任务几十条事件，整块重建会让滚动位置跳、折叠状态丢。
  //   所以按「回合」增量追加，只有结构真的变化时才动 DOM。
  let turnRefs = null;   // {wrap, timelineHost, outHost, metaHost}

  function scrollChatToBottom(force = false) {
    // 用户手动往上翻的时候不要抢他的滚动
    const near = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 80;
    if (force || near) chat.scrollTop = chat.scrollHeight;
  }

  /** 在对话流里追加一条用户消息（右对齐气泡） */
  function appendUserMessage(text) {
    const wrap = el("div", { class: "mya-msg mya-msg-user" });
    wrap.appendChild(el("div", { class: "mya-bubble", text }));
    chat.appendChild(wrap);
    scrollChatToBottom(true);
  }

  /**
   * 新建一个 agent 回合块，返回它的各个插槽。
   * 结构：
   *   .mya-msg.mya-msg-agent
   *     ├ .mya-msg-who         「Agent」
   *     ├ .mya-tl-toggle       执行过程折叠条
   *     ├ .mya-tl              时间线（过程）
   *     └ .mya-out             最终答复（Markdown）
   */
  function createAgentTurn() {
    const wrap = el("div", { class: "mya-msg mya-msg-agent" });
    wrap.appendChild(el("div", { class: "mya-msg-who", text: "Agent" }));

    // 每个回合独立一份折叠条，避免多回合互相干扰
    const toggle = el("div", { class: "mya-tl-toggle", text: "▾ 执行过程" });
    const tl = el("div", { class: "mya-tl" });
    const outHost = el("div", {});
    const metaHost = el("div", { class: "mya-enh-meta", style: "margin-top:2px" });

    wrap.appendChild(toggle);
    wrap.appendChild(tl);
    wrap.appendChild(outHost);
    wrap.appendChild(metaHost);
    chat.appendChild(wrap);

    let folded = false;
    toggle.addEventListener("click", () => {
      folded = !folded;
      tl.classList.toggle("folded", folded);
      toggle.textContent = (folded ? "▸ 执行过程" : "▾ 执行过程");
    });

    turnRefs = { wrap, toggle, tl, outHost, metaHost };
    scrollChatToBottom(true);
    return turnRefs;
  }

  /** 渲染最终答复：Markdown + 复制按钮 */
  function renderFinalAnswer(outHost, text, ok) {
    outHost.innerHTML = "";
    if (!text || !text.trim()) return;

    const head = el("div", { class: "mya-row", style: "justify-content:flex-end;gap:4px" });
    const copy = el("button", {
      class: "mya-copy", type: "button", text: "复制",
      title: "复制这段答复的 Markdown 原文",
    });
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text);
      } catch {
        // 非 https / 无权限时 clipboard 会失败，退化成选中文本
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); } catch { /* 尽力而为 */ }
        ta.remove();
      }
      copy.textContent = "已复制";
      copy.classList.add("done");
      setTimeout(() => {
        copy.textContent = "复制";
        copy.classList.remove("done");
      }, 1400);
    });
    head.appendChild(copy);

    const body = renderMarkdown(text);
    if (!ok) body.style.borderColor = "rgba(255,120,120,.45)";
    outHost.appendChild(head);
    outHost.appendChild(body);
    scrollChatToBottom();
  }

  function renderEmpty() {
    if (tlCount === 0 && turnRefs) {
      turnRefs.tl.innerHTML = "";
      turnRefs.tl.appendChild(
        el("div", { class: "mya-empty", text: "还没有执行记录。" })
      );
    }
  }

  /** 初始欢迎态。清空对话后也回到这里。 */
  function renderWelcome() {
    chat.innerHTML = "";
    chat.appendChild(buildWelcome());
  }

  /**
   * 把某个会话**完整重画**到对话区。
   *
   * 用于：切会话、删会话、刷新页面后恢复。
   * 复用 appendEvents / renderFinalAnswer 那套渲染函数 —— 历史的显示
   * 必须和实时显示**一模一样**，否则用户切回去会发现「同样的对话长得不一样」。
   *
   * 重放时把 lastSeq 复位成 0：历史事件是按原 seq 存的，用当前
   * lastSeq 去过滤会把它们全挡掉（踩过一次，切过去一片空白）。
   */
  function paintConv(silent = false) {
    const c = ensureConv();
    chat.innerHTML = "";
    turnRefs = null;
    resetTimeline();
    if (!c || !c.messages.length) {
      renderWelcome();
      if (!silent) scrollChatToBottom(true);
      return;
    }
    for (const m of c.messages) {
      if (m.role === "user") {
        appendUserMessage(m.text || "");
        continue;
      }
      // agent 回合：先建块，再喂事件，最后写答复
      const refs = createAgentTurn();
      const evs = Array.isArray(m.events) ? m.events : [];
      if (evs.length) {
        // 重放期间不能依赖 lastSeq 的单调递增（不同会话的 seq 都从 1 开始）
        lastSeq = 0;
        appendEvents(evs);
        // 历史回合默认折叠「执行过程」，和任务刚成功时的显示一致：
        // 用户要读的是结论，过程点开才看。
        refs.tl.classList.add("folded");
        refs.toggle.textContent = "▸ 执行过程";
      }
      if (m.text) renderFinalAnswer(refs.outHost, m.text, m.ok !== false);
      turnRefs = refs;
    }
    if (!silent) scrollChatToBottom(true);
  }

  function appendEvents(events) {
    if (!events || !events.length) return;
    if (!turnRefs) return;      // 还没开始任务，事件不该出现

    const tl = turnRefs.tl;
    // 靠近底部时才自动滚动，用户手动翻看历史时不打断他
    const nearBottom =
      tl.scrollHeight - tl.scrollTop - tl.clientHeight < 60;

    // 用 seq 去重；但没有 seq 的事件（本地执行事件）不该被过滤掉。
    // 拿 `(e.seq||0) > lastSeq` 一刀切会把 seq=0 的也挡掉 ——
    // 历史重放时全部 seq 都可能从 0 开始，于是整段空白。
    // 现在：有 seq 才参与比较，没有的当作「总是新事件」。
    const fresh = events.filter((e) => {
      const s = e && e.seq;
      if (typeof s !== "number" || s <= 0) return true;
      return s > lastSeq;
    });
    if (!fresh.length) return;

    if (tlCount === 0) tl.innerHTML = "";   // 清掉空态提示

    // 用 DocumentFragment 批量插入：一次 reflow 而不是 N 次。
    // 一轮几十条事件时，逐条 appendChild 会让滚动位置抖动。
    const frag = document.createDocumentFragment();
    for (const ev of fresh) {
      frag.appendChild(renderEvent(ev));
      tlCount++;
      const s = ev && ev.seq;
      if (typeof s === "number" && s > lastSeq) lastSeq = s;
      // 同时进存档。放在这里而不是 appendEvents 的调用方，
      // 是因为所有「后端事件进入界面」的路径最终都走这个循环。
      pushConvEvent(ev);
    }
    tl.appendChild(frag);
    if (nearBottom) tl.scrollTop = tl.scrollHeight;
  }

  /**
   * 渲染一条**本地**事件（来自 ComfyUI 执行事件，不是后端 job 事件流）。
   *
   * 为什么单独一个函数而不复用 appendEvents：
   *   那些事件没有 seq（不归后端编号），走 appendEvents 会被
   *   `(e.seq||0) > lastSeq` 全过滤掉，一条都显示不出来。
   *   这里直接追加，并按时间戳补一个显示时间。
   */
  function appendLocalEvent(ev) {
    if (!turnRefs || !ev) return;
    const tl = turnRefs.tl;
    const nearBottom =
      tl.scrollHeight - tl.scrollTop - tl.clientHeight < 60;
    if (tlCount === 0) tl.innerHTML = "";
    tl.appendChild(renderEvent(ev));
    tlCount++;
    execWatch.seen++;
    if (nearBottom) tl.scrollTop = tl.scrollHeight;
    // 本地事件也要进会话存档，否则切回去只剩「后端 job 事件」，
    // 画面和执行过程对不上（用户看到过程和刚才不一样）。
    pushConvEvent(ev);
  }

  // 把执行事件的落点接到当前回合的时间线上。
  // 传函数而不是直接传 turnRefs，因为回合会被 clearConversation 换掉。
  initExecutionBridge(() => (turnRefs ? appendLocalEvent : null));

  function resetTimeline() {
    lastSeq = 0;
    tlCount = 0;
  }

  // ====== 会话存档 ======
  //
  // 一个 agent 回合在会话里存成一条 message：{role:"agent", events:[], text, ok}。
  // 事件边到边追加，答复在 poll 收尾时补上 —— 这样**刷新页面或切走再切回**
  // 都能看到完整的历史过程，而不是只剩最后一句结论。

  /** 当前会话里「正在写」的那条 agent 消息（没有就造一个）。 */
  function convAgentMsg(create = true) {
    const c = ensureConv();
    if (!c) return null;
    let m = c.messages[c.messages.length - 1];
    if (m && m.role === "agent" && !m.closed) return m;
    if (!create) return null;
    m = { role: "agent", events: [], text: "", ok: true, t: Date.now() };
    c.messages.push(m);
    return m;
  }

  /**
   * 追加一条事件到当前 agent 消息并存档。
   *
   * 封顶 CONV_EVENTS_MAX：长任务几十轮、每轮几次工具调用，事件数是
   * 几百量级；不封顶的话 localStorage 很快被单个会话顶满，
   * 之后所有会话都存不进去（saveConvs 虽然有救援，但那是最后手段）。
   * 封顶时保留**最后** N 条 —— 越靠后越接近结论，比丢尾部有用。
   */
  function pushConvEvent(ev) {
    const m = convAgentMsg();
    if (!m || !ev) return;
    m.events.push(ev);
    if (m.events.length > CONV_EVENTS_MAX) {
      m.events.splice(0, m.events.length - CONV_EVENTS_MAX);
    }
    touchConv();
  }

  /** 写入 agent 最终答复，并把这条消息「封口」（之后的事件会开新消息）。 */
  function pushConvAnswer(text, ok) {
    const m = convAgentMsg();
    if (!m) return;
    m.text = text || "";
    m.ok = ok !== false;
    m.closed = true;
    touchConv();
  }

  /** 记一条用户消息，并在需要时用它的首行给会话起标题。 */
  function pushConvUser(text) {
    const c = ensureConv();
    if (!c) return;
    c.messages.push({ role: "user", text: text || "", t: Date.now() });
    // 只在「还没起过名」时用首句当标题：用户第二句往往不是主题，
    // 每次覆盖会让标题一直跳。
    if (c.title === "新对话" || !c.title) {
      c.title = titleFrom(text);
    }
    touchConv();
    renderConvList();
  }

  // ====== 数据交互 ======

  async function fetchModels() {
    try {
      showErr("");
      const r = await fetch(PREFIX + "/models");
      const d = await r.json();
      if (!d.ok) throw new Error(d.error || "读取失败");
      ckpt.innerHTML = "";
      ckpt.appendChild(el("option", { value: "", text: "（不指定，由 agent 自选）" }));
      for (const c of d.checkpoints || []) {
        ckpt.appendChild(el("option", { value: c, text: c }));
      }
      if (saved.ckpt) ckpt.value = saved.ckpt;
      pushLog(`[models] ${(d.checkpoints || []).length} 个 checkpoint`);
    } catch (e) {
      showErr("读取模型失败：" + e.message);
    }
  }

  function stopPoll() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  async function poll() {
    if (!jobId) return;
    try {
      // ?since=lastSeq 只取新事件，长任务下避免每次全量重传
      const r = await fetch(`${PREFIX}/jobs/${jobId}?since=${lastSeq}`);
      if (!r.ok) return;
      const { job } = await r.json();
      badge.textContent = job.state;
      badge.className = "mya-badge " + job.state;

      // 跑动中给出阶段名，明确「现在卡在哪一步」
      const running = job.state === "queued" || job.state === "running";
      // 发送键是圆形图标按钮，不能把 textContent 换成「运行中…」
      // ——那样会变成一个难看的宽方块。改用图标本身表达状态。
      runBtn.textContent = running ? "◼" : "↑";
      runBtn.title = running ? "运行中…（点此中止）" : "发送（Enter），换行用 Shift+Enter";
      if (running && job.phase) {
        badge.textContent = job.phase;
      }

      // 实时事件流：边跑边渲染，不用等结束
      if (job.events && job.events.length) appendEvents(job.events);

      // 结果汇总（只在结束后写一次）
      if (job.result && !resultShown) {
        resultShown = true;
        const res = job.result;
        log.textContent = "";
        pushLog(`状态: ${res.state}   ok=${res.ok}`);
        pushLog(`轮数: ${res.turns}   工具调用: ${res.tool_calls}`);
        if (res.executions && res.executions.length) {
          pushLog(`执行: ${res.executions.filter((e) => e.ok).length}/${res.executions.length} 成功`);
          for (const e of res.executions) {
            pushLog(`  ${e.prompt_id} → ${e.status}  输出节点 ${(e.outputs || []).join(",") || "-"}`);
          }
        }
        if (res.errors && res.errors.length) {
          pushLog("");
          pushLog(`错误 ${res.errors.length} 条:`);
          for (const e of res.errors.slice(0, 6)) {
            pushLog(`  [${e.code || e.tool}] ${(e.message || "").slice(0, 200)}`);
            // hint 往往才是最可操作的修复建议
            // （"检查 base_url 是否可访问" / "把任务拆小"），
            // 只打 message 用户依然不知道该干什么。
            if (e.hint) pushLog(`      ↳ ${String(e.hint).slice(0, 200)}`);
          }
        }
        pushLog("");
        pushLog("说明: " + (res.text || "(无)"));
        pushLog(`耗时: ${(res.elapsed_ms / 1000).toFixed(1)}s`);

        // ---- 关键：把最终答复渲染进对话流 ----
        // 这是本次改造的核心目的 —— 用户要读的是「结论」，
        // 而不是上面那一堆工具调用流水。所以答复单独成块、Markdown 渲染。
        if (turnRefs) {
          renderFinalAnswer(turnRefs.outHost, res.text || "", res.ok !== false);
          // 跑完后默认把执行过程收起来，把视觉重心让给结论。
          // 用户想看过程点一下折叠条即可（一步操作，不藏起来）。
          if (res.ok !== false) {
            turnRefs.tl.classList.add("folded");
            turnRefs.toggle.textContent = "▸ 执行过程";
          }
        }
        // 存档：把答复写进会话并「封口」，下次这条事件不会再往这里追加。
        // 封口是必需的 —— 否则用户下一次说话时，新事件会继续堆在上一条
        // agent 消息里，历史就串成一大坨了。
        pushConvAnswer(res.text || "", res.ok !== false);
      }
      if (job.error) pushLog("\n[错误] " + job.error);
      if (job.error_hint) pushLog("[建议] " + job.error_hint);

      if (job.state !== "queued" && job.state !== "running") {
        stopPoll();
        runBtn.disabled = false;
        goal.disabled = false;
        enhanceBtn.disabled = false;
        // 任务收工，关掉执行事件转发。留着的话用户自己点 Queue 跑图，
        // 事件会灌进这个已经结束的回合，看着像 agent 还在干活。
        execWatch.on = false;
        // 兜底清一次画布视觉：万一 execution_success / execution_error
        // 因故没到（比如执行被 interrupt），这里保证不会有残留高亮。
        clearExecVisualLater(1500);
        // 任务收工，恢复正常节拍并允许推图。
        // 先把推图恢复再做一次「对齐」：后端此时可能还有最后一帧没推完
        // （收尾的 _publish_graph_if_changed 是最后一步），所以延迟一点再推。
        canvasBusy = false;
        canvasSync.lastSent = "";
        setTimeout(() => { pushGraphOnce(true).catch(() => {}); }, 1200);
      }
    } catch (e) {
      /* 轮询失败不打扰用户，下次再试 */
    }
  }

  runBtn.addEventListener("click", async () => {
    const g = goal.value.trim();
    if (!g) {
      showErr("请先填写目标");
      goal.focus();
      return;
    }
    // 配置来源从「表单」改成「当前选中的模型档案」。
    // 这样切换模型就是一步操作，不必进设置页重新填一遍。
    const cur = activeModel();
    if (!cur || !cur.baseUrl || !cur.model) {
      showErr("还没配置 LLM 端点与模型名，已在设置页里，填完保存再运行。");
      openSettings(true);
      return;
    }
    showErr("");
    // 只存草稿和界面偏好，不再把整份模型配置写回扁平字段
    //
    // ⚠️ 这里必须传 goal.value，不能传 goal 本身。
    // 传 DOM 元素的话，JSON.stringify 会把它变成字符串 "[object Object]"
    // 写进 localStorage，刷新后又被回填到输入框 —— 用户看到输入框里
    // 莫名其妙写着 [object Object]，还以为自己之前打了这句话。（踩过）
    saveState({ goal: goal.value, workspace: workspace.value });

    runBtn.disabled = true;
    goal.disabled = true;
    enhanceBtn.disabled = true;
    resetTimeline();

    // 把用户这句话放进对话流，然后开一个 agent 回合。
    // 输入框在发送后立刻清空（像聊天软件），但内容保存在对话里可回看。
    appendUserMessage(g);
    pushConvUser(g);        // 会话存档（顺带给新会话起标题）
    createAgentTurn();
    goal.value = "";
    autoGrow();

    resultShown = false;
    pushLog(`[submit] ${new Date().toLocaleTimeString()}`);
    pushLog(g);

    // 打开执行事件转发。之后 ComfyUI 的 executing / progress / executed
    // 会被写进本回合的时间线（画布高亮由 ComfyUI 原生负责，见 execWatch 注释）。
    execWatch.on = true;
    execWatch.seen = 0;
    execWatch.lastPct = -1;
    execWatch.lastNode = "";
    execWatch.startedAt = 0;
    // 清掉上一次执行留下的高亮/进度环，避免脏视觉
    if (clearVisualTimer) { clearTimeout(clearVisualTimer); clearVisualTimer = 0; }
    clearExecVisual();
    // 先装一次钩子。虽然 handleExecuting 里也会装，但提前装能让
    // 「开始执行到第一个节点」之间就有绘制通道，不出现空窗。
    installCanvasOverlay();

    // 进入运行期：画布拉取提速到 200ms，并且停掉推图（只拉不推）。
    // 不设这个标志的话，3 秒一次的推图会在 agent 改到一半时把旧快照
    // PATCH 回去，后端 apply 版本被顶高 → 后续回写判「图被换了」→ 丢弃。
    canvasBusy = true;

    try {
      const r = await fetch(PREFIX + "/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          goal: g,
          options: {
            protocol: cur.protocol,
            base_url: cur.baseUrl,
            model: cur.model,
            ...(cur.apiKey ? { api_key: cur.apiKey } : {}),
            ...(ckpt.value ? { ckpt_hint: ckpt.value } : {}),
            ...(workspace.value.trim() ? { workspace: workspace.value.trim() } : {}),
            ...(Number.isFinite(cur.maxTokens) ? { max_tokens: cur.maxTokens } : {}),
            ...(Number.isFinite(cur.temperature) ? { temperature: cur.temperature } : {}),
            ...(Number.isFinite(cur.timeout) ? { timeout: cur.timeout } : {}),
            ...(Number.isFinite(cur.maxTurns) ? { max_turns: cur.maxTurns } : {}),
          },
        }),
      });
      const d = await r.json();
      if (!d.ok) throw new Error(d.error || "提交失败");
      jobId = d.job.id;
      badge.textContent = d.job.state;
      badge.className = "mya-badge " + d.job.state;
      pushLog(`[job] ${jobId}`);
      stopPoll();
      timer = setInterval(poll, 1200);
      poll();
    } catch (e) {
      showErr("提交失败：" + e.message);
      runBtn.disabled = false;
      goal.disabled = false;
      enhanceBtn.disabled = false;
      // 提交没成功就没人在改图，必须立刻退出运行期。
      // 否则会永久卡在「只拉不推 + 200ms 轮询」：画布上手动改的东西
      // 再也同步不到后端，而且每 200ms 白打一次请求。
      canvasBusy = false;
    }
  });

  refreshBtn.addEventListener("click", fetchModels);

  /**
   * 清空对话与执行过程。
   *
   * 原来由输入区下方的「清空」文字按钮触发。用户要求去掉那颗按钮，
   * 但「清空重来」是有用的——所以做成顶栏一个小图标（见组装段），
   * 逻辑收在这里，避免顶栏里塞一大段语句。
   *
   * ★ 现在的语义变了：有了多会话之后，「清空」= **开一个新对话**，
   *   而不是把历史抹掉。这更符合直觉（东西不该自己消失），
   *   也避免用户误点一下就把几小时的记录删了。
   *   真要删历史，走左侧列表里的 ✕。
   */
  function clearConversation() {
    startNewConv();
    enhPanel.classList.remove("open");
    enhPanel.innerHTML = "";
  }

  // ====== 提示词优化 ======

  // 优化模式已移到设置页（enhMode + enhModeSel），这里不再有模式胶囊。

  /** 关掉优化结果面板 */
  function closeEnh() {
    enhPanel.classList.remove("open");
    enhPanel.innerHTML = "";
  }

  /**
   * 展示优化结果。
   *
   * 交互原则（用户明确要求「避免复杂弹窗或隐藏步骤」）：
   *   - 结果直接内联在输入卡片上方，不弹 modal、不切页面
   *   - 主按钮「用这个」一步替换输入框内容，用户再自己决定要不要发送
   *   - 明确标注来源（本地规则 / 模型），别让用户误以为没接模型也能 AI 改写
   */
  function showEnhResult(d) {
    enhPanel.innerHTML = "";

    const srcLabel = d.source === "llm" ? "模型优化"
      : d.source === "llm-raw" ? "模型输出（未结构化）"
        : "本地整理";
    const modeLabel = { rewrite: "改写", complete: "补全", format: "格式化" }[d.mode] || d.mode;

    const head = el("div", { class: "mya-enh-head" });
    head.appendChild(el("span", { text: "✨ " + modeLabel }));
    head.appendChild(el("span", {
      style: "opacity:.6;font-weight:400",
      text: "· " + srcLabel,
    }));
    head.appendChild(el("span", { class: "mya-grow" }));
    const closeBtn = el("button", {
      class: "mya-copy", type: "button", text: "✕", title: "关闭",
    });
    closeBtn.addEventListener("click", closeEnh);
    head.appendChild(closeBtn);
    enhPanel.appendChild(head);

    // 优化后的提示词本体 —— 可直接读、可直接改
    const body = el("div", { class: "mya-enh-body", text: d.prompt || "" });
    enhPanel.appendChild(body);

    // 结构拆解：让用户看清「这句对应哪个维度」
    // 每个维度独占一行。挤成一行（主体 = … · 风格 = … · 光照 = …）时，
    // 维度多了根本读不下去，也就失去了"拆解"的意义。
    if (d.breakdown && d.breakdown.length) {
      const bd = el("div", { class: "mya-enh-meta" });
      bd.appendChild(el("b", { text: "要素拆解：" }));
      const list = el("div", { class: "mya-enh-bd" });
      for (const x of d.breakdown) {
        const row = el("div", { class: "mya-enh-bdrow" });
        row.appendChild(el("span", { class: "mya-enh-bdk", text: String(x.label || "") }));
        row.appendChild(el("span", { class: "mya-enh-bdv", text: String(x.value || "") }));
        list.appendChild(row);
      }
      bd.appendChild(list);
      enhPanel.appendChild(bd);
    }

    // 改了什么 / 还缺什么
    if (d.changes && d.changes.length) {
      const ch = el("div", { class: "mya-enh-meta" });
      ch.appendChild(el("b", { text: "本次调整：" }));
      ch.appendChild(document.createTextNode(" " + d.changes.join("；")));
      enhPanel.appendChild(ch);
    }

    // 提醒类信息（未配置 LLM / 输入被截断 / 模型没按格式返回）
    for (const w of (d.warnings || [])) {
      enhPanel.appendChild(el("div", {
        class: "mya-enh-meta", style: "color:#ffd76e", text: "⚠ " + w,
      }));
    }
    if (d.notice) {
      enhPanel.appendChild(el("div", {
        class: "mya-enh-meta", style: "opacity:.72", text: d.notice,
      }));
    }

    // 操作区：采纳 / 追加到原文 / 再来一次
    const acts = el("div", { class: "mya-enh-acts" });
    const useBtn = el("button", {
      class: "mya-btn mya-primary", type: "button", text: "用这个",
      title: "替换输入框内容（不会自动发送）",
    });
    useBtn.addEventListener("click", () => {
      goal.value = d.prompt || "";
      autoGrow();
      goal.focus();
      closeEnh();
    });

    const appendBtn = el("button", {
      class: "mya-btn", type: "button", text: "追加",
      title: "保留原文，把优化结果追加在后面",
    });
    appendBtn.addEventListener("click", () => {
      const cur = goal.value.trim();
      const add = (d.prompt || "").trim();
      goal.value = cur && add ? cur + "\n" + add : (cur || add);
      autoGrow();
      goal.focus();
      closeEnh();
    });

    const againBtn = el("button", {
      class: "mya-btn", type: "button", text: "重试",
      title: "用同样的输入再优化一次",
    });
    againBtn.addEventListener("click", () => enhance());

    acts.appendChild(useBtn);
    acts.appendChild(appendBtn);
    acts.appendChild(againBtn);
    enhPanel.appendChild(acts);

    enhPanel.classList.add("open");
    scrollChatToBottom();
  }

  /**
   * 触发优化。
   *
   * 关键设计：**优化的是输入框里当前的内容，不影响已发送的历史**。
   * 用户可能正在改一段旧提示词，这时不该让他先去新建一条消息。
   */
  async function enhance() {
    const text = goal.value.trim();
    if (!text) {
      showErr("先写点内容再点「增强提示词」");
      goal.focus();
      return;
    }
    showErr("");
    enhanceBtn.disabled = true;
    enhanceBtn.classList.add("mya-busy");
    const oldLabel = enhanceBtn.textContent;
    enhanceBtn.textContent = "✨ 优化中…";

    // 配置来源必须是「当前选中的模型档案」，而不是设置页表单。
    // 表单只是编辑缓冲，用户可能正在改另一条档案；用表单值会导致
    // 「切到 B 模型点增强，实际跑的是设置页里正在编辑的 A」。
    const cur = activeModel();

    try {
      const r = await fetch(PREFIX + "/improve_prompt", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          mode: enhMode,
          ...(cur && cur.baseUrl && cur.model
            ? {
                options: {
                  protocol: cur.protocol,
                  base_url: cur.baseUrl,
                  model: cur.model,
                  ...(cur.apiKey ? { api_key: cur.apiKey } : {}),
                  ...(Number.isFinite(cur.timeout) ? { timeout: cur.timeout } : {}),
                },
              }
            : {}),
        }),
      });
      const d = await r.json();
      if (!d.ok) throw new Error(d.error || "优化失败");
      showEnhResult(d);
    } catch (e) {
      showErr("提示词优化失败：" + e.message);
    } finally {
      enhanceBtn.disabled = false;
      enhanceBtn.classList.remove("mya-busy");
      enhanceBtn.textContent = oldLabel;
    }
  }

  enhanceBtn.addEventListener("click", enhance);

  // 首次打开时自动读一次模型清单，顺带验证路由是否挂了
  fetchModels();
  // 下拉框与列表都必须在启动时画一次。漏掉 refreshModelPicker 的后果是
  // 输入区那个 select 保持空白 —— 明明有模型，但用户看不到也选不了，
  // 界面上还找不到任何报错（实测踩过）。
  refreshProfileUI();
  autoGrow();
  // 注意：这里**不要**再调 renderWelcome()。
  // 会话首屏由 createPanel 末尾的 paintConv(true) 负责 —— 它会根据
  // localStorage 里恢复出来的会话决定「画欢迎卡」还是「画上次的历史」。
  // 两处都画的话，历史会被欢迎卡覆盖掉（顺序上 paintConv 在后，
  // 但 autoGrow 里的 setTimeout 可能把欢迎态又插回来）。

  // 输入框自动长高：单行起步，随内容增高，到上限后内部滚动。
  // 固定高度会让长提示词只能看到一小截，体验很差。
  //
  // 但「自动长高」和「用户手动拖高」会打架，必须让手动优先：
  //   · 用户没拖过（goalUserH 为 0）→ 完全自动，按内容长，上限 132px
  //   · 用户拖过 → 以他设定的高度为**基准**，内容超了再继续长，但不低于基准
  // 只做前者的话，用户辛辛苦苦拖大，一打字高度就缩回去，等于白拖。
  function autoGrow() {
    const minH = goalUserH > 0 ? goalUserH : 24;
    const capH = goalUserH > 0
      ? Math.max(goalUserH, 132)     // 拖大了就允许长得更高
      : 132;
    goal.style.height = "auto";
    const h = Math.max(minH, Math.min(goal.scrollHeight, capH));
    goal.style.height = h + "px";
  }

  // ---- 上沿拖拽手柄：可调节输入框高度 ----
  //
  // 用 pointer 事件而非 mouse：pointer 天然带 capture，
  // 快速拖动时鼠标滑出手柄也不会丢事件（mouse 需要额外挂 document 监听，
  // 而且容易在 iframe / 侧边栏边界处断掉）。
  //
  // 方向：往上拖变大（卡片贴底，"拉抽屉"的直觉）。
  {
    let dragging = false, startY = 0, startH = 0;

    const onDown = (e) => {
      dragging = true;
      startY = e.clientY;
      startH = goal.getBoundingClientRect().height || 24;
      grip.classList.add("drag");
      try { grip.setPointerCapture(e.pointerId); } catch { /* 老浏览器忽略 */ }
      e.preventDefault();
    };

    const onMove = (e) => {
      if (!dragging) return;
      // 往上拖 → clientY 变小 → startY - e.clientY 为正 → 高度增加
      const next = Math.round(startH + (startY - e.clientY));
      // 下限 24px（约一行），上限取面板可用高度的 65%，避免把对话区挤没
      const panelH = panel.clientHeight || 600;
      const maxH = Math.max(120, Math.round(panelH * 0.65));
      goalUserH = Math.max(24, Math.min(next, maxH));
      // 拖动期间完全按用户的高度来，不再让 autoGrow 覆盖
      goal.style.height = goalUserH + "px";
      e.preventDefault();
    };

    const onUp = (e) => {
      if (!dragging) return;
      dragging = false;
      grip.classList.remove("drag");
      try { grip.releasePointerCapture(e.pointerId); } catch { /* 忽略 */ }
      // 松手才落盘（拖动过程中每帧都写 localStorage 是无意义的 IO）
      saveState({ goalH: goalUserH });
    };

    grip.addEventListener("pointerdown", onDown);
    grip.addEventListener("pointermove", onMove);
    grip.addEventListener("pointerup", onUp);
    grip.addEventListener("pointercancel", onUp);

    // 键盘可达：聚焦手柄后按 ↑/↓ 调整，方便不用鼠标的人
    grip.tabIndex = 0;
    grip.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
      e.preventDefault();
      const step = e.shiftKey ? 48 : 16;
      const panelH = panel.clientHeight || 600;
      const maxH = Math.max(120, Math.round(panelH * 0.65));
      const base = goalUserH > 0 ? goalUserH : goal.getBoundingClientRect().height;
      goalUserH = Math.max(24, Math.min(base + (e.key === "ArrowUp" ? step : -step), maxH));
      goal.style.height = goalUserH + "px";
      saveState({ goalH: goalUserH });
    });
  }
  goal.addEventListener("input", autoGrow);
  autoGrow();
  if (saved.goal) {
    // 恢复上次没发出去的草稿时，也要把高度撑开
    setTimeout(autoGrow, 0);
  }

  // 输入卡片聚焦高亮：让用户明确「焦点在这里」
  goal.addEventListener("focus", () => compose.classList.add("focus"));
  goal.addEventListener("blur", () => compose.classList.remove("focus"));

  // 改配置后摘要跟着变
  for (const n of [baseUrl, model, protocol]) {
    n.addEventListener("input", refreshCfgSum);
    n.addEventListener("change", refreshCfgSum);
  }

  // Enter 发送；Ctrl/⌘+Enter 与 Shift+Enter 都换行。
  //
  // 这个默认值改过一次，理由是「主流 AI 对话框」的实际习惯：
  //   · ChatGPT / Claude / 各类 IM 都是 Enter 直接发
  //   · 想换行的人会本能地按 Shift+Enter（写代码的人更习惯 Ctrl+Enter）
  // 早先反过来（Enter 换行、Ctrl+Enter 发送），结果用户打完一句话按
  // Enter 没反应，以为卡住了 —— 因为绝大多数场景就是想发出去。
  // 长提示词要分行的需求同样真实，所以两个修饰键都保留换行。
  goal.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    // 输入法组字中（中文拼音候选框开着）时不能抢 —— 那一下 Enter
    // 是"选词/上屏"，抢了会把用户打了一半的拼音吞掉。
    if (e.isComposing || e.keyCode === 229) return;
    // Shift+Enter：textarea 的默认行为就是插入换行，放行即可。
    if (e.shiftKey && !e.ctrlKey && !e.metaKey) return;
    // Ctrl+Enter / ⌘+Enter：**浏览器默认不插入换行** —— textarea 只认
    // 不带修饰键的 Enter 和 Shift+Enter。之前这里写成 `return` 交给默认
    // 行为，结果 Ctrl+Enter 变成「什么都不发生」（实测 BBB 和 CCC 贴在
    // 同一行）。必须手动插一个 \n。
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      const s = goal.selectionStart ?? goal.value.length;
      const t = goal.selectionEnd ?? s;
      goal.value = goal.value.slice(0, s) + "\n" + goal.value.slice(t);
      goal.selectionStart = goal.selectionEnd = s + 1;
      // 走 input 事件，让 autoGrow 把输入框撑高（否则新行被裁掉看不见）
      goal.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }
    e.preventDefault();
    if (!runBtn.disabled) runBtn.click();
  });

  // ====== 组装 ======

  // 输入卡片内部结构。在这里一次性拼好，return 里只放节点引用，
  // 避免把语句混进数组字面量（语法上不合法，且可读性差）。
  // 手柄必须是 compose 的第一个子元素 —— 它贴着卡片上沿，往上拖才符合直觉。
  compose.appendChild(grip);
  compose.appendChild(enhPanel);
  compose.appendChild(goal);
  compose.appendChild(
    // 输入区只剩这一行：增强提示词 / 模型选择 —— 发送。
    // 「清空 / 展开思考 / 日志」和「改写 / 补全 / 格式化」都已移走：
    // 前三个是低频操作（清空进顶栏图标、思考按回合独立折叠、日志进 console），
    // 后三个是「设一次就不用动」的偏好，统一归设置页。
    el("div", { class: "mya-tools" }, [
      enhanceBtn,
      modelPicker,
      el("span", { class: "mya-grow" }),
      runBtn,
    ])
  );

  // 会话侧栏的头部：标题 + 新建 + 关闭。
  // 「新建」放这里而不是顶栏 —— 顶栏已经有 3 个图标，再加会挤掉状态徽标。
  convPanel.appendChild(
    el("div", { class: "mya-conv-head" }, [
      convTitleEl,
      el("span", { class: "mya-grow" }),
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "＋",
        title: "新建对话",
        onclick: () => startNewConv(),
      }),
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "✕",
        title: "关闭列表",
        onclick: () => openConvs(false),
      }),
    ])
  );
  convPanel.appendChild(convList);

  const panel = el("div", { class: "mya-panel" }, [
    // 顶栏：一眼看到状态、连的是谁、以及 agent 能不能看见你的图
    el("div", { class: "mya-head" }, [
      // 「☰」放最左：它是「切换上下文」的入口，比右侧的操作按钮层级更高。
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "☰",
        title: "对话列表 / 历史对话",
        onclick: () => openConvs(!convPanel.classList.contains("open")),
      }),
      el("span", { class: "mya-title", text: "Agent" }),
      canvasTag,
      el("span", { class: "mya-grow" }),
      badge,
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "＋",
        title: "新建对话（历史保留，可随时切回）",
        onclick: () => startNewConv(),
      }),
      el("button", {
        class: "mya-btn mya-icon", type: "button", text: "⚙",
        title: "设置（模型列表 / 参数 / 提示词 / ComfyUI）",
        onclick: () => openSettings(true),
      }),
    ]),

    // 配置摘要单独一行：顶栏挤不下，且它是「次要但需要随时可查」的信息
    el("div", { class: "mya-row" }, [cfgSum]),

    // 画布同步失败时把原因**直接写在界面上**，不要只藏在 title 里。
    // 之前 `画布 ✗` 只能 hover 看到错误，用户和我都看不出到底哪里断了。
    canvasErr,

    // ====== 上半：对话 / 输出区（滚动） ======
    chat,

    // ====== 下半：输入区（固定在底，与输出区视觉分离） ======
    compose,

    errBox,
    settings,

    // 会话抽屉必须放在最后（DOM 顺序即层叠顺序，配合 z-index 盖住内容）
    convMask,
    convPanel,
  ]);

  // 首屏：把上次的会话画出来。
  // 刷新页面后要回到「上次聊到哪儿」，而不是一片空白 —— 这是历史
  // 对话功能的另一半价值（前半是主动去翻）。
  paintConv(true);
  renderConvList();

  return panel;
}

/** 欢迎卡片：没有对话时给用户一个明确的起点和示例，而不是空白页。 */
function buildWelcome() {
  const box = el("div", { class: "mya-msg mya-msg-agent" });
  box.appendChild(el("div", { class: "mya-msg-who", text: "Agent" }));
  const out = el("div", { class: "mya-out" });
  out.appendChild(el("p", { text: "我是 ComfyUI 的智能体。可以直接说你要什么，我会读画布、建图、跑任务。" }));

  const ul = el("ul", {});
  for (const s of [
    "「检查当前工作流有没有问题」— 我会读你画布上的图",
    "「用 SDXL 生成橘猫坐在窗台，阳光，写实」— 我会从零建图并跑通",
    "「有哪些模型可用」— 纯查询，不会动你的画布",
  ]) {
    ul.appendChild(el("li", { text: s }));
  }
  out.appendChild(ul);
  out.appendChild(el("p", {
    style: "opacity:.7;font-size:12px",
    text: "写提示词时可以先点「✨ 增强提示词」，改写后再发送。",
  }));
  box.appendChild(out);
  return box;
}

// ---------- 注册到 ComfyUI 侧边栏 ----------

app.registerExtension({
  name: "myagent.panel",
  async setup() {
    const panel = createPanel();
    const label = "Agent";

    // 画布同步与面板无关，即使侧边栏没开也要跑 —— agent 随时可能要读图。
    // 放在 setup 里启动，而不是 render 回调里（后者可能永远不被调用）。
    // 先对齐 apply 版本号，再开始轮询，避免刷新页面时把旧图重放到画布上。
    primeApplyVersion().finally(() => startCanvasSync());

    // 新版前端：侧边栏 Tab
    if (app.extensionManager && app.extensionManager.registerSidebarTab) {
      app.extensionManager.registerSidebarTab({
        id: "myagent",
        icon: "pi pi-bolt",
        title: label,
        tooltip: "ComfyUI 自定义智能体",
        type: "custom",
        render: (node) => {
          // 给宿主节点兜住高度。面板用 height:100% + overflow:hidden 收敛，
          // 前提是父级有确定高度；这里显式补上，避免 height:100% 解析成 auto
          // 后内容把面板顶得无限高。
          node.style.position = "relative";
          node.style.height = "100%";
          node.style.minHeight = "0";
          node.style.overflow = "hidden";
          node.style.display = "flex";
          node.style.flexDirection = "column";
          node.appendChild(panel);
        },
      });
      return;
    }

    // 回退：右侧浮动窗口
    const win = el("div", {
      style:
        "position:fixed;right:12px;top:72px;width:360px;height:70vh;z-index:9998;" +
        "background:var(--comfy-menu-bg,#1b1b1b);border:1px solid var(--border-color,#444);" +
        "border-radius:10px;box-shadow:0 8px 28px rgba(0,0,0,.5);display:flex;flex-direction:column;overflow:hidden;",
    });
    const bar = el("div", {
      style:
        "display:flex;align-items:center;padding:8px 10px;border-bottom:1px solid var(--border-color,#444);" +
        "cursor:move;font-weight:600;font-size:12px;",
    }, [el("span", { text: "ComfyUI Agent", style: "flex:1" })]);
    const close = el("button", { class: "mya-btn", text: "×", style: "flex:0 0 auto;padding:2px 8px;" });
    bar.appendChild(close);
    const body = el("div", { style: "flex:1;min-height:0;overflow:hidden;" });
    body.appendChild(panel);
    win.appendChild(bar);
    win.appendChild(body);
    document.body.appendChild(win);

    let hidden = true;
    win.style.display = "none";
    const toggle = () => {
      hidden = !hidden;
      win.style.display = hidden ? "none" : "flex";
    };
    close.addEventListener("click", toggle);

    const btn = el("button", {
      class: "comfy-menu-toggle-button",
      text: "Agent",
      style:
        "position:fixed;right:12px;bottom:124px;z-index:9997;padding:6px 12px;border-radius:6px;" +
        "border:1px solid var(--border-color,#444);background:var(--comfy-menu-bg,#1b1b1b);" +
        "color:var(--fg-color,#ddd);cursor:pointer;font-size:12px;",
      onclick: toggle,
    });
    document.body.appendChild(btn);
  },
});
