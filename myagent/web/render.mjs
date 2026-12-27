// 纯渲染工具：DOM 元素构造 + Markdown 轻量渲染。
//
// 拆出来的原因：这两块是**纯函数**（只依赖 document，不碰面板状态），
// 可以被任意地方复用，也方便单独验证。而且 myagent.js 里剩下的
// 「面板逻辑」和「渲染实现」混在一起时，改样式相关的东西要翻很久。
//
// 为什么自己写 Markdown 而不用库：
//   1. ComfyUI 前端没有打包器，不能 import npm 包；
//   2. 动态 import 远程 CDN 会在离线/内网环境直接失效，而 ComfyUI 大量
//      跑在本地断网机器上；
//   3. 模型输出只需要一小撮语法（标题/列表/代码/粗体/表格），
//      完整 CommonMark 是过度设计。
//
// 安全：**全程走 textContent 建节点，绝不拼 innerHTML**。
//   模型输出是不可信文本（它可能复述用户粘贴的内容），拼 HTML 等于开 XSS。
//   下面每个函数都只用 el() 造节点、用 textContent 写文字。

export function el(tag, attrs = {}, children = []) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v);
  }
  for (const c of [].concat(children)) {
    if (c) n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return n;
}

// ---------- Markdown 轻量渲染 ----------
//
// 为什么自己写而不用库：
//   1. ComfyUI 前端没有打包器，不能 import npm 包；
//   2. 动态 import 远程 CDN 会在离线/内网环境直接失效，而 ComfyUI 大量
//      跑在本地断网机器上；
//   3. 模型输出只需要一小撮语法（标题/列表/代码/粗体/表格），
//      完整 CommonMark 是过度设计。
//
// 安全：**全程走 textContent 建节点，绝不拼 innerHTML**。
//   模型输出是不可信文本（它可能复述用户粘贴的内容），拼 HTML 等于开 XSS。
//   下面每个函数都只用 el() 造节点、用 textContent 写文字。

/** 行内：`code` / **bold** / *italic* / [text](url)。
 *  返回节点数组，由调用方 append 到目标元素。 */
export function renderInline(text) {
  const out = [];
  const src = String(text ?? "");
  // 一次扫描，按标记切分。正则按「最左最优先」排列，
  // 避免 ** 被单个 * 先吃掉（这是手写解析最常翻车的地方）。
  const re = /(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*]+\*)|(\[[^\]]+\]\([^)]+\))/g;
  let last = 0;
  let m;
  while ((m = re.exec(src)) !== null) {
    if (m.index > last) out.push(document.createTextNode(src.slice(last, m.index)));
    const tok = m[0];
    if (m[1]) {
      out.push(el("code", { text: tok.slice(1, -1) }));
    } else if (m[2]) {
      out.push(el("strong", { text: tok.slice(2, -2) }));
    } else if (m[3]) {
      out.push(el("em", { text: tok.slice(1, -1) }));
    } else if (m[4]) {
      const mm = tok.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      const label = mm ? mm[1] : tok;
      const href = mm ? mm[2] : "";
      // 只允许 http(s) / 相对路径，挡掉 javascript: 这类伪协议
      const safe = /^(https?:\/\/|\/|#|\.)/i.test(href);
      out.push(safe
        ? el("a", { href, target: "_blank", rel: "noopener noreferrer", text: label })
        : document.createTextNode(label));
    }
    last = m.index + tok.length;
  }
  if (last < src.length) out.push(document.createTextNode(src.slice(last)));
  return out;
}

/** 判断一行是不是表格分隔行（|---|:--:|） */
function isTableSep(line) {
  return /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(line) && /-/.test(line);
}

/** 把一行表格拆成单元格 */
function splitRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

/**
 * 主渲染器：把 markdown 文本转成 DOM 节点。
 * @param {string} md 模型输出的原始文本
 * @returns {HTMLElement} .mya-out 容器
 */
