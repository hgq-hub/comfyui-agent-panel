// 多对话 / 历史对话的**逻辑**校验（不是静态 grep）。
//
// 为什么需要这个：verify_ui.mjs 只能证明「代码里有这段字」，证明不了
// 「这段代码真的能跑对」。会话存储这一层有三个只有真跑才暴露的坑：
//
//   1) 配额救援是死循环还是真能收敛？
//      saveConvs 里那层 for (keep = len/2; keep >= 0; keep--) 如果写错，
//      要么一直抛、要么把 activeId 指向已删会话 → 侧栏点不动。
//
//   2) activeId 会不会悬空？
//      删掉当前会话 / 救援砍掉当前会话后，activeId 必须落到一个**存在**的
//      会话上，否则刷新后 ensureConv 找不到 → 每次开面板都新建一个空会话，
//      用户的记录看起来"全没了"。
//
//   3) 事件封顶是丢头还是丢尾？
//      必须丢头保尾 —— 越靠后越接近结论。
//
// 做法：把 myagent.js 里 `// ---------- 多会话 ----------` 到
// `// ---------- 多模型配置 ----------` 这一段原样切出来 eval，
// 给它一个假 localStorage（可注入配额上限），然后按真实调用序列跑。
import fs from "fs";
import vm from "vm";

const src = fs.readFileSync("myagent/web/myagent.js", "utf8");

// ---- 会话存储层独立成 web/convs.mjs ----
//
// 原来是从 myagent.js 里按 `// ---------- 多会话 ----------` 到
// `// ---------- 多模型配置 ----------` 切片。拆出去之后直接读那个文件，
// 并且**剥掉 export 关键字** —— 它是 ESM 语法，vm 当普通脚本跑会报错。
let chunk;
try {
  chunk = fs.readFileSync("myagent/web/convs.mjs", "utf8")
    .replace(/^export /gm, "");
} catch {
  console.log("FAIL 读不到 myagent/web/convs.mjs（会话存储层被挪走了？）");
  process.exit(1);
}

let fails = 0;
const ok = (cond, msg, detail) => {
  if (cond) console.log("  OK   " + msg);
  else {
    console.log("  FAIL " + msg + (detail ? `  [${detail}]` : ""));
    fails++;
  }
};

// ---- 假 localStorage：可设字节上限，超了抛 QuotaExceededError ----
function makeStorage(quotaBytes = Infinity) {
  const map = new Map();
  return {
    _map: map,
    quotaBytes,
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      const s = String(v);
      // 粗略按 UTF-16 两字节计
      if (s.length * 2 > this.quotaBytes) {
        const e = new Error("quota exceeded");
        e.name = "QuotaExceededError";
        throw e;
      }
      map.set(k, s);
    },
    removeItem(k) {
      map.delete(k);
    },
    clear() {
      map.clear();
    },
    get size() {
      let n = 0;
      for (const v of map.values()) n += v.length * 2;
      return n;
    },
  };
}

/** 在沙箱里求值会话存储层，返回它导出的符号 */
function loadStore(storage) {
  const ctx = vm.createContext({ localStorage: storage, Date, Math, JSON, String, Array, Object, Number, console });
  const code = chunk + "\n;({ emptyConvStore, loadConvs, saveConvs, newConv, titleFrom, CONV_KEY, CONV_MAX, CONV_EVENTS_MAX })";
  return vm.runInContext(code, ctx, { filename: "conv-store.js" });
}

// ============================================================
console.log("[1] 常量与默认形状");
// ============================================================
{
  const S = loadStore(makeStorage());
  ok(S.CONV_KEY === "myagent.conversations.v1", "会话 key 独立于配置 key", S.CONV_KEY);
  ok(S.CONV_MAX > 0 && S.CONV_MAX <= 100, `会话上限合理 (${S.CONV_MAX})`);
  ok(S.CONV_EVENTS_MAX > 0 && S.CONV_EVENTS_MAX <= 1000, `事件上限合理 (${S.CONV_EVENTS_MAX})`);
  const e = S.emptyConvStore();
  ok(e.activeId === "" && Array.isArray(e.items) && e.items.length === 0, "空仓库形状正确");
}

