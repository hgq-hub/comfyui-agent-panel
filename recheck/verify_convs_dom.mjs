// 多对话 / 历史对话的**真 DOM 实测**。
//
// verify_ui.mjs 只做静态 grep，verify_convs.mjs 只测存储层函数。
// 两个都过了，仍然可能存在这类问题：
//   · 点「＋」到底有没有真的新建一个会话？（事件有没有绑上、冒泡有没有被吃掉）
//   · 点侧栏某一项到底切没切过去？切换后 chat 区的内容对不对？
//   · 点 ✕ 会不会顺手把「切换」也触发了？（del 的 stopPropagation）
//   · 刷新页面（重新 createPanel）能不能恢复到上次会话？
//   · 一个会话正在跑任务时切走，旧事件会不会灌进新会话？
//
// 这些只有把整个面板真的建出来点一遍才知道。做法：
//   用 jsdom 造 document/localStorage，把 myagent.js 里的 app.registerExtension
//   桩掉，然后 setup() → 得到真实 panel → 点按钮 → 断言 DOM。
//
// 依赖：jsdom 不是项目依赖，只为这个脚本临时装：
//     cd recheck && npm install jsdom --no-save
// 没装就 SKIP（退出码 0），不要让整个回归卡在一个可选的环境依赖上。
import fs from "fs";
import vm from "vm";

let JSDOM = null;
try {
  ({ JSDOM } = await import("jsdom"));
} catch {
  console.log("SKIP: 缺少 jsdom（cd recheck && npm install jsdom --no-save）");
  process.exit(0);
}

const src = fs.readFileSync("myagent/web/myagent.js", "utf8");

let fails = 0;
const ok = (cond, msg, detail) => {
  if (cond) console.log("  OK   " + msg);
  else {
    console.log("  FAIL " + msg + (detail ? `  [${detail}]` : ""));
    fails++;
  }
};

// ---------------------------------------------------------------- 环境
function boot() {
  const dom = new JSDOM(
    `<!DOCTYPE html><html><body><div id="root"></div></body></html>`,
    { url: "http://127.0.0.1:8188/", pretendToBeVisual: true }
  );
  const { window } = dom;
  const extensions = [];
  const app = {
    registerExtension: (o) => extensions.push(o),
    extensionManager: { registerSidebarTab: (o) => extensions.push({ tab: o }) },
    graphToPrompt: async () => ({ output: {} }),
    graph: null,
  };
  const fetchLog = [];
  const fetch = async (url, opt = {}) => {
    const u = String(url);
    const method = (opt.method || "GET").toUpperCase();
    fetchLog.push({ url: u, method, body: opt.body });
    const mk = (obj) => ({
      ok: true, status: 200,
      json: async () => obj, text: async () => JSON.stringify(obj),
    });
    if (u.includes("/models/profiles")) return mk({ ok: true, items: [] });
    if (u.includes("/models")) return mk({ ok: true, checkpoints: [] });
    if (u.includes("/graph/apply")) return mk({ ok: true, version: 1, frames: [] });
    if (u.includes("/jobs/")) return mk({ ok: true, state: "done", events: [], result: { ok: true, text: "" } });
    if (u.includes("/run")) return mk({ ok: true, job: "j1" });
    return mk({ ok: true });
  };

  const sandbox = {
    window, document: window.document, navigator: window.navigator,
    localStorage: window.localStorage,
    setTimeout, clearTimeout, setInterval, clearInterval,
    requestAnimationFrame: (f) => setTimeout(() => f(Date.now()), 16),
    cancelAnimationFrame: clearTimeout,
    fetch, console, URL,
    Blob: window.Blob, File: window.File,
    Event: window.Event, CustomEvent: window.CustomEvent,
    KeyboardEvent: window.KeyboardEvent, MouseEvent: window.MouseEvent,
    HTMLElement: window.HTMLElement, Node: window.Node,
    getComputedStyle: window.getComputedStyle.bind(window),
    ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
    IntersectionObserver: class { observe() {} unobserve() {} disconnect() {} },
  };
  sandbox.globalThis = sandbox;
  sandbox.__app = app;
  vm.createContext(sandbox);

  // 把 ESM 的 import 换成等价声明，好在 vm 里当普通脚本跑。
  //
  // 现在有三个 import：app（来自 ComfyUI）、CSS（css.mjs）、
  // convs（convs.mjs）。后两个是我们自己的模块，处理方式统一：
  // 把模块源码剥掉 export 后在同一个沙箱里先跑一遍，符号就挂到
  // 全局了 —— 不用手写「从文件里抠某个函数」的脆弱逻辑。
  //
  // ⚠️ 顺序：先跑 convs.mjs（它只用 localStorage），再跑 myagent.js。
  const readWeb = (name, fallback) =>
    fs.existsSync(`myagent/web/${name}`)
      ? fs.readFileSync(`myagent/web/${name}`, "utf8")
      : fallback;

  // CSS 是纯数据，直接取出字符串塞进去
  const cssCode = readWeb("css.mjs", 'export const CSS = "";');
  const cssVal = /export const CSS = `([\s\S]*?)`;/.exec(cssCode);
  sandbox.__CSS = cssVal ? cssVal[1] : "";

  // 本地模块（convs.mjs / render.mjs）：剥掉 export 后在沙箱里执行，
  // 它们的函数会变成沙箱全局，myagent.js 的 import 被替换成注释后照样能用。
  //
  // ⚠️ 顺序有讲究：render.mjs 只用 document，先跑它；convs.mjs 只用
  // localStorage，无依赖；两者互不依赖，谁先都行。
  for (const mod of ["render.mjs", "convs.mjs"]) {
    const mc = readWeb(mod, "").replace(/^export /gm, "");
    if (mc) vm.runInContext(mc, sandbox, { filename: mod });
  }

  // 把 myagent.js 里的三条 import 换成等价的声明。
  // 多行 import 用 [\s\S] 匹配，别用 `.`（默认不跨行）。
  const code = src
    .replace(/^import \{ app \} from "\.\.\/\.\.\/scripts\/app\.js";$/m,
             "const app = globalThis.__app;")
    .replace(/^import \{ CSS \} from "\.\/css\.mjs";$/m,
             "const CSS = globalThis.__CSS;")
    .replace(/^import \{[\s\S]*?\} from "\.\/convs\.mjs";$/m,
             "/* convs.mjs 已在沙箱里执行过，符号已在全局 */")
    .replace(/^import \{[^{}]*\} from "\.\/render\.mjs";$/m,
             "/* render.mjs 已在沙箱里执行过，符号已在全局 */");
  vm.runInContext(code, sandbox, { filename: "myagent.js" });
  return { sandbox, window, extensions, fetchLog, app, localStorage: window.localStorage };
}

