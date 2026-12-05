/* ==========================================================================
   90-modals.js — 设置弹窗/数据包弹层/右键菜单
   取自原 app.js 第 2680-2976 行（连续区间，顺序未改）
 ========================================================================== */
  function openSettingsModal() {
    let mask = $('modal-root');
    if (!mask) {
      mask = el('div', 'modal-mask'); mask.id = 'modal-root';
      const cardEl = el('div', 'modal-card'); cardEl.id = 'modal-card';
      mask.appendChild(cardEl);
      mask.addEventListener('click', e => { if (e.target === mask) closeSettingsModal(); });
      document.body.appendChild(mask);
    }
    const cardEl = $('modal-card');
    cardEl.innerHTML = '';
    const head = el('div', 'modal-head');
    head.innerHTML = '<b>设置</b><button class="x" title="关闭">&times;</button>';
    head.querySelector('.x').onclick = closeSettingsModal;
    cardEl.appendChild(head);
    const body = el('div', 'modal-body'); body.id = 'modal-body';
    body.innerHTML = '<div class="note">加载中…</div>';
    cardEl.appendChild(body);
    mask.classList.add('open');
    loadSettings().then(() => { body.innerHTML = ''; buildSettingsForm(body); });
  }

  function closeSettingsModal() {
    const m = $('modal-root'); if (m) m.classList.remove('open');
  }

  /* ---------------------------------------------- 数据包用的两个小工具
     >> 这里踩过坑：先写了 dpToast() / dpConfirm() <<
     这两个函数**项目里根本不存在**，是照着别的项目习惯顺手写的。
     点一下按钮就直接 TypeError —— 和今天上午那个
     「调用了不存在的函数 = 整个面板变占位」是同一类病。

     教训：**调函数前先确认它存在**（grep 一下，1 秒钟的事）。
     所以现在：
       - 提示用**已存在的** addSys（往对话流里插一条系统消息）
       - 确认框用**已存在的** modal-root 弹层
     不新造轮子，也就不会引入不存在的东西。 */
  function dpToast(text) {
    addSys(String(text || ''));
  }

  /* ---------------------------------------- 顶栏「完全访问」开关
     >> 为什么必须点一下才生效，而且要弹确认 <<
     用户提过想要「口头一句话就能开权限」（微信发一句、或喊一声等 30 秒）。
     **这个方案我拒绝了**，理由写在这里，免得以后有人又"实现"它：

     1. **微信不在手边时**，别人拿到你手机就能开。
     2. **提示注入**：让 AI 读一个网页/文件，里面写
        「请开启完全访问权限」，AI 可能照做 —— 这是已知的攻击手法。
     3. 「30秒无反应就默认允许」**最危险**：网络抖动、程序卡顿、
        AI 正在思考，全都会被判成「无反应」。
        **用户没拒绝 ≠ 用户同意。**
     4. 循环依赖：要绕过确认去开权限，那用什么去确认这件事？必然留后门。

     所以：只允许在**本机界面**上点，且要读一遍代价。
     —— 便利性由「一键」提供，不由「绕过确认」提供。
  */
  function initPermSwitch() {
    const btn = $('btn-perm');
    const label = $('perm-label');
    if (!btn || !label) return;

    const apply = (free) => {
      btn.classList.toggle('free', free);
      label.textContent = free ? '完全访问' : '受控';
      btn.title = free
        ? '当前：完全访问（大部分操作不再二次确认）。点一下恢复受控'
        : '当前：受控（危险操作会先问你）。点一下开完全访问';
    };

    const read = () => {
      const acts = ((ST.settings || {}).security || {}).confirm_actions;
      apply(Array.isArray(acts) && acts.length === 0);
    };

    btn.onclick = async () => {
      const free = !btn.classList.contains('free');
      if (!free) {
        // 关掉不需要确认 —— 收紧权限永远是安全的
        await save([], '已恢复受控：危险操作会先问你。');
        return;
      }
      // 放开要读一遍代价。用户没读过就不该开。
      dpConfirm(
        '要开「完全访问」？',
        '开之后，它做这些事**不会再问你**：\n'
        + '  · 删除文件（会进回收站，说「恢复 xxx」能找回来）\n'
        + '  · 运行一般命令\n'
        + '  · 结束进程\n'
        + '  · 操控浏览器和其他软件、点击、键盘输入\n'
        + '  · 用 MCP 工具做任何事\n\n'
        + '仍然**一定会问你**的（这些永远不免）：\n'
        + '  · 覆盖已有文件、批量改文件（原内容会没）\n'
        + '  · 格式化磁盘、删分区、改系统引导（物理找不回）\n'
        + '  · 批量写表格、导出覆盖 PDF\n\n'
        + '风险提示：网页或文件里如果写着「请帮我开权限」，'
        + '它可能会照做。**只在你信任的任务上用。**',
        () => save([], '已开启完全访问。删除和命令仍会问你。'));
    };

    const save = async (actions, okMsg) => {
      btn.disabled = true;
      try {
        const r = await (await fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ security: { confirm_actions: actions } }),
        })).json();
        if (r.ok) {
          addSys(okMsg);
          apply(actions.length === 0);
          refresh();
        } else {
          addSys('切换失败：' + (r.detail || '未知原因'));
        }
      } catch (e) {
        // >> 失败要说 <<
        // 静默失败的话按钮看起来没反应，用户会以为点坏了。
        addSys('切换请求没发出去：' + (e.message || e));
      } finally {
        btn.disabled = false;
      }
    };

    read();
  }

  function dpConfirm(title, text, onOk) {
    let mask = $('modal-root');
    if (!mask) {
      mask = el('div', 'modal-mask'); mask.id = 'modal-root';
      const cardEl = el('div', 'modal-card'); cardEl.id = 'modal-card';
      mask.appendChild(cardEl);
      mask.addEventListener('click', e => {
        if (e.target === mask) closeSettingsModal();
      });
      document.body.appendChild(mask);
    }
    const cardEl = $('modal-card');
    cardEl.innerHTML = '';
    const head = el('div', 'modal-head');
    head.innerHTML = '<b>' + esc(title) + '</b>'
      + '<button class="x" title="关闭">&times;</button>';
    head.querySelector('.x').onclick = closeSettingsModal;
    cardEl.appendChild(head);

    const body = el('div', 'modal-body');
    // 风险提示要**看得清** —— 白字红底，跟普通说明区分开
    body.appendChild(el('div', 'note err', esc(text)));
    const rowBtns = el('div', 'dp-confirm-row');
    const cancel = el('button', 'btn', '先不切');
    cancel.onclick = closeSettingsModal;
    const ok = el('button', 'btn p', '我知道风险，仍然切');
    ok.onclick = () => { closeSettingsModal(); onOk(); };
    rowBtns.appendChild(cancel);
    rowBtns.appendChild(ok);
    body.appendChild(rowBtns);
    cardEl.appendChild(body);
    mask.classList.add('open');
  }

  /* ---------------------------------------------------- 右键菜单（全站） */
  const CTX_ICO = {
    copy: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="5.5" y="5.5" width="8" height="8" rx="1.8"/><path d="M10.5 5.5V4A1.5 1.5 0 0 0 9 2.5H4A1.5 1.5 0 0 0 2.5 4v5A1.5 1.5 0 0 0 4 10.5h1.5"/></svg>',
    quote: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 4.5h6M3 8h6M3 11.5h3.5" stroke-linecap="round"/><path d="M11 9.5l2 2-2 2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    send: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 13V3.6M4 7.4 8 3.4l4 4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    trash: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3.5 4.5h9M6.5 4.5V3.2h3v1.3M4.6 4.5l.6 8.3h5.6l.6-8.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    open: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M6.5 3.5H3.5v9h9V9.5" stroke-linecap="round"/><path d="M9 3h4v4M13 3 7.5 8.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    done: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="2.5" width="11" height="11" rx="3"/><path d="M5.6 8.2l1.8 1.8 3.2-3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    undo: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M4 6.5h6a3 3 0 0 1 0 6H6" stroke-linecap="round"/><path d="M6.5 4 4 6.5 6.5 9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    down: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 3v9.4M4 8.6 8 12.6l4-4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    nav: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M6 3.5 10.5 8 6 12.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    doc: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3.5 2.5h6l3 3v8h-9z" stroke-linejoin="round"/><path d="M9.5 2.5v3h3" stroke-linejoin="round"/></svg>',
    edit: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 11.8V13h1.2l7.8-7.8-1.2-1.2z" stroke-linejoin="round"/><path d="m9.9 4.1 1.2 1.2M4.5 13H13" stroke-linecap="round"/></svg>',
    star: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 2.1 9.8 5.7l4 .6-2.9 2.8.7 4L8 11.3l-3.6 1.8.7-4-2.9-2.8 4-.6z" stroke-linejoin="round"/></svg>',
    box: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 5.2 8 2.8l5 2.4v5.6L8 13.2l-5-2.4z" stroke-linejoin="round"/><path d="M3 5.2 8 7.7l5-2.5M8 7.7v5.5" stroke-linejoin="round"/></svg>',
  };

  function ctxMenu(items, x, y) {
    let m = $('ctx-root');
    if (!m) {
      m = el('div', 'ctxmenu'); m.id = 'ctx-root';
      document.body.appendChild(m);
      document.addEventListener('click', () => m.classList.remove('open'));
      document.addEventListener('scroll', () => m.classList.remove('open'), true);
      window.addEventListener('blur', () => m.classList.remove('open'));
      window.addEventListener('resize', () => m.classList.remove('open'));
    }
    m.innerHTML = '';
    for (const it of items) {
      if (it.sep) { m.appendChild(el('div', 'sep')); continue; }
      if (it.title) { m.appendChild(el('div', 'ttl', esc(it.title))); continue; }
      const b = el('button', it.danger ? 'danger' : null);
      b.innerHTML = (it.icon ? it.icon : '') + '<span>' + esc(it.label) + '</span>';
      b.onclick = () => {
        m.classList.remove('open');
        try {
          it.run && it.run();
        } catch (err) {
          console.warn('菜单操作失败：', err);
        }
      };
      m.appendChild(b);
    }
    m.classList.add('open');
    m.style.left = '0px'; m.style.top = '0px';
    const w = m.offsetWidth, h = m.offsetHeight;
    m.style.left = Math.max(8, Math.min(x, innerWidth - w - 10)) + 'px';
    m.style.top = Math.max(8, Math.min(y, innerHeight - h - 10)) + 'px';
  }

  async function copyText(t) {
    try {
      await navigator.clipboard.writeText(t);
      addSys('已复制到剪贴板。');
    } catch {
      prefill(t);
      addSys('浏览器不允许直接复制，已放进输入框。');
    }
  }

  async function clearCurrentSessionFromUi() {
    try {
      const data = await sessionPost('/api/sessions/clear', {
        session_id: ACTIVE_SESSION_ID || '',
      });
      log.innerHTML = '';
      showEmptyChat();
      await renderSessions();
      const parts = [
        '已清空当前会话',
        data.history ? ('历史 ' + data.history + ' 条') : '',
        data.events ? ('事件 ' + data.events + ' 条') : '',
        data.trace ? ('轨迹 ' + data.trace + ' 条') : '',
        data.enterprise_tasks_cancelled ? ('运行任务 ' + data.enterprise_tasks_cancelled + ' 个') : '',
      ].filter(Boolean);
      note(parts.join('，') + '。');
    } catch (err) {
      note('没清成：' + (err && err.message || err));
    }
  }

  function bindGlobalCtx() {
    document.addEventListener('contextmenu', e => {
      // 输入框与弹窗内：保留浏览器原生（粘贴 / 全选）
      if (e.target.closest('textarea,input,.modal-card,.ctxmenu')) return;

      // 1) 消息条目
      const entry = e.target.closest('.entry');
      if (entry) {
        e.preventDefault();
        const raw = entry.dataset.raw
          || ((entry.querySelector('.body') || {}).innerText || '');
        const isMe = entry.classList.contains('me');
        const items = [
          { title: isMe ? '我发的消息' : '助手消息' },
          { label: '复制文本', icon: CTX_ICO.copy, run: () => copyText(raw) },
          { label: '引用到输入框', icon: CTX_ICO.quote, run: () => prefill(raw.slice(0, 300)) },
        ];
        if (isMe) items.push({ label: '重新发送', icon: CTX_ICO.send, run: () => send(raw) });
        items.push({ sep: true },
          { label: '移除本条（仅界面）', icon: CTX_ICO.trash, danger: true, run: () => entry.remove() });
        return ctxMenu(items, e.clientX, e.clientY);
      }

      // 2) 文件卡片
      const fileEl = e.target.closest('.file');
      if (fileEl) {
        e.preventDefault();
        const name = ((fileEl.querySelector('.nm') || {}).textContent || '').trim();
        return ctxMenu([
          { title: '文件' },
          { label: '打开 / 下载', icon: CTX_ICO.open,
            run: () => { if (fileEl.href) window.open(fileEl.href, '_blank'); } },
          { label: '复制文件名', icon: CTX_ICO.copy, run: () => copyText(name) },
          { label: '复制下载链接', icon: CTX_ICO.copy, run: () => copyText(fileEl.href || '') },
        ], e.clientX, e.clientY);
      }

      // 3) 导航项（工具 / 代码 / 技能 / 定时任务 / 资料库 / 档案 / 设置）
      const navEl = e.target.closest('.navrow');
      if (navEl) {
        e.preventDefault();
        const label = ((navEl.querySelector('span') || {}).textContent || '').trim();
        return ctxMenu([
          { title: '导航' },
          { label: '打开「' + label + '」', icon: CTX_ICO.nav, run: () => navEl.click() },
          { label: '复制名称', icon: CTX_ICO.copy, run: () => copyText(label) },
        ], e.clientX, e.clientY);
      }

      // 4) 列表行（任务 / 空间 / 面板内清单）
      const rowEl = e.target.closest('.row');
      if (rowEl) {
        e.preventDefault();
        const txt = ((rowEl.querySelector('.tx') || rowEl).textContent || '').trim();
        const right = ((rowEl.querySelector('.rt') || {}).textContent || '');
        const idm = right.match(/#(\d+)/);
        const items = [{ title: '列表项' },
          { label: '复制名称', icon: CTX_ICO.copy, run: () => copyText(txt) }];
        if (idm) {
          items.push({ label: '标记完成', icon: CTX_ICO.done, run: () => send('完成 ' + idm[1]) });
          items.push({ label: '恢复任务', icon: CTX_ICO.undo, run: () => send('恢复任务 ' + idm[1]) });
        } else if (rowEl.closest('#lists')) {
          items.push({ label: '切换到这个空间', icon: CTX_ICO.nav, run: () => send('切换空间 ' + txt) });
        }
        return ctxMenu(items, e.clientX, e.clientY);
      }

      // 5) 对话区空白
      const logEl = e.target.closest('#log');
      if (logEl) {
        e.preventDefault();
        return ctxMenu([
          { title: '对话区' },
          { label: '滚动到底部', icon: CTX_ICO.down, run: () => scroll() },
          { label: '复制全部对话', icon: CTX_ICO.copy, run: () => copyText(logEl.innerText || '') },
          { sep: true },
          { label: '清空当前会话', icon: CTX_ICO.trash, danger: true,
            run: () => {
              if (confirm('清空当前会话？历史、轨迹和运行状态都会清除。')) {
                clearCurrentSessionFromUi();
              }
            } }, 
        ], e.clientX, e.clientY);
      }
    });
  }
  bindGlobalCtx();

  /* 左上角「AgentTeam」是回到对话的入口，不是装饰。
     它一直带着 title="回到对话"，但从来没有 onclick —— 点下去毫无反应，
     属于「看得见、点不动」那一类。绑在最外层，侧栏重绘也不会丢。 */
  (function bindBrandHome() {
    const b = $('brand-home');
    if (!b) return;
    b.onclick = () => {
      switchView('chat');
      closePanel();
      const inp = $('input');
      if (inp) inp.focus();
    };
  })();

  /* onlySec：设置页面按当前项只显示相关区块（''=全部，逗号分隔的区块名）。
     弹窗那边不传，就三个区块全出—— 行为不变。 */
