const APP_LANGUAGE_KEY = 'omni_ui_language';
const ZH_UI = Object.freeze({
  'Language': '界面语言', 'System language': '跟随系统',
  'Relay connected': 'Relay 已连接', '{count} session': '{count} 个会话', '{count} sessions': '{count} 个会话',
  'Filters': '筛选', 'Clear filters': '清除筛选', 'Apply filters': '应用筛选',
  'Space': '空间', 'Source': '来源', 'All spaces': '全部空间', 'All sources': '全部来源', 'Unavailable space': '不可用的空间',
  'AI Type': 'AI 类型', 'All AI types': '全部 AI 类型',
  'No sessions match these filters.': '没有符合这些筛选条件的会话。', 'No sessions or terminals to display in this space.': '此空间暂无可显示的会话或终端。',
  'The relay is not listing the panes in this space.': '中继当前未展示此空间中的窗格。',
  'Answer required': '待回答', 'Status updated just now': '状态刚刚更新', 'Status updated {age} ago': '状态更新于 {age}前',
  'Esc may interrupt work or dismiss a prompt.': 'Esc 可能中断任务或关闭提示。',
  'Start the relay with': '运行中继：', 'Custom {mode} palette.': '自定义{mode}配色。', '{count} agents': '{count} 个 Agent',
  'Uploading {done} of {total}…': '正在上传 {done} / {total}…', 'The demo relay is read-only.': '演示中继仅供查看。',
  'pane target changed; reopen its actions': '目标窗格已变化，请重新打开。',
  'pane target is unavailable; reopen its actions': '目标窗格不可用，请重新打开。',
  'agent is blocked; answer the current question instead': 'Agent 正在等待，请先处理当前问题。',
  'Voice dictation unavailable': '语音输入不可用。',
  'Monitor & approve agents from your phone': '在手机上查看 Agent 状态并处理审批',
  'Try Demo': '试用演示', 'Connect your own:': '连接自己的中继：',
  '1. Run:': '1. 运行：', '2. Tap ⚙ → paste the wss:// URL': '2. 打开设置 → 粘贴 wss:// 地址',
  'Sort oldest first': '按时间从早到晚', 'Sort newest first': '按时间从晚到早',
  'Collapse {section}': '收起{section}', 'Expand {section}': '展开{section}', 'New tab here': '新建标签页',
  'Focus in Herdr': '在 Herdr 中聚焦', 'Focus in Rex': '在 Rex 中聚焦',
  'Rename Tab': '重命名标签页', 'Close Tab': '关闭标签页', 'The action was not confirmed.': '未确认操作成功。',
  'Rename Agent': '重命名 Agent', 'Interrupt (Esc)': '中断（Esc）',
  "session '{name}' is not running": '会话「{name}」未运行',
  ' …clipped': ' …已截断', 'showing the first {count} lines': '显示前 {count} 行',
  'this question requires direct interaction with the pane': '此问题需要在终端内操作。',
  'response does not match an option on the current question': '回复与当前问题的选项不匹配。',
  'This pane names no agent session, so there is no transcript to read.': '此窗格没有关联的 Agent 会话，因此无法读取对话。',
  "No transcript file was found for this pane's session yet.": '还没有找到此会话的对话记录。',
  "This relay cannot read this agent's transcript format yet.": '此中继还不支持该 Agent 的记录格式。',
  'Transcript history is switched off on this relay.': '此中继已关闭对话记录。',
  'Could not read the transcript. Pull back and try again.': '无法读取记录，请返回后重试。',
  'Only the interface is translated. Commands, terminal output and messages stay unchanged.': '只翻译界面。命令、终端输出和消息保留原文。',
  'Settings': '设置', 'Timeline': '动态', 'Appearance': '外观', 'Auto': '自动', 'Light': '浅色', 'Dark': '深色', 'Custom': '自定义',
  'light': '浅色', 'dark': '深色', 'Now {mode}.': '当前为{mode}。', 'Using a custom palette.': '正在使用自定义配色。',
  'Auto follows the system.': '自动模式跟随系统。', 'Customize colors': '自定义配色', 'Palette JSON': '配色 JSON',
  'Edit or paste a palette JSON, then apply to enable Custom. Use #RRGGBB colors with at least 4.5:1 text contrast. This changes the web interface and history, not live terminal colors.': '编辑或粘贴配色 JSON，然后应用。请使用 #RRGGBB 格式，并保持至少 4.5:1 的文字对比度。配色只影响界面和对话记录，不改变终端颜色。',
  'Apply custom colors': '应用自定义配色', 'Reset custom colors': '重置自定义配色', 'Reading & Display': '阅读与显示',
  'Open agents in Chat view': '默认打开对话', 'Start with the transcript when available; ordinary terminals open in Terminal.': '有记录时优先打开对话；普通终端仍打开终端视图。',
  'Compact terminal header': '精简会话顶部', 'Hide the app bar in sessions. Settings stays available in the session header.': '在会话中隐藏应用顶栏，仍可从会话标题栏进入设置。',
  'On': '开启', 'Off': '关闭', 'Customize terminal keys': '自定义终端快捷键',
  'Choose the keys that appear below the terminal. The full keyboard is still available.': '选择终端底部显示的快捷键。完整键盘仍可使用。',
  'Keys on the terminal bar': '终端快捷键', 'Reset keys': '恢复默认快捷键', 'Relay URL': '中继地址', 'Token (optional)': '令牌（可选）', 'shared secret': '共享令牌',
  'Connect': '连接', 'Setup guide →': '设置指南 →', 'Saved Sessions': '已保存的连接', '+ Save Current Session': '+ 保存当前连接',
  'Switch between multiple herdr relays.': '在多个中继之间切换。', 'No saved sessions': '没有已保存的连接',
  'Push Notifications': '推送通知', 'Enable Push': '开启推送', 'Disable Push': '关闭推送', 'Enabled': '已开启', 'Disabled': '已关闭',
  'Get notified when agents are blocked, even with this tab closed.': '当 Agent 等待处理时收到通知，即使这个标签页已关闭。',
  'Push not supported in this browser': '此浏览器不支持推送', 'VAPID key not configured on relay': '中继未配置 VAPID 密钥',
  'Status': '状态', 'Connected': '已连接', 'Not connected': '未连接', 'live': '在线', 'connecting…': '正在连接…', 'offline': '离线',
  'Reconnecting…': '正在重新连接…', 'Offline': '已离线', 'Switch herdr session': '切换 Herdr 会话', 'herdr sessions': 'Herdr 会话', 'sessions ▾': '会话 ▾',
  'syncing…': '同步中…', 'Syncing…': '同步中…', 'Syncing · cached': '同步中 · 缓存',
  'Offline · cached': '已离线 · 缓存', 'Reconnecting · cached': '重新连接中 · 缓存',
  'Pane unavailable': '窗格不可用', 'Scrollback · paused': '历史输出 · 已暂停',
  'Wait for the relay to sync. Your text is still here.': '请等中继同步完成，输入内容已保留。',
  'Tab panes': '当前标签页的窗格', 'Pane layout: {tab}': '{tab}的窗格布局',
  'View mode': '视图', 'Inbox': '收件箱', 'Spaces': '项目', 'Project location': '当前项目', 'Sources': '来源', 'Filter by runtime source': '按运行环境筛选',
  'Agents': 'Agent', 'Terminals': '终端', 'Projects': '项目', 'Local': '本机',
  'Jump to a session': '跳到会话', 'Search…': '搜索…', 'Search agents, terminals and projects.': '搜索 Agent、终端和项目。',
  'No matching agents, terminals or projects.': '没有匹配的 Agent、终端或项目。', 'Several hosts use this pane ID.': '多个主机使用同一个窗格 ID，无法安全定位。',
  'Needs you': '待处理', 'Ready · unseen': '完成未读', 'Working': '运行中', 'Recent': '最近', 'Agent actions': 'Agent 操作', 'Agent actions (pinned)': 'Agent 操作（已置顶）',
  'Pin': '置顶', 'Unpin': '取消置顶', 'Mark read': '标为已读', 'Send Esc': '发送 Esc', 'Esc sent': '已发送 Esc',
  'All': '全部', 'Tabs': '标签页', 'Tab {number}': '标签页 {number}', '{count} needs': '{count} 待处理', '{count} live': '{count} 运行中',
  'No matching spaces or terminals.': '没有匹配的项目或终端。', 'No agents running.': '暂无运行的 Agent。', 'open Spaces →': '打开项目 →',
  '{count} terminal': '{count} 个终端', '{count} terminals': '{count} 个终端', 'Waiting for agents…': '等待 Agent…', 'switching…': '正在切换…',
  'This tab has no panes.': '此标签页没有窗格。', 'This space has no panes.': '此项目没有窗格。', '(empty tab)': '（空标签页）',
  'Pane map': '窗格地图', 'Hide pane map': '收起窗格地图', 'Loading pane layout…': '正在加载窗格布局…', 'Layout unavailable. Use the pane list.': '布局不可用，请使用窗格列表。',
  'Back to agent list': '返回 Agent 列表', 'Session view': '会话视图', 'Terminal': '终端', 'Chat': '对话', 'Terminal options': '终端选项',
  'Find in output': '在输出中查找', 'Refresh pane': '刷新窗格', 'Smaller terminal text': '缩小终端字体', 'Larger terminal text': '放大终端字体',
  'Terminal layout': '终端布局', 'Auto': '自动', 'Original layout': '原始布局', 'Phone reading': '手机阅读',
  'Lines wrap to fit the screen.': '长行折到屏幕宽度。', 'Swipe sideways to see all columns.': '横滑查看所有列。',
  'Panes in this space, by tab': '当前项目的窗格，按标签页分组', 'Filter loaded turns...': '搜索已加载的消息…', 'Find': '查找', 'Filter loaded turns': '搜索已加载的消息',
  'Tools': '工具', 'Show tool calls': '显示工具记录', 'Find in output...': '在输出中查找…', 'Previous': '上一个', 'Next': '下一个', 'Close': '关闭',
  'Loading…': '加载中…', 'Scroll to bottom': '回到最新', 'Compose prompt': '编辑消息', 'Clear': '清空', 'Close composer': '关闭编辑器',
  'Write a multi-line prompt or paste code…': '输入多行消息或粘贴代码…', 'Voice dictation': '语音输入', '🎤 Dictate': '🎤 听写', '⏹ Stop': '⏹ 停止',
  'Draft saved locally': '草稿保存在本机', 'Send Prompt': '发送消息', 'Quick terminal keys': '终端快捷键', 'Commands': '命令', 'Attach files': '添加附件',
  'Message': '消息', 'Type…': '输入…', 'Reply…': '回复…', 'Multi-line compose': '多行编辑', 'Quick actions': '快捷操作', 'Quick Actions': '快捷操作', 'Keys': '键盘', 'Send': '发送', 'Presets': '预设',
  'Send text from this box': '发送此输入框里的文字', 'Terminal Enter': '终端回车',
  'Search commands…': '搜索命令…', 'Sending…': '发送中…', 'Written to terminal': '已写入终端', 'Not sent. Your draft is kept.': '未发送，草稿已保留。',
  'Delivery not confirmed. Check the terminal before resending.': '未确认送达，重发前请先检查终端。', 'The destination changed. Reopen the pane before sending.': '目标会话已变化，请重新打开后再发送。',
  'Not connected. Your text is still here.': '未连接，输入内容已保留。', 'Answer the current prompt first.': '请先处理当前问题。',
  'prompt changed; refresh and try again': '问题已变化，请刷新后重试。', 'unknown pane_id': '找不到该窗格。', 'text empty or too long': '消息为空或太长。',
  'response empty or too long': '回复为空或太长。', 'free-text response requires a detected question': '未识别到可接收文字的问题，请查看终端。',
  'Not connected. History is unavailable.': '未连接，无法读取聊天记录。', 'History unavailable. Showing live output.': '暂不支持气泡模式，已切回终端视图。',
  'Chat bubble mode is not supported yet': '暂不支持气泡模式',
  'Reconnecting to the conversation': '正在重新连接对话',
  'Waiting for the terminal to report the current conversation.': '正在等待终端确认当前会话。',
  'Switch to Terminal': '切换到终端', 'Retry': '重试',
  'Ordinary terminals only support Terminal view.': '普通终端暂不支持气泡模式，请使用终端视图。',
  'This session is not bound to a readable transcript yet.': '当前会话暂未绑定可读对话记录，请先在终端视图查看。',
  'Multiple panes for this agent share the same folder. Name the session or open it in Herdr TUI to bind chat bubbles safely.': '同目录有多个同类会话，无法安全区分；给会话命名或在 Herdr TUI 中打开后即可启用气泡。',
  'Chat bubbles are not available for panes on another host.': '跨主机窗格暂不支持气泡模式。',
  'Queued': '等待队列', 'Dismiss queued message': '移除队列提示',
  'Conversation history is unavailable.': '对话记录不可用。', 'This conversation has no turns yet.': '这段对话还没有消息。',
  'Loading older…': '加载较早的消息…', 'Load older turns': '加载较早的消息', 'Start of the conversation.': '对话开始',
  'Older turns were not fetched from this host.': '未从此主机获取更早的消息。', 'No loaded turn matches that.': '已加载的消息中没有匹配项。',
  '{shown} in {loaded} loaded': '匹配 {shown} 条，已加载 {loaded} 条', '{loaded} of {total}': '已加载 {loaded} / {total}',
  'New terminal': '新建终端',
  'Creating tab…': '正在新建标签页…', 'Waiting for the new pane…': '正在等待新窗格…',
  'Tab created. Open it from the project.': '标签页已创建，可从项目打开。',
  'Could not confirm creation. Check the project before trying again.': '未确认是否创建成功，重试前请先查看项目。',
  'The target project or tab is unavailable.': '目标项目或标签页不可用。',
  'Run a command…': '运行自定义命令…', 'Shell command': 'Shell 命令', 'Open terminal': '打开终端',
  'Omni opens a new shell. Check the command there and tap Send to run it.': 'Omni 会打开新的 Shell。请在终端核对命令，点发送后才执行。',
  'Command ready. Check it and tap Send to run.': '命令已填好，核对后点发送执行。',
  'The new pane is not a shell. Your command was not sent.': '新窗格不是 Shell，命令未发送。',
  'This program is not available on the relay host.': '中继所在主机找不到此程序。',
  'Live output from the original terminal': '原终端 · 实时输出', 'Chat history': '聊天记录',
  'Live terminal screen': '实时终端屏幕', 'Terminal output': '终端输出',
  'The destination changed. The upload stopped.': '目标会话已变化，已停止上传。',
  '{count} tool actions': '{count} 次工具操作', 'Copy': '复制', 'Copy code': '复制代码', 'Copy message': '复制回复', 'Copied ✓': '已复制 ✓', 'Copied to clipboard': '已复制到剪贴板',
  'Stop': '中断', 'Approval required': '需要确认',
  'Code': '代码', 'you': '你', 'agent': 'Agent', 'note': '备注', 'tool': '工具', 'now': '刚刚', '{count}m': '{count} 分钟', '{count}h': '{count} 小时', '{count}d': '{count} 天',
  'No activity yet. Status changes appear here.': '暂无动态。状态变化会显示在这里。',
  'Right arrow': '右方向键', 'Left arrow': '左方向键', 'Up arrow': '上方向键', 'Down arrow': '下方向键',
  'Snippets': '快捷短语', 'Search snippets…': '搜索短语…', 'Add snippet…': '添加常用短语…', 'Add': '添加',
  'Insert': '填入输入框', 'Delete': '删除', 'No snippets match': '没有匹配的短语',
  'Continue': '继续', 'Run full test suite and report results': '跑全量测试并回报结果',
  'Summarize conclusions and changed files only': '只给结论和改动清单',
  'Investigate root cause only — do not edit code yet': '先别改代码，只排查根因',
  'All Hosts': '全部主机',
  'Aggregate all hosts in Inbox': '在收件箱聚合全部主机',
  'Watch alerts and running agents across every saved relay in one view.': '在一个收件箱同时监控所有已保存主机的待处理与运行中会话。',
  'Git changes': 'Git 变更', 'Refresh': '刷新', 'Wrap': '换行', 'Scroll': '滚动', 'Loading git status…': '正在读取 Git 状态…',
  'Not a Git repository.': '当前目录不是 Git 仓库。', 'Working tree clean.': '工作区干净，暂无改动。',
  'Loading diff…': '正在加载 Diff…', 'No diff to display.': '暂无可展示的差异。',
  'Diff clipped to preview size.': '差异内容过长，已截断预览。',
  'Showing first 200 changed files.': '仅显示前 200 个改动文件。',
  'Insert @path': '插入 @路径',
  'Prompts': '提问', 'Diffs': '改动', 'Errors': '报错',
  'Pair another device': '扫码连接其他设备', 'Show QR Code': '显示配对二维码',
  'Copy Pairing Link': '复制配对链接', 'Pairing QR code': '配对二维码',
  'Anyone who scans this QR code gets access to this relay. Generated locally in your browser.': '扫码即可携带当前 Token 访问该中继；二维码完全在浏览器本地离线生成。',
  'Configure a Relay URL first.': '请先填写 Relay URL。',
  'Pairing URL is too long for a QR code.': '配对链接过长，无法生成二维码。',
  'Keyboard capture': '键盘直通捕获',
  'Capture physical keyboard in Terminal': '在终端视图捕获物理键盘按键',
  'Keyboard capture active — keys go to terminal': '键盘直通已开启，按键将直接发送到终端',
  'Turn off': '关闭',
  'Key could not be sent.': '按键发送失败。',
  'send_keys command failed': '终端按键发送失败。',
  'backend send_keys failed': '后端按键发送失败。',
  'Question {index}/{total}': '问题 {index}/{total}',
  '{count} unanswered': '未答 {count} 题',
  'Submit with unanswered questions?': '存在未回答问题，确认提交？',
  'Previous question': '上一题',
  'Next question': '下一题',
  'Add notes (Tab)': '添加备注 (Tab)',
  'Clear notes (Tab)': '清除备注 (Tab)',
  'Submit (Enter)': '提交 (Enter)',
  'Submit': '提交',
  'Cancel (Esc)': '取消 (Esc)',
  'Type your answer below, then Send': '请在下方输入回答后点击发送',
  'Shortcuts (?)': '快捷键 (?)',
  'Alt modifier': 'Alt 修饰键',
});

