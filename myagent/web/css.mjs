// 面板样式。故意单独一个文件：
//
// 1) 它是纯数据，没有任何逻辑，放哪儿都安全 —— 拆出来是低风险高收益；
// 2) 改样式是最高频的操作，混在 4000 行的 JS 里翻起来太痛苦；
// 3) 高度探针要从源码里抽这段 CSS，独立后抽取更稳。
//
// ⚠️ 扩展名必须是 .mjs 而不是 .js。
//    ComfyUI 的 /extensions 端点会对 WEB_DIRECTORY 递归 glob `**/*.js`，
//    并把每个命中文件当**独立扩展**注入页面执行。若这个文件叫 .js，
//    它会被单独加载一遍（此时 CSS 常量导出了但没人用），更糟的是任何
//    被拆出来的内部模块都会各自注册一次，面板出现 N 份。
//    .mjs 不在 glob 范围内，但 aiohttp 的静态路由照样能取到，
//    所以 import 完全正常。

export const CSS = `
/* 面板外壳。
   overflow:hidden 是关键：不设它，子元素撑大时面板会跟着长高，
   而面板是 height:100%，于是整个侧边栏被撑出滚动条、内容跑出屏幕。
   position:relative 给设置页的覆盖层做定位基准。 */
.mya-panel{position:relative;display:flex;flex-direction:column;gap:8px;
  padding:10px;height:100%;max-height:100%;min-height:0;box-sizing:border-box;
  overflow:hidden;font:13px/1.5 var(--comfy-font,system-ui,sans-serif);
  color:var(--fg-color,#ddd);}

.mya-row{display:flex;gap:6px;align-items:center;min-width:0;}
.mya-label{font-size:11px;opacity:.7;margin-bottom:2px;}
.mya-grow{flex:1 1 auto;min-width:0;}

.mya-input,.mya-textarea,.mya-select{width:100%;box-sizing:border-box;padding:6px 8px;
  border-radius:6px;border:1px solid var(--border-color,#444);
  background:var(--comfy-input-bg,#1a1a1a);color:var(--input-text,#ddd);
  font:inherit;outline:none;min-width:0;}
.mya-textarea{resize:vertical;min-height:64px;max-height:120px;}
.mya-input:focus,.mya-textarea:focus,.mya-select:focus{border-color:var(--p-primary-color,#4a9eff);}
.mya-input[type=number]{text-align:right;}

.mya-btn{flex:1;padding:7px 12px;border-radius:6px;border:1px solid var(--border-color,#444);
  background:var(--comfy-input-bg,#242424);color:var(--input-text,#ddd);cursor:pointer;
  font:inherit;white-space:nowrap;}
.mya-btn:hover:not(:disabled){background:var(--p-primary-color,#2a5d8f);border-color:transparent;color:#fff;}
.mya-btn:disabled{opacity:.45;cursor:not-allowed;}
.mya-btn.mya-primary{background:var(--p-primary-color,#2a6dbf);border-color:transparent;
  color:#fff;font-weight:600;flex:2;}
.mya-btn.mya-primary:hover:not(:disabled){filter:brightness(1.15);}
.mya-btn.mya-danger:hover:not(:disabled){background:#8b2c2c;}
.mya-btn.mya-icon{flex:0 0 auto;padding:4px 9px;line-height:1.2;}

/* 顶部标题栏：标题 + 配置摘要 + 状态 + 齿轮 */
.mya-head{display:flex;align-items:center;gap:6px;flex:0 0 auto;min-width:0;}
.mya-title{font-weight:600;font-size:13px;white-space:nowrap;}
.mya-cfgsum{flex:1 1 auto;min-width:0;font-size:10px;opacity:.55;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.mya-cfgsum.mya-warn{color:#ffd76e;opacity:.95;cursor:pointer;}

.mya-badge{flex:0 0 auto;display:inline-block;padding:1px 7px;border-radius:9px;
  font-size:11px;font-weight:600;white-space:nowrap;}
.mya-badge.queued{background:#5a4a1a;color:#ffd76e;}
.mya-badge.running{background:#1a3f5a;color:#6ec6ff;}
.mya-badge.done{background:#1a4a2a;color:#7ee89b;}
.mya-badge.failed,.mya-badge.error{background:#5a1a1a;color:#ff8a8a;}
.mya-badge.idle{background:rgba(128,128,128,.22);color:var(--fg-color,#ddd);opacity:.75;}

.mya-hint{font-size:11px;opacity:.6;line-height:1.4;}
.mya-err{flex:0 0 auto;font-size:12px;color:#ff8a8a;background:#3a1a1a;
  border-radius:6px;padding:6px 8px;}
/* 画布同步失败提示：必须可见，不能只藏在 title 里 */
.mya-canv-err{flex:0 0 auto;font-size:11px;color:#ffb4a0;background:#3a2a1a;
  border-radius:6px;padding:5px 8px;overflow-wrap:anywhere;line-height:1.4;}
.mya-sep{height:1px;background:var(--border-color,#333);margin:2px 0;flex:0 0 auto;}

/* ---- 执行过程 ---- */
.mya-bar{display:flex;align-items:center;gap:6px;flex:0 0 auto;min-width:0;}
.mya-mini{flex:0 0 auto;padding:2px 8px;border-radius:5px;cursor:pointer;
  border:1px solid var(--border-color,#444);background:transparent;
  color:var(--fg-color,#ccc);font-size:10px;opacity:.75;}
.mya-mini:hover{opacity:1;border-color:var(--p-primary-color,#4a9eff);}

/* ============================================================
   对话流布局（输出在上、输入固定在底）
   ------------------------------------------------------------
   为什么改成对话流：
     旧版把「目标输入框」放在最上方，运行后结果出现在下面的时间线里，
     输入区和结果区在视觉上连成一片，用户分不清「哪里是我说的话、
     哪里是 agent 的回答」。对话流天然把这两件事分开。
   ============================================================ */

/* 对话区：吃掉全部剩余高度，内部滚动。
   min-height:0 是必需的 —— flex 子项默认 min-height:auto，
   内容一多就把容器撑破（这个坑旧版踩过，注释里记着）。 */
.mya-chat{flex:1 1 auto;min-height:0;overflow-y:auto;overflow-x:hidden;
  display:flex;flex-direction:column;gap:10px;padding:2px 2px 6px;
  scroll-behavior:smooth;}

/* 单条消息。
   align-items 让用户消息靠右、agent 消息占满，形成自然的对话节奏。 */
.mya-msg{display:flex;flex-direction:column;gap:4px;min-width:0;}
.mya-msg-user{align-items:flex-end;}

/* 用户消息气泡：右对齐、窄一些，和 agent 的长回复区分开 */
.mya-bubble{max-width:88%;padding:7px 10px;border-radius:10px 10px 2px 10px;
  background:var(--p-primary-color,#2a6dbf);color:#fff;
  white-space:pre-wrap;word-break:break-word;font-size:12.5px;line-height:1.55;
  box-shadow:0 1px 2px rgba(0,0,0,.18);}

/* agent 消息块：左侧一条竖线表示「这是它的回答」，比气泡更适合长文 */
.mya-msg-agent{padding-left:8px;border-left:2px solid rgba(74,158,255,.35);}
.mya-msg-who{font-size:10px;opacity:.55;font-weight:600;letter-spacing:.02em;}

/* 时间线（执行过程）现在嵌在 agent 消息内部，高度上限调小：
   它只是「过程」，不该把最终答复挤出屏幕。 */
.mya-tl{flex:0 1 auto;min-height:0;max-height:32vh;overflow-y:auto;overflow-x:hidden;
  background:var(--comfy-input-bg,#111);border:1px solid var(--border-color,#333);
  border-radius:6px;padding:6px;font:11px/1.5 ui-monospace,Consolas,monospace;}
.mya-tl.detached{max-height:46vh;}
.mya-empty{opacity:.38;font-size:11px;padding:6px 2px;font-style:italic;}

/* 执行过程可折叠：默认展开（用户能看到 agent 在动），一键收起看结论 */
.mya-tl-toggle{display:flex;align-items:center;gap:6px;cursor:pointer;
  font-size:10px;opacity:.6;padding:1px 0;user-select:none;}
.mya-tl-toggle:hover{opacity:.95;}
.mya-tl.folded{display:none;}

/* ====== 最终输出（Markdown 渲染） ======
   这是面板里最该「好看」的地方：agent 的答复是用户真正要读的东西。 */
.mya-out{font-size:13px;line-height:1.65;word-break:break-word;
  padding:8px 10px;border-radius:8px;background:rgba(128,128,128,.06);
  border:1px solid var(--border-color,#333);}
.mya-out>*:first-child{margin-top:0;}
.mya-out>*:last-child{margin-bottom:0;}
.mya-out h1,.mya-out h2,.mya-out h3,.mya-out h4{
  margin:10px 0 5px;font-weight:650;line-height:1.35;}
.mya-out h1{font-size:15px;}
.mya-out h2{font-size:14px;}
.mya-out h3{font-size:13.5px;}
.mya-out h4{font-size:13px;opacity:.9;}
.mya-out p{margin:5px 0;}
.mya-out ul,.mya-out ol{margin:5px 0;padding-left:20px;}
.mya-out li{margin:2px 0;}
.mya-out li>ul,.mya-out li>ol{margin:2px 0;}
.mya-out code{font-family:ui-monospace,Consolas,monospace;font-size:11.5px;
  background:rgba(128,128,128,.2);padding:1px 4px;border-radius:3px;}
.mya-out pre{margin:7px 0;padding:8px 10px;border-radius:6px;overflow-x:auto;
  background:var(--comfy-input-bg,#0d0d0d);border:1px solid var(--border-color,#333);}
.mya-out pre code{background:none;padding:0;font-size:11.5px;line-height:1.5;
  display:block;white-space:pre;}
.mya-out blockquote{margin:6px 0;padding:2px 0 2px 10px;opacity:.82;
  border-left:2px solid var(--border-color,#555);}
.mya-out hr{border:none;border-top:1px solid var(--border-color,#333);margin:9px 0;}
.mya-out a{color:var(--p-primary-color,#6ec6ff);text-decoration:underline;}
.mya-out strong{font-weight:650;}
.mya-out table{border-collapse:collapse;margin:7px 0;width:100%;font-size:12px;}
.mya-out th,.mya-out td{border:1px solid var(--border-color,#444);
  padding:4px 7px;text-align:left;vertical-align:top;}
.mya-out th{background:rgba(128,128,128,.16);font-weight:600;}

/* 复制按钮：结构化输出的一大价值就是「能直接拿去用」 */
.mya-copy{flex:0 0 auto;padding:1px 7px;border-radius:4px;cursor:pointer;
  border:1px solid var(--border-color,#444);background:transparent;
  color:var(--fg-color,#ccc);font-size:10px;opacity:.7;}
.mya-copy:hover{opacity:1;border-color:var(--p-primary-color,#4a9eff);}
.mya-copy.done{color:#7ee89b;border-color:#2a6a3a;opacity:1;}

.mya-ev{display:flex;gap:6px;padding:3px 4px;border-radius:4px;margin-bottom:2px;
  align-items:flex-start;}
.mya-ev:hover{background:rgba(128,128,128,.12);}
.mya-ev-ic{flex:0 0 auto;width:14px;text-align:center;opacity:.85;}
.mya-ev-tx{flex:1 1 auto;min-width:0;white-space:pre-wrap;word-break:break-word;}
.mya-ev-ts{flex:0 0 auto;opacity:.35;font-size:10px;}

.mya-ev.thinking{color:var(--fg-color,#ddd);background:rgba(74,158,255,.06);
  border-left:2px solid rgba(74,158,255,.55);}
/* 折叠态：单行 + 省略号。展开态：保留换行，完整可读。 */
.mya-ev.thinking.collapsed .mya-ev-tx{white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;cursor:pointer;}
.mya-ev.thinking.expanded .mya-ev-tx{white-space:pre-wrap;cursor:pointer;}
.mya-ev.thinking .mya-ev-ic{cursor:pointer;}

.mya-ev.tool{color:#9fd0ff;}
.mya-ev.result-ok{color:#7ee89b;}
.mya-ev.result-err{color:#ff8a8a;background:rgba(255,80,80,.08);}
.mya-ev.note{opacity:.62;}
.mya-ev.warn{color:#ffd76e;}
.mya-ev-tool{opacity:.6;font-size:10px;display:block;margin-top:2px;}

/* ====== 底部输入区（固定，与输出区清晰分离） ======
   参考截图：一个圆角卡片，输入在上，工具按钮和发送键在下。
   这里不用弹窗、不用二级面板 —— 所有操作就地完成。 */
.mya-compose{flex:0 0 auto;display:flex;flex-direction:column;gap:6px;
  padding:8px;border-radius:12px;
  border:1px solid var(--border-color,#3a3a3a);
  background:var(--comfy-menu-bg,#1b1b1b);
  box-shadow:0 -2px 10px rgba(0,0,0,.18);}
.mya-compose.focus{border-color:var(--p-primary-color,#4a9eff);}

/* 上边缘拖拽手柄：拉高/压低输入框。
   为什么放在卡片**上沿**而不是下沿：卡片是贴底布局（flex 布局里它在最下面），
   往下拽既没有空间也违反直觉。往上拽扩大、往下拽缩小，符合"拉抽屉"。
   ::before 假装成一条 3px 的线，hover/拖动时才显形，静置时不可见。 */
.mya-grip{flex:0 0 auto;height:9px;margin:-8px -8px 2px;cursor:ns-resize;
  display:flex;align-items:center;justify-content:center;position:relative;
  touch-action:none;}
.mya-grip::before{content:"";width:34px;height:3px;border-radius:2px;
  background:var(--border-color,#3a3a3a);opacity:.5;transition:opacity .12s,width .12s;}
.mya-grip:hover::before,.mya-grip.drag::before{opacity:1;width:48px;
  background:var(--p-primary-color,#4a9eff);}

/* 输入框：无边框融入卡片。
   height 由内联样式控制（用户拖动设定）；min/max 兜住极端值。
   max-height 不再写死 132px —— 拖高之后要真的能用上那些空间。 */
.mya-goal{width:100%;box-sizing:border-box;padding:4px 2px;border:none;
  background:transparent;color:var(--input-text,#ddd);font:13px/1.55 inherit;
  outline:none;resize:none;min-height:24px;overflow-y:auto;
  font-family:inherit;}
.mya-goal::placeholder{opacity:.42;}

/* 输入区工具条：左侧操作图标，右侧发送键 */
.mya-tools{display:flex;align-items:center;gap:6px;min-width:0;}
.mya-tool{flex:0 0 auto;display:inline-flex;align-items:center;gap:4px;
  padding:4px 9px;border-radius:14px;cursor:pointer;
  border:1px solid var(--border-color,#3a3a3a);background:transparent;
  color:var(--fg-color,#ccc);font-size:11px;white-space:nowrap;
  transition:background .12s,border-color .12s;}
.mya-tool:hover:not(:disabled){border-color:var(--p-primary-color,#4a9eff);
  background:rgba(74,158,255,.1);}
.mya-tool:disabled{opacity:.5;cursor:not-allowed;}
/* 「增强提示词」是主推能力，给一点强调色，但不能抢发送键的风头 */
.mya-tool.mya-enhance{border-color:rgba(150,120,255,.5);
  background:rgba(150,120,255,.1);}
.mya-tool.mya-enhance:hover:not(:disabled){border-color:rgba(170,140,255,.9);
  background:rgba(150,120,255,.2);}
.mya-tool.mya-busy{opacity:.75;cursor:wait;}

.mya-send{flex:0 0 auto;width:32px;height:32px;border-radius:50%;cursor:pointer;
  border:none;background:var(--p-primary-color,#2a6dbf);color:#fff;
  font-size:15px;line-height:1;display:inline-flex;align-items:center;
  justify-content:center;transition:filter .12s,transform .08s;}
.mya-send:hover:not(:disabled){filter:brightness(1.16);}
.mya-send:active:not(:disabled){transform:scale(.94);}
.mya-send:disabled{opacity:.45;cursor:not-allowed;}

/* 提示词优化的结果预览：浮在输入卡片上方，可直接采纳 / 放弃。
   做成内联面板而不是 modal —— 用户要求「避免复杂弹窗」。 */
.mya-enh{flex:0 0 auto;display:none;flex-direction:column;gap:6px;
  padding:8px 9px;border-radius:10px;margin-bottom:2px;
  border:1px solid rgba(150,120,255,.45);background:rgba(150,120,255,.08);}
.mya-enh.open{display:flex;}
.mya-enh-head{display:flex;align-items:center;gap:6px;font-size:11px;
  font-weight:600;opacity:.9;}
.mya-enh-body{max-height:150px;overflow-y:auto;font-size:12px;line-height:1.55;
  white-space:pre-wrap;word-break:break-word;padding:6px 8px;border-radius:6px;
  background:var(--comfy-input-bg,#111);border:1px solid var(--border-color,#333);}
.mya-enh-meta{font-size:10px;opacity:.62;line-height:1.45;}
.mya-enh-meta b{font-weight:600;opacity:.85;}
/* 要素拆解：一行一个维度。label 定宽对齐，value 自动换行不截断 */
.mya-enh-bd{margin-top:3px;display:flex;flex-direction:column;gap:1px;}
.mya-enh-bdrow{display:flex;gap:6px;min-width:0;}
.mya-enh-bdk{flex:0 0 auto;min-width:34px;font-weight:600;opacity:.9;}
.mya-enh-bdv{flex:1 1 auto;min-width:0;opacity:.9;word-break:break-word;}
.mya-enh-acts{display:flex;gap:6px;}
.mya-enh-acts .mya-btn{flex:1;padding:5px 10px;font-size:11px;}

/* ---- 运行日志（默认折叠） ---- */
.mya-logwrap{flex:0 0 auto;display:flex;flex-direction:column;gap:4px;}
.mya-log{display:none;max-height:110px;overflow:auto;background:var(--comfy-input-bg,#111);
  border:1px solid var(--border-color,#333);border-radius:6px;padding:6px 8px;
  font:10px/1.45 ui-monospace,Consolas,monospace;white-space:pre-wrap;
  word-break:break-word;opacity:.85;}
.mya-logwrap.open .mya-log{display:block;}

/* ---- 设置页：覆盖在面板上的整页视图 ---- */
/* inset:0 让它严格等于面板尺寸；配合 display:flex + min-height:0，
   内部 body 才能正确滚动而不是把 footer 顶出可视区。
   之前只写 inset:0 没约束子项高度，body 一长就把「保存并返回」挤出屏幕。 */
.mya-set{position:absolute;inset:0;z-index:20;display:none;flex-direction:column;
  background:var(--comfy-menu-bg,#1b1b1b);box-sizing:border-box;
  overflow:hidden;min-height:0;}
.mya-set.open{display:flex;}
.mya-set-head{flex:0 0 auto;display:flex;align-items:center;gap:8px;
  padding:10px;border-bottom:1px solid var(--border-color,#333);}
.mya-set-title{flex:1 1 auto;font-weight:600;font-size:13px;}
.mya-set-body{flex:1 1 auto;min-height:0;overflow-y:auto;padding:10px;
  display:flex;flex-direction:column;gap:12px;}
.mya-set-foot{flex:0 0 auto;display:flex;gap:6px;padding:10px;
  border-top:1px solid var(--border-color,#333);background:var(--comfy-menu-bg,#1b1b1b);}
.mya-group{border:1px solid var(--border-color,#333);border-radius:8px;
  padding:8px 10px 10px;display:flex;flex-direction:column;gap:6px;
  background:rgba(128,128,128,.045);}
.mya-group-t{font-size:11px;font-weight:600;opacity:.8;letter-spacing:.02em;}
.mya-grid2{display:grid;grid-template-columns:1fr 1fr;gap:6px;}
.mya-field{display:flex;flex-direction:column;gap:2px;min-width:0;}
.mya-field .mya-label{margin:0;}
.mya-note{font-size:10px;opacity:.5;line-height:1.35;}

/* ---- 模型列表（设置页）----
   一张紧排的清单，每行一个档案。做成「点一行 = 载入到下方表单」，
   而不是每行内联一整套输入框 —— 后者在窄侧边栏里会挤成一团。 */
.mya-mlist{display:flex;flex-direction:column;gap:3px;
  max-height:132px;overflow-y:auto;min-height:0;}
.mya-mlist:empty{display:none;}
.mya-mrow{display:flex;align-items:center;gap:6px;padding:4px 7px;
  border-radius:6px;cursor:pointer;font-size:11px;min-width:0;
  border:1px solid transparent;background:rgba(128,128,128,.07);
  transition:background .12s,border-color .12s;}
.mya-mrow:hover{background:rgba(74,158,255,.12);}
.mya-mrow.editing{border-color:var(--p-primary-color,#4a9eff);
  background:rgba(74,158,255,.16);}
.mya-mrow-name{flex:1 1 auto;min-width:0;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;}
/* 「当前」标记：只有真正 select 生效的那条才有，避免用户误判正在用哪个 */
.mya-mrow-cur{flex:0 0 auto;font-size:9px;padding:1px 5px;border-radius:8px;
  background:rgba(120,220,140,.22);color:#8fe0a5;white-space:nowrap;}
.mya-mrow-dot{flex:0 0 auto;font-size:9px;opacity:.45;white-space:nowrap;}

/* 主页面模型下拉：和普通输入框一个观感，但要能收缩 */
.mya-select.mya-model-pick{flex:0 1 152px;width:auto;min-width:0;
  padding:3px 6px;font-size:11px;height:26px;line-height:1;}

/* ============================================================
   多会话侧栏（多对话 / 历史对话）
   ------------------------------------------------------------
   做成「覆盖在对话区上」的抽屉，而不是常驻第二列：
     面板本身只有 360px 宽，常驻两列会把每条消息压成一根竖线。
     抽屉只在需要翻历史时出现，不影响日常阅读。
   ============================================================ */
.mya-conv-mask{position:absolute;inset:0;background:rgba(0,0,0,.35);
  z-index:20;display:none;}
.mya-conv-mask.open{display:block;}

.mya-conv{position:absolute;left:0;top:0;bottom:0;width:min(78%,260px);
  z-index:21;display:flex;flex-direction:column;gap:6px;padding:8px;
  background:var(--comfy-menu-bg,#1b1b1b);border-right:1px solid var(--border-color,#444);
  box-shadow:4px 0 18px rgba(0,0,0,.4);
  /* 默认移出屏幕，open 时滑回来 */
  transform:translateX(-102%);transition:transform .16s ease-out;}
.mya-conv.open{transform:translateX(0);}

.mya-conv-head{display:flex;align-items:center;gap:6px;flex:0 0 auto;}
.mya-conv-title{font-size:12px;font-weight:600;opacity:.85;}
.mya-conv-list{flex:1 1 auto;min-height:0;overflow-y:auto;overflow-x:hidden;
  display:flex;flex-direction:column;gap:2px;}

/* 一条会话。当前会话高亮，悬停显示删除 */
.mya-conv-item{display:flex;align-items:center;gap:5px;padding:5px 7px;border-radius:6px;
  cursor:pointer;font-size:12px;line-height:1.35;min-width:0;}
.mya-conv-item:hover{background:rgba(128,128,128,.16);}
.mya-conv-item.cur{background:rgba(74,158,255,.2);
  box-shadow:inset 2px 0 0 var(--p-primary-color,#4a9eff);}
.mya-conv-item-tx{flex:1 1 auto;min-width:0;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;}
.mya-conv-item-meta{flex:0 0 auto;font-size:9px;opacity:.45;white-space:nowrap;}
.mya-conv-del{flex:0 0 auto;padding:0 3px;border:none;background:transparent;
  color:inherit;cursor:pointer;opacity:0;font-size:11px;line-height:1;}
.mya-conv-item:hover .mya-conv-del{opacity:.55;}
.mya-conv-del:hover{opacity:1 !important;color:#ff8a8a;}
.mya-conv-empty{opacity:.4;font-size:11px;padding:8px 4px;text-align:center;}
`;