export function renderMarkdown(md) {
  const root = el("div", { class: "mya-out" });
  const lines = String(md ?? "").replace(/\r\n?/g, "\n").split("\n");

  let i = 0;
  // 当前打开的列表节点。用栈是因为模型常输出嵌套列表，
  // 而纯文本解析拿不到「缩进层级」以外的线索，靠缩进量推断。
  let listStack = [];   // [{node, indent}]

  const closeLists = (toIndent = -1) => {
    while (listStack.length && listStack[listStack.length - 1].indent > toIndent) {
      listStack.pop();
    }
  };

  while (i < lines.length) {
    const raw = lines[i];
    const line = raw.replace(/\s+$/, "");

    // ---- 代码块 ----
    if (/^\s*```/.test(line)) {
      closeLists(-1);
      const lang = line.replace(/^\s*```/, "").trim();
      const buf = [];
      i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) {
        buf.push(lines[i]);
        i++;
      }
      i++; // 跳过结束围栏
      const pre = el("pre", {});
      const codeEl = el("code", { text: buf.join("\n") });
      if (lang) codeEl.setAttribute("data-lang", lang);
      pre.appendChild(codeEl);
      root.appendChild(pre);
      continue;
    }

    // ---- 空行：结束当前列表 ----
    if (!line.trim()) {
      closeLists(-1);
      i++;
      continue;
    }

    // ---- 表格 ----
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      closeLists(-1);
      const head = splitRow(line);
      const tbl = el("table", {});
      const thead = el("thead", {});
      const htr = el("tr", {});
      for (const h of head) {
        const th = el("th", {});
        for (const n of renderInline(h)) th.appendChild(n);
        htr.appendChild(th);
      }
      thead.appendChild(htr);
      tbl.appendChild(thead);
      i += 2;   // 跳过表头 + 分隔行

      const tbody = el("tbody", {});
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        const cells = splitRow(lines[i]);
        const tr = el("tr", {});
        for (let c = 0; c < head.length; c++) {
          const td = el("td", {});
          for (const n of renderInline(cells[c] ?? "")) td.appendChild(n);
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
        i++;
      }
      tbl.appendChild(tbody);
      root.appendChild(tbl);
      continue;
    }

    // ---- 标题 ----
    const h = line.match(/^\s*(#{1,6})\s+(.*)$/);
    if (h) {
      closeLists(-1);
      const level = Math.min(h[1].length, 4);   // 侧边栏太窄，h5/h6 压成 h4
      const node = el("h" + level, {});
      for (const n of renderInline(h[2])) node.appendChild(n);
      root.appendChild(node);
      i++;
      continue;
    }

    // ---- 分隔线 ----
    if (/^\s*([-*_])\s*\1\s*\1[\s\1]*$/.test(line)) {
      closeLists(-1);
      root.appendChild(el("hr", {}));
      i++;
      continue;
    }

    // ---- 引用 ----
    if (/^\s*>\s?/.test(line)) {
      closeLists(-1);
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        buf.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      const bq = el("blockquote", {});
      for (const n of renderInline(buf.join("\n"))) bq.appendChild(n);
      root.appendChild(bq);
      continue;
    }

    // ---- 列表（有序 / 无序，支持缩进嵌套） ----
    const li = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (li) {
      const indent = li[1].length;
      const ordered = /\d/.test(li[2]);
      const tag = ordered ? "ol" : "ul";
      closeLists(indent);

      const top = listStack[listStack.length - 1];
      let parent;
      if (!top) {
        // 最外层：新建列表挂到 root
        const lst = el(tag, {});
        root.appendChild(lst);
        listStack.push({ node: lst, indent, tag, lastItem: null });
        parent = lst;
      } else if (top.indent === indent) {
        if (top.tag === tag) {
          parent = top.node;
        } else {
          // 同缩进但换了列表类型（模型常把 - 和 1. 混用）：
          // 开一个新列表挂在同一个父级下，但**不要**嵌进上一个 li ——
          // 那样会凭空多出一层缩进，编号也会错位。
          listStack.pop();
          const outer = listStack[listStack.length - 1];
          const host = outer ? (outer.lastItem || outer.node) : root;
          const lst = el(tag, {});
          host.appendChild(lst);
          listStack.push({ node: lst, indent, tag, lastItem: null });
          parent = lst;
        }
      } else {
        // 更深的缩进 → 嵌套。必须新建一个内层列表并挂到上一个 li 上，
        // 不能直接把 li 塞进 li（浏览器会当成两个平级项，缩进全丢）。
        const hostItem = top.lastItem;
        if (!hostItem) {
          // 上一层级还没有列表项，退化成同级
          parent = top.node;
        } else {
          const lst = el(tag, {});
          hostItem.appendChild(lst);
          listStack.push({ node: lst, indent, tag, lastItem: null });
          parent = lst;
        }
      }

      const item = el("li", {});
      for (const n of renderInline(li[3])) item.appendChild(n);
      parent.appendChild(item);
      const cur = listStack[listStack.length - 1];
      if (cur) cur.lastItem = item;
      i++;
      continue;
    }

    // ---- 普通段落：连续非空行合并成一段 ----
    closeLists(-1);
    const buf = [line];
    i++;
    while (i < lines.length) {
      const nxt = lines[i];
      if (!nxt.trim()) break;
      if (/^\s*(#{1,6}\s|```|>|\||([-*+]|\d+[.)])\s)/.test(nxt)) break;
      buf.push(nxt.replace(/\s+$/, ""));
      i++;
    }
    const p = el("p", {});
    for (const n of renderInline(buf.join(" "))) p.appendChild(n);
    root.appendChild(p);
  }

  // 空内容给个占位，避免出现一个空白框让人以为是渲染失败
  if (!root.childNodes.length) {
    root.appendChild(el("p", { text: String(md ?? "") }));
  }
  return root;
}