let appLanguageChoice = 'auto';
try {
  const saved = localStorage.getItem(APP_LANGUAGE_KEY);
  if (saved === 'en' || saved === 'zh-CN') appLanguageChoice = saved;
} catch (e) {}

function resolvedAppLanguage() {
  if (appLanguageChoice !== 'auto') return appLanguageChoice;
  return /^zh(?:-|$)/i.test(navigator.language || '') ? 'zh-CN' : 'en';
}

function tr(text, values) {
  const translated = resolvedAppLanguage() === 'zh-CN' && Object.hasOwn(ZH_UI, text) ? ZH_UI[text] : text;
  return values ? translated.replace(/\{(\w+)\}/g, (match, name) => Object.hasOwn(values, name) ? values[name] : match) : translated;
}

function applyStaticLocale() {
  document.documentElement.lang = resolvedAppLanguage();
  for (const node of document.querySelectorAll('[data-i18n]')) node.textContent = tr(node.dataset.i18n);
  for (const attr of ['aria-label', 'title', 'placeholder']) {
    for (const node of document.querySelectorAll(`[data-i18n-${attr}]`)) {
      node.setAttribute(attr, tr(node.getAttribute(`data-i18n-${attr}`)));
    }
  }
  const select = document.getElementById('appLanguage');
  if (select) select.value = appLanguageChoice;
}

