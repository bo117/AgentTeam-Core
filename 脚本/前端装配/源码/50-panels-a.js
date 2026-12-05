/* ==========================================================================
   50-panels-a.js — 面板：插件/隐私/代码
   取自原 app.js 第 1409-1555 行（连续区间，顺序未改）
 ========================================================================== */
  function panelPlugins() {
    const head = el('div', 'phead');
    head.appendChild(el('b', null, '插件'));
    const st = (ST && ST.plugins && ST.plugins.stats) || {};
    head.appendChild(el('span', 'pmeta',
      st.total ? (st.on + ' / ' + st.total + ' 个开着') : ''));
    DB.appendChild(head);

    DB.appendChild(el('p', 'pnote',
      '代码、聊天、办公默认就有，不用你装。关掉某个插件只是不加载它，'
      + '随时能再开回来 —— 不是删除。'));

    const items = (ST && ST.plugins && ST.plugins.items) || [];
    if (!items.length) {
      DB.appendChild(el('div', 'note', '插件清单还没加载出来。'));
      return;
    }

    const groups = [
      ['builtin', '内置能力'],
      ['code', '代码插件'],
      ['prompt', '指令插件'],
      ['mcp', 'MCP 插件'],
    ];
    for (const [kind, label] of groups) {
      const list = items.filter(p =>
        kind === 'builtin' ? p.builtin : (!p.builtin && p.kind === kind));
      if (!list.length) continue;
      DB.appendChild(el('div', 'pgroup', esc(label) + '（' + list.length + '）'));
      for (const p of list) DB.appendChild(pluginRow(p));
    }
  }

  function pluginRow(p) {
    const row = el('div', 'prow' + (p.risky ? ' risky' : ''));

    const top = el('div', 'prow-top');
    top.appendChild(el('b', null, esc(p.name)));
    const tags = el('span', 'ptags');
    tags.appendChild(el('i', 'ptag', esc(p.version)));
    if (p.author && p.author !== 'built-in')
      tags.appendChild(el('i', 'ptag', esc(p.author)));
    // 只有真正该注意的才亮
    if (p.issues && p.issues.length)
      tags.appendChild(el('i', 'ptag bad', '需注意'));
    top.appendChild(tags);
    row.appendChild(top);

    if (p.description) row.appendChild(el('div', 'pdesc', esc(p.description)));
    if (p.permissions && p.permissions.length)
      row.appendChild(el('div', 'pperm', '会用到：' + p.permissions.join('、')));

    // 硬拦：装不了
    if (p.issues && p.issues.length) {
      const h = el('div', 'pflag bad');
      h.appendChild(el('b', null, '这些操作被拦下'));
      for (const it of p.issues) h.appendChild(el('span', null, esc(it)));
      row.appendChild(h);
    }
    // 提醒：只是让你知道
    if (p.warnings && p.warnings.length) {
      const w = el('div', 'pflag');
      w.appendChild(el('b', null, '装之前可以知道'));
      for (const it of p.warnings) w.appendChild(el('span', null, esc(it)));
      row.appendChild(w);
    }

    if (!p.user_disableable) {
      row.appendChild(el('div', 'plock',
        '内置能力，关不掉 —— 关掉之后主流程就没有落点了。'));
      return row;
    }

    const btn = el('button', 'ptog' + (p.on ? ' on' : ''),
      p.on ? '已开启' : '已关闭');
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const r = await (await fetch('/api/plugins/toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: p.id, on: !p.on, uid: UID }),
        })).json();
        if (!r.ok) {
          // >> 注意字段名是 `detail` 不是 `error`<<
          // `Response.error()` 固定返回 `{"ok": false, "detail": ...}`，
          // 全项目 50 处调用都按这个约定。写成 `r.error` 的话
          // 拿到 undefined，用户看到的是「改不了」三个字——
          // **他不知道内置能力为什么关不掉**。
          DB.querySelectorAll('.note').forEach(n => n.remove());
          note('warn', r.detail || '改不了');
          btn.disabled = false;
          return;
        }
        p.on = !p.on;
        btn.textContent = p.on ? '已开启' : '已关闭';
        btn.className = 'ptog' + (p.on ? ' on' : '');
      } catch (err) {
        note('warn', '没改成：' + (err && err.message || err));
        btn.disabled = false;
      }
    };
    row.appendChild(btn);
    return row;
  }

  /* ------------------------------------------------------------ 隐私 */

  function panelPrivacy() {
    const head = el('div', 'phead');
    head.appendChild(el('b', null, '隐私'));
    DB.appendChild(head);
    const box = el('div', 'ppriv');
    box.id = 'priv-body';
    DB.appendChild(box);
    // 从后端读，不在前端硬写一份 ——
    // 前端写一份 = 文档改了前端没改，两边对不上。
    fetch('/api/privacy').then(r => r.json()).then(d => {
      if (d && d.html) box.innerHTML = d.html;
      // `detail` 才是错误字段（Response.error 的约定）
      else box.textContent = '读不到隐私说明（' + ((d && d.detail) || '未知') + '）';
    }).catch(e => {
      box.textContent = '读不到隐私说明：' + (e && e.message || e);
    });
  }

  function panelCode() {    const f = field('项目绝对路径', '后续代码/版本指令会携带这个路径，仍走主消息处理和安全确认。');
    const path = el('input'); path.type = 'text'; path.placeholder = '例如 D:/Agent/wechat-desktop-agent';
    f.appendChild(path);
    const bar = el('div', 'code-actions');
    for (const [label, command] of [['历史记录', '代码历史'], ['查看 diff', '代码 diff']]) {
      const b = el('button', 'btn s', label); b.onclick = () => send((path.value.trim() ? '"' + path.value.trim() + '" ' : '') + command); bar.appendChild(b);
    }
    const restore = el('button', 'btn s', '恢复版本');
    restore.onclick = () => { const v = prompt('输入要恢复的版本号（例如 v000001）'); if (v) send((path.value.trim() ? '"' + path.value.trim() + '" ' : '') + '代码恢复 ' + v); };
    bar.appendChild(restore);
    const undo = el('button', 'btn danger', '撤销一次修改');
    undo.onclick = () => { const v = prompt('输入要撤销的版本号（恢复该次修改前的内容，例如 v000001）'); if (v) send((path.value.trim() ? '"' + path.value.trim() + '" ' : '') + '代码撤销 ' + v); };
    bar.appendChild(undo); DB.appendChild(bar);
    const tip = el('div', 'note warn', '恢复只会发起请求，不会立即写文件；系统会先给出安全确认。'); DB.appendChild(tip);
    const c = el('div', 'card'); c.innerHTML = '<h5>说明</h5><p>历史和 diff 展示主助手返回的真实结果，不使用独立 REST 执行路径。</p>'; DB.appendChild(c);
  }

  /* ═══════════════════════ 视图切换（顶栏 tab ↔ 主区） ═══════════════════════
   原来功能入口散在侧栏，市场视图靠 show/hide 零散控制 ——
   结果是「聊天、市场、搜索」三种状态互相打架，谁都管不好。
   这里改成**单一状态机**：一个 __view 决定主区显示哪一块。 */
