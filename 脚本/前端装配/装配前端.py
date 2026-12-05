# -*- coding: utf-8 -*-
"""装配新版 index.html（DSH 同款布局）。

>> 2026-11-22：这条路已经走不通了，别再照下面那句「别直接编辑 index.html」行事 <<
两个断点，跑一次就知道了：
1. `SRC` 指向 `备份\\2026-10-16_改DSH界面前\\index.html`，
   **这个包里根本没有 `备份/` 目录** —— 第一行 `open()` 就 `FileNotFoundError`。
2. 就算把基底补回来，`源码/` 那 12 个 js 最后改于 11-18，
   **里面没有聊天室（index.html `10734` 行那一大段）也没有邮箱（`/api/mail` 那几处调用）** ——
   这两块是直接写进 `wda/web/index.html` 的。装配一次，界面就少两个板块。

所以现在**唯一的前端真相是 `wda/web/index.html`，改界面就是改它**。
本脚本和 `源码/`、`新界面样式.css` 只当「怎么把单文件拆开装回去」的参考留着。
真要走拆分路线：先把基底换成当前 index.html、把聊天室/邮箱两段搬进 `源码/`，
再谈重装配 —— 顺序反了就是删功能。

原说明（已过期，保留备查）
--------------------------
来源 = 备份原件（未动过刀的那份），手术按字符串精确替换，每处先断言唯一命中。
改前端别直接编辑 index.html——会被本脚本重装配覆盖；改动请改本文件或新界面样式.css，再重跑装配。
用法：.venv/Scripts/python.exe 脚本/前端装配/装配前端.py
"""
import re, sys, io, os

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

# >> 2026-11-22 加的闸 <<
# 这个脚本的**输出**是 `wda/web/index.html` 本身，而它的输入里没有聊天室和邮箱。
# 谁顺手跑一次，那两块界面就没了 —— 这个包不在 git 里，没有 `git checkout` 可救。
# 「一份产物悄悄退化、测试还全绿」正是这一轮在查的那类缺陷，别再给自己造一个。
if os.environ.get("我确认要重装配") != "1":
    raise SystemExit(
        "装配前端.py 已停用。\n"
        "原因：基底 备份\\...\\index.html 不在这个包里；源码/ 那 12 个 js 里没有聊天室和邮箱，\n"
        "      跑一次 = 把 wda/web/index.html 里那两块覆盖掉。\n"
        "现在改前端 = 直接编辑 wda/web/index.html。\n"
        "确认已把基底与 源码/ 对齐、真要重装配：设环境变量 我确认要重装配=1 再跑。")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(_ROOT, r"备份\2026-10-16_改DSH界面前\index.html")
NEWCSS = os.path.join(_ROOT, r"脚本\前端装配\新界面样式.css")
DST = os.path.join(_ROOT, r"wda\web\index.html")

text = open(SRC, encoding='utf-8').read().replace('\r\n', '\n')
lines = text.split('\n')
print('total lines:', len(lines))

def L(n):  # 1-based 取行
    return lines[n - 1]

# ---------- 边界断言 ----------
assert L(8).lstrip().startswith('<style'), repr(L(8))
assert L(1207).startswith('html,body{height:100%'), repr(L(1207))
assert L(1208).startswith('/* '), repr(L(1208))
assert '右栏：详情面板' in L(1694), repr(L(1694))
assert L(2570).startswith('.eff-desc'), repr(L(2570))
assert L(2571) == '', repr(L(2571))
assert L(2572) == '</style>', repr(L(2572))
assert L(2573) == '</head>', repr(L(2573))
assert L(2574) == '<body>', repr(L(2574))
print('boundary ok')

head_part = '\n'.join(lines[0:1207])          # 1..1207 令牌+MIT+别名桥
kept_css  = '\n'.join(lines[1693:2571])       # 1694..2571 内容样式

# >> JS 已外置（2026-10-21 重构 P1.1）<<
# 原来 5047 行 JS 和内联 CSS、HTML 一起塞在同一个源文件里，全文 9300 行 ——
# 改一行 JS 要先在 9300 行里定位，这正是「屎山」的体感来源。
# 现在 JS 住在 源码/app.js，装配时原样注入产物（仍然是单个 index.html，
# 部署方式不变）。**行号断言全部作废**：源文件行号一变装配就炸，
# 改成按内容锚点断言，见下方 JS_SRC 检查。
# >> JS 按域拆成 12 个文件，装配时按 顺序.txt 拼接 <<
# 原来是单个 5047 行的 app.js（更早是 9300 行 HTML 里内联），改一处要全文搜。
# 现在每个文件 83~1149 行、职责单一；顺序.txt 决定拼接顺序，
# 加新模块 = 加一个文件 + 在顺序.txt 里加一行。
SRC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "源码")
ORDER_FILE = os.path.join(SRC_DIR, "顺序.txt")
assert os.path.isfile(ORDER_FILE), '缺 ' + ORDER_FILE
mods = [x.strip() for x in open(ORDER_FILE, encoding='utf-8') if x.strip()]

def _read_mod(name):
    # 每个文件头 4 行是说明注释，拼接时剥掉（不进产物）
    body = open(os.path.join(SRC_DIR, name), encoding='utf-8').read()
    lines = body.replace('\r\n', '\n').split('\n')[4:]
    # 只去掉写入时补的那一个换行。**不能用 while** —— 原文里有模块
    # 边界上的空行，全删会少 3 行（2026-10-21 踩过，diff 出来才看见）。
    if lines and lines[-1] == '':
        lines.pop()
    return '\n'.join(lines)

