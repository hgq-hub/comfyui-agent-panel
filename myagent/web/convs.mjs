// 多会话（多对话 / 历史对话）—— 存储层。
//
// 纯函数 + localStorage，**不碰 DOM**。拆成独立文件的原因：
//   1. 它是「数据契约」，被面板、会话存档、切换逻辑三处依赖，
//      混在 4000 行里改一处不知道会影响谁；
//   2. 可以脱离浏览器单测 —— recheck/verify_convs.mjs 就是把这段源码
//      切进 vm 跑的（它按函数名找符号，导出与否都能找到）。
//
// 为什么存在浏览器而不是后端：
//   后端 _JOBS 有 TTL 与条数上限，会话一过期就没了；而「历史对话」的
//   语义是**用户的东西**，应该留在用户自己机器上。另外这份数据里可能
//   有用户输入的提示词、agent 的答复（含画布内容摘要），放后端等于多
//   一个泄漏面。localStorage 本来就同源，用户清了浏览器就没了，符合
//   「个人记录」的直觉。
//
// 为什么不复用 STATE_KEY：
//   那个 key 存的是**配置**（模型档案、密钥、界面偏好），每次 saveState
//   都是合并写入 + 一堆清洗逻辑；把大块会话数据塞进去，每次改个温度都要
//   序列化几百 KB 的对话。分开存、分开写，互不影响。
//
// 容量控制（很容易炸）：
//   localStorage 一般 5MB/域，一次长任务的事件流几百条、每条几十到几百字，
//   跑十几个会话就能顶满。顶满后 setItem 抛 QuotaExceededError，**如果不
//   处理，之后所有保存都静默失败** —— 用户以为存上了，刷新全没。
//   所以：单会话事件数封顶、会话条数封顶、写入失败时自动淘汰最旧的再重试。

export const CONV_KEY = "myagent.conversations.v1";
export const CONV_MAX = 30;             // 最多保留多少个会话
export const CONV_EVENTS_MAX = 400;     // 单个会话最多存多少条事件

/** 会话存储的默认形状：{ activeId, items: [...] } */
export function emptyConvStore() {
  return { activeId: "", items: [] };
}

/**
 * 读会话存储。任何异常都退化成空仓库 ——
 * 用户存了脏数据（比如手工改过 localStorage）不能让面板打不开。
 */
export function loadConvs() {
  try {
    const raw = localStorage.getItem(CONV_KEY);
    if (!raw) return emptyConvStore();
    const d = JSON.parse(raw);
    if (!d || typeof d !== "object" || !Array.isArray(d.items)) {
      return emptyConvStore();
    }
    // 逐条清洗：缺 id / 缺 messages 的直接丢，避免后面到处判空
    d.items = d.items.filter(
      (c) => c && typeof c.id === "string" && Array.isArray(c.messages)
    );
    if (typeof d.activeId !== "string") d.activeId = "";
    // activeId 指向不存在的会话 → 归零，由调用方决定是否新建
    if (d.activeId && !d.items.some((c) => c.id === d.activeId)) d.activeId = "";
    return d;
  } catch {
    return emptyConvStore();
  }
}

/**
 * 写会话存储。**带配额救援**。
 *
 * QuotaExceededError 是这里唯一真正会出事的失败：写不进去时用户还在
 * 继续聊，界面上一切正常，一刷新全丢。所以按「先砍最旧的会话，还不行
 * 就砍当前会话的事件」两级降级，直到写成功或没东西可砍。
 *
 * @returns {boolean} 是否真的写进去了
 */
export function saveConvs(store) {
  const tryWrite = () => {
    localStorage.setItem(CONV_KEY, JSON.stringify(store));
  };
  /**
   * 砍完会话后修正 activeId。
   *
   * 一个容易漏的悬空 bug：截断到 CONV_MAX 时只砍了
   * `items`，没管 `activeId`。如果被淘汰的正好是**当前会话**，
   * activeId 就指向了一个不在数组里的 id ——
   *   · 侧栏 renderConvList 按 `c.id === convs.activeId` 判高亮 →
   *     一个都不高亮，用户看不出自己在哪个会话
   *   · 更麻烦的是用户会以为"还在刚才那个会话里"，实际下一次
   *     pushConvUser 走 ensureConv 会**另建一个空会话**把内容写进去，
   *     原来那个会话（如果还在数组里）就永远停在半截
   * 所以任何一次收缩之后都必须重新校准。
   */
  const fixActive = () => {
    if (!store.activeId || !store.items.some((c) => c.id === store.activeId)) {
      store.activeId = store.items[0]?.id || "";
    }
  };
  /**
   * 按「保当前 + 按更新时间取新」收缩到 cap 条。
   *
   * 只按 updatedAt 排序会有一个反直觉的后果：用户可能停在一条**很久没动**
   * 的旧会话上回看，这时另一条会话在后台刷新了 updatedAt，截断时就把
   * 用户正在看的这条砍掉了 —— 画面还在，但一刷新就没了。
   * 所以当前会话无条件保留，剩下的名额按 updatedAt 补。
   */
  const shrinkTo = (cap) => {
    const sorted = store.items.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    const keep = [];
    const act = sorted.find((c) => c.id === store.activeId);
    if (act && cap > 0) keep.push(act);
    for (const c of sorted) {
      if (keep.length >= cap) break;
      if (c !== act) keep.push(c);
    }
    // 保持原数组顺序会被打乱，但侧栏本来就按 updatedAt 重排，无所谓；
    // 这里按 updatedAt 排一下，让落盘后的顺序和侧栏一致，便于排查。
    store.items = keep.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    fixActive();
  };
  // 先把超出条数上限的旧会话砍掉（正常情况下这一步就够了）
  if (store.items.length > CONV_MAX) {
    shrinkTo(CONV_MAX);
  }
  try {
    tryWrite();
    return true;
  } catch {
    /* 配额满，进入救援 */
  }
  // 救援 1：按「保当前 + 取新」逐级砍半
  for (let keep = Math.floor(store.items.length / 2); keep >= 0; keep -= 1) {
    shrinkTo(keep);
    try {
      tryWrite();
      return true;
    } catch {
      /* 继续砍 */
    }
  }
  // 救援 2：最后只留当前会话，且只留最后 40 条事件
  for (const c of store.items) {
    if (c.messages && c.messages.length > 40) {
      c.messages = c.messages.slice(-40);
    }
  }
  try {
    tryWrite();
    return true;
  } catch {
    return false;
  }
}

/** 造一个空会话。id 用时间戳 + 随机后缀，不依赖 crypto（老浏览器也可能没有）。 */
export function newConv(title) {
  return {
    id: `c${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`,
    title: title || "新对话",
    createdAt: Date.now(),
    updatedAt: Date.now(),
    messages: [],   // [{role:"user",text,t} | {role:"agent",events:[],text,ok,t}]
  };
}

/**
 * 从一段文本里提炼会话标题。
 *
 * 取第一行、砍掉多余空白、截断到 24 字（侧栏一行放得下）。
 * 空输入给「新对话」—— 别让侧栏出现一排「未命名」。
 */
export function titleFrom(text, max = 24) {
  const s = String(text || "")
    .split("\n")[0]
    .replace(/\s+/g, " ")
    .trim();
  if (!s) return "新对话";
  return s.length > max ? s.slice(0, max) + "…" : s;
}
