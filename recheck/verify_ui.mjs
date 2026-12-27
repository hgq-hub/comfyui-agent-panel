// 纯静态断言：验证重构后的关键行为是否落在源码里
// 不跑真实 DOM，只做结构性检查 —— 这些点一旦回退，UI 问题就会复发。
import fs from "fs";

const src = fs.readFileSync("myagent/web/myagent.js", "utf8");
let fails = 0;
const ok = (cond, msg) => {
  if (cond) console.log("  OK   " + msg);
  else { console.log("  FAIL " + msg); fails++; }
};

// 只看「真实的代码行」：剥掉注释，避免解释性文字反过来触发断言
// （这个坑真踩过：注释里写「之前用 g.links = {} 是错的」，断言就误报）
//
// 注意：**块注释也必须剥掉**。之前只丢 `//` 整行，结果 JSDoc 里
// 「`(e.seq||0) > lastSeq` 全过滤掉」这种说明文字被当成代码，
// 让〔无 seq 事件放行〕这条反向断言永远失败。
function stripComments(s) {
  return s
    .replace(/\/\*[\s\S]*?\*\//g, "")          // 先整段干掉 /* ... */
    .split("\n")
    .map((l) => {
      // 整行注释（前面只有空白）：直接丢掉整行
      if (/^\s*\/\//.test(l)) return "";
      // 行尾注释：`//` 前面必须有空白，且不能是 `://`
      // （保住 http:// 这类字面量，别把 URL 切断）
      return l.replace(/(^|[^:\w])\s*\/\/.*$/, "$1");
    })
    .join("\n");
}
const codeOnly = stripComments(src);

// 样式已抽到独立文件 web/css.mjs。
// 所有 CSS 断言都从 cssSrc 里找 —— 若把它改回内联，这里自动回退到 src，
// 两种布局都能测，免得重构一次测试就全红。
let cssSrc = fs.existsSync("myagent/web/css.mjs")
  ? fs.readFileSync("myagent/web/css.mjs", "utf8")
  : "";
if (!cssSrc) cssSrc = src;
const cssCodeOnly = stripComments(cssSrc);

// 会话存储层独立成 web/convs.mjs。
// 它的纯函数（loadConvs/saveConvs/newConv/titleFrom）都在那个文件里；
// 面板里的会话**逻辑**（switchConv/deleteConv/paintConv...）仍在 myagent.js。
// 断言按「函数在哪」分别取源，缺文件时回退到 src。
const convSrc = fs.existsSync("myagent/web/convs.mjs")
  ? fs.readFileSync("myagent/web/convs.mjs", "utf8")
  : src;
const convCode = stripComments(convSrc);

// Markdown 渲染与 DOM 构造在 web/render.mjs。
const renderSrc = fs.existsSync("myagent/web/render.mjs")
  ? fs.readFileSync("myagent/web/render.mjs", "utf8")
  : src;
const renderCode = stripComments(renderSrc);

// 提取某个选择器的 CSS 块内容
function block(sel) {
  const esc = sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(esc + "\\s*\\{([^}]*)\\}");
  const m = cssSrc.match(re);
  return m ? m[1] : null;
}

console.log("[1] 高度收敛（对应问题 1：日志窗口无限撑大）");
{
  const p = block(".mya-panel");  ok(p !== null, ".mya-panel 存在");
  ok(p && /overflow\s*:\s*hidden/.test(p), ".mya-panel overflow:hidden");
  ok(p && /min-height\s*:\s*0/.test(p), ".mya-panel min-height:0（允许收缩）");
  ok(p && /max-height\s*:\s*100%/.test(p), ".mya-panel max-height:100%");

  // 时间线现在嵌在对话流的 agent 回合内部，是「过程」而非主体，
  // 所以上限从 58vh 降到 32vh —— 不能让它把最终答复挤出屏幕。
  const tl = block(".mya-tl");
  ok(tl && /max-height\s*:\s*32vh/.test(tl), ".mya-tl 有高度上限 32vh（让位给结论）");
  ok(tl && /overflow-y\s*:\s*auto/.test(tl), ".mya-tl 内部滚动而非外溢");
  ok(tl && /min-height\s*:\s*0/.test(tl), ".mya-tl min-height:0（可被压缩到让位）");

  const lg = block(".mya-log");
  ok(lg && /display\s*:\s*none/.test(lg), ".mya-log 默认隐藏");
  ok(lg && /max-height\s*:\s*110px/.test(lg), ".mya-log 上限 110px");

  // 宿主节点也要兜高度，否则 height:100% 解析成 auto
  ok(/node\.style\.minHeight\s*=\s*"0"/.test(src), "宿主 node min-height 已兜底");
  ok(/node\.style\.overflow\s*=\s*"hidden"/.test(src), "宿主 node overflow 已兜底");

  // 对话流必须自己吃掉剩余高度并内部滚动，不能把输入区顶出屏幕
  const chatCss = block(".mya-chat");
  ok(chatCss && /flex\s*:\s*1\s+1\s+auto/.test(chatCss), ".mya-chat 吃掉剩余高度");
  ok(chatCss && /min-height\s*:\s*0/.test(chatCss), ".mya-chat min-height:0");
  ok(chatCss && /overflow-y\s*:\s*auto/.test(chatCss), ".mya-chat 内部滚动");
}

console.log("[2] 思考可折叠（对应问题 2）");
{
  ok(/class:\s*cls\s*\+\s*"\s*collapsed"/.test(src), "思考事件默认带 collapsed");
  ok(/\.mya-ev\.thinking\.collapsed \.mya-ev-tx\{[^}]*text-overflow:ellipsis/.test(cssCodeOnly),
     "折叠态用单行省略号");
  ok(/\.mya-ev\.thinking\.expanded \.mya-ev-tx\{[^}]*white-space:pre-wrap/.test(cssCodeOnly),
     "展开态保留换行");
  ok(/_setExpanded/.test(src), "提供了批量展开钩子");
  // 全局「展开思考」按钮已按用户要求移除，改为每个回合独立折叠头
  ok(!/text: "展开思考"/.test(src), "全局「展开思考」按钮已移除");
  ok(/mya-turn-toggle/.test(src) || /setExpanded/.test(src),
     "改为按回合独立折叠（每个回合自己的开关）");
  // 预览只放首行 + 字数，不把整段塞进 DOM
  ok(/body\.split\("\\n"\)\[0\]/.test(src), "折叠预览只取首行");
  ok(/（\$\{body\.length\} 字）/.test(src) || /字）/.test(src), "折叠态显示思考字数");
}

console.log("[3] 设置页（对应问题 3）");
{
  ok(/class: "mya-set"/.test(src), "设置层存在");
  ok(/text: "⚙"/.test(src), "齿轮按钮存在");
  ok(/\.mya-set\.open\{[^}]*display:flex/.test(cssCodeOnly), "设置层可显隐");
  ok(/position:absolute;inset:0/.test(cssCodeOnly), "设置层覆盖在面板上");
  ok(/LLM 连接/.test(src) && /模型参数/.test(src) && /ComfyUI/.test(src),
     "设置页分三组：LLM / 参数 / ComfyUI");

  // 主页面组装区不得再出现配置控件
  // 锚点同 [4]：兼容 `return el(...)` 与 `const panel = el(...)` 两种写法
  let idx = src.indexOf('return el("div", { class: "mya-panel" }');
  if (idx < 0) idx = src.indexOf('const panel = el("div", { class: "mya-panel" }');
  const assembly = src.slice(idx);
  ok(!/\bbaseUrl,/.test(assembly), "主页面无 baseUrl");
  ok(!/\bapiKey,/.test(assembly), "主页面无 apiKey");
  ok(!/\bckpt,/.test(assembly), "主页面无 ckpt");
  ok(!/\bprotocol,/.test(assembly), "主页面无 protocol");
  ok(!/rememberKey,/.test(assembly), "主页面无 rememberKey");
  // 设置层必须是 panel 的直接子节点（否则 z-index/定位层级会错）
  ok(/^\s*settings,\s*$/m.test(assembly), "设置层已挂载到 panel");
}

console.log("[4] 主页面清爽（对应问题 4）");
{
  // 锚点要同时兼容两种写法：
  //   老的 `return el("div", { class: "mya-panel" }, [...])`
  //   新的 `const panel = el("div", { class: "mya-panel" }, [...]); ... return panel;`
  // 后者是「上沿拖拽手柄」那轮改造引入的 —— 需要先建 panel 变量才能
  // 在拖拽闭包里引用它的 clientHeight。断言不能只认老写法，
  // 否则代码一重构就整片假失败（锚点失效比真 bug 更常见）。
  let idx = src.indexOf('return el("div", { class: "mya-panel" }');
  if (idx < 0) idx = src.indexOf('const panel = el("div", { class: "mya-panel" }');
  ok(idx > 0, "能定位到 panel 组装区");
  const assembly = src.slice(idx);
  // 输入卡片内部结构在 return 之前拼装，检查范围要往前延伸到组装区
  const asmIdx = src.indexOf("// ====== 组装 ======");
  const composeBlock = src.slice(asmIdx, idx + 1200);
  ok(/mya-title/.test(assembly), "有标题行");
  ok(/cfgSum/.test(assembly), "有配置摘要（不开设置页也知道连的谁）");
  ok(/\bbadge\b/.test(assembly), "有状态徽标");
  // 布局改造后，目标输入在底部输入卡片（compose）里，不再是裸的 goal 节点
  ok(/\bcompose\b/.test(assembly), "底部输入卡片已挂载");
  ok(/\bchat\b/.test(assembly), "对话/输出区已挂载");
  ok(/enhanceBtn/.test(composeBlock), "提示词增强入口在输入区");
  ok(/\brunBtn\b/.test(composeBlock), "有发送键");
  // 输入区只留「增强提示词 / 模型选择 / 发送」三件。
  // 原来的清空、展开思考、日志、模式胶囊全部移走，必须断言它们真的不在了 —
  // 否则后续改动很容易又把它们加回来（用户明确要求过不要）。
  ok(/modelPicker/.test(composeBlock), "模型下拉框在输入区");
  ok(!/modeBar/.test(composeBlock), "模式胶囊已从输入区移除");
  ok(!/clearBtn/.test(src), "「清空」按钮已移除（改为顶栏图标）");
  ok(!/thinkBtn/.test(src), "「展开思考」按钮已移除（按回合独立折叠）");
  ok(!/logBtn/.test(src), "「日志」按钮已移除（改走 console）");
  // 控件计数：主页面只应有输入卡片 + 对话区 + 工具栏
  const inputs = (assembly.match(/\bcompose\b/g) || []).length;
  ok(inputs <= 3, `主页面结构引用少（${inputs} 次）`);
}

console.log("[4b] 对话式布局（输入固定底部、输出在上）");
{
  // 上下分区：chat 在上、compose 在下，且都在 panel 的直接子节点里
  // 同 [4]：锚点要兼容 `return el(...)` 与 `const panel = el(...)` 两种写法
  let idx = src.indexOf('return el("div", { class: "mya-panel" }');
  if (idx < 0) idx = src.indexOf('const panel = el("div", { class: "mya-panel" }');
  const assembly = src.slice(idx);
  const chatAt = assembly.indexOf("\n    chat,");
  const composeAt = assembly.indexOf("\n    compose,");
  ok(chatAt > 0 && composeAt > 0, "chat 与 compose 都是 panel 的直接子节点");
  ok(chatAt < composeAt, "输出区在输入区之上（输入固定在底）");

  const composeCss = block(".mya-compose");
  ok(composeCss && /flex\s*:\s*0\s+0\s+auto/.test(composeCss),
     ".mya-compose 不参与伸缩（固定在底）");
  ok(composeCss && /border-radius\s*:\s*12px/.test(composeCss),
     ".mya-compose 圆角卡片（与截图一致）");

  // 输入框无边框融入卡片
  const goalCss = block(".mya-goal");
  ok(goalCss && /border\s*:\s*none/.test(goalCss), ".mya-goal 无边框融入卡片");
  ok(goalCss && /resize\s*:\s*none/.test(goalCss), ".mya-goal 禁用手动改尺寸（用自动长高）");
  ok(/autoGrow/.test(src), "输入框自动长高");
  ok(/goal\.addEventListener\("input", autoGrow\)/.test(src), "输入时触发长高");

  // 发送键是圆形图标
  const sendCss = block(".mya-send");
  ok(sendCss && /border-radius\s*:\s*50%/.test(sendCss), ".mya-send 圆形");
  ok(/Ctrl\/⌘\+Enter/.test(src) || /Ctrl\/Cmd\/Command/.test(src) ||
     /Ctrl\/⌘\+Enter|Ctrl\/Cmd\+Enter/.test(src), "提示了快捷键");

  // 用户消息右对齐气泡，agent 消息占满左侧
  const userCss = block(".mya-msg-user");
  ok(userCss && /align-items\s*:\s*flex-end/.test(userCss), "用户消息右对齐");
  const bubbleCss = block(".mya-bubble");
  ok(bubbleCss && /max-width\s*:\s*88%/.test(bubbleCss), "用户气泡窄于 agent 回复");
  ok(/appendUserMessage/.test(src), "发送时把用户消息推进对话流");
  ok(/createAgentTurn/.test(src), "每次任务新建 agent 回合");
  ok(/buildWelcome/.test(src), "空态有欢迎卡片（不是空白页）");
}

console.log("[4c] 模型输出结构化渲染（Markdown，无第三方依赖）");
{
  ok(/function renderMarkdown/.test(renderSrc), "有 Markdown 渲染器");
  ok(/function renderInline/.test(renderSrc), "有行内标记解析");
  // 安全底线：绝不能拼 innerHTML 渲染模型输出
  ok(!/\.innerHTML\s*=\s*[^"';]*(?:md|text|body|content)\b/.test(
       codeOnly.replace(/outHost\.innerHTML\s*=\s*""/g, "")),
     "不用 innerHTML 渲染模型文本（防 XSS）");
  ok(/document\.createTextNode/.test(renderSrc), "用 createTextNode 写文本");
  // 支持的语法覆盖面
  for (const [re, label] of [
    [/el\("h" \+ level/, "标题"],
    [/el\("pre"/, "代码块"],
    [/el\("code"/, "行内代码"],
    [/el\("strong"/, "加粗"],
    [/el\("table", \{\}\)/, "表格"],
    [/el\("blockquote"/, "引用"],
    [/el\("hr"/, "分隔线"],
    // 列表用的是 el(tag)，tag 在 ordered ? "ol" : "ul" 处决定
    [/const tag = ordered \? "ol" : "ul"/, "有序/无序列表"],
  ]) {
    ok(re.test(renderSrc), `支持${label}`);
  }
  // 嵌套列表必须挂在 li 下（曾渲染成 li>li，缩进全丢）
  ok(/hostItem\.appendChild\(lst\)/.test(renderSrc) || /lastItem/.test(renderSrc),
     "嵌套列表挂在 li 下的内层列表里");
  // 渲染进对话流
  ok(/renderFinalAnswer/.test(src), "最终答复单独渲染成块");
  ok(/\.mya-out\{/.test(cssCodeOnly), "有结论区样式");
  ok(/复制/.test(src), "结论可一键复制（便于复用）");
}

console.log("[4d] 提示词优化入口（就地，无弹窗）");
{
  ok(/增强提示词/.test(src), "有「增强提示词」按钮");
  ok(/improve_prompt/.test(src), "调用 /improve_prompt 接口");
  // 三种模式
  ok(/"rewrite"/.test(src) && /"complete"/.test(src) && /"format"/.test(src),
     "三种模式：改写/补全/格式化");
  // 模式切换在设置页下拉框里
  ok(/enhModeSel/.test(src), "模式配置在设置页（下拉框）");
  ok(/let enhMode = saved\.enhMode/.test(src), "模式持久化到本地状态");
  // 结果面板内联在输入卡片里，不是 modal
  ok(/enhPanel/.test(src), "有优化结果面板");
  ok(/compose\.appendChild\(enhPanel\)/.test(src), "结果面板内联在输入卡片内");
  ok(!/showModal|dialog\(|createModal/.test(src), "没有复杂弹窗");
  // 采纳动作：替换 / 追加，都不自动发送
  ok(/用这个/.test(src), "可一键替换输入内容");
  ok(/追加/.test(src), "可追加而非覆盖");
  ok(!/runBtn\.click\(\)[\s\S]{0,80}useBtn/.test(src), "采纳后不自动发送（用户自己决定）");
  ok(/source === "llm"/.test(src), "标注来源（模型 / 本地规则）");
  ok(/未配置 LLM/.test(src), "无 LLM 时明确告知已用本地规则");

  // 要素拆解必须一行一个维度。
  // 曾经把五个维度拼成一行（`主体 = … · 风格 = … · 光照 = …`），
  // 维度一多就糊成一片，"拆解"等于没做。
  ok(/mya-enh-bdrow/.test(src), "要素拆解每个维度独立成行");
  ok(/mya-enh-bdk/.test(src) && /mya-enh-bdv/.test(src), "维度名与内容分列显示");
  ok(!/breakdown\.map\(\(x\) => `\$\{x\.label\} = \$\{x\.value\}`\)\.join/.test(src),
    "不再把拆解压成单行字符串");
  ok(/\.mya-enh-bdrow\{display:flex/.test(cssCodeOnly), "拆解行用 flex 排版（label 对齐）");
}

console.log("[5] 配置项真正随请求提交");
{
  for (const k of ["max_turns", "temperature", "max_tokens", "timeout", "ckpt_hint", "workspace"]) {
    ok(src.includes(k + ":"), `提交体含 ${k}`);
  }
  ok(/Number\.isFinite/.test(src), "数值非法时不传（走后端默认）");
  ok(!/numOpt/.test(src), "临时兜底函数 numOpt 已清理（档案已带默认值）");
}

console.log("[6] 其他体验项");
{
  // 键盘语义在「问题 5」里被有意反转了：
  //   早期：Enter 换行、Ctrl/Cmd+Enter 发送
  //   现在：Enter 发送、Ctrl/Cmd/Shift+Enter 换行（对齐主流 AI 对话框）
  // 所以断言要从「有 Ctrl+Enter 快捷运行」改成「Enter 直接运行、
  // 修饰键只换行」。改之前这条断言是**反向**的 —— 它保护的是旧行为。
  ok(/e\.key !== "Enter"/.test(src), "只处理 Enter 键");
  // Shift+Enter：放行给 textarea 默认行为（它本来就会插换行）✓
  // Ctrl/⌘+Enter：**浏览器默认不插换行**（只认裸 Enter 和 Shift+Enter）。
  //   之前这里写成 return 交给默认行为 → 实测 BBB 和 CCC 挤在同一行，
  //   用户按 Ctrl+Enter 什么都不会发生。必须手动插 \n。
  ok(/if \(e\.shiftKey && !e\.ctrlKey && !e\.metaKey\) return;/.test(src),
     "Shift+Enter 放行给 textarea 默认换行");
  ok(/if \(e\.ctrlKey \|\| e\.metaKey\)/.test(src)
     && /goal\.value\.slice\(0, s\) \+ "\\n" \+ goal\.value\.slice\(t\)/.test(src),
     "Ctrl/⌘+Enter 手动插入换行（默认行为不认）");
  ok(/goal\.selectionStart = goal\.selectionEnd = s \+ 1/.test(src),
     "插换行后光标落在新行行首");
  ok(/dispatchEvent\(new Event\("input"/.test(src),
     "插换行后触发 input 让输入框自动撑高");
  ok(/e\.preventDefault\(\);\s*\n\s*if \(!runBtn\.disabled\) runBtn\.click\(\);/.test(src),
     "裸 Enter 直接触发发送");
  ok(/isComposing \|\| e\.keyCode === 229/.test(src),
     "输入法组字中不抢 Enter（中文拼音候选框）");
  ok(/DocumentFragment/.test(src), "事件批量插入用 DocumentFragment");
  ok(/mya-warn/.test(src), "未配置 LLM 时高亮提示");
  ok(/openSettings\(true\)/.test(src), "未配置时自动打开设置页");
}

console.log("[6b] 错误信息必须说人话（不能甩裸 JSON）");
{
  // 实测界面里出现过：HTTP 401: {"error":{"message":"Missing API key",
  // "type":"authentication_error","code":"AUTH_FAILED"}}
  // 用户既不知道改哪里，也看不出这跟提示词无关。
  ok(/function humanizeError/.test(src), "有错误翻译函数");
  ok(/const friendly = humanizeError\(body\)/.test(src), "错误条目走翻译");
  ok(/401[\s\S]{0,200}鉴权失败/.test(src), "401 → 鉴权失败");
  ok(/404[\s\S]{0,200}端点或模型名/.test(src), "404 → 端点/模型名");
  ok(/429[\s\S]{0,200}限流/.test(src), "429 → 限流");
  ok(/timeout|timed out[\s\S]{0,200}超时/.test(src), "超时 → 重试建议");
  ok(/urlopen|10061[\s\S]{0,200}连不上/.test(src), "连接失败 → 查 Base URL");
  ok(/replace\(\/\\\{\[\\s\\S\]\*\\\}\/g/.test(src), "认不出时剥掉 JSON 噪音");
  ok(/ev\._full = body/.test(src), "原始报错留档（点击可看）");
}

console.log("[6c] 多模型配置（用户要求：可配置保存多个模型，可切换）");
{
  // —— 数据结构 ——
  ok(/function normalizeProfiles/.test(src), "有档案规范化函数（统一形状）");
  ok(/models:\s*out,\s*activeId/.test(src), "返回 models 数组 + activeId");
  ok(/function newModelId/.test(src), "有 id 生成器");
  // id 生成必须避开已有 id，否则新增会把旧档案顶掉
  ok(/while \(used\.has\("m" \+ i\)\)/.test(src), "新 id 避让已有 id（不覆盖）");

  // —— 老配置迁移：这是最容易伤用户信任的一步 ——
  // 老版本只有扁平 baseUrl/model/apiKey，升级后若不迁移，用户会以为配置全丢了
  ok(/if \(!out\.length && \(st\.baseUrl \|\| st\.model\)\)/.test(src),
     "老的单模型配置会迁移成第一条档案");
  ok(/normalizeOne\(st, "migrated"\)/.test(src), "迁移档案有稳定 id（migrated）");

  // —— activeId 必须指向存在的档案 ——
  // 列表为空时不能留一个悬空 id，否则面板会显示「当前」一个不存在的模型
  ok(/out\.some\(\(m\) => m\.id === wantId\) \? wantId : \(out\[0\] \? out\[0\]\.id : ""\)/.test(src),
     "activeId 非法时回退到第一条或空串");

  // —— 主页面：只有一个下拉框 ——
  ok(/class: "mya-select mya-model-pick"/.test(src), "主页面有模型下拉框");
  ok(/function refreshModelPicker/.test(src), "下拉框会随档案变化重建");
  ok(/modelPicker\.addEventListener\("change"/.test(src), "下拉框切换立即生效");
  // 切换必须落盘，否则刷新后回到旧模型，用户会以为没切成功
  ok(/activeId = id;[\s\S]{0,200}persist\(/.test(src), "切换模型后立即持久化");
  ok(/（未完成）/.test(src), "配到一半的档案在下拉框里标出来");

  // —— 设置页：列表 + 增删 + 设为当前 ——
  ok(/class: "mya-mlist"/.test(src), "设置页有模型列表容器");
  ok(/class: "mya-mrow"/.test(src), "列表项是一行一条");
  ok(/mya-mrow-cur/.test(src), "列表里标出「当前」");
  ok(/function refreshModelList/.test(src), "列表会重绘选中态");
  ok(/addModelBtn/.test(src) && /delModelBtn/.test(src) && /useModelBtn/.test(src),
     "有新建 / 删除 / 设为当前三个操作");
  ok(/text: "设为当前"/.test(src), "可把某条设为当前模型");

  // —— 表单读写分离 ——
  ok(/function draftToForm/.test(src), "档案 → 表单");
  ok(/function formToDraft/.test(src), "表单 → 档案");
  ok(/function saveCurrentProfile/.test(src), "有显式保存（非实时保存）");
  // 删除当前模型时要顺延，不能留一个删掉的 id 在 activeId 上
  ok(/if \(activeId === editingId\) activeId = models\[0\] \? models\[0\]\.id : ""/.test(src),
     "删除当前模型时 activeId 顺延（不留悬空 id）");

  // —— 运行/优化都必须用「当前选中档案」，不能读设置页表单 ——
  // 这是本轮最容易埋的坑：表单是编辑缓冲，用户可能正在改另一条
  ok(/const cur = activeModel\(\);/.test(src), "运行与优化都从 activeModel() 取配置");
  ok(/options: \{[\s\S]{0,240}base_url: cur\.baseUrl/.test(src),
     "请求参数来自当前档案（不是表单值）");
  ok(/timeout: cur\.timeout/.test(src), "timeout 也取自当前档案");

  // —— 密钥落盘要听「记住密钥」的 ——
  ok(/let rememberKeys = models\.some/.test(src), "记住密钥开关有独立状态");
  ok(/rememberKeys\s*\n?\s*\? models\s*\n?\s*: models\.map\(\(m\) => \(\{ \.\.\.m, apiKey: "" \}\)\)/.test(src)
     || /rememberKeys[\s\S]{0,80}apiKey: ""/.test(src),
     "不勾「记住密钥」时密钥不落盘（否则开关是摆设）");
  ok(/rememberKey\.addEventListener\("change"/.test(src), "取消勾选立刻生效（抹掉已存的密钥）");
  // 迁移到多模型后，老的扁平明文密钥字段必须清掉，否则等于没取消记住
  ok(/delete next\[k\]/.test(src), "多模型落盘时清理老的扁平字段（含明文密钥）");

  // —— CSS 必须真的存在，否则列表是一堆没有排版的 div ——
  for (const cls of [".mya-mlist", ".mya-mrow", ".mya-mrow.editing",
                     ".mya-mrow-name", ".mya-mrow-cur", ".mya-model-pick"]) {
    ok(new RegExp(cls.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\{").test(cssSrc)
       || cssSrc.includes(cls + "{"),
       `样式 ${cls} 已定义`);
  }
}

console.log("[7] 画布同步（agent 要能看到用户当前打开的图）");
{
  ok(/startCanvasSync\(\)/.test(src), "启动画布同步");
  ok(/app\.graphToPrompt/.test(src), "用官方 graphToPrompt 转 API 格式");
  ok(/PREFIX \+ "\/graph"/.test(src), "推图到 /graph");
  ok(/graph\/apply\?since=/.test(src), "轮询 /graph/apply");
  // 关键回归：两个计数器必须分开，混用会让回写永久静默失效
  ok(/lastPushVersion/.test(src) && /lastApplyVersion/.test(src),
     "推/拉两个版本号分开存（混用会静默失效）");
  ok(!/lastVersion/.test(src), "没有残留的单版本号字段");
  // 刷新不能重放旧图
  ok(/primeApplyVersion/.test(src), "启动前对齐 apply 版本（防刷新重放旧图）");
  // 回写必须就地改当前 graph，不能走 app.loadApiJson / loadGraphData(data,true)
  // —— 那两个内部 rootGraphForLoad(null, true) 会 createRootGraph() 新建标签页，
  //    实测每回写一次多一个 "Unsaved Workflow (2)"。
  ok(/applyApiInPlace/.test(src), "回写走 applyApiInPlace 就地改图");
  ok(!/[^.\w]app\.loadApiJson\s*\(/.test(codeOnly),
     "不再直接调 app.loadApiJson（会新建标签页）");
  // 关键回归：g.links 在 litegraph 里是 `new Proxy(Map)`，不是普通对象。
  // 任何 `g.links = {}` / `g.links = []` 的赋值都会把索引换掉 → 画布连线全消失
  // → 继而 graphToPrompt() 抛错 → 推送循环停摆（版本号卡住）。
  ok(!/(?:^|[^.\w])g\.links\s*=(?!=)\s*[\[{]/.test(codeOnly),
     "绝不整体赋值 g.links（Proxy 会被破坏、连线全丢）");
  ok(/disconnectInput/.test(src), "断开连线用 node.disconnectInput（官方 API）");
  ok(/连线重建不完整/.test(src), "连线数自检，不完整时亮红而非静默");
  // 回归：id 冲突必须校验类名。
  //
  // 场景：用户画布上本来就有 1..N 号节点（比如 2 号是 CLIPTextEncode），
  // agent 用 1..N 重新建图（2 号是 CheckpointLoaderSimple）。旧实现直接
  // `g.getNodeById(idStr)` 复用，导致 widget 按名字写全部落空、连线按槽位
  // 硬接 —— 实测 12 次 connect 全 ok、link_value 全对，画布上 4 条边却没了。
  // 视觉上完全不像 bug（节点都在、参数没变），面板只报「需要 6 条实际 3 条」。
  ok(/nodeClassOf/.test(src), "有 nodeClassOf 取节点真实类名");
  ok(/comfyClass/.test(src), "类名优先取 comfyClass（type 可能带命名空间前缀）");
  ok(/normClassType/.test(src), "有 normClassType 归一化 API 的 class_type");
  ok(/nodeClassOf\(old\) === wantCls/.test(src),
     "复用节点前校验类名一致（不一致必须重建）");
  ok(/const rebuild = new Map\(\)/.test(src), "类不符的节点收集进 rebuild 表");
  ok(/rebuild\.get\(idStr\)/.test(src), "重建的节点沿用旧坐标（布局不跳）");
  // 必须先全部删完再建：边删边建会让两个节点同时持有同一个 id，
  // getNodeById 取到哪个不确定，后来的连线可能连到幽灵节点上。
  {
    const rmIdx = src.indexOf("for (const idStr of rebuild.keys())");
    const addIdx = src.indexOf("node = LG.createNode(spec.class_type)", rmIdx);
    ok(rmIdx > 0 && addIdx > rmIdx,
       "先统一删旧节点，再统一建新节点（避免两个同 id 节点并存）");
  }
  ok(src.includes("无此输入槽") && src.includes("（未连）"),
     "自检报错带具体缺口明细（哪条边、为什么缺）");
  // 后端快照被外部覆盖时，前端不能因为「我内容没变」就一直走缓存，
  // 否则后端永远停在别人的图上（测试脚本 POST 一次就能复现）。
  // 但判断依据必须是**内容指纹**，不能用版本号 —— 多标签页下版本号会被
  // 互相顶高形成死循环（实测 version 每 4 秒 +2，永远停不下来）。
  ok(/serverDigest/.test(src), "记录后端内容指纹，用于发现快照被外部覆盖");
  ok(/myDigest/.test(src), "记录自己推上去的指纹");
  ok(/myDigest === canvasSync\.serverDigest/.test(src),
     "去重时比对内容指纹（多标签页安全，版本号会死循环）");
  ok(/push_digest/.test(src), "从 /graph/apply 读 push_digest");
  // 版本号比对必须已经移除
  ok(!/lastPushVersion === canvasSync\.serverVersion/.test(codeOnly),
     "不再用版本号做去重判断（会导致多标签页推送死循环）");
  ok(/payload\.format === "api"/.test(src), "识别 api 格式载荷");
  ok(/loadGraphData/.test(src), "保留 loadGraphData 兜底");
  // 静默失效防护
  ok(/拉取画布回写失败/.test(src), "拉取失败不再静默吞掉");
  ok(/canvasTag/.test(src), "顶栏有画布状态徽标");
  ok(/画布 \$\{n\} 节点/.test(src) || /画布 \$\{/.test(src), "徽标显示节点数");
  // 同步必须在 setup 里启动，不能放在 render 回调
  const setupIdx = src.indexOf("async setup()");
  ok(setupIdx > 0 && src.slice(setupIdx).includes("startCanvasSync"),
     "同步在 setup 启动（侧边栏没开也要跑）");

  // ---- 搭建/运行统一在同一画布 ----
  //
  // 这一段守的是几条容易再次退化的约定，每条都对应一个真实踩过的坑。
  console.log("[8] 执行事件桥：运行进度在画布内可见");

  // 1) 必须 import api。没有它就拿不到 ComfyUI 的执行事件，
  //    「运行在画布内推进」直接不成立（之前完全没订阅，只能干等）。
  ok(/import\s*\{\s*api\s*\}\s*from\s*"\.\.\/\.\.\/scripts\/api\.js"/.test(src),
     "import api（执行事件来源）");

  // 2) 六个事件全部订阅。少一个就会出现某种状态永久不刷新：
  //    缺 execution_start → 开始时不出现进度段
  //    缺 executing       → 看不到当前节点
  //    缺 progress        → 看不到百分比
  //    缺 executed        → 看不到产物文件名
  //    缺 success/error   → 收尾永远停在"运行中"
  for (const evName of ["execution_start", "executing", "progress",
                        "progress_state", "executed",
                        "execution_success", "execution_error"]) {
    ok(new RegExp(`addEventListener\\("${evName}"`).test(src),
       `订阅 ${evName}`);
  }

  // progress_state 是「必须有」而不只是"最好有"。
  // 实测本机 ComfyUI 0.48.2 执行时**只发 progress_state、不发 progress**，
  // 缺了它面板上永远没有百分比 → 用户以为卡住了。
  // 这条断言防止有人以为 progress 就够了而删掉它。
  ok(/handleProgressState/.test(src),
     "有 progress_state 处理器（本机版本只发这个）");
  ok(/st\.state !== "running"/.test(src) || /state !== "running"/.test(src),
     "progress_state 只取 running/finished 节点（忽略 pending 的 0%）");

  // 3) **绝不自己改节点颜色**。
  //    这是我最初的错误设计：想自绘高亮。实际 ComfyUI 前端 executionStore
  //    收到 executing 就会自己高亮并画进度条，一旦我们也去改 bgcolor，
  //    两者会打架——恢复时颜色错乱、切节点时闪烁。
  //    正确做法是让 agent 用浏览器的 clientId 提交，走官方渲染。
  //    这条断言防止后来者"好心"加回自绘逻辑。
  ok(!/bgcolor\s*=/.test(codeOnly),
     "不自己改节点 bgcolor（会与 ComfyUI 原生高亮打架、导致闪烁）");
  ok(!/boxcolor\s*=/.test(codeOnly),
     "不自己改节点 boxcolor（同上）");

  // 4) 必须把浏览器 clientId 推给后端，否则执行事件定向发不到这个页面。
  //    注意：取法必须是 getApi()，不能是裸 api —— 裸引用会让模块顶层抛错。
  ok(/client_id:\s*\(\(getApi\(\) \|\| \{\}\)\.clientId\) \|\| undefined/.test(src),
     "推送画布时带上 clientId（执行事件才能定向回来），且经 getApi() 安全获取");

  // 5) 事件频率高，必须节流。没有节流时 progress 每步一条，
  //    一次 30 步的采样就是 30 条 DOM 插入，时间线直接刷屏。
  ok(/EXEC_MIN_GAP_MS/.test(src) && /EXEC_PCT_STEP/.test(src),
     "进度事件节流（时间 + 百分比双阈值）");
  ok(/pct === execWatch\.lastPct/.test(src), "百分比未变不重复写");

  // 6) 本地事件必须走独立追加函数。
  //    走 appendEvents 会被 `(e.seq||0) > lastSeq` 全过滤掉 ——
  //    本地事件没有 seq，一条都显示不出来，而且不会报错。
  ok(/function appendLocalEvent/.test(src), "本地事件有独立渲染入口");
  ok(/appendLocalEvent/.test(src) && /execWatch\.seen\+\+/.test(src),
     "本地事件直接追加（不受 seq 过滤影响）");

  // 7) 转发只在面板发起的任务期间开启。
  //    常开会把用户自己点 Queue 的事件也灌进对话记录。
  ok(/execWatch\.on = true/.test(src) && /execWatch\.on = false/.test(src),
     "转发有明确的开关（任务开始开、结束关）");

  console.log("[9] 搭建期实时回写：图一改画布就动");

  // 后端节流发布器。
  // ⚠️ 2026-12 拆分后画布相关代码在 graph_state.py、任务在 jobs.py，
  //    plugin.py 只剩路由。断言的落点必须跟着代码走 —— 否则断的是空文件，
  //    /test(py)/ 全部 false，红得莫名其妙。
  const py = fs.readFileSync("myagent/graph_state.py", "utf8")
           + "\n" + fs.readFileSync("myagent/jobs.py", "utf8");

  ok(/class _GraphPublisher/.test(py), "后端有节流回写器");
  ok(/_PUBLISH_MIN_GAP/.test(py), "有最小间隔（否则画布闪成幻灯片）");
  // 这条是最隐蔽的一个 bug：水位线如果用常量，第一次推成功后
  // version 涨了，第二次就命中"版本不一致⇒用户切走了图⇒丢弃"，
  // 于是整个任务只同步一刀，后面的改动全部静默丢失。
  ok(/self\.consumed_ver = _GRAPH\.get\("version"/.test(py),
     "推送成功后同步水位线（否则只同步第一次）");
  ok(/publisher\.tick\(\)/.test(py), "改图工具成功后触发回写");
  ok(/quiet=True/.test(py), "节流回写不刷时间线（避免冲掉真正进展）");
  // 收尾必须用发布器的最新水位线，用旧的会被判成"别人改了图"而丢弃
  ok(/publisher\.consumed_ver if publisher is not None else canvas_ver/.test(py),
     "收尾回写用发布器最新水位线");

  // 8) client_id 必须走正式 setter，且拒绝空值。
  //    空 client_id 会让 execution.py 的 `if server.client_id is not None`
  //    整段跳过 —— 执行照跑、界面零进度、还不报错，是最难查的一类。
  const comfy = fs.readFileSync("myagent/comfy.py", "utf8");
  ok(/@client_id\.setter/.test(comfy), "ComfyClient 有 client_id 正式 setter");
  ok(/isinstance\(value, str\) and value/.test(comfy),
     "setter 拒绝空串/非字符串（否则执行进度静默丢失）");
  ok(/ctx\.client\.client_id = _browser_cid/.test(py),
     "用 setter 而非直接改私有属性");

  console.log("[10] 增量连线 diff（不闪的关键）");
  // 旧实现「全部断开再全部重连」，功能对但视觉上画布会哆嗦。
  // 搭建期 0.45s 一次回写，哆嗦连成片就像抽搐 —— 正是用户要求避免的。
  ok(/已经连对了/.test(src), "已连对的槽位直接跳过（静置时画布不动）");
  ok(/String\(curSrcId\) === wantSrcId/.test(src), "按 源节点+源槽位 比对是否已连对");
  ok(/Array\.isArray\(lk\)/.test(src),
     "兼容老版数组式 link（否则每次都误判未连，又退化回会闪）");
  ok(/origin_id/.test(src) && /origin_slot/.test(src), "新版对象式 link 字段");
  // 必须只对差异槽位 disconnect，不能无条件全断
  ok(!/for \(let i = 0; i < n\.inputs\.length; i\+\+\) \{\s*const inp = n\.inputs\[i\];\s*if \(!inp \|\| inp\.link == null\) continue;\s*try \{\s*if \(typeof n\.disconnectInput/.test(codeOnly),
     "不再无条件断开全部输入");

  console.log("[11] clientId 就绪等待（刷新后首个任务的隐藏失效）");
  // api.clientId 要等 ws 的 status 事件才赋值。启动时立刻推图很可能
  // 早于这个时刻 → 推上去的 client_id 是 undefined → bound_canvas=False
  // → agent 借不到浏览器 id → 画布看不到进度。
  // 这个 bug 只在"刷新后第一次跑任务"时出现，很容易漏测。
  ok(/function watchClientId/.test(src), "有 watchClientId（常驻守望，不靠一次性超时）");
  // 回归：不能退回「等 X 秒就放弃」的旧实现。
  // 旧版 waitForClientId(8000) 在 ws 晚握手 / 断线重连拿到新 sid 两种场景下
  // 会让整次会话都借不到 clientId（bound_canvas 永久 False），且永不自愈。
  ok(!/function waitForClientId/.test(src), "不再有一次性超时的 waitForClientId");
  ok(/cid !== last/.test(src), "clientId 变化时重新推送（ws 重连会换新 sid）");
  ok(!/if \(cid\) \{ resolve\(cid\); return; \}/.test(codeOnly),
     "没有「拿到一次就结束」的旧逻辑");
  ok(/api\.clientId/.test(src), "读 api.clientId");
  ok(/pushGraphOnce\(true\)/.test(src), "拿到 id 后强制重推一次（绕过去重）");
  ok(/canvasSync\.lastSent = ""/.test(src), "清 lastSent 以突破内容去重");

  console.log("[11b] localStorage 只存字符串（防输入框显示 [object Object]）");
  // 踩过：`saveState({ goal, workspace: workspace.value })` —— goal 是 DOM
  // 元素，JSON.stringify 把它变成 "[object Object]" 落盘，刷新后又回填到
  // 输入框。用户看到输入框里写着 [object Object]，以为是自己打的字。
  // 这条断言要求 saveState 里传 DOM 元素的地方必须显式取 .value。
  {
    const known = ["goal", "workspace", "ckpt", "baseUrl", "model", "apiKey",
                   "modelName", "protocol", "maxTokens", "temperature",
                   "timeout", "maxTurns", "enhModeSel", "modelPicker"];
    const bad = [];
    const re = /saveState\(\{([\s\S]{0,500}?)\}\)/g;
    let m;
    while ((m = re.exec(src))) {
      const body = m[1];
      for (const name of known) {
        // 裸引用：前面是 { 逗号或空白，后面不是 . 或 单词字符
        const bare = new RegExp(`(^|[{,\\s])${name}(?![\\w$.])`);
        if (bare.test(body) && !new RegExp(`${name}\\.value`).test(body)) {
          bad.push(name);
        }
      }
    }
    ok(bad.length === 0,
       "saveState 不传 DOM 元素" + (bad.length ? " → " + [...new Set(bad)].join(",") : ""));
  }

  console.log("[13] 实时画布与可视运行（问题 1 的两个根因）");
  // 用户反馈「实时画布处理，没有实时连线以及可视运行」。
  // 排查出三个叠加根因，这里逐条锁死，防止以后回归：
  //   A. 后端 tick() 节流后直接 return，没有 trailing 补偿 → 只推 1 帧
  //      （后端侧由发布器单测验，这里验前端配合）
  //   B. 前端 GRAPH_SYNC_MS=3000 → 后端推 8 帧也只拉到 1 帧
  //   C. 后端 apply_payload 单值覆盖 → 中间帧被吞
  // 前端要做的两件事：运行期加快节拍、按节奏重放帧队列。

  // ---- B：运行期必须有明显更快的节拍 ----
  ok(/GRAPH_SYNC_FAST_MS\s*=\s*\d+/.test(src),
     "定义了运行期快节拍 GRAPH_SYNC_FAST_MS");
  {
    const m = src.match(/GRAPH_SYNC_FAST_MS\s*=\s*(\d+)/);
    const fast = m ? Number(m[1]) : -1;
    ok(fast > 0 && fast <= 500,
       `运行期节拍 ≤500ms（实际 ${fast}ms，要跟上后端 0.45s 一推）`);
    const m2 = src.match(/GRAPH_SYNC_MS\s*=\s*(\d+)/);
    const slow = m2 ? Number(m2[1]) : -1;
    ok(slow >= 2000, `静置节拍仍 ≥2s（实际 ${slow}ms，空闲不浪费请求）`);
    ok(!/setInterval\(tick, GRAPH_SYNC_MS\)/.test(src),
       "不再用固定 setInterval（否则运行期还是 3 秒一拉）");
  }

  // ---- C：帧队列 + 按节奏重放 ----
  ok(/frameQueue\s*:\s*\[\]/.test(src), "canvasSync 初始化了 frameQueue");
  ok(/function pumpFrameQueue\(\)/.test(src), "有帧泵 pumpFrameQueue");
  ok(/function sleepMs\(/.test(src), "有 sleepMs 用于帧间节流");
  ok(/canvasSync\.frameQueue\.shift\(\)/.test(src), "帧泵从队列头部取帧");
  ok(/canvasSync\.frameQueue\.push\(/.test(src), "拉取到的新帧入队");
  ok(/await sleepMs\(gap\)/.test(src), "帧之间有间隔（否则视觉上还是一次性）");
  {
    // 队列积压时要加速，否则画布永远落后
    const m = src.match(/frameQueue\.length\s*>\s*(\d+)\s*\?\s*(\d+)\s*:\s*(\d+)/);
    ok(!!m, "帧间延时按队列深度自适应（积压时加速）");
    if (m) {
      const [, deep, fastGap, normalGap] = m.map(Number);
      ok(fastGap < normalGap,
         `积压时更快（${fastGap}ms < ${normalGap}ms）`);
      ok(deep >= 5, `积压阈值合理（>${deep - 1} 帧才开始加速）`);
    }
  }
  // 水位线必须推到「已入队的最新帧」，不是「已应用的帧」
  // 否则同一个 since 会被反复拉回同一批帧，队列无限膨胀。
  ok(/lastApplyVersion\s*=\s*newest\.version/.test(src),
     "水位线推到已入队最新帧（防重复拉取）");

  // ---- 打开页面时不能把 agent 回写顶掉 ----
  // 端到端实测：浏览器标签页每 3s 把手里旧图 POST 上去 → 后端 version 被
  // 顶高 → publisher 的 cur_ver != consumed_ver 判「图被换了」→ agent 的
  // 全部回写被静默丢弃（25 帧变 5 帧、图只建到 4 节点）。
  // 所以运行期必须「只拉不推」，且 serverBusy 与 canvasBusy 必须分开存。
  ok(/let serverBusy = false/.test(src), "有独立的 serverBusy 标记");
  ok(/serverBusy = d\.busy/.test(src),
     "serverBusy 每轮被后端值覆盖（外部任务结束能自己回落）");
  ok(!/canvasBusy = canvasBusy \|\| d\.busy/.test(src),
     "不能用 || 把后端 busy 灌进 canvasBusy（会永久卡在只拉不推）");
  ok(/canvasBusy \|\| serverBusy \|\| midReplay/.test(src),
     "运行期三种情况都只拉不推");
  ok(/const fast = canvasBusy \|\| serverBusy/.test(src),
     "后端有任务时前端也走快节拍（别人的任务也要实时看）");

  // ==== 可视运行 ====
  ok(/function installCanvasOverlay\(/.test(src), "有画布绘制钩子安装函数");
  ok(/function drawExecOverlay\(/.test(src), "有执行态叠加绘制");
  ok(/function followActiveNode\(/.test(src), "有自动跟随正在执行的节点");
  ok(/function clearExecVisual\(/.test(src), "有视觉清理（任务结束不留脏高亮）");
  ok(/function markNode\(/.test(src), "有节点状态标记");
  ok(/nodeStates\s*:\s*new Map\(\)/.test(src), "execWatch 有 nodeStates 记录各节点状态");
  ok(/activeNode\s*:\s*""/.test(src), "execWatch 有 activeNode");

  // 关键：**必须链式保留**官方 onDrawForeground。
  // 官方自己也用这个钩子（core 包里是 e?.call(this,t,n) 的形式包装），
  // 直接赋值会干掉官方的选中框绘制 —— 用户会觉得"选中节点没反应了"。
  ok(/const prev = cv\.onDrawForeground/.test(src),
     "包钩子前先保存官方实现");
  ok(/prev\.call\(this, ctx, area\)/.test(src),
     "链式调用官方 onDrawForeground（不覆盖官方选中框）");
  ok(/try\s*\{\s*if \(typeof prev === "function"\)/.test(codeOnly.replace(/\s+/g, " ")) ||
     /typeof prev === "function"/.test(src),
     "官方实现抛错不能阻断我们的绘制");

  // 自动跟随必须只在「节点不在视口内」时才动，
  // 否则用户手一拖画布就被抢回去，比看不见更烦人。
  ok(/visible_area/.test(src), "跟随前检查节点是否已在视口内");
  ok(/if \(cx >= vx && cx <= vx \+ vw && cy >= vy && cy <= vy \+ vh\) return;/.test(src),
     "节点在视口内时不平移（不抢用户对画布的控制）");
  ok(/FOLLOW_MIN_GAP_MS/.test(src), "跟随有最小间隔节流");

  // 事件处理必须真的驱动视觉，否则上面这些全是死代码
  ok(/markNode\(id, "running"\)/.test(src), "executing 事件标记节点 running");
  ok(/followActiveNode\(\)/.test(src), "executing 事件触发跟随");
  ok(/installCanvasOverlay\(\)/.test(src), "执行期装上钩子");
  ok(/execWatch\.execPct = pct/.test(src), "进度写进 execWatch 供画布绘制");
  ok(/markNode\(badId, "error"\)/.test(src), "出错节点标红");

  // 清理必须覆盖三条路径：正常完成 / 出错 / 任务轮询收尾
  {
    const n = (src.match(/clearExecVisual(Later)?\(/g) || []).length;
    ok(n >= 4, `清理调用覆盖多路径（找到 ${n} 处）`);
  }

  console.log("[14] 多对话 / 历史对话（localStorage 持久化）");
  // 要让「切换会话」真的不串味，这几条必须同时成立：
  //   ① 会话数据存独立的 key，不能混进配置 key（否则改个温度都要
  //      序列化几百 KB 对话，而且 saveState 的合并清洗会顺手把对话洗掉）
  //   ② 配额顶满要有救援（顶满后 setItem 抛错，不处理则**之后所有保存
  //      静默失败** —— 用户以为存上了，刷新全没）
  //   ③ 切换/删除/新建前必须先停轮询，否则上一条会话的 poll 回调继续
  //      往新会话的 DOM 里灌事件
  //   ④ 历史重放必须复用实时渲染函数，否则同一条对话「实时长一个样、
  //      切回去长另一个样」
  //   ⑤ appendEvents 的 seq 去重不能一刀切（历史重放的 seq 会从 0 开始）

  // ---- ① 存储 key 独立 ----
  ok(/CONV_KEY\s*=\s*["']myagent\.conversations\.v1["']/.test(convSrc),
     "会话用独立 key myagent.conversations.v1");
  ok(/STATE_KEY\s*=\s*["']myagent\.panel\.state["']/.test(src),
     "配置仍是 myagent.panel.state");
  ok(!/localStorage\.setItem\(\s*STATE_KEY[^)]*conv/i.test(codeOnly),
     "会话不写进配置 key");
  {
    // saveState 的函数体里不能出现 convs / conversations
    const m = /function saveState\([\s\S]{0,900}?\n\}/.exec(codeOnly);
    ok(m && !/conv/i.test(m[0]), "saveState 不掺会话数据");
  }
  // 配置和会话必须各写各的
  ok(/function loadConvs\(/.test(convCode) && /function saveConvs\(/.test(convCode),
     "有独立的 loadConvs / saveConvs");
  ok(/localStorage\.getItem\(CONV_KEY\)/.test(convSrc), "读会话走 CONV_KEY");
  ok(/localStorage\.setItem\(CONV_KEY/.test(convSrc), "写会话走 CONV_KEY");

  // ---- ② 配额救援 ----
  ok(/QuotaExceededError|catch\s*\{\s*\/\* 配额满/.test(convSrc) || /配额/.test(convSrc),
     "配额问题有处理（不静默吞掉写入失败）");
  ok(/CONV_MAX\s*=\s*\d+/.test(convSrc), "会话条数有上限 CONV_MAX");
  ok(/CONV_EVENTS_MAX\s*=\s*\d+/.test(convSrc), "单会话事件数有上限 CONV_EVENTS_MAX");
  // 救援必须真的降级重写，而不是 catch 里什么也不做
  {
    const m = /function saveConvs\([\s\S]*?\n\}/.exec(convCode);
    const body = m ? m[0] : "";
    ok((body.match(/tryWrite\(\)/g) || []).length >= 2,
       "saveConvs 失败后会降级重试（tryWrite 多次调用）");
    ok(/\.slice\(0, keep\)/.test(body) || /slice\(-40\)/.test(body),
       "救援时会真的砍掉旧内容");
    ok(/return false/.test(body), "彻底写不进时返回 false（不假装成功）");
  }
  ok(/\.splice\(0, m\.events\.length - CONV_EVENTS_MAX\)/.test(codeOnly),
     "事件封顶时丢头保尾（保留最接近结论的部分）");

  // ---- ③ 切换/删除/新建前必须先停轮询 ----
  for (const fn of ["switchConv", "deleteConv", "startNewConv"]) {
    const re = new RegExp(`function ${fn}\\([\\s\\S]{0,600}?\\n  \\}`);
    const m = re.exec(codeOnly);
    const body = m ? m[0] : "";
    ok(!!m, `有 ${fn}`);
    ok(/stopPoll\(\)/.test(body), `${fn} 先 stopPoll（不让旧会话的事件灌进新会话）`);
    ok(/turnRefs = null/.test(body), `${fn} 清空 turnRefs`);
  }
  // switchConv 必须在 paint 之前就把 activeId 换掉，否则 paint 读的是旧会话
  {
    const m = /function switchConv\([\s\S]*?\n  \}/.exec(codeOnly);
    const body = m ? m[0] : "";
    const iSet = body.indexOf("convs.activeId = id");
    const iPaint = body.indexOf("paintConv(");
    ok(iSet >= 0 && iPaint > iSet, "switchConv 先换 activeId 再 paintConv");
  }

  // ---- ④ 历史重放复用实时渲染函数 ----
  {
    const m = /function paintConv\([\s\S]*?\n  \}/.exec(codeOnly);
    const body = m ? m[0] : "";
    ok(!!m, "有 paintConv（历史重放）");
    ok(/appendUserMessage\(/.test(body), "重放用户消息复用 appendUserMessage");
    ok(/createAgentTurn\(/.test(body), "重放 agent 回合复用 createAgentTurn");
    ok(/appendEvents\(/.test(body), "重放事件复用 appendEvents");
    ok(/renderFinalAnswer\(/.test(body), "重放答复复用 renderFinalAnswer");
    // 重放前必须清场，否则新旧叠加
    ok(/chat\.innerHTML = ""/.test(body), "重放前清空消息区");
    ok(/resetTimeline\(\)/.test(body), "重放前复位时间线");
    // 重放必须复位 lastSeq：历史事件的 seq 从 1 开始，
    // 用当前（可能已经很大的）lastSeq 去过滤会把它们全挡掉
    ok(/lastSeq = 0/.test(body), "重放前复位 lastSeq（否则历史一片空白）");
  }

  // ---- ⑤ appendEvents 的 seq 过滤不能一刀切 ----
  // 旧写法 `(e.seq||0) > lastSeq` 会把 seq=0 / 无 seq 的事件全挡掉，
  // 而本地执行事件恰恰没有 seq → 历史重放整段空白。
  ok(!/\(e\.seq\s*\|\|\s*0\)\s*>\s*lastSeq/.test(codeOnly),
     "没有 (e.seq||0) > lastSeq 的一刀切过滤");
  {
    const m = /const fresh = events\.filter\([\s\S]{0,400}?\}\);/.exec(codeOnly);
    const body = m ? m[0] : "";
    ok(!!m, "appendEvents 用 fresh 过滤");
    ok(/typeof s !== "number" \|\| s <= 0\) return true/.test(body),
       "无 seq 的事件放行（本地执行事件不能被吞）");
  }

  // ---- 会话写入口必须真的被调用（否则存了也白存） ----
  ok(/pushConvUser\(/.test(codeOnly), "发消息时存档用户消息");
  ok(/pushConvAnswer\(/.test(codeOnly), "poll 收尾时存档答复");
  {
    // 答复必须同时「封口」，否则下一次说话的新事件会继续堆在上一条里
    const m = /function pushConvAnswer\([\s\S]*?\n  \}/.exec(codeOnly);
    ok(m && /closed = true/.test(m[0]), "答复写入时封口（closed = true）");
  }
  ok(/function convAgentMsg\([\s\S]{0,300}?!m\.closed/.test(codeOnly),
     "取「正在写」的消息时跳过已封口的");
  // 本地执行事件也要进存档
  {
    const m = /function appendLocalEvent\([\s\S]*?\n  \}/.exec(codeOnly);
    ok(m && /pushConvEvent\(ev\)/.test(m[0]), "本地执行事件也进会话存档");
  }
  // appendEvents 内也要存档（后端事件唯一入口）
  {
    const m = /function appendEvents\([\s\S]*?\n  \}/.exec(codeOnly);
    ok(m && /pushConvEvent\(ev\)/.test(m[0]), "后端事件在 appendEvents 里存档");
  }
  // 标题只用首句起，别每次覆盖
  ok(/if \(c\.title === "新对话" \|\| !c\.title\)/.test(codeOnly),
     "标题只在没起过名时用首句（不会一路跳）");
  ok(/function titleFrom\(/.test(convCode), "有 titleFrom 提炼标题");

  // ---- 刷新后要恢复上次会话 ----
  ok(/paintConv\(true\)/.test(codeOnly), "启动时静默重放上次会话（刷新不丢）");
  // 启动处不能再无条件 renderWelcome（会盖掉刚重放的历史）
  {
    // 允许 paintConv 内部调用 renderWelcome，但 createPanel 末尾的
    // 独立 renderWelcome() 调用必须去掉
    const tail = codeOnly.slice(codeOnly.lastIndexOf("return panel"));
    ok(!/^\s*renderWelcome\(\);?\s*$/m.test(tail), "组装末尾不再单独 renderWelcome");
  }

  // ---- localStorage 脏数据不能让面板打不开 ----
  {
    const m = /function loadConvs\([\s\S]*?\n\}/.exec(convCode);
    const body = m ? m[0] : "";
    ok(/catch\s*\{/.test(body), "loadConvs 有 try/catch 兜底");
    ok(/emptyConvStore\(\)/.test(body), "异常时退化成空仓库");
    ok(/typeof c\.id === "string" && Array\.isArray\(c\.messages\)/.test(body),
       "逐条清洗缺字段的会话");
    ok(/if \(d\.activeId && !d\.items\.some\(\(c\) => c\.id === d\.activeId\)\) d\.activeId = "";/.test(body),
       "activeId 指向不存在的会话时归零");
  }

  console.log("[12] 模块顶层零风险（防「面板整个消失」）");
  // 踩过：加了 `import { api } from "../../scripts/api.js"`，
  // 结果侧边栏 Agent 标签整个消失，服务、JS、静态资源全 200，看不出问题。
  //
  // 原因：scripts/api.js 是 shim，内容只有一行
  //     export const api = window.comfyAPI.api.api;
  // 它在**模块求值时**立刻读 window.comfyAPI.api。若扩展脚本求值
  // 早于主包挂载该字段 → TypeError → ESM 顶层抛错 → **整个模块**加载
  // 失败 → app.registerExtension 压根没执行 → 没有 tab。
  // 这个失败模式比"功能不对"严重得多：功能坏了用户还能反馈，入口没了
  // 用户只觉得"东西不见了"，且控制台之外毫无线索。
  //
  // 因此：api 一律运行时经 getApi() 取，拿不到就降级。
  ok(/^import \{ app \} from "\.\.\/\.\.\/scripts\/app\.js";$/m.test(src),
     "只 import app");
  ok(!/^import \{[^}]*\bapi\b[^}]*\} from/m.test(src),
     "不顶层 import api（否则整个模块加载失败、面板消失）");
  ok(/function getApi\(\)/.test(src), "有运行时安全取 api 的 getApi()");
  ok(/window\.comfyAPI && window\.comfyAPI\.api/.test(src),
     "getApi() 直接从 window.comfyAPI 取，不依赖 shim");
  // getApi() 必须容错：任何"取不到"都要返回 null 而不是抛错
  ok(/catch \(e\) \{\s*return null;/.test(codeOnly.replace(/\n\s*/g, " ")) ||
     /catch\s*\(e\)\s*\{\s*return null/.test(src), "getApi() 内部 try/catch 兜底返回 null");

  // ---- 反向断言：任何一处裸 `api.x` 都会重新引入 ReferenceError ----
  // 允许的形态只有三种：`const api = getApi()` 得到的局部变量、
  // 注释文字、以及 `getApi()` 内部。这里用「赋值前是否声明」近似判断：
  // 只要出现裸 api. 且该函数内没有 `const api = getApi()` 就报警。
  {
    const lines = codeOnly.split("\n");
    const bad = [];
    // 找出所有含 `api.` 的行（排除 getApi 定义内部、排除形如 xxx.api. 的）
    for (let i = 0; i < lines.length; i++) {
      const l = lines[i];
      if (!/(^|[^.\w$])api\./.test(l)) continue;
      if (/window\.comfyAPI/.test(l)) continue;   // getApi() 自身实现
      if (/^\s*\*/.test(l)) continue;             // 块注释正文
      // 向上回溯到**所在函数的起点**，看那个函数里有没有 `const api = getApi()`。
      //
      // 不能用固定行数窗口（原来是 200 行）：加了画布叠加代码后，
      // initExecutionBridge 里 `const api = getApi()` 与
      // `api.addEventListener(...)` 之间的距离被推过了 200 行，
      // 于是这处**完全合法**的局部变量被误判成裸引用。
      // 按函数边界回溯才稳：函数内的 api 一定是局部的。
      let guarded = false;
      for (let j = i; j >= 0; j--) {
        if (/const api = getApi\(\)/.test(lines[j])) { guarded = true; break; }
        // 碰到本函数的起点（顶格 function/async function）就停
        if (/^(async )?function \w/.test(lines[j])) break;
      }
      if (!guarded) bad.push(`${i + 1}: ${l.trim()}`);
    }
    ok(bad.length === 0,
       "无未受保护的裸 api 引用" + (bad.length ? " → " + bad.slice(0, 3).join(" | ") : ""));
  }
}

console.log("\n" + (fails === 0 ? "全部通过" : `${fails} 项失败`));
process.exit(fails === 0 ? 0 : 1);