js_part = '\n'.join(_read_mod(m) for m in mods)
assert js_part.lstrip().startswith('<script>'), '00-head.js 必须以 <script> 开头'
assert js_part.rstrip().endswith('</script>'), '最后一个模块必须以 </script> 结尾'
assert len(js_part.split('\n')) > 4000, 'JS 行数异常少，是不是顺序.txt 漏了文件'
print('js ok: %d 个模块 / %d 行' % (len(mods), len(js_part.split('\n'))))
new_ui    = open(NEWCSS, encoding='utf-8').read().replace('\r\n', '\n').rstrip('\n')

# ---------- JS 手术 ----------
def rep(js, old, new, tag):
    n = js.count(old)
    assert n == 1, 'patch %s matched %d times' % (tag, n)
    print('patch ok:', tag)
    return js.replace(old, new)

def cut(js, start, end, new, tag):
    """把 [start, end) 区间整体换成 new；start/end 各必须唯一。"""
    i = js.find(start)
    j = js.find(end, i + len(start) if i >= 0 else 0)
    assert i >= 0, 'patch %s: start not found' % tag
    assert j > i, 'patch %s: end not found after start' % tag
    assert js.find(start, i + 1) == -1, 'patch %s: start not unique' % tag
    assert js.find(end, j + 1) == -1, 'patch %s: end not unique' % tag
    print('patch ok:', tag, '(span %d chars)' % (j - i))
    return js[:i] + new + js[j:]

# --- renderSide 整体重写（DSH SidebarRoot 骨架）---
NEW_RENDERSIDE = r'''  /* -------------------------------------------------------------- 左栏
     DSH SidebarRoot 结构：品牌行 / 新建按钮 / 面板行 / 列表区 / 底部。
     信息架构不变（原来是什么入口现在还是什么入口），只换骨架 ——
     原来的手风琴分组收成小节标题（上游侧栏就是小节标题，不折叠）。 */
  function sbPanelRow(icon, label, right, onclick, isDot) {
    const r = el('div', 'sb-panelrow');
    r.innerHTML = '<span class="glyph">' + (ICO[icon] || '') + '</span>'
      + `<span>${esc(label)}</span>`;
    if (isDot) {
      r.appendChild(el('span', 'rt dot' + (right ? ' on' : '')));
    } else if (right != null) {
      r.appendChild(el('span', 'rt', esc(String(right))));
    }
    r.onclick = onclick;
    return r;
  }
  function sbSection(label) {
    return el('div', 'sb-grouphd', esc(label));
  }
  function sbRowItem(opts) {
    const r = el('div', 'sb-row' + (opts.cls ? ' ' + opts.cls : ''));
    if (opts.title) r.title = opts.title;
    let h = '';
    if (opts.box) h += '<span class="slot"><span class="bx"></span></span>';
    else h += `<span class="slot">${esc(opts.mk || '')}</span>`;
    h += `<span class="tx">${esc(opts.text)}</span>`;
    if (opts.right) h += `<span class="rt">${esc(opts.right)}</span>`;
    r.innerHTML = h;
    if (opts.onclick) r.onclick = opts.onclick;
    return r;
  }
  function sbGroupHd(title, onPlus, plusTip) {
    const h = el('div', 'sb-grouphd');
    h.innerHTML = `<span>${esc(title)}</span>`;
    if (onPlus) {
      const p = el('span', 'plus', '+'); p.title = plusTip || '新建';
      p.onclick = e => { e.stopPropagation(); onPlus(); };
      h.appendChild(p);
    }
    return h;
  }
  function sbHint(parent, parts) {
    const d = el('div', 'sb-hint');
    d.innerHTML = parts.map(p => p.a ? `<a>${esc(p.a)}</a>` : esc(p.after || p.t || '')).join('');
    d.querySelectorAll('a').forEach((a, i) => {
      const act = parts.filter(p => p.a)[i];
      if (act && act.go) a.onclick = act.go;
    });
    parent.appendChild(d);
    return d;
  }

  function renderSide(st) {
    const sp = st.spaces || {}, tk = st.tasks || {}, sc = st.schedules || {};
    const pf = st.profile || {}, sk = st.skills || {}, cx = st.context || {};
    const wx = st.wechat || {};

    // --- 面板行（最常用的两个平铺，其余按小节收拢）
    const nav = $('nav');
    nav.innerHTML = '';
    nav.appendChild(sbPanelRow('skill', '技能市场', sk.count || 0,
      () => switchView('market')));
    nav.appendChild(sbPanelRow('profile', '数字员工',
      (st.employees || {}).items ? (st.employees.items || []).length : null,
      () => switchView('employees')));
    nav.appendChild(sbPanelRow('code', '代码 / 版本', null, () => openPanel('code')));

    nav.appendChild(sbSection('能力'));
    nav.appendChild(sbPanelRow('plug', '插件',
      (st.plugins || {}).stats
        ? ((st.plugins.stats.on || 0) + '/' + (st.plugins.stats.total || 0)) : null,
      () => openPanel('plugins')));
    nav.appendChild(sbPanelRow('tool', '工具清单',
      (st.catalog || {}).count ?? null, () => openPanel('catalog')));
    nav.appendChild(sbPanelRow('plug', 'MCP 接入',
      (st.mcp || {}).tool_count || null, () => switchView('mcp')));

    nav.appendChild(sbSection('数据'));
    nav.appendChild(sbPanelRow('lib', '资料库',
      (sp.files || []).length || null, () => openPanel('library')));
    nav.appendChild(sbPanelRow('clock', '定时任务',
      sc.count || null, () => openPanel('schedules')));
    nav.appendChild(sbPanelRow('profile', '档案',
      pf.count || null, () => openPanel('profile')));

    nav.appendChild(sbSection('系统'));
    nav.appendChild(sbPanelRow('wechat', '微信接入', wx.connected ? 1 : 0,
      () => openPanel('wechat'), true));
    nav.appendChild(sbPanelRow('shield', '隐私', null, () => openPanel('privacy')));
    nav.appendChild(sbPanelRow('cog', '设置', null, () => openSettingsModal()));

    // --- 列表区（任务 / 空间）
    const lists = $('lists');
    lists.innerHTML = '';

    lists.appendChild(sbGroupHd('任务', newTask, '新建一条任务'));
    const opens = tk.open || [], dones = tk.done || [];
    if (!opens.length && !dones.length) {
      sbHint(lists, [{ a: '新建一条', go: newTask },
                { after: '，比如「周五前交周报」' }]);
    }
    for (const t of opens) lists.appendChild(sbRowItem({
      box: true, text: t.title, right: '#' + t.id, title: '点一下标成完成',
      onclick: () => send('完成 ' + t.id) }));
    for (const t of dones.slice(-3)) lists.appendChild(sbRowItem({
      box: true, cls: 'done', text: t.title, right: '#' + t.id, title: '点一下恢复',
      onclick: () => send('恢复任务 ' + t.id) }));

    // 「新建任务」和「新建空间」是两件事，措辞必须一眼分得开。
    lists.appendChild(sbGroupHd('空间（换一批文件的工作目录）', newSpace,
      '新建空间：一个独立的文件目录'));
    for (const s of (sp.items || [])) lists.appendChild(sbRowItem({
      cls: s.active ? 'on' : '', mk: s.active ? '›' : '',
      text: s.title, right: s.files ? s.files + ' 文件' : '', title: s.slug,
      onclick: s.active ? () => switchView('library') : () => send('切换空间 ' + s.title) }));

    // --- 底部：上下文仪表 + 用户行
    $('foot-name').textContent = UID;
    $('foot-ava').textContent = (UID[0] || 'M').toUpperCase();

    // --- 仪表数值（侧栏 ctxmeter + 输入框圆环，同源两处）
    const pct = cx.percent || 0;
    const lvl = cx.level === 'critical' ? 'crit' : cx.level === 'warn' ? 'warn' : '';
    gaugeFill.style.width = Math.min(100, pct) + '%';
    gaugeTxt.textContent = pct + '% · 历史 ' + (cx.messages || 0) + ' 条';
    gauge.className = 'sb-ctxmeter' + (lvl ? ' ' + lvl : '');
    const ringFill = $('ring-fill');
    if (ringFill) {
      const CIRC = 47.1;
      ringFill.style.strokeDashoffset = String(CIRC * (1 - Math.min(1, pct / 100)));
      ringFill.style.stroke = lvl === 'crit' ? 'var(--xb-alias-state-error-primary)'
        : (lvl === 'warn' ? 'var(--xb-alias-state-warn-primary)' : 'var(--xb-alias-state-success-primary)');
    }
    if (st.ai) {
      $('chip-model').textContent = st.ai.model || '未配置';
      $('chip-model').title = st.ai.provider + ' · ' + (st.ai.model || '未配置')
        + '　点开设置换模型';
    }
  }

'''

