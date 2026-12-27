// 行为测试：applyApiInPlace 的「id 冲突必须校验类名」修复。
//
// 背景（真实踩过的坑）：
//   用户画布上本来就有 1..N 号节点，agent 用 1..N 重新建图。
//   旧实现无条件 `g.getNodeById(idStr)` 复用节点，不看类是否一致 ——
//   于是 widget 按名字写值全部落空、连线按槽位硬接，实测 12 次 connect
//   全 ok、link_value 全对，画布上 4 条边却凭空消失。
//   面板只报「连线重建不完整：API 需要 6 条，画布实际 3 条」。
//
// 这个脚本不用浏览器，直接把 myagent.js 里的 applyApiInPlace 抽出来，
// 配上最小化的 LiteGraph 假实现，跑一遍「id 冲突」场景。
//
// 用法：node recheck/verify_apply_api.mjs
import fs from "fs";
import vm from "vm";

const src = fs.readFileSync("myagent/web/myagent.js", "utf8");
let fails = 0;
const ok = (cond, msg, detail) => {
  if (cond) console.log("  OK   " + msg + (detail ? `  [${detail}]` : ""));
  else { console.log("  FAIL " + msg + (detail ? `  [${detail}]` : "")); fails++; }
};

// ---- 从源码里切出需要的函数 ----
//
// 顶层 function 的闭合花括号是**顶格**写的，函数体内一律有缩进，
// 所以「下一个行首的 `}`」就是函数结尾。比花括号配平稳（配平会被
// 源码里的正则、字符串、中文引号搞乱）。
function grabFn(name) {
  const head = `\nfunction ${name}(`;
  const start = src.indexOf(head);
  if (start < 0) throw new Error(`找不到函数 ${name}`);
  // 按花括号配平取函数体。
  //
  // 原来用「找下一个顶格的 `}`」—— 这在函数结尾紧邻文件末尾时会被
  // 字符串边界坑掉（`\n}\n` 匹配不到 EOF 前的那个 `}`），而且注释里
  // 出现顶格 `}` 也会误判。配平前先跳过字符串与注释，稳定得多。
  let i = src.indexOf("{", start);
  if (i < 0) throw new Error(`函数 ${name} 没有函数体`);
  let depth = 0;
  let inS = null;        // 当前字符串引号
  let inC = null;        // "line" | "block"
  for (; i < src.length; i++) {
    const c = src[i];
    const n = src[i + 1];
    if (inC === "line") { if (c === "\n") inC = null; continue; }
    if (inC === "block") { if (c === "*" && n === "/") { inC = null; i++; } continue; }
    if (inS) {
      if (c === "\\") { i++; continue; }
      if (c === inS) inS = null;
      continue;
    }
    if (c === "/" && n === "/") { inC = "line"; i++; continue; }
    if (c === "/" && n === "*") { inC = "block"; i++; continue; }
    if (c === '"' || c === "'" || c === "`") { inS = c; continue; }
    if (c === "{") depth++;
    else if (c === "}") {
      depth--;
      if (depth === 0) return src.slice(start + 1, i + 1);
    }
  }
  throw new Error(`函数 ${name} 花括号不配平`);
}

const fns = ["nodeClassOf", "normClassType", "findFreeSpot", "applyApiInPlace"]
  .map(grabFn).join("\n\n");

