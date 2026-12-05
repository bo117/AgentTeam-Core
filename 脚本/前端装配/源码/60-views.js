/* ==========================================================================
   60-views.js — 视图切换/设置分组/顶栏
   取自原 app.js 第 1556-1927 行（连续区间，顺序未改）
 ========================================================================== */
  const VIEWS = [
    { id: 'chat', label: '对话', icon: 'chat' },
    { id: 'market', label: '技能市场', icon: 'skill' },
    { id: 'employees', label: '数字员工', icon: 'profile' },
    { id: 'tools', label: '工具', icon: 'tool' },
    { id: 'mcp', label: 'MCP 接入', icon: 'plug' },
    { id: 'library', label: '资料库', icon: 'lib' },
    { id: 'schedule', label: '定时任务', icon: 'clock' },
    { id: 'profile', label: '档案', icon: 'profile' },
    { id: 'settings', label: '设置', icon: 'cog' },
  ];

  const EMPLOYEE_STORAGE_KEY = 'wda_employee_id';

  function currentView() { return window.__view || 'chat'; }

  function employeeItems() {
    const items = ST && ST.employees && ST.employees.items;
    return Array.isArray(items) ? items : [];
  }

  function activeEmployeeId() {
    return String((window.__employeeMeta || {}).employee_id || '').trim();
  }

  function restoreEmployeeMeta(serverId) {
    const server = String(serverId || '').trim();
    const items = employeeItems();
    const known = id => items.some(item => String(item.id || '') === id);
    let stored = '';
    try {
      stored = String(localStorage.getItem(EMPLOYEE_STORAGE_KEY) || '').trim();
    } catch (err) {
      console.warn('读取数字员工选择失败：', err);
    }
    const current = activeEmployeeId();
    const selected = (server && known(server)) ? server
      : (current && known(current)) ? current
      : (stored && known(stored)) ? stored : '';
    if (!selected) {
      window.__employeeMeta = {};
      return '';
    }
    window.__employeeMeta = { employee_id: selected };
    try {
      localStorage.setItem(EMPLOYEE_STORAGE_KEY, selected);
    } catch (err) {
      console.warn('保存数字员工选择失败：', err);
    }
    if (ST) ST.employee_id = selected;
    return selected;
  }

  function selectEmployee(employeeId) {
    const id = String(employeeId || '').trim();
    if (!id || !employeeItems().some(item => String(item.id || '') === id)) return false;
    window.__employeeMeta = { employee_id: id };
    try {
      localStorage.setItem(EMPLOYEE_STORAGE_KEY, id);
    } catch (err) {
      console.warn('保存数字员工选择失败：', err);
    }
    if (ST) ST.employee_id = id;
    if (currentView() === 'employees') renderEmployeesView();
    return true;
  }

  function employeeToolLabel(policy) {
    return ({
      coding: '代码与验证',
      desktop: '桌面操作',
      office: '办公文档',
      skills: '专项 Skill',
      command: '快捷指令',
    })[String(policy || '')] || '受限能力';
  }

  function employeeDeviceSummary(item) {
    const ids = new Set(((ST.devices || {}).installed || []).map(x => String(x.id || '')));
    const skills = Array.isArray(item.skills) ? item.skills : [];
    const deviceSkills = skills.filter(skill => ids.has(String(skill.id || '')));
    if (!deviceSkills.length) return '未绑定设备 Skill';
    const connected = ((ST.devices || {}).installed || []).some(device => {
      if (!ids.has(String(device.id || ''))) return false;
      const status = Array.isArray(device.status) ? device.status : [];
      return status.includes('connected');
    });
    return connected ? `${deviceSkills.length} 个设备 Skill · 已连接` : `${deviceSkills.length} 个设备 Skill · 资料已载入，未连接`;
  }

  function renderEmployeesView() {
    const page = $('v-page');
    if (!page) return;
    const employees = employeeItems();
    const current = activeEmployeeId();
    page.innerHTML = '<div class="mk-hero"><h1>数字员工</h1>'
      + '<p>按岗位组织工具、Skill 和执行边界。选择一个岗位后，下一条消息会沿用它的身份。</p></div>'
      + '<div class="stf-wrap"><div class="stf-toolbar">'
      + `<span>已配置 ${employees.length} 个岗位</span><span class="stf-limit">单个岗位最多绑定 6 个 Skill</span>`
      + '</div><div class="stf-grid" id="employee-grid"></div></div>';

    const grid = $('employee-grid');
    if (!employees.length) {
      grid.appendChild(el('div', 'note warn', '暂时读不到数字员工配置。刷新后会重新读取，不会把空数据当成没有岗位。'));
      return;
    }

    const policyText = employeeToolLabel;
    for (const item of employees) {
      const id = String(item.id || '');
      const skills = Array.isArray(item.skills) ? item.skills : [];
      const selected = id === current;
      const card = el('article', 'stf-card' + (selected ? ' on' : ''));
      card.dataset.employeeId = id;
      card.tabIndex = 0;
      card.setAttribute('role', 'button');
      card.setAttribute('aria-pressed', selected ? 'true' : 'false');
      card.onclick = () => selectEmployee(id);
      card.onkeydown = event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault(); selectEmployee(id);
        }
      };

      const head = el('div', 'stf-head');
      const icon = el('span', 'stf-icon');
      icon.innerHTML = ICO.profile || '';
      head.appendChild(icon);
      const title = el('div', 'stf-title');
      title.innerHTML = `<b>${esc(item.name || id)}</b><span>${esc(item.role || '数字岗位')}</span>`;
      head.appendChild(title);
      head.appendChild(el('span', 'stf-state ' + (selected ? 'on' : 'off'), selected ? '当前岗位' : '可选择'));
      card.appendChild(head);

      const duty = el('p', 'stf-duty');
      duty.textContent = item.duty || '暂无岗位职责说明。';
      card.appendChild(duty);

      const metrics = el('div', 'stf-metrics');
      const skillMetric = el('div', 'stf-metric');
      skillMetric.innerHTML = `<b class="stf-count">${Number(item.skill_count || 0)} 项</b><span>已绑定 Skill</span>`;
      const remainMetric = el('div', 'stf-metric');
      remainMetric.innerHTML = `<b>${Number(item.remaining == null ? 0 : item.remaining)} 个</b><span>剩余额度</span>`;
      const policyMetric = el('div', 'stf-metric');
      policyMetric.innerHTML = `<b class="stf-policy">${esc(policyText(item.tool_policy))}</b><span>工具权限</span>`;
      metrics.appendChild(skillMetric); metrics.appendChild(remainMetric); metrics.appendChild(policyMetric);
      card.appendChild(metrics);

      const skillLine = el('div', 'stf-skills');
      skillLine.innerHTML = '<span class="stf-label">绑定内容</span>';
      if (skills.length) {
        for (const skill of skills.slice(0, 6)) {
          const tag = el('span', 'stf-tag' + (skill.installed ? '' : ' missing'), skill.title || skill.id || '未命名 Skill');
          skillLine.appendChild(tag);
        }
      } else {
        skillLine.appendChild(el('span', 'stf-empty', '暂未绑定，可从现场设备封装'));
      }
      card.appendChild(skillLine);

      const foot = el('div', 'stf-foot');
      foot.appendChild(el('span', 'stf-device', employeeDeviceSummary(item)));
      foot.appendChild(el('span', 'stf-action', selected ? '新消息将使用此岗位' : '点击切换岗位'));
      card.appendChild(foot);
      grid.appendChild(card);
    }
  }

  /* 视图切换：**所有非聊天视图都在主区渲染**。
     踩过（用户原话：「右边那一大块你不放，挤在左边那个小篮子里面，有病啊」）：
     之前只有 market 有主区容器，其他视图全走 openPanel() ——
     那玩意儿把内容塞进**右侧抽屉**，中间最大的一块反而空着。
     抽屉的定位是「详情」，不是主内容区。 */
  /* 各页面的副标题与左导航分类。为什么要这个：左栏该给「内容的分类」，
     不是把侧栏的功能入口再抄一遍。 */
  const PAGE_LEAD = {
    tools: '这个助手现在能做的所有事，按类别列。点开每项看用法和示例。',
    mcp: '接上别人写好的工具（GitHub、数据库、浏览器…）。装完点自测，真连一次看能不能用。',
    library: '空间里的文件。发给我或放进来，都能用。',
    schedule: '到点自动跑的任务。程序开着才会执行。',
    profile: '关于你的规矩和偏好。我每次回答前都会全读一遍。',
    skills: '装了的技能。装了哪些、能干什么、说哪句话能触发，都写在这。',
    settings: '模型、通道、权限都在这里配。改完立刻生效。',
  };

  const PAGE_GROUPS = {
    tools: [
      { label: '按能力', items: [
        { key: 'all', label: '全部', icon: 'tool' },
        { key: 'office', label: '办公文档', icon: 'lib' },
        { key: 'system', label: '电脑操控', icon: 'cog' },
        { key: 'code', label: '代码开发', icon: 'code' },
      ] },
    ],
    mcp: [
      { label: '操作', items: [
        { key: 'servers', label: '已接入的 server', icon: 'plug' },
        { key: 'add', label: '接入新的', icon: 'plus' },
      ] },
    ],
  };

  const PANEL_OF = {
    tools: 'catalog', mcp: 'mcp', library: 'library',
    schedule: 'schedules', profile: 'profile', skills: 'skills',
  };

  function switchView(v) {
    if (!VIEWS.some(x => x.id === v)) v = 'chat';
    window.__view = v;
    if (v !== 'chat') { window.__skFinder = false; window.__skMarket = false; }

    renderTopbar();
    document.querySelectorAll('.view').forEach(el => el.classList.remove('on'));
    const chat = $('v-chat');
    const page = $('v-page');
    if (chat) chat.classList.toggle('on', v === 'chat');
    if (page) page.classList.toggle('on', v !== 'chat');
    // 离开聊天视图时把右侧抽屉收起来 —— 别让空抽屉占着位置
    if (v !== 'chat') closePanel();

    if (v === 'chat') return;
    if (v === 'market') { renderMarketView(); return; }
    if (v === 'employees') { renderEmployeesView(); return; }
    if (v === 'settings') { renderSettingsView(); return; }
    renderPageView(v);
  }

  /* 设置：左导航（分组）+ 右内容。这是 LobeChat 的做法 ——
     设置项多到几十条，塞抽屉里根本没法找。 */
  const SET_GROUPS = [
    { key: 'ai', label: 'AI 与模型', items: [
      { k: 'provider', l: '供应商与 API Key', ic: 'key' },
      { k: 'model', l: '模型与参数', ic: 'model' },
      { k: 'window', l: '上下文与预算', ic: 'win' },
    ] },
    { key: 'chan', label: '消息通道', items: [
      { k: 'wechat', l: '微信接入', ic: 'wechat' },
      { k: 'local', l: '本地控制台', ic: 'local' },
    ] },
    { key: 'cap', label: '能力', items: [
      { k: 'coding', l: '代码能力', ic: 'code' },
      { k: 'office', l: '办公参数', ic: 'doc' },
      { k: 'mcp', l: 'MCP', ic: 'plug' },
    ] },
    { key: 'sys', label: '系统', items: [
      { k: 'datapack', l: '数据包', ic: 'box' },
      { k: 'security', l: '安全与权限', ic: 'shield' },
      { k: 'identity', l: '身份', ic: 'profile' },
      { k: 'sysopts', l: '开机自启 · 链接 · 代理', ic: 'cog' },
      { k: 'about', l: '关于', ic: 'info' },
    ] },
  ];

  async function renderSettingsView() {
    const page = $('v-page');
    if (!page) return;
    if (window.__setKey === undefined) window.__setKey = 'provider';
    const cur = SET_GROUPS.flatMap(g => g.items).find(x => x.k === window.__setKey)
      || SET_GROUPS[0].items[0];
    const curGroup = SET_GROUPS.find(g => g.items.some(x => x.k === cur.k));

    page.innerHTML =
      '<div class="mk-hero"><h1>设置</h1>'
      + '<p>模型、通道、能力、权限都在这里。改完立刻生效，不用重启。</p></div>'
      + '<div class="st-wrap">'
      + '<div class="st-nav" id="set-nav"></div>'
      + '<div class="st-body" id="set-body"></div>'
      + '</div>';

    const nav = $('set-nav');
    const box = el('input', 'sk-search');
    box.style.margin = '0 8px 14px';
    box.placeholder = '搜设置项…';
    box.oninput = () => filterSet(box.value.trim());
    nav.appendChild(box);
    const listWrap = el('div');
    nav.appendChild(listWrap);

    function filterSet(q) {
      listWrap.innerHTML = '';
      const lq = q.toLowerCase();
      let shown = 0;
      for (const g of SET_GROUPS) {
        const items = g.items.filter(i => !lq
          || i.l.toLowerCase().includes(lq) || g.label.includes(q));
        if (!items.length) continue;
        listWrap.appendChild(el('div', 'mk-fl', q ? '' : g.label));
        for (const i of items) {
          const b = el('button', 'mk-fitem' + (i.k === window.__setKey ? ' on' : ''));
          // 每项带图标 —— WorkBuddy 设置的左导航就是这样，
          // 纯文字列表十几项下来根本分不清。
          b.innerHTML = (ICO[i.ic] || ICO.cog)
            + '<span>' + esc(i.l) + '</span>';
          b.style.paddingLeft = '10px';
          b.onclick = () => { window.__setKey = i.k; renderSettingsView(); };
          listWrap.appendChild(b);
          shown += 1;
        }
      }
      if (!shown) listWrap.appendChild(el('div', 'mk-fl', '没有匹配的设置项'));
    }
    filterSet('');

    // 右内容：复用**真实可用的**设置表单（buildSettingsForm 才是真实现）。
    // >> 这里原来是真bug <<
    // 原来调的是 `renderSettingSection(cur.k, ...)` —— 这个函数**根本不存在**，
    // 于是每次都掉进 else 分支，显示「这一项还在配置中」。
    // 用户看到的就是「设置界面全是占位、点什么都配不了」。
    // 真身是 ``buildSettingsForm``（弹窗里用的那份，模型/Key/保存都是活的）。
    const body = $('set-body');
    const card = el('div', 'set-card');
    card.appendChild(el('h4', null, cur.l));
    card.appendChild(el('p', 'lead', setLead(cur.k)));
    const formWrap = el('div');
    formWrap.id = 'set-form';
    card.appendChild(formWrap);
    body.appendChild(card);
    const form = formWrap;

    // 每项对应要显示的表单区块。
    // 映射错了用户就会看到「点模型却显示个性化」—— 那比不显示更糟。
    const SEC_OF = {
      provider: 'model', model: 'model', window: 'model',
      wechat: 'providers', local: 'providers',
      coding: 'pref', office: 'pref', mcp: 'providers',
      security: 'pref', identity: 'pref', about: 'providers',
      datapack: 'datapack',
      sysopts: 'sys',
    };
    const WANT = SEC_OF[cur.k] || 'model';

    // >> 这里的 else 分支曾经是设置页全变占位的真凶 <<
    // 原来写 `typeof buildSettingsForm === 'function'` 兜底，
    // 函数不存在就显示「这一项还在配置中」——
    // 那句话把 bug 伪装成了功能，用户以为「哦这功能还没做」，
    // 而真相是**代码调了个不存在的函数**。
    // 现在兜底改成报错：坏掉的设置项必须看起来是坏的。
    try {
      buildSettingsForm(form, WANT);
    } catch (e) {
      form.innerHTML = '<div class="note warn">'
        + '这一项的设置表单没能显示：' + esc(String(e && e.message || e))
        + '<br>这是界面的问题，不是配置缺失。'
        + '可先用 <code>配置/配置.yaml</code> 改。</div>';
    }
    void curGroup;
  }

  function setLead(k) {
    return {
      provider: '选哪家模型、填什么 Key。Key 存在本机配置里，不会外发。',
      model: '哪个模型、多长、创作还是求稳。改动立刻生效。',
      window: '一次能塞多少上下文、读多少文件。',
      wechat: '微信连上之后，发消息它就回。',
      local: '浏览器打开这个地址就能用，手机连同一个网也行。',
      coding: '写代码时的力气大小：想快还是想做到极致。',
      office: '大文件、多久算超时、一次读多少行。',
      mcp: '接别人写好的工具。改完记得点自测。',
      security: '哪些操作需要你点头，哪些直接放行。',
      identity: '它以谁的身份说话。',
      sysopts: '这台机器上它怎么跟着你：开机自启、用哪个浏览器开链接、出网走不走代理。',
      about: '版本和出处。',
    }[k] || '';
  }

  /* 非聊天视图统一渲染到主区：左导航 + 右内容（LobeChat 式） */
  function renderPageView(v) {
    const page = $('v-page');
    if (!page) return;
    const panel = PANEL_OF[v];
    const title = (VIEWS.find(x => x.id === v) || {}).label || '页面';
    const lead = PAGE_LEAD[v] || '';
    if (v === 'employees') { renderEmployeesView(); return; }
    page.innerHTML =
      '<div class="mk-hero"><h1>' + esc(title) + '</h1>'
      + (lead ? '<p>' + esc(lead) + '</p>' : '') + '</div>'
      + '<div class="st-wrap">'
      + '<div class="st-nav" id="pv-nav"></div>'
      + '<div class="st-body" id="pv-body"></div>'
      + '</div>';

    // 左导航：给出该视图下「内容能做的事」分类 —— 不是一堆重复入口
    const nav = $('pv-nav');
    const groups = PAGE_GROUPS[v] || [];
    if (!groups.length) {
      nav.innerHTML = '<div class="mk-fl">全部</div>';
    }
    for (const g of groups) {
      const h = el('div', 'mk-fl', g.label);
      nav.appendChild(h);
      for (const it of g.items) {
        const b = el('button', 'mk-fitem' + (window.__pvKey === it.key ? ' on' : ''));
        b.innerHTML = (ICO[it.icon] || ICO.tool) + '<span>' + esc(it.label) + '</span>';
        b.onclick = () => { window.__pvKey = it.key; renderPageView(v); };
        nav.appendChild(b);
      }
    }

    // 右内容：复用已有的面板渲染器，但**渲染进主区而不是抽屉**
    renderPanelInto($('pv-body'), panel);
  }

  /* 把已有的 panelXxx 内容搬进指定容器。
     这些函数都往 dBody 写，而 dBody 是 const 改不了 ——
     所以用一个「当前渲染目标」间接层：设成主区，渲染完立刻还原。 */
  function renderPanelInto(host, panel) {
    const fn = { catalog: panelCatalog, mcp: panelMcp, library: panelLibrary,
                 schedules: panelSchedules, profile: panelProfile, skills: panelSkills,
                 code: panelCode, wechat: panelWechat }[panel];
    if (typeof fn !== 'function') {
      host.innerHTML = '<div class="note">这个页面还没内容。</div>';
      return;
    }
    const prevTarget = window.__panelTarget;
    const prevPanel = PANEL;
    window.__panelTarget = host;
    PANEL = panel;
    try {
      host.innerHTML = '';
      fn();
    } catch (e) {
      host.innerHTML = '<div class="note warn">这个页面出错了：'
        + esc(String(e && e.message || e)) + '</div>';
    } finally {
      window.__panelTarget = prevTarget;
      PANEL = prevPanel;
    }
  }

  function renderTopbar() {
    const bar = $('topbar');
    if (!bar) return;
    const v = currentView();
    const sk = ST.skills || {};
    const counts = {
      market: (sk.items || []).length,
      mcp: (ST.mcp || {}).tool_count || 0,
      library: ((ST.spaces || {}).files || []).length,
      schedule: (ST.schedules || {}).count || 0,
      profile: (ST.profile || {}).count || 0,
      tools: (ST.catalog || {}).count || 0,
    };
    bar.classList.add('on');
    // 顶栏不铺功能 tab（LobeChat 就是这么做的）：只显示**当前视图名** +
    // 一个返回对话的入口 + 全局搜索。功能导航在侧栏。
    const tabs = $('tb-tabs');
    const cur = VIEWS.find(x => x.id === v) || VIEWS[0];
    const employee = employeeItems().find(item => String(item.id || '') === activeEmployeeId());
    const employeeChip = '<button class="tb-employee" id="tb-employee" title="切换数字员工">'
      + '<span class="tb-employee-dot"></span>'
      + `<span class="tb-employee-name">${esc(employee ? (employee.name || employee.id) : '选择数字员工')}</span>`
      + (employee && employee.role ? `<span class="tb-employee-role">${esc(employee.role)}</span>` : '')
      + '</button>';
    tabs.innerHTML =
      (v === 'chat'
        ? '<span class="tb-title">对话</span>' + employeeChip
        : `<button class="tb-back" id="tb-back">${ICO.chat}<span>回到对话</span></button>`
          + `<span class="tb-title">${esc(cur.label)}</span>`);
    if (v !== 'chat') {
      const bk = $('tb-back');
      if (bk) bk.onclick = () => switchView('chat');
    } else {
      const eb = $('tb-employee');
      if (eb) eb.onclick = () => switchView('employees');
    }

    // 顶栏搜索：Enter 进市场并搜。这是**跨视图的全局搜索**——
    // 用户不该先知道该去哪个视图才能搜东西。
    //
    // >> 原来输入框常驻顶栏，现在改成点图标展开<<
    // 330px 的框常驻，把会话标题挤没了 ——
    // 而搜索是低频动作，顶栏该留给「现在在哪、会话叫什么」。
    // 展开层用同一份输入框和同一段逻辑（`doSearchIn`），
    // **不是两套实现**。
    const _sb = $('tb-search-btn');
    if (_sb && !_sb._wired) {
      _sb._wired = true;
      _sb.onclick = () => openTopSearch();
    }
    // 会话栏的收起 / 清空
    const _sx = $('sess-close');
    if (_sx && !_sx._wired) {
      _sx._wired = true;
      _sx.onclick = () => {
        const p = $('sessions');
        if (p) p.classList.toggle('off');
        // 记住用户的选择。**写不进去要说，不能空吞**——
        // 隐私模式下 localStorage 写不了是常事，用户不会怪；
        // 但真出错（配额满 / 被策略拦）时他也不知道为什么下次没记住。
        try {
          localStorage.setItem('sessOff', p.classList.contains('off') ? '1' : '0');
        } catch (e) {
          // 只提示一次，别每次点都弹
          if (!window.__sessStoreFail) {
            window.__sessStoreFail = true;
            note('这次收起的状态没能记住（浏览器不让写本地存储），'
                 + '下次开窗口会按宽度自动来。');
          }
        }
      };
    }
  const _sc = $('sess-clear');
  if (_sc && !_sc._wired) {
    _sc._wired = true;
    _sc.onclick = async () => {
      if (!confirm('清空当前会话？这一轮说过的话会没了。')) return;
      try {
        const r = await fetch('/api/sessions/clear', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ uid: UID, session_id: ACTIVE_SESSION_ID || '' }),
        });
        const d = await r.json();
        if (!d.ok) { note(d.detail || '没清成功'); return; }
        note('清掉了 ' + d.cleared + ' 条。');
        log.innerHTML = '';
        showEmptyChat();
        renderSessions();
      } catch (err) {
        note('没清成：' + (err && err.message || err));
      }
    };
  }
    document.addEventListener('keydown', (e) => {
      // `/` 唤起搜索，但不能打在输入框里（那儿要能正常打斜杠）
      const t = e.target;
      const typing = t && (t.tagName === 'TEXTAREA' || t.tagName === 'INPUT');
      if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey) {
        e.preventDefault();
        openTopSearch();
      }
      if (e.key === 'Escape') closeTopSearch();
    });
  }

  /* ═══════════════════════ 市场视图（hero + 左筛选 + 工具条 + 卡片墙）═══════ */