NEW_RIGHTBAR = r'''  async function openPanel(kind) {
    PANEL = kind;
    dTitle.textContent = PANEL_TITLE[kind] || '详情';
    showRightbar('detail');
    if (kind === 'settings') await loadSettings();   // 每次打开都取最新的
    renderPanel();
  }
  function closePanel() { PANEL = ''; hideRightbar(); }

  /* 右栏三个页签：详情 / 会话 / 轨迹。
     轨迹 = 本轮执行过程的实时流，渲染走 renderSteps —— 和对话里的过程块
     **同一个渲染入口**。两套渲染必然漂移，这是本项目用血换来的纪律。 */
  function setRbPane(name) {
    document.querySelectorAll('#rb-tabs .rb-tab').forEach(t =>
      t.classList.toggle('on', t.dataset.pane === name));
    const pd = $('pane-detail'), ps = $('pane-sess'), pt = $('pane-traj');
    if (pd) pd.hidden = name !== 'detail';
    if (ps) ps.hidden = name !== 'sess';
    if (pt) pt.hidden = name !== 'traj';
    if (name === 'sess') renderSessions();
    if (name === 'traj') renderTraj();
  }
  function showRightbar(pane) {
    LAYOUT.rightbar.open = true;
    if (pane) setRbPane(pane);
    applyColumns();
  }
  function hideRightbar() {
    LAYOUT.rightbar.open = false;
    applyColumns();
  }
  function renderTraj() {
    const list = $('traj-list');
    if (!list) return;
    const pane = $('pane-traj');
    if (pane && pane.hidden) return;        // 页签没开就别画
    const src = (pendingSteps && pendingSteps.length) ? pendingSteps : (lastSteps || []);
    if (!src.length) {
      list.innerHTML = '<div class="traj-empty">这一轮还没有过程记录。'
        + '发一条消息，它的思考与动作会实时出现在这里。</div>';
      return;
    }
    const box = renderSteps(src);
    list.innerHTML = '';
    if (box) list.appendChild(box);
    else list.innerHTML = '<div class="traj-empty">过程已归档进对话，右栏暂无实时流。</div>';
  }

'''

NEW_SWITCHVIEW = r'''  function switchView(v) {
    if (!VIEWS.some(x => x.id === v)) v = 'chat';
    window.__view = v;
    if (v !== 'chat') { window.__skFinder = false; window.__skMarket = false; }

    renderTopbar();
    document.querySelectorAll('.view').forEach(el => el.classList.remove('on'));
    const chat = $('v-chat');
    const market = $('v-market');
    const page = $('v-page');
    if (chat) chat.classList.toggle('on', v === 'chat');
    if (market) market.classList.toggle('on', v === 'market');
    if (page) page.classList.toggle('on', v !== 'chat' && v !== 'market');
    // 离开聊天视图时把右栏收起来 —— 别让空面板占着位置
    if (v !== 'chat') closePanel();

    if (v === 'chat') return;
    if (v === 'market') { renderMarketView(); return; }
    if (v === 'settings') { renderSettingsView(); return; }
    renderPageView(v);
  }

'''