// ============================================================
console.log("[2] 脏数据不能让面板打不开");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);

  // 2.1 完全没存过
  st.clear();
  ok(S.loadConvs().items.length === 0, "没存过 → 空仓库");

  // 2.2 不是 JSON
  st.clear(); st.setItem(S.CONV_KEY, "{{{ 这不是 json");
  ok(S.loadConvs().items.length === 0, "坏 JSON → 空仓库（不抛错）");

  // 2.3 是 JSON 但形状不对
  st.clear(); st.setItem(S.CONV_KEY, JSON.stringify([1, 2, 3]));
  ok(S.loadConvs().items.length === 0, "数组而非对象 → 空仓库");

  // 2.4 items 不是数组
  st.clear(); st.setItem(S.CONV_KEY, JSON.stringify({ activeId: "x", items: "nope" }));
  ok(S.loadConvs().items.length === 0, "items 不是数组 → 空仓库");

  // 2.5 items 里混着坏条目 —— 干净的必须留下
  st.clear();
  st.setItem(S.CONV_KEY, JSON.stringify({
    activeId: "a",
    items: [
      { id: "a", title: "好的", messages: [], updatedAt: 1 },
      { id: 123, messages: [] },              // id 不是字符串
      { title: "没有 id", messages: [] },      // 缺 id
      { id: "b" },                             // 缺 messages
      null,                                    // 空
    ],
  }));
  const d5 = S.loadConvs();
  ok(d5.items.length === 1 && d5.items[0].id === "a", "逐条清洗：只留下合法会话", `留下 ${d5.items.length} 个`);
  ok(d5.activeId === "a", "activeId 指向存在的会话时保留");

  // 2.6 activeId 指向已不存在的会话 → 必须归零
  st.clear();
  st.setItem(S.CONV_KEY, JSON.stringify({
    activeId: "ghost",
    items: [{ id: "a", title: "t", messages: [], updatedAt: 1 }],
  }));
  ok(S.loadConvs().activeId === "", "activeId 指向不存在的会话时归零（否则开面板永远空白）");

  // 2.7 activeId 不是字符串
  st.clear();
  st.setItem(S.CONV_KEY, JSON.stringify({ activeId: 42, items: [] }));
  ok(S.loadConvs().activeId === "", "activeId 非字符串时归零");
}

// ============================================================
console.log("[3] 正常读写");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);
  const c = S.newConv();
  ok(typeof c.id === "string" && c.id.length > 4, "newConv 生成 id", c.id);
  ok(c.title === "新对话", "默认标题是「新对话」");
  ok(Array.isArray(c.messages) && c.messages.length === 0, "messages 初始为空数组");
  ok(typeof c.createdAt === "number" && typeof c.updatedAt === "number", "带时间戳");

  // id 不能碰撞（用户会连点几次「＋」）
  const ids = new Set();
  for (let i = 0; i < 200; i++) ids.add(S.newConv().id);
  ok(ids.size === 200, "连续新建 200 个 id 不碰撞", `去重后 ${ids.size}`);

  const store = S.emptyConvStore();
  store.items.push(c);
  store.activeId = c.id;
  ok(S.saveConvs(store) === true, "写入成功返回 true");
  const back = S.loadConvs();
  ok(back.items.length === 1 && back.activeId === c.id, "读回来一致");
}

// ============================================================
console.log("[4] 会话条数封顶");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);
  const store = S.emptyConvStore();
  // 造 CONV_MAX + 10 个，updatedAt 递增 → 最老的是第一个
  for (let i = 0; i < S.CONV_MAX + 10; i++) {
    const c = S.newConv("会话" + i);
    c.id = "c" + i;
    c.updatedAt = 1000 + i;
    store.items.push(c);
  }
  store.activeId = "c0";           // 故意把 activeId 指向**最老**的那个
  S.saveConvs(store);
  const d = S.loadConvs();
  ok(d.items.length === S.CONV_MAX, `写入后截断到 CONV_MAX（${d.items.length}）`);
  // ★ 这条是悬空 bug 的回归断言：
  //   旧实现只砍 items 不管 activeId → activeId 指向已不存在的会话 →
  //   侧栏一个都不高亮，且下一次说话会另建空会话把内容写到别处去。
  ok(d.activeId && d.items.some((c) => c.id === d.activeId),
     "activeId 永远指向存在的会话（不悬空）", `activeId=${d.activeId}`);
  // 当前会话哪怕是最老的也要保住：用户可能正在里面回看
  ok(d.items.some((c) => c.id === "c0"), "当前会话被无条件保留（哪怕它最老）");
  ok(d.items.some((c) => c.id === "c" + (S.CONV_MAX + 9)), "最新的也保留");
  ok(!d.items.some((c) => c.id === "c1"), "中间最老的被淘汰", "c1 应被淘汰");
}