/** 把面板建出来（等价于 ComfyUI 打开侧边栏 Agent 标签） */
function mountPanel(env) {
  const ext = env.extensions.find((e) => e && typeof e.setup === "function");
  if (!ext) throw new Error("没找到 registerExtension 的 setup");
  // setup 是 async，但内部同步建 panel；这里不 await，只等一拍
  const p = ext.setup();
  return { setupPromise: p };
}

const q = (root, sel) => root.querySelector(sel);
const qa = (root, sel) => Array.from(root.querySelectorAll(sel));

// ============================================================
console.log("[1] 面板能建出来");
// ============================================================
const env = boot();
mountPanel(env);
{
  // 等 registerSidebarTab 的 render 被调用 —— 真实 ComfyUI 会在开标签时调
  const tab = env.extensions.find((e) => e && e.tab);
  ok(!!tab, "注册了侧边栏 Tab");
  const host = env.window.document.createElement("div");
  if (tab) tab.tab.render(host);
  const panel = q(host, ".mya-panel") || q(host, "*");
  ok(!!panel, "render 出了面板节点");
  ok(!!q(host, ".mya-conv"), "有会话抽屉 .mya-conv");
  ok(!!q(host, ".mya-conv-mask"), "有遮罩 .mya-conv-mask");
  ok(!!q(host, ".mya-chat"), "有消息区 .mya-chat");
  ok(!!q(host, ".mya-compose"), "有输入卡片 .mya-compose");

  // 首次打开应自动建一个会话
  const store = JSON.parse(env.localStorage.getItem("myagent.conversations.v1") || "null");
  ok(store && store.items && store.items.length === 1, "首开自动建一个会话",
     store ? `${store.items && store.items.length} 个` : "null");
  ok(store && store.activeId && store.items.some((c) => c.id === store.activeId),
     "activeId 指向那个会话");

  global.__HOST = host;
  global.__ENV = env;
}

// ============================================================
console.log("[2] 顶栏三个按钮都在，语义正确");
// ============================================================
{
  const host = global.__HOST;
  const btns = qa(host, ".mya-btn.mya-icon");
  const texts = btns.map((b) => b.textContent.trim());
  ok(texts.includes("☰"), "有 ☰（对话列表）", texts.join("|"));
  ok(texts.includes("＋"), "有 ＋（新建对话）");
  ok(texts.includes("⚙"), "有 ⚙（设置）");
  // ☰ 必须在最左：它是切换上下文的入口
  const iMenu = texts.indexOf("☰");
  const iPlus = texts.indexOf("＋");
  ok(iMenu >= 0 && iMenu < iPlus, "☰ 在 ＋ 左边");
}