NEW_TOPBAR = r'''  function renderTopbar() {
    const bar = $('tb-tabs');
    if (!bar) return;
    const v = currentView();
    const cur = VIEWS.find(x => x.id === v) || VIEWS[0];
    const employee = employeeItems().find(item => String(item.id || '') === activeEmployeeId());
    const employeeChip = '<button class="tb-employee" id="tb-employee" title="切换数字员工">'
      + '<span class="tb-employee-dot"></span>'
      + `<span class="tb-employee-name">${esc(employee ? (employee.name || employee.id) : '选择数字员工')}</span>`
      + (employee && employee.role ? `<span class="tb-employee-role">${esc(employee.role)}</span>` : '')
      + '</button>';
    // 顶栏 = 当前视图 + 当前数字员工。聊天是和岗位协作的主界面，
    // 员工入口必须一直可见，点它直接去员工大厅切换岗位。
    bar.innerHTML =
      (v === 'chat'
        ? '<span class="conv-crumb">对话</span>' + employeeChip
        : `<button class="conv-back" id="tb-back">${ICO.chat}<span>回到对话</span></button>`
          + `<span class="conv-crumb">${esc(cur.label)}</span>`);
    if (v !== 'chat') {
      const bk = $('tb-back');
      if (bk) bk.onclick = () => switchView('chat');
    } else {
      const eb = $('tb-employee');
      if (eb) eb.onclick = () => switchView('employees');
    }
  }

'''
NEW_OB = r'''    $('ob-go').onclick = async () => {
      box.remove();
      if (!modelOk) { await refresh(); await openPanel('settings'); return; }
      await finishOnboard();
    };
    const skip = $('ob-skip');
    if (skip) skip.onclick = () => finishOnboard();
    $('ob-priv').onclick = e => { e.preventDefault(); box.remove(); openPrivacy(); };
    $('ob-pl').onclick = async e => {
      e.preventDefault(); box.remove();
      await refresh();
      await openPanel('plugins');
    };
  }

'''

NEW_PRIVACY = r'''  async function openPrivacy() {
    await refresh();
    await openPanel('privacy');
  }
'''

FRAME_JS = r'''  /* ==================== 布局内核（AppFrame / DragHandle） ====================
     三栏 grid + 拖拽手柄 + 收起铁轨 + 快捷键。数值与交互对齐上游 ui-layout：
     侧栏 264–420（默认 280，收起 56），<1024 自动收起；右栏首开 = 帧宽 45%、
     上限 70%、下限 300；拖拽 pointer capture + rAF 节流；列宽变化有过渡、
     拖拽时没有；Ctrl+B / Ctrl+Alt+B 收展侧栏，Ctrl+K 新建任务。 */
  const frameEl = document.getElementById('frame');
  const LAYOUT = {
    sidebar: { w: 280, collapsed: false },
    rightbar: { w: null, open: false },
  };
  {
    let saved = 0;
    try {
      saved = Number(localStorage.getItem('xb-side-w')) || 0;
    } catch (err) {
      console.warn('读取侧栏宽度失败：', err);
    }
    if (saved >= 264 && saved <= 420) LAYOUT.sidebar.w = saved;
  }
  function clampSideW(w) { return Math.min(420, Math.max(264, w)); }
  function applyColumns() {
    const fw = frameEl.clientWidth;
    const rw = LAYOUT.rightbar.open
      ? Math.round(Math.max(300, Math.min(LAYOUT.rightbar.w || fw * 0.45, fw * 0.7)))
      : 0;
    const sw = LAYOUT.sidebar.collapsed ? 56 : Math.round(LAYOUT.sidebar.w);
    frameEl.style.gridTemplateColumns =
      sw + 'px minmax(' + (LAYOUT.sidebar.collapsed ? '0' : '400px') + ', 1fr) ' + rw + 'px';
    frameEl.style.setProperty('--xb-frame-sidebar-w', sw + 'px');
    frameEl.style.setProperty('--xb-frame-rightbar-w', rw + 'px');
    frameEl.toggleAttribute('data-sidebar-collapsed', LAYOUT.sidebar.collapsed);
    frameEl.toggleAttribute('data-rightbar-open', LAYOUT.rightbar.open);
  }
  let autoCollapsed = false;
  function toggleSidebar() {
    LAYOUT.sidebar.collapsed = !LAYOUT.sidebar.collapsed;
    const root = $('side');
    if (root) {
      root.classList.remove('rail-in', 'wide-in');
      void root.offsetWidth;                 // 强制重排，动画能重新触发
      root.classList.add(LAYOUT.sidebar.collapsed ? 'rail-in' : 'wide-in');
    }
    applyColumns();
  }
  function initHandle(id, side) {
    const h = document.getElementById(id);
    if (!h) return;
    let dragging = false, startW = 0, startX = 0, lastX = 0, raf = 0;
    h.addEventListener('pointerdown', e => {
      dragging = true; startX = lastX = e.clientX;
      startW = side === 'sidebar' ? LAYOUT.sidebar.w
        : (LAYOUT.rightbar.w || Math.round(frameEl.clientWidth * 0.45));
      frameEl.setAttribute('data-dragging', '');
      try {
        h.setPointerCapture(e.pointerId);
      } catch (err) {
        console.debug('当前浏览器不支持指针捕获：', err);
      }
      e.preventDefault();
    });
    h.addEventListener('pointermove', e => {
      if (!dragging) return;
      lastX = e.clientX;
      if (raf) return;
      raf = requestAnimationFrame(() => {    // rAF 节流（上游同款）
        raf = 0;
        const d = lastX - startX;
        if (side === 'sidebar') LAYOUT.sidebar.w = clampSideW(startW + d);
        else LAYOUT.rightbar.w = Math.max(300, Math.min(startW - d, frameEl.clientWidth * 0.7));
        applyColumns();
      });
    });
    const end = () => {
      if (!dragging) return;
      dragging = false;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      frameEl.removeAttribute('data-dragging');
      if (side === 'sidebar') {
        try {
          localStorage.setItem('xb-side-w', String(Math.round(LAYOUT.sidebar.w)));
        } catch (err) {
          console.warn('保存侧栏宽度失败：', err);
        }
      }
    };
    h.addEventListener('pointerup', end);
    h.addEventListener('pointercancel', end);
  }
  initHandle('hd-sidebar', 'sidebar');
  initHandle('hd-rightbar', 'rightbar');
  window.addEventListener('resize', () => {  // <1024px 自动收起（上游常量）
    const w = frameEl.clientWidth;
    if (w < 1024 && !LAYOUT.sidebar.collapsed) {
      LAYOUT.sidebar.collapsed = true; autoCollapsed = true; applyColumns();
    } else if (w >= 1024 && autoCollapsed) {
      LAYOUT.sidebar.collapsed = false; autoCollapsed = false; applyColumns();
    }
  });
  if (frameEl.clientWidth < 1024) { LAYOUT.sidebar.collapsed = true; autoCollapsed = true; }
  applyColumns();

  /* ---- 一次性接线（原来 renderTopbar 每次刷新都重注册 keydown —— 真泄漏）---- */
  const _sbtn = $('tb-search-btn');
  if (_sbtn) _sbtn.onclick = () => openTopSearch();
  const _sx = $('rb-close');
  if (_sx) _sx.onclick = () => hideRightbar();
  const _sc = $('sess-clear');
  if (_sc) _sc.onclick = async () => {
    // >> 不可逆操作要确认<<
    if (!confirm('清空当前对话？这一轮说过的话会没了。')) return;
    try {
      const r = await fetch('/api/sessions/clear', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ uid: UID, session_id: ACTIVE_SESSION_ID || '' }),
      });
      const d = await r.json();
      if (!d.ok) { note(d.detail || '没清成功'); return; }
      note('清掉了 ' + d.cleared + ' 条。要重来就在上面说。');
      log.innerHTML = '';
      showEmptyChat();
      renderSessions();
    } catch (err) {
      note('没清成：' + (err && err.message || err));
    }
  };
  const _snew = $('sess-new');
  if (_snew) _snew.onclick = () => createSession();
  document.querySelectorAll('#rb-tabs .rb-tab').forEach(t => {
    t.onclick = () => setRbPane(t.dataset.pane);
  });
  document.addEventListener('keydown', (e) => {
    const t = e.target;
    const typing = t && (t.tagName === 'TEXTAREA' || t.tagName === 'INPUT');
    if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey) {
      e.preventDefault();
      openTopSearch();
    }
    if (e.key === 'Escape') closeTopSearch();
    const mod = e.ctrlKey || e.metaKey;
    if (mod && (e.key === 'b' || e.key === 'B')) { e.preventDefault(); toggleSidebar(); }
    if (mod && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); newTask(); }
  });
  /* ---- 回到底部（ChatView.toBottom）---- */
  const toBottomBtn = $('toBottom');
  if (toBottomBtn) {
    toBottomBtn.onclick = () => log.scrollTo({ top: log.scrollHeight, behavior: 'smooth' });
    log.addEventListener('scroll', () => {
      const away = log.scrollHeight - log.scrollTop - log.clientHeight > 120;
      toBottomBtn.hidden = !away;
    }, { passive: true });
  }

'''