// ============================================================
console.log("[5] 配额满时必须救援，不能静默失败");
// ============================================================
{
  // 给一个很小的额度：装不下全部，但装得下几个
  const st = makeStorage(4000);
  const S = loadStore(st);
  const store = S.emptyConvStore();
  for (let i = 0; i < 20; i++) {
    const c = S.newConv("会话" + i);
    c.id = "c" + i;
    c.updatedAt = 1000 + i;
    // 每个塞点消息，撑大体积
    for (let j = 0; j < 5; j++) {
      c.messages.push({ role: "user", text: "x".repeat(120), t: 1 });
    }
    store.items.push(c);
  }
  store.activeId = "c19";       // 当前会话是最新的
  const ret = S.saveConvs(store);
  ok(ret === true, "配额不足时靠降级仍能写成功（不是直接放弃）");
  const d = S.loadConvs();
  ok(d.items.length > 0 && d.items.length < 20, `确实砍掉了一部分 (${d.items.length}/20)`);
  ok(d.items.some((c) => c.id === "c19"), "最新（当前）会话被保住");
  ok(d.activeId === "c19", "activeId 仍然指向当前会话");
  ok(st.size <= 4000, `落盘体积在配额内 (${st.size}B)`);

  // 5.2 配额小到连一个都装不下 → 必须返回 false，不能假装成功
  const st2 = makeStorage(50);
  const S2 = loadStore(st2);
  const s2 = S2.emptyConvStore();
  const big = S2.newConv();
  big.messages.push({ role: "user", text: "y".repeat(500), t: 1 });
  s2.items.push(big);
  s2.activeId = big.id;
  const ret2 = S2.saveConvs(s2);
  ok(ret2 === false, "彻底写不进时返回 false（调用方能感知，不静默）");
  ok(st2.getItem(S2.CONV_KEY) === null, "返回 false 时确实没写入（不是写了一半）");
}

// ============================================================
console.log("[6] 事件封顶：丢头保尾");
// ============================================================
{
  // 模拟 pushConvEvent 的裁剪逻辑（与源码同一表达式）
  const st = makeStorage();
  const S = loadStore(st);
  ok(/\.splice\(0, m\.events\.length - CONV_EVENTS_MAX\)/.test(src),
     "源码用的是 splice(0, len - MAX) 丢头保尾");
  // 用等价逻辑验一遍语义
  const arr = [];
  for (let i = 1; i <= 500; i++) {
    arr.push({ seq: i });
    if (arr.length > S.CONV_EVENTS_MAX) {
      arr.splice(0, arr.length - S.CONV_EVENTS_MAX);
    }
  }
  ok(arr.length === S.CONV_EVENTS_MAX, `封顶到 ${S.CONV_EVENTS_MAX}`);
  ok(arr[0].seq === 500 - S.CONV_EVENTS_MAX + 1, "保留的是**后面**的（接近结论）", `首条 seq=${arr[0].seq}`);
  ok(arr[arr.length - 1].seq === 500, "最后一条是刚推的", `末条 seq=${arr[arr.length - 1].seq}`);
}

// ============================================================
console.log("[7] titleFrom：侧栏一行放得下");
// ============================================================
{
  const S = loadStore(makeStorage());
  ok(S.titleFrom("") === "新对话", "空文本 → 新对话");
  ok(S.titleFrom("   \n\n  ") === "新对话", "纯空白 → 新对话");
  ok(S.titleFrom("第一行\n第二行") === "第一行", "只取第一行");
  ok(S.titleFrom("  多余   空白  ") === "多余 空白", "压缩连续空白");
  const long = "字".repeat(100);
  const t = S.titleFrom(long);
  ok(t.length === 25 && t.endsWith("…"), "超长截断到 24 字 + 省略号", `len=${t.length}`);
  ok(S.titleFrom("短标题").length === 3, "短标题不截断");
}