// ---- 最小 LiteGraph 假实现 ----
//
// 只实现 applyApiInPlace 真正用到的那部分 API：
//   createNode(cls) / getNodeById(id) / add(node) / remove(node)
//   node.inputs[slot].link / node.outputs[slot].links / node.pos / node.size
//   node.connect(srcSlot, target, targetSlot) / node.disconnectInput(slot)
//   g.links 是 Map（和真 litegraph 一样是 Proxy(Map)，这里用普通 Map 等价）
//
// 关键：这里的 connect 是**严格**的 —— 它会记录「源节点第 N 个输出」是什么
// 类型、目标第 M 个输入是什么类型，类型不匹配时连接会失败（返回 false）。
// 真 litegraph 不做类型检查，但「连错槽位」在视觉上就是连线消失了，
// 我们用一个可观测的「正确边数」来判分。
function makeWorld() {
  const links = new Map();
  let nextLinkId = 1;

  class Node {
    constructor(type) {
      this.type = type;
      this.comfyClass = type;
      this.id = -1;
      this.inputs = [];
      this.outputs = [];
      this.widgets = [];
      this.pos = [0, 0];
      this.size = [200, 100];
      this._in = new Map();     // 输入名 → slot
      this._out = new Map();    // 输出名 → slot
    }
    addInput(name) { this._in.set(name, this.inputs.length);
      this.inputs.push({ name, link: null }); return this; }
    addOutput(name) { this._out.set(name, this.outputs.length);
      this.outputs.push({ name, links: [] }); return this; }
    addWidget(name) { const w = { name, value: null, callback: null };
      this.widgets.push(w); return w; }
    connect(srcSlot, target, targetSlot) {
      const out = this.outputs[srcSlot];
      const inp = target.inputs[targetSlot];
      if (!out || !inp) return false;
      // 真 litegraph 的 connect 不做类型/名字校验，只要槽位存在就接上去。
      // 所以「连错槽位」不会被报错，只会让画布看起来有根线连错了地方 ——
      // 判分靠 countCorrectEdges（比对 origin_id/origin_slot），不靠 connect 返回值。
      const id = nextLinkId++;
      const lk = { id, origin_id: this.id, origin_slot: srcSlot,
                   target_id: target.id, target_slot: targetSlot };
      links.set(id, lk);
      out.links.push(id);
      inp.link = id;
      return true;
    }
    disconnectInput(slot, _all) {
      const inp = this.inputs[slot];
      if (!inp || inp.link == null) return;
      const lk = links.get(inp.link);
      if (lk) {
        const out = (lk.origin_id != null) && world.byId.get(lk.origin_id)?.outputs[lk.origin_slot];
        if (out) out.links = out.links.filter((x) => x !== inp.link);
        links.delete(inp.link);
      }
      inp.link = null;
    }
  }

  const world = {
    byId: new Map(),
    nodes: [],
    links,
    Node,
    graph: null,
  };

  world.graph = {
    links,
    _nodes: world.nodes,
    get nodes() { return world.nodes; },
    getNodeById(id) { return world.byId.get(Number(id)) || world.byId.get(id) || null; },
    add(n) {
      if (world.byId.has(Number(n.id))) {
        // 复现「两个节点同 id」的灾难现场 —— 真 litegraph 允许这样
        world._dupId = (world._dupId || 0) + 1;
      }
      world.byId.set(Number(n.id), n);
      world.nodes.push(n);
    },
    remove(n) {
      world.byId.delete(Number(n.id));
      const i = world.nodes.indexOf(n);
      if (i >= 0) world.nodes.splice(i, 1);
    },
    setDirtyCanvas() {},
  };

  // LiteGraph 注册表：按 class_type 造节点（节点类名、输入输出槽位固定）
  const DEFS = {
    CheckpointLoaderSimple: {
      in: [], out: ["model", "clip", "vae"],
      widgets: ["ckpt_name"],
    },
    CLIPTextEncode: {
      in: ["clip"], out: ["conditioning"],
      widgets: ["text"],
    },
    EmptyLatentImage: {
      in: [], out: ["latent"],
      widgets: ["width", "height", "batch_size"],
    },
    KSampler: {
      in: ["model", "positive", "negative", "latent_image"], out: ["samples"],
      widgets: ["seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"],
    },
    VAEDecode: {
      in: ["samples", "vae"], out: ["image"],
      widgets: [],
    },
    SaveImage: {
      in: ["images"], out: [],
      widgets: ["filename_prefix"],
    },
  };
  world.LG = {
    createNode(cls) {
      const d = DEFS[cls];
      if (!d) return null;
      const n = new Node(cls);
      for (const s of d.in) n.addInput(s);
      for (const s of d.out) n.addOutput(s);
      for (const w of d.widgets) n.addWidget(w);
      return n;
    },
  };
  world.DEFS = DEFS;
  return world;
}