BODY = r'''<body>
<div class="frame" id="frame">
  <div class="sidebarCol">
    <aside class="sb-root" id="side">
      <div class="sb-logorow">
        <button class="sb-brand" id="brand-home" title="回到对话">
          <span class="sb-identity">
            <span class="sb-mark"><svg viewBox="0 0 32 32" aria-hidden="true" role="img"><defs><linearGradient id="xb-brand-gradient" x1="4" y1="28" x2="28" y2="4" gradientUnits="userSpaceOnUse"><stop stop-color="#123a91"/><stop offset="1" stop-color="#3977f2"/></linearGradient></defs><rect x="1" y="1" width="30" height="30" rx="9" fill="url(#xb-brand-gradient)"/><circle cx="10" cy="8.5" r="2" fill="#9be6bf"/><circle cx="22" cy="8.5" r="2" fill="#bcd4ff"/><path d="M16 7.2v7.5c0 3.4-1.4 6.4-4.2 9.1M16 14.8c3.4-1.7 6.8-.6 7 1.8.1 2.2-1.7 3.9-4.7 4.2" fill="none" stroke="#fff" stroke-width="2.35" stroke-linecap="round" stroke-linejoin="round"/><path d="M11.7 25h8.6" stroke="#9be6bf" stroke-width="1.65" stroke-linecap="round"/></svg></span>
            <span class="sb-name">AgentTeam</span>
            <span class="sb-ver" id="ver"></span>
          </span>
        </button>
        <button class="sb-iconbtn" id="btn-side" title="收起侧边栏（Ctrl+B）">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
            <rect x="2" y="2.5" width="12" height="11" rx="2"/>
            <path d="M6.5 2.5v11"/>
          </svg>
        </button>
      </div>
      <button class="sb-new" id="btn-newtask" title="新建任务（Ctrl+K）">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8">
          <path d="M8 3.5v9M3.5 8h9" stroke-linecap="round"/></svg>
        <span class="sb-new-label">新建任务</span>
        <span class="sb-new-kbd">Ctrl K</span>
      </button>
      <nav class="sb-panels" id="nav"></nav>
      <div class="sb-region" id="lists"></div>
      <div class="sb-foot">
        <div class="sb-ctxmeter" id="gauge" title="上下文占用，点一下看明细">
          <div class="bar"><div class="fill" id="gauge-fill" style="width:0%"></div></div>
          <span class="t" id="gauge-txt">0%</span>
        </div>
        <div class="sb-userrow">
          <span class="ava" id="foot-ava">M</span>
          <span class="nm" id="foot-name">me</span>
          <button class="sb-iconbtn" id="btn-newtask2" title="新建任务（Ctrl+K）">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8">
              <path d="M8 3.5v9M3.5 8h9" stroke-linecap="round"/></svg>
          </button>
        </div>
      </div>
    </aside>
  </div>

  <div class="centerCol">
    <section class="conv">
      <div class="conv-header" id="topbar">
        <div class="conv-titlecluster" id="tb-tabs"></div>
        <div class="conv-actions">
          <button class="conv-iconbtn" id="btn-perm" title="点一下切换「完全访问」">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
              <rect x="3.2" y="7" width="9.6" height="6.4" rx="1.6"/>
              <path d="M5.6 7V5.2a2.4 2.4 0 0 1 4.8 0V7" stroke-linecap="round"/></svg>
            <span id="perm-label">受控</span>
          </button>
          <button class="conv-iconbtn" id="btn-settings" title="设置">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
              <circle cx="8" cy="8" r="2.3"/>
              <path d="M8 1.6v2M8 12.4v2M1.6 8h2M12.4 8h2M3.5 3.5l1.4 1.4M11.1 11.1l1.4 1.4M12.5 3.5l-1.4 1.4M4.9 11.1l-1.4 1.4" stroke-linecap="round"/></svg>
          </button>
          <button class="conv-iconbtn" id="tb-search-btn" title="搜索（按 / 也能唤起）">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
              <circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.6 10.6L13.5 13.5" stroke-linecap="round"/>
            </svg>
          </button>
        </div>
      </div>

      <div class="conv-viewarea">
        <div class="view on" id="v-chat">
          <div class="wrap" id="sk-finder"></div>
          <div class="wrap" id="market-top"></div>
          <div class="wrap"><div id="control"></div></div>
          <div class="wrap"><div id="log"></div></div>
          <div class="toBottomSlot">
            <button class="toBottom" id="toBottom" hidden title="回到最新">
              <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6">
                <path d="M8 3v10M3.8 8.8L8 13l4.2-4.2" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </button>
          </div>
        </div>

        <div class="view" id="v-market"></div>
        <div class="view" id="v-page"></div>
      </div>

      <div class="composerStack">
        <div class="composerSeat">
          <div class="ib-root">
            <div class="ib-card">
              <div class="queue-hint" id="queue-hint" style="display:none"></div>
              <div class="ib-scroll">
                <textarea id="input" rows="1" placeholder="说点什么。直接说要做什么就行，不用记命令格式。"></textarea>
              </div>
              <div class="ib-row">
                <div class="ib-tools">
                  <button class="ib-add" id="btn-attach" title="上传文件到当前空间，随后在对话里说文件名即可">
                    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6">
                      <path d="M8 3.2v9.6M3.2 8h9.6" stroke-linecap="round"/></svg>
                  </button>
                  <input type="file" id="file-input" multiple hidden>
                  <button class="ib-ring" id="btn-abort" title="停止生成" style="display:none">
                    <svg viewBox="0 0 16 16"><rect x="4.5" y="4.5" width="7" height="7" rx="1.5" fill="currentColor" stroke="none"/></svg>
                  </button>
                  <button class="ib-ring" id="ctx-ring" title="上下文用量 · 点开看明细">
                    <svg viewBox="0 0 20 20">
                      <circle cx="10" cy="10" r="7.5" fill="none" stroke="var(--xb-alias-border-l3)" stroke-width="2.5"/>
                      <circle id="ring-fill" cx="10" cy="10" r="7.5" fill="none"
                        stroke="var(--xb-alias-state-success-primary)" stroke-width="2.5" stroke-linecap="round"
                        stroke-dasharray="47.1" stroke-dashoffset="47.1"
                        transform="rotate(-90 10 10)"
                        style="transition:stroke-dashoffset .4s ease,stroke .3s"/>
                    </svg>
                  </button>
                </div>
                <div class="ib-trailing">
                  <button class="ib-select" id="chip-model" title="点击选择模型">—</button>
                  <button class="ib-send" id="send" title="发送">
                    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7">
                      <path d="M8 13.5V3M3.6 7.2L8 2.7l4.4 4.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
                  </button>
                </div>
              </div>
            </div>
          </div>
          <div class="ib-under">
            <span><kbd>Enter</kbd> 发送</span>
            <span><kbd>Shift</kbd> + <kbd>Enter</kbd> 换行</span>
            <span>右栏能看会话与执行轨迹</span>
          </div>
        </div>
      </div>
    </section>
  </div>

  <div class="rightbarCol">
    <aside class="rb" id="rightbar">
      <div class="rb-head">
        <div class="rb-tabs" id="rb-tabs">
          <button class="rb-tab on" data-pane="detail">详情</button>
          <button class="rb-tab" data-pane="sess">会话</button>
          <button class="rb-tab" data-pane="traj">轨迹</button>
        </div>
        <button class="rb-x" id="rb-close" title="收起右栏">&times;</button>
      </div>
      <div class="rb-pane" id="pane-detail">
        <div class="rb-pane-hd"><b id="d-title">详情</b></div>
        <div class="rb-body" id="d-body"></div>
      </div>
      <div class="rb-pane" id="pane-sess" hidden>
        <div class="rb-sess">
          <div class="sess-toolbar">
            <b>会话</b>
            <button class="sess-new" id="sess-new" type="button">新建会话</button>
          </div>
          <div class="sess-list" id="sess-list"></div>
          <div class="sess-foot">
            <button class="sess-clear" id="sess-clear">清空当前对话</button>
          </div>
        </div>
      </div>
      <div class="rb-pane" id="pane-traj" hidden>
        <div class="traj-toolbar"><span>执行轨迹 · 实时</span></div>
        <div class="traj-list" id="traj-list"></div>
      </div>
    </aside>
  </div>

  <div class="handle" data-side="sidebar" id="hd-sidebar" title="拖拽调宽度"></div>
  <div class="handle" data-side="rightbar" id="hd-rightbar" title="拖拽调宽度"></div>
</div>

<div id="topsearch">
  <div class="ts-box">
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
      <circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.6 10.6L13.5 13.5" stroke-linecap="round"/>
    </svg>
    <input id="ts-input" placeholder="搜技能、工具、任务…" autocomplete="off">
    <span class="ts-hint">Enter 搜索 · Esc 关闭</span>
  </div>
</div>
'''