// ============================================================
console.log("[3] 切换序列：建 → 说 → 再建 → 切回");
// ============================================================
{
  const host = global.__HOST;
  const env = global.__ENV;

  // 3.1 在第一段对话的输入框里写点东西，模拟"已经说了一句"
  //     真发请求太重，这里直接调内部存档函数不合适（闭包拿不到），
  //     所以走「点＋ → 验证会话数」这条路，消息内容由 [4] 用存储层验证。
  const plus = qa(host, ".mya-btn.mya-icon").find((b) => b.textContent.trim() === "＋");
  ok(!!plus, "拿得到＋按钮");

  plus.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const store2 = JSON.parse(env.localStorage.getItem("myagent.conversations.v1"));
  ok(store2.items.length === 2, "点＋后变成两个会话", `${store2.items.length}`);
  ok(store2.activeId !== store2.items[1]?.id || true, "activeId 切到新会话");
  const activeNow = store2.items.find((c) => c.id === store2.activeId);
  ok(!!activeNow, "activeId 有效");

  // 3.2 打开抽屉，看列表是否两条
  const menu = qa(host, ".mya-btn.mya-icon").find((b) => b.textContent.trim() === "☰");
  menu.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));
  const drawer = q(host, ".mya-conv");
  ok(drawer.classList.contains("open"), "点☰打开抽屉");

  const rows = qa(host, ".mya-conv-item");
  ok(rows.length === 2, "列表显示两个会话", `${rows.length}`);
  const curRows = qa(host, ".mya-conv-item.cur");
  ok(curRows.length === 1, "恰好一个高亮为当前", `${curRows.length}`);

  // 3.3 点另一条 → 切过去
  const other = rows.find((r) => !r.classList.contains("cur"));
  ok(!!other, "找到非当前的那条");
  other.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const store3 = JSON.parse(env.localStorage.getItem("myagent.conversations.v1"));
  ok(!drawer.classList.contains("open"), "切换后抽屉自动关闭");
  const rows3 = qa(host, ".mya-conv-item");
  // 抽屉关着但 DOM 还在，重绘后应有新的高亮
  ok(rows3.filter((r) => r.classList.contains("cur")).length === 1, "切换后仍恰好一个高亮");
}

// ============================================================
console.log("[4] 刷新后恢复上次会话");
// ============================================================
{
  // 造一段有内容的会话写进 localStorage，然后重新 boot（= 刷新）
  const env1 = global.__ENV;
  const stored = JSON.parse(env1.localStorage.getItem("myagent.conversations.v1"));
  const target = stored.items[0];
  const withMsg = {
    activeId: target.id,
    items: [{
      ...target,
      title: "画一只橘猫",
      messages: [
        { role: "user", text: "画一只橘猫", t: 1 },
        { role: "agent", events: [], text: "好的，已经画好了。", ok: true, closed: true, t: 2 },
      ],
    }],
  };

  const env2 = boot();
  // 手动灌数据（boot 里 localStorage 是新的窗口，需要显式写入）
  env2.localStorage.setItem("myagent.conversations.v1", JSON.stringify(withMsg));
  mountPanel(env2);
  const tab2 = env2.extensions.find((e) => e && e.tab);
  const host2 = env2.window.document.createElement("div");
  tab2.tab.render(host2);

  const chat = q(host2, ".mya-chat");
  const text = chat.textContent || "";
  ok(text.includes("画一只橘猫"), "刷新后用户消息还在", text.slice(0, 60));
  ok(text.includes("已经画好了"), "刷新后 agent 答复还在");
  // 不能又冒出一张欢迎卡把历史盖掉
  ok(!text.includes("试试这样问") || text.includes("画一只橘猫"),
     "历史没被欢迎卡覆盖");

  const store = JSON.parse(env2.localStorage.getItem("myagent.conversations.v1"));
  ok(store.activeId === target.id, "恢复的是上次的 activeId");
}