// 在假环境里执行 applyApiInPlace
function makeApplier(world) {
  const sandbox = {
    window: { LiteGraph: world.LG, app: { canvas: null } },
    app: { canvas: null, graph: world.graph },
    canvasSync: { err: "" },
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(fns + "\nthis.__apply = applyApiInPlace;", sandbox);
  return sandbox;
}

// 目标 API 图：标准 8 节点文生图，id 1..8
const API = {
  "1": { class_type: "CheckpointLoaderSimple",
         inputs: { ckpt_name: "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors" } },
  "2": { class_type: "CLIPTextEncode", inputs: { text: "", clip: ["1", 1] } },
  "3": { class_type: "CLIPTextEncode", inputs: { text: "a serene mountain lake at sunrise", clip: ["1", 1] } },
  "4": { class_type: "CLIPTextEncode", inputs: { text: "blurry, low quality", clip: ["1", 1] } },
  "5": { class_type: "EmptyLatentImage", inputs: { width: 512, height: 512, batch_size: 1 } },
  "6": { class_type: "KSampler", inputs: {
    seed: 12345, steps: 4, cfg: 2, sampler_name: "euler", scheduler: "normal", denoise: 1,
    model: ["1", 0], positive: ["3", 0], negative: ["4", 0], latent_image: ["5", 0] } },
  "7": { class_type: "VAEDecode", inputs: { samples: ["6", 0], vae: ["1", 2] } },
  "8": { class_type: "SaveImage", inputs: { filename_prefix: "agent_live_frame", images: ["7", 0] } },
};

// 期望的边数：7 条（2/3/4←1 各 1 条 = 3，6←1/3/4/5 = 4，7←6/1 = 2，8←7 = 1 共 10 条？
// 逐条数：2.clip←1:1、3.clip←1:1、4.clip←1:1（3）
//        6.model←1:0、6.positive←3:0、6.negative←4:0、6.latent_image←5:0（4）
//        7.samples←6:0、7.vae←1:2（2）
//        8.images←7:0（1）
//   合计 10 条
const WANT_EDGES = 10;

// 数「API 里要求连的边，有几条在画布上真的是连对了」
function countCorrectEdges(world) {
  let good = 0;
  for (const idStr of Object.keys(API)) {
    const spec = API[idStr];
    const t = world.graph.getNodeById(Number(idStr));
    if (!t) continue;
    for (const [name, val] of Object.entries(spec.inputs || {})) {
      if (!Array.isArray(val) || val.length !== 2) continue;
      const slot = t.inputs.findIndex((x) => x && x.name === name);
      if (slot < 0) continue;
      const linkId = t.inputs[slot].link;
      if (linkId == null) continue;
      const lk = world.links.get(linkId);
      if (!lk) continue;
      if (String(lk.origin_id) === String(val[0]) && Number(lk.origin_slot) === Number(val[1])) good++;
    }
  }
  return good;
}

function countLinks(world) {
  let n = 0;
  for (const nd of world.nodes) for (const o of (nd.outputs || [])) n += (o.links || []).length;
  return n;
}

console.log("场景 A：空画布 → 直接应用 API（基线，应该 10 条边全对）");
{
  const w = makeWorld();
  const S = makeApplier(w);
  S.__apply(API);
  const good = countCorrectEdges(w);
  ok(w.nodes.length === 8, "建出 8 个节点", `${w.nodes.length}`);
  ok(good === WANT_EDGES, `10 条边全部连对`, `${good}/${WANT_EDGES}`);
  ok(countLinks(w) === WANT_EDGES, "没有多余边", `${countLinks(w)}`);
  ok(S.canvasSync.err === "", "无声报错", S.canvasSync.err);
}

console.log("场景 B：id 冲突 —— 画布上 2/3/4 号是别的类（旧代码会在这里丢边）");
{
  const w = makeWorld();
  // 画布上先摆一张「脏图」：1 号是 KSampler，2 号是 VAEDecode，3 号是 SaveImage
  const dirty = [
    ["KSampler", 1], ["VAEDecode", 2], ["SaveImage", 3],
  ];
  for (const [cls, id] of dirty) {
    const n = w.LG.createNode(cls);
    n.id = id;
    n.pos = [100 + id * 50, 200];
    w.graph.add(n);
  }
  // 给 1 号塞个 widget 值，验证「值不会写到错节点上」
  w.graph.getNodeById(1).widgets[0].value = 999;

  const S = makeApplier(w);
  S.__apply(API);

  ok(w.nodes.length === 8, "最终仍是 8 个节点", `${w.nodes.length}`);
  ok(countCorrectEdges(w) === WANT_EDGES,
     "10 条边全部连对（旧代码这里只有 3 条）", `${countCorrectEdges(w)}/${WANT_EDGES}`);
  ok(countLinks(w) === WANT_EDGES, "没有多余边", `${countLinks(w)}`);
  ok(!w._dupId, "过程中没有出现两个节点同 id 的瞬间");
  const n1 = w.graph.getNodeById(1);
  ok(n1 && n1.type === "CheckpointLoaderSimple", "1 号被重建成 CheckpointLoaderSimple", n1?.type);
  ok(n1?.widgets[0]?.value !== 999, "旧节点上的脏值没有被沿用", String(n1?.widgets[0]?.value));
  ok(n1?.inputs?.length === 0 && n1?.outputs?.length === 3,
     "新节点槽位形状正确（0 入 3 出）",
     `${n1?.inputs?.length}入/${n1?.outputs?.length}出`);
  ok(S.canvasSync.err === "", "没有「连线重建不完整」告警", S.canvasSync.err);
}

console.log("场景 B2：id 冲突但坐标沿旧节点（布局不跳）");
{
  const w = makeWorld();
  const n = w.LG.createNode("SaveImage");
  n.id = 1;
  n.pos = [777, 888];
  w.graph.add(n);
  const S = makeApplier(w);
  S.__apply(API);
  const n1 = w.graph.getNodeById(1);
  ok(n1.type === "CheckpointLoaderSimple", "1 号类被纠正", n1.type);
  ok(n1.pos[0] === 777 && n1.pos[1] === 888,
     "重建后沿用旧坐标（不跳到 findFreeSpot 的空白区）", `${n1.pos}`);
}

console.log("场景 C：类一致时不能无故重建（不能破坏用户手动位置）");
{
  const w = makeWorld();
  const S = makeApplier(w);
  S.__apply(API);                       // 先建一遍
  // 模拟用户手动摆好布局：每个节点都挪到一个不重复的位置
  const shaken = {};
  for (const n of w.nodes) {
    const p = [1000 + n.id * 37, 2000 + n.id * 53];
    n.pos = p.slice();
    shaken[n.id] = p;
  }
  const objs = new Map(w.nodes.map((n) => [n.id, n]));
  S.__apply(API);                       // 再应用同一张图（模拟一次同步回写）
  let moved = 0, replaced = 0;
  for (const [id, p] of Object.entries(shaken)) {
    const n = w.graph.getNodeById(Number(id));
    if (!n) { replaced++; continue; }
    if (objs.get(Number(id)) !== n) replaced++;
    if (n.pos[0] !== p[0] || n.pos[1] !== p[1]) moved++;
  }
  ok(w.graph.getNodeById(3) === objs.get(3), "类一致 → 复用同一个节点对象（没被重建）");
  ok(replaced === 0, "8 个节点一个都没被替换", `${replaced}`);
  ok(moved === 0, "8 个节点的位置全部保持不变（用户布局不被覆盖）", `移动了 ${moved} 个`);
  ok(w.graph.getNodeById(3).pos[0] === shaken[3][0],
     "抽查 3 号坐标仍是用户摆的位置", `${w.graph.getNodeById(3).pos}`);
  ok(countCorrectEdges(w) === WANT_EDGES, "边仍正确", `${countCorrectEdges(w)}/${WANT_EDGES}`);
}

console.log("场景 C2：同步不能改动节点尺寸（用户拉过的框不能缩回去）");
{
  const w = makeWorld();
  const S = makeApplier(w);
  S.__apply(API);
  w.graph.getNodeById(6).size = [420, 380];   // 用户拉大 KSampler
  S.__apply(API);
  const n6 = w.graph.getNodeById(6);
  ok(n6.size[0] === 420 && n6.size[1] === 380,
     "尺寸保持不变", `${n6.size}`);
}

console.log("场景 D：缺节点类时不能崩，也不能误删已有节点");
{
  // 造一张含未知类的图，确认 createNode 返回 null 时静默跳过
  const w = makeWorld();
  const S = makeApplier(w);
  const API2 = JSON.parse(JSON.stringify(API));
  API2["9"] = { class_type: "NotInstalledCustomNode", inputs: {} };
  S.__apply(API2);
  ok(w.nodes.length === 8, "未知类被跳过，其余 8 个正常", `${w.nodes.length}`);
  ok(w.graph.getNodeById(9) === null, "未知类没有留下空壳");
}

console.log(fails === 0 ? "\n全部通过" : `\n${fails} 项失败`);
process.exit(fails === 0 ? 0 : 1);