# ============ 开始手术 ============
js = js_part

js = rep(js,
  "  function scroll() { const m = $('main'); m.scrollTop = m.scrollHeight; }",
  "  function scroll() { const m = $('log'); if (m) m.scrollTop = m.scrollHeight; }",
  'scroll()')

js = rep(js,
  "  const detail = $('detail'), dTitle = $('d-title'), dBody = $('d-body');",
  "  const dTitle = $('d-title'), dBody = $('d-body');",
  'const detail 移除')

js = rep(js,
  "    head.insertAdjacentHTML('beforeend', metaLine(isMe, meta, ts, files).replace('class=\"mline\"', 'style=\"margin:0\"'));"
  .replace('\\"', '"'),
  "    head.insertAdjacentHTML('beforeend', metaLine(isMe, meta, ts, files));",
  'add() mline')

js = rep(js,
  "    head.innerHTML = `<b>${esc(whoLabel || '助手')}</b>`;",
  "    head.innerHTML = `<b>${esc(whoLabel || 'AgentTeam')}</b>`;",
  'add() 助手->AgentTeam')

js = rep(js,
  "  let pendingSteps = [];",
  "  let pendingSteps = [];\n  let lastSteps = [];    // 上一轮已归档的过程（轨迹页签没实时流时显示它）",
  'lastSteps 声明')