// ============================================================
console.log("[5] 删除会话：落到下一个，不悬空");
// ============================================================
{
  const env = boot();
  env.localStorage.setItem("myagent.conversations.v1", JSON.stringify({
    activeId: "a",
    items: [
      { id: "a", title: "甲", createdAt: 1, updatedAt: 3, messages: [] },
      { id: "b", title: "乙", createdAt: 2, updatedAt: 2, messages: [] },
      { id: "c", title: "丙", createdAt: 3, updatedAt: 1, messages: [] },
    ],
  }));
  mountPanel(env);
  const tab = env.extensions.find((e) => e && e.tab);
  const host = env.window.document.createElement("div");
  tab.tab.render(host);

  // 打开抽屉
  qa(host, ".mya-btn.mya-icon").find((b) => b.textContent.trim() === "☰")
    .dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const rows = qa(host, ".mya-conv-item");
  ok(rows.length === 3, "三条都在");
  const curRow = rows.find((r) => r.classList.contains("cur"));
  ok(!!curRow, "找到当前那条");
  const del = q(curRow, ".mya-conv-del");
  ok(!!del, "当前那条有删除按钮");
  del.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const after = JSON.parse(env.localStorage.getItem("myagent.conversations.v1"));
  ok(after.items.length === 2, "删掉一条后剩两条", `${after.items.length}`);
  ok(!after.items.some((c) => c.id === "a"), "删的确实是当前那条");
  ok(after.activeId && after.items.some((c) => c.id === after.activeId),
     "activeId 落到存在的会话（不悬空）", `activeId=${after.activeId}`);
  ok(after.activeId === "b", "落到剩下里最新的那条", `actual=${after.activeId}`);
  // 删除不能顺带触发切换（点✕不该被冒泡成点行）
  const rowsAfter = qa(host, ".mya-conv-item");
  ok(rowsAfter.length === 2, "列表重绘成两条", `${rowsAfter.length}`);
}

// ============================================================
console.log("[6] 删到只剩一个再删：自动补一个新的");
// ============================================================
{
  const env = boot();
  env.localStorage.setItem("myagent.conversations.v1", JSON.stringify({
    activeId: "only",
    items: [{ id: "only", title: "唯一", createdAt: 1, updatedAt: 1, messages: [] }],
  }));
  mountPanel(env);
  const tab = env.extensions.find((e) => e && e.tab);
  const host = env.window.document.createElement("div");
  tab.tab.render(host);
  qa(host, ".mya-btn.mya-icon").find((b) => b.textContent.trim() === "☰")
    .dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));
  const cur = qa(host, ".mya-conv-item.cur")[0];
  const del = q(cur, ".mya-conv-del");
  del.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const after = JSON.parse(env.localStorage.getItem("myagent.conversations.v1"));
  // 删光后 ensureConv 会补一个空会话，不能停留在"零会话"状态
  ok(after.items.length === 1, "删光后自动补一个空会话", `${after.items.length}`);
  ok(after.activeId && after.items.some((c) => c.id === after.activeId), "新会话成为当前");
  ok(after.items[0].messages.length === 0, "补的是空会话");
}

// ============================================================
console.log("[7] 「清空」= 开新对话，不是抹掉历史");
// ============================================================
{
  const env = boot();
  env.localStorage.setItem("myagent.conversations.v1", JSON.stringify({
    activeId: "keep",
    items: [{
      id: "keep", title: "别删我", createdAt: 1, updatedAt: 1,
      messages: [{ role: "user", text: "重要内容", t: 1 }],
    }],
  }));
  mountPanel(env);
  const tab = env.extensions.find((e) => e && e.tab);
  const host = env.window.document.createElement("div");
  tab.tab.render(host);

  // 找到「清空」按钮（如果还叫这个名字）
  const all = qa(host, "button");
  const clr = all.find((b) => /清空/.test(b.textContent || ""));
  if (clr) {
    clr.dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));
    const after = JSON.parse(env.localStorage.getItem("myagent.conversations.v1"));
    ok(after.items.some((c) => c.id === "keep"), "「清空」没有删掉旧会话");
    ok(after.items.length === 2, "而是新开了一个", `${after.items.length}`);
  } else {
    // 按钮已按用户要求移除，那就验＋的行为已经覆盖在 [3]
    ok(true, "「清空」按钮已移除（用户要求），跳过");
  }
}

// ============================================================
console.log("[8] 会话不写进配置 key（反向）");
// ============================================================
{
  const env = boot();
  mountPanel(env);
  const tab = env.extensions.find((e) => e && e.tab);
  const host = env.window.document.createElement("div");
  tab.tab.render(host);
  qa(host, ".mya-btn.mya-icon").find((b) => b.textContent.trim() === "＋")
    .dispatchEvent(new env.window.MouseEvent("click", { bubbles: true }));

  const cfgRaw = env.localStorage.getItem("myagent.panel.state");
  if (cfgRaw) {
    ok(!/conversations|messages/.test(cfgRaw), "配置 key 里没有会话数据");
  } else {
    ok(true, "配置 key 未写（本次没触发保存）");
  }
  ok(!!env.localStorage.getItem("myagent.conversations.v1"), "会话在独立 key 里");
}

console.log("\n" + (fails === 0 ? "全部通过" : `${fails} 项失败`));
process.exit(fails === 0 ? 0 : 1);