// ============================================================
console.log("[8] 存取往返：事件与答复都得活下来");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);
  const store = S.emptyConvStore();
  const c = S.newConv("往返测试");
  c.id = "rt";
  c.messages.push({ role: "user", text: "画一只猫", t: 1 });
  c.messages.push({
    role: "agent",
    events: [
      { seq: 1, type: "tool", name: "build_graph" },
      { type: "exec", text: "本地事件（无 seq）" },     // 无 seq 的本地事件
      { seq: 2, type: "done" },
    ],
    text: "画好了",
    ok: true,
    closed: true,
    t: 2,
  });
  store.items.push(c);
  store.activeId = "rt";
  S.saveConvs(store);

  const back = S.loadConvs();
  const bc = back.items[0];
  ok(bc.messages.length === 2, "两条消息都在");
  ok(bc.messages[0].role === "user" && bc.messages[0].text === "画一只猫", "用户消息完整");
  ok(bc.messages[1].events.length === 3, "事件数完整");
  ok(bc.messages[1].events[1].type === "exec" && bc.messages[1].events[1].seq === undefined,
     "无 seq 的本地事件原样保留（不能被序列化丢掉）");
  ok(bc.messages[1].text === "画好了" && bc.messages[1].closed === true, "答复与封口标记都在");
}

// ============================================================
console.log("[9] 切换/删除后的落点（模拟 switchConv / deleteConv 的存储部分）");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);
  const store = S.emptyConvStore();
  for (const id of ["a", "b", "c"]) {
    const c = S.newConv(id);
    c.id = id;
    c.updatedAt = id.charCodeAt(0);
    store.items.push(c);
  }
  store.activeId = "b";
  S.saveConvs(store);
  ok(S.loadConvs().activeId === "b", "初始 activeId=b");

  // 删除当前会话 b → 源码逻辑：activeId = 剩余第一个
  const s = S.loadConvs();
  s.items.splice(s.items.findIndex((c) => c.id === "b"), 1);
  s.activeId = s.items[0]?.id || "";
  S.saveConvs(s);
  const d = S.loadConvs();
  ok(d.items.length === 2, "删掉一个后剩两个");
  ok(d.activeId === "a", "删当前会话后落到下一个", `activeId=${d.activeId}`);
  ok(d.items.some((c) => c.id === d.activeId), "落点确实存在");

  // 删光 → activeId 归零，下次 ensureConv 会新建
  const s2 = S.loadConvs();
  s2.items = [];
  s2.activeId = s2.items[0]?.id || "";
  S.saveConvs(s2);
  ok(S.loadConvs().activeId === "", "删光后 activeId 为空（交给 ensureConv 新建）");
}

// ============================================================
console.log("[10] 与配置存储互不干扰");
// ============================================================
{
  const st = makeStorage();
  const S = loadStore(st);
  // 模拟配置先写进去
  st.setItem("myagent.panel.state", JSON.stringify({ model: "x", temperature: 0.7 }));

  const store = S.emptyConvStore();
  const c = S.newConv("a");
  store.items.push(c);
  store.activeId = c.id;
  S.saveConvs(store);

  // 配置没被动
  const cfg = JSON.parse(st.getItem("myagent.panel.state"));
  ok(cfg.model === "x" && cfg.temperature === 0.7, "写会话不影响配置 key");
  // 会话里也没有配置字段
  const conv = JSON.parse(st.getItem(S.CONV_KEY));
  ok(!("model" in conv) && !("temperature" in conv), "会话里不掺配置字段");

  // 反过来：写配置不影响会话
  st.setItem("myagent.panel.state", JSON.stringify({ model: "y" }));
  ok(S.loadConvs().items.length === 1, "写配置不影响会话");
}

console.log("\n" + (fails === 0 ? "全部通过" : `${fails} 项失败`));
process.exit(fails === 0 ? 0 : 1);