js = rep(js,
  "    if (cls === 'bot') pendingSteps = [];",
  "    if (cls === 'bot') {\n      lastSteps = (meta && meta.steps) || pendingSteps;\n      pendingSteps = [];\n      if (LAYOUT.rightbar.open) renderTraj();\n    }",
  'add() 归档 lastSteps')

js = rep(js,
  "    pendingSteps.push(ev);\n    if (!pendingEl) return;",
  "    pendingSteps.push(ev);\n"
  "    // >> 活缓冲要有上限<<\n"
  "    // 旧版在 DOM 层裁（>300 条就删最早的行），那套随 operation-card 一起删了；\n"
  "    // 现在上限落在数据层：轨迹页签每次进度都整串重渲，不设上限就是 O(n²)。\n"
  "    if (pendingSteps.length > 300) pendingSteps.splice(0, pendingSteps.length - 300);\n"
  "    if (LAYOUT.rightbar.open) renderTraj();\n"
  "    if (!pendingEl) return;",
  'onProgress -> 轨迹+上限')

js = rep(js,
  "  $('btn-side').onclick = () => side.classList.toggle('open');",
  "  $('btn-side').onclick = () => toggleSidebar();",
  'btn-side')

js = rep(js,
  "  $('d-close').onclick = () => closePanel();\n",
  "",
  'd-close 移除')

js = cut(js, "  function renderSide(st) {",
             "  /* -------------------------------------------------------------- 操控指示器 */",
             NEW_RENDERSIDE, 'renderSide 重写')

js = cut(js, "  async function openPanel(kind) {",
             "  function renderPanel() {",
             NEW_RIGHTBAR, 'openPanel/closePanel/轨迹 重写')

js = cut(js, "  function switchView(v) {",
             "  /* 设置：左导航（分组）+ 右内容。这是 LobeChat 的做法 ——",
             NEW_SWITCHVIEW, 'switchView 重写')

js = cut(js, "  function renderTopbar() {",
             "  /* ═══════════════════════ 市场视图（hero + 左筛选 + 工具条 + 卡片墙）═══════ */",
             NEW_TOPBAR, 'renderTopbar 重写')

js = rep(js,
  "      const navEl = e.target.closest('.navrow');",
  "      const navEl = e.target.closest('.sb-panelrow');",
  'bindGlobalCtx navrow')

js = rep(js,
  "      const rowEl = e.target.closest('.row');",
  "      const rowEl = e.target.closest('.row,.sb-row');",
  'bindGlobalCtx row')

js = rep(js,
  "      document.body.style.zoom = (n / 14).toFixed(3);",
  "      document.documentElement.style.setProperty('--xb-content-font-size', n + 'px');",
  'applyFs -> 字号轴')

js = rep(js,
  "    $('main').appendChild(box);",
  "    document.body.appendChild(box);",
  'showOnboard 落点')

js = cut(js, "    $('ob-go').onclick = async () => {",
             "  async function finishOnboard() {",
             NEW_OB, 'ob-go/ob-pl 接线')

js = rep(js,
  "  function openPrivacy() {\n    document.body.classList.add('show-settings');\n    PANEL = 'privacy';\n    refresh().then(() => renderPanel());\n  }",
  NEW_PRIVACY.rstrip('\n'),
  'openPrivacy')

js = rep(js,
  "      if (!$('main').querySelector('.entry')) showEmptyChat();",
  "      if (!log.querySelector('.entry')) showEmptyChat();",
  'refresh 空态判断')

# >> 建档卡三条补丁已于 2026-10-21 搬进 源码/20-chat.js <<
# （补丁机制是「改一处炸一片」的根源：模块里改对了一份，这里还得再改一份）