function setAppLanguage(choice) {
  if (!['auto', 'en', 'zh-CN'].includes(choice)) return;
  appLanguageChoice = choice;
  try { localStorage.setItem(APP_LANGUAGE_KEY, choice); } catch (e) {}
  refreshAppLanguage();
}
function initStaticLocale() {
  for (const attr of ['aria-label', 'title', 'placeholder']) {
    for (const node of document.querySelectorAll(`[${attr}]`)) {
      const text = node.getAttribute(attr);
      if (Object.hasOwn(ZH_UI, text)) node.setAttribute(`data-i18n-${attr}`, text);
    }
  }
  applyStaticLocale();
}


function refreshAppLanguage() {
  applyStaticLocale();
  if (document.querySelector('#agents [data-setup]')) showSetup();
  else render();
  applyTheme();
  renderSessionSelector();
  renderSessions();
  renderTimeline();
  applyNativePrefs();
  renderQuickKeys();
  renderRelayStatus();
  renderReplyStatus();
  if (typeof syncGitWrapBtn === 'function') syncGitWrapBtn();
  if (activePane) renderSessionModes(paneById(activePane));
  applyTerminalLayout();
  renderConversationChrome();
  if (document.getElementById('termHistory').style.display !== 'none' && !history_.loading) renderHistory();
  updatePushUI();
}

document.documentElement.lang = resolvedAppLanguage();
document.addEventListener('DOMContentLoaded', initStaticLocale);
window.addEventListener('languagechange', () => { if (appLanguageChoice === 'auto') refreshAppLanguage(); });