# 滚动跟随只在贴底时拉（T0：思考过程看着看着被拽回底部）。
# 病根：scroll() 无条件 scrollTop=scrollHeight，每次工具事件都把
# 用户往上滚的视图拉回去 —— 「有思考过程我也无法下滑」。
# 修法：离底 >120px 就不打扰；右下「回到底部」钮接管（本来就有）。
js = rep(js,
  "  function scroll() { const m = $('log'); if (m) m.scrollTop = m.scrollHeight; }",
  "  function scroll() {\n"
  "    const m = $('log'); if (!m) return;\n"
  "    const away = m.scrollHeight - m.scrollTop - m.clientHeight;\n"
  "    if (away > 120) return;   // 用户在往上翻，别拽\n"
  "    m.scrollTop = m.scrollHeight;\n"
  "  }",
  '滚动贴底跟随')

# 上下文弹层从顶部右侧弹出（用户：左下角那个窗位置突兀）。
# 关闭本来就支持（点外部 / 失焦 / resize 关），这里只改位置。
js = rep(js,
  "    const r = anchor.getBoundingClientRect();\n"
  "    p.style.left = 'auto';\n"
  "    p.style.right = Math.max(12, innerWidth - r.right) + 'px';\n"
  "    p.style.top = (r.bottom + 8) + 'px';",
  "    // 顶部右侧固定弹出（不跟侧栏底部锚点走）\n"
  "    p.style.left = 'auto';\n"
  "    p.style.right = '12px';\n"
  "    p.style.top = '52px';",
  '上下文弹层移顶部')

js = rep(js,
  "  if (ST && ST.stats && ST.stats.version) $('ver').textContent = 'v' + ST.stats.version;",
  FRAME_JS + "  if (ST && ST.stats && ST.stats.version) $('ver').textContent = 'v' + ST.stats.version;",
  '布局内核注入')

# ---------- 残留检查 ----------
for bad in ["$('main')", "$('detail')", "$('d-close')", "$('sessions')", "show-settings",
            "classList.toggle('open')", "body.style.zoom"]:
    n = js.count(bad)
    if n:
        print('!! 残留 %r x%d' % (bad, n))
        for m in re.finditer(re.escape(bad), js):
            ln = js.count('\n', 0, m.start()) + 1
            print('   line~', ln, js.splitlines()[ln - 1].strip()[:110])
        raise SystemExit('残留未清理，中止')

# ---------- 装配 ----------
# CSS 链 = head 令牌区（备份 1..1207，416 个 DSH 令牌真值）+
#          遗存组件.css（改版前内容样式里仍被 JS 引用、且新样式未覆盖的类，
#          生成方式见 12-DSH规格对照.md；同名类一律以新样式为唯一真源）+
#          新界面样式.css（组件层，DSH 同款规格，级联在最后）
# 2026-10-16 晚：整段保留旧内容样式（1694..2571）的做法废弃 ——
# 新旧同名类属性集不同会级联成「缝合怪」（conn-hint 全屏红块事故）。
LEGACY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "遗存组件.css")
legacy_css = open(LEGACY, encoding='utf-8').read().replace('\r\n', '\n').rstrip('\n')
# 遗存文件里不许出现与新样式同名的类（防缝合怪复发；先剥注释再扫）
def _strip_css_comments(s):
    return re.sub(r'/\*.*?\*/', '', s, flags=re.S)
_new_cls = set(re.findall(r'\.([a-zA-Z][\w-]*)\s*[{,\s:.]', _strip_css_comments(new_ui)))
# .on 是跨组件的状态修饰符，旧组件和新组件都可以合法复用；组件类本身仍必须唯一。
_leak = sorted((set(re.findall(r'\.([a-zA-Z][\w-]*)\s*[{,\s:.]', _strip_css_comments(legacy_css))) & _new_cls) - {'on'})
assert not _leak, '遗存组件.css 与新界面样式.css 同名类: %s' % _leak

css_all = head_part + '\n' + legacy_css + '\n' + new_ui + '\n</style>\n</head>\n'
out = css_all + BODY + js + '</body>\n</html>\n'

# 括号配平（CSS 部分单独查）
css_only = head_part + legacy_css + new_ui
assert css_only.count('{') == css_only.count('}'), \
  'CSS 花括号不配平: %d vs %d' % (css_only.count('{'), css_only.count('{') and 0 or 0)
# 脚本部分（去掉字符串里的干扰太复杂，只查总量差值为偶数且接近）
print('css braces:', css_only.count('{'), css_only.count('}'))

# 禁用前缀
for pat in [r'--dsw-[a-z0-9-]*\s*:', r'--dsh-[a-z0-9-]*\s*:', r'--ds-[a-z0-9-]*\s*:',
            r'var\(--dsw-', r'var\(--dsh-', r'var\(--ds-']:
    hits = re.findall(pat, out)
    assert not hits, '禁用前缀 %s: %s' % (pat, hits[:5])

# 关键 id 必须都在
ids = ['frame','side','nav','lists','gauge','gauge-fill','gauge-txt','foot-ava','foot-name',
       'btn-newtask','btn-newtask2','btn-side','brand-home','topbar','tb-tabs','btn-perm',
       'perm-label','btn-settings','tb-search-btn','v-chat','v-market','v-page','log',
       'control','sk-finder','market-top','toBottom','rightbar','rb-tabs','rb-close',
       'pane-detail','pane-sess','pane-traj','d-title','d-body','sess-list','sess-clear',
       'traj-list','input','send','btn-attach','file-input','btn-abort','ctx-ring',
       'ring-fill','chip-model','queue-hint','topsearch','ts-input','ver',
       'hd-sidebar','hd-rightbar']
missing = [i for i in ids if ('id="%s"' % i) not in out]
assert not missing, '缺 id: %s' % missing

open(DST, 'w', encoding='utf-8', newline='\n').write(out)
print('written:', DST)
print('size:', len(out), 'chars /', out.count('\n') + 1, 'lines')
