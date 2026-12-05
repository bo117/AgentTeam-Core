/* ==========================================================================
   95-settings.js — 设置表单 + 数据包区
   取自原 app.js 第 2977-3898 行（连续区间，顺序未改）
 ========================================================================== */
  function buildSettingsForm(root, onlySec) {
    const s = ST.settings || {};
    const ai = s.ai || {};
    const provs = s.providers || [];
    // 只显示被点开的那个设置项对应的区块。
    // 不做筛选的话，用户点「模型」和点「个性化」看到的是**同一屏**，
    // 左导航就等于没有 —— 这是之前最大的问题。
    const want = (sec) => !onlySec || !onlySec.length
      || onlySec.split(',').indexOf(sec) >= 0;
    const secOn = sec => { if (want(sec)) return true; return false; };

    /* ---- 模型区 ---- */
    const secModel = el('div', 'mset-section');
    secModel.appendChild(el('h4', null, '模型'));

    const grid = el('div', 'mset-grid');
    const f1 = el('div', 'field');
    f1.appendChild(el('label', null, '模型供应商'));
    const sel = el('select'); sel.id = 'sm-provider';
    f1.appendChild(sel);
    const f2 = el('div', 'field');
    f2.appendChild(el('label', null, '模型'));
    const msel = el('select'); msel.id = 'sm-model';
    f2.appendChild(msel);
    const ctxLine = el('div', 'tip'); ctxLine.id = 'sm-ctx';
    f2.appendChild(ctxLine);
    grid.appendChild(f1); grid.appendChild(f2);

    const f3 = el('div', 'field');
    f3.appendChild(el('label', null, 'API Key'));
    const kinp = el('input'); kinp.type = 'password'; kinp.id = 'sm-key';
    kinp.placeholder = ai.has_key ? '已配置（' + (ai.key_masked || '') + '），留空表示不改' : '粘贴 Key';
    f3.appendChild(kinp);
    const keyBtn = el('button', 'btn s', '去官网获取 Key'); keyBtn.id = 'sm-key-site';
    keyBtn.style.marginTop = '8px';
    f3.appendChild(keyBtn);
    const f4 = el('div', 'field');
    f4.appendChild(el('label', null, '自定义模型名（下拉里没有的写这里）'));
    const minp = el('input'); minp.type = 'text'; minp.id = 'sm-model-custom';
    minp.placeholder = '例如 deepseek-flash';
    f4.appendChild(minp);
    const grid2 = el('div', 'mset-grid');
    grid2.appendChild(f3); grid2.appendChild(f4);

    secModel.appendChild(grid);
    secModel.appendChild(grid2);

    // 推理强度不在这里 —— 它属于「模型弹层」（点输入框旁的模型名打开）。
    // 2026-10-12 按用户要求从设置里移除，改成弹层里的"思考强度"行。

    const acts = el('div', 'mset-actions');
    const save = el('button', 'btn p', '保存'); save.id = 'sm-save';
    const st = el('span'); st.id = 'sm-out';
    st.style.cssText = 'font-size:12.5px;color:var(--ink-3)';
    acts.appendChild(save); acts.appendChild(st);
    secModel.appendChild(acts);
    if (secOn('model')) root.appendChild(secModel);

    const keyBox = el('div', 'note', '');
    keyBox.style.cssText = 'background:var(--accent-soft);border:1px solid var(--accent-line);color:var(--accent);font-size:12px';
    root.appendChild(keyBox);

    function curProvider() { return provs.find(x => x.id === sel.value); }
    function modelList() {
      const p = curProvider();
      return ((p && p.models) || []).map(m => (typeof m === 'string' ? { id: m } : m));
    }
    function fillCtx() {
      const ms = modelList();
      const mid = msel.value || minp.value.trim() || '';
      const m = ms.find(x => x.id === mid) || null;
      if (!m) {
        ctxLine.textContent = mid
          ? '（该模型不在内置清单，参数以官网为准）'
          : '（不选则使用该供应商的默认推荐模型）';
        return;
      }
      const parts = [];
      if (m.context_window) parts.push('上下文 ' + fmtCtx(m.context_window)
        + (m.max_output ? ' · 单次输出 ' + fmtCtx(m.max_output) : ''));
      if (m.vision) parts.push('支持图片');
      if (m.recommended) parts.push('官方推荐');
      ctxLine.textContent = parts.join(' · ') || '（官方未提供参数）';
    }
    function fillModels() {
      const ms = modelList();
      msel.innerHTML = '<option value="">（用推荐模型）</option>'
        + ms.map(m => '<option value="' + esc(m.id) + '">' + esc(m.id)
            + (m.recommended ? '　· 推荐' : '') + '</option>').join('');
      const cur = ai.model || '';
      if (cur && ms.some(m => m.id === cur)) { msel.value = cur; }
      else if (cur) { minp.value = cur; }
      fillCtx();
    }
    function fillKeyHint() {
      const p = curProvider();
      keyBox.innerHTML = (p && p.key_url)
        ? '申请 Key：' + esc(p.key_url)
        : '该供应商需要在配置里手填 base_url。';
      keyBtn.style.display = (p && p.key_url) ? '' : 'none';
    }
    keyBtn.onclick = () => {
      const p = curProvider();
      if (p && p.key_url) window.open(p.key_url, '_blank');
    };
    sel.onchange = () => { fillModels(); fillKeyHint(); };
    msel.onchange = fillCtx;
    minp.oninput = fillCtx;

    sel.innerHTML = provs.map(p =>
      '<option value="' + esc(p.id) + '">' + esc(p.label) + '</option>').join('');
    sel.value = ai.provider || '';
    fillModels(); fillKeyHint();

    save.onclick = async () => {
      save.disabled = true; st.textContent = '保存中…';
      const model = (minp.value.trim() || msel.value || '');
      const payload = {
        ai: {
          provider: sel.value,
          model,
          // 思考强度不在这里改 —— 在输入框旁的「模型弹层」里（2026-10-12 起）
        },
      };
      const k = kinp.value.trim();
      if (k) payload.ai.api_key = k;
      try {
        const r = await (await fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        })).json();
        if (r.ok) {
          st.textContent = '已保存，立刻生效。';
          kinp.value = ''; minp.value = '';
          refresh();
        } else {
          st.textContent = r.detail || '保存失败';
        }
      } catch (e) {
        st.textContent = '请求失败：' + e.message;
      } finally {
        save.disabled = false;
      }
    };

    /* ---- 全部厂商与模型速览 ---- */
    const secPv = el('div', 'mset-section');
    secPv.appendChild(el('h4', null, '全部厂商与模型（内置 ' + provs.length + ' 家）'));
    const pvg = el('div', 'pv-grid');
    pvg.innerHTML = '<div class="pv-card">加载中…</div>';
    secPv.appendChild(pvg);
    if (secOn('providers')) root.appendChild(secPv);
    fetch('/api/providers').then(r => r.json()).then(d => {
      pvg.innerHTML = '';
      for (const p of (d.providers || [])) {
        const c = el('div', 'pv-card');
        const ms = (p.models || []).map(m =>
          '<span><code class="' + (m.recommended ? 'reco' : '') + '">' + esc(m.id) + '</code>'
          + esc(m.label || '') + (m.vision ? ' [图片]' : '') + '</span>').join('');
        c.innerHTML = '<h5>' + esc(p.label) + '</h5>'
          + '<div class="tag">' + esc(p.id) + (p.base_url ? ' · ' + esc(p.base_url) : ' · 需手填地址') + '</div>'
          + '<div class="ms">' + ms + '</div>';
        pvg.appendChild(c);
      }
    }).catch(() => { pvg.innerHTML = '<div class="pv-card">加载失败</div>'; });

    /* ---- 个性化 ---- */
    const secPref = el('div', 'mset-section');
    secPref.appendChild(el('h4', null, '个性化'));
    const prefGrid = el('div', 'mset-grid');

    const fFs = el('div', 'field');
    fFs.appendChild(el('label', null, '字体大小'));
    // 分段点选，不用滑动块（用户明确要求；WorkBuddy 设置里也是这个形态）。
    // 滑动块的毛病：拖到哪一档全凭手感，看不见全部档位，
    // 想确认「我现在是第几档」得来回拖。
    const FS_KEY = 'wda_font_size';
    const FS_OPTS = [
      { t: '小', px: 13 }, { t: '默认', px: 14 },
      { t: '大', px: 16 }, { t: '特大', px: 18 },
    ];
    const fsSeg = el('div', 'eff-seg');
    const fsLabel = el('div', 'eff-desc', '14px');
    const fsBtns = [];
    function applyFs(px) {
      const n = Math.min(19, Math.max(13, Number(px) || 14));
      document.body.style.zoom = (n / 14).toFixed(3);
      fsLabel.textContent = n + 'px';
      fsBtns.forEach(b => b.classList.toggle('on', Number(b.dataset.px) === n));
      try {
        localStorage.setItem(FS_KEY, String(n));
      } catch (err) {
        console.warn('保存字号设置失败：', err);
      }
    }
    for (const o of FS_OPTS) {
      const b = el('button', 'eff-sg');
      b.type = 'button';
      b.dataset.px = String(o.px);
      b.textContent = o.t;
      b.onclick = () => applyFs(o.px);
      fsBtns.push(b);
      fsSeg.appendChild(b);
    }
    fFs.appendChild(fsSeg);
    fFs.appendChild(fsLabel);
    // 本机存过的那一档要能对上号；存的值不在列表里就落到最接近的
    const saved = Number(localStorage.getItem(FS_KEY)) || 14;
    const near = FS_OPTS.reduce((a, b) =>
      Math.abs(b.px - saved) < Math.abs(a.px - saved) ? b : a);
    applyFs(near.px);
    fFs.appendChild(el('div', 'tip', '整体缩放本机界面，立即生效。'));

    const fLang = el('div', 'field');
    fLang.appendChild(el('label', null, '界面语言'));
    const langSel = el('select');
    langSel.innerHTML = '<option value="zh-CN">简体中文</option>';
    langSel.value = 'zh-CN';
    fLang.appendChild(langSel);
    fLang.appendChild(el('div', 'tip', '目前提供简体中文；更多语言随版本加入。'));

    prefGrid.appendChild(fFs); prefGrid.appendChild(fLang);
    secPref.appendChild(prefGrid);
    if (secOn('pref')) root.appendChild(secPref);

    /* ---- 默认权限 ---- */
    const secPerm = el('div', 'mset-section');
    secPerm.appendChild(el('h4', null, '默认权限（哪些操作需要二次确认）'));
    const sec0 = s.security || {};
    const have = new Set(sec0.confirm_actions || []);
    const PERM_DEFS = [
      ['kill_process', '结束进程', '停了可以再开'],
      ['shutdown', '关机 / 重启', ''],
      ['overwrite_file', '覆盖已有文件', '⚠ 原内容没了'],
      ['write_cell_bulk', '批量写表格', '⚠ 超过 50 格'],
    ];
    /* ---- 权限体检：替代「一个一个打勾」----
       用户 2026-10-13 的原话：「你这边是拿文字一个一个去筛的，有毒吧？
       你就不能够默认问一遍 Agent，哪些是要打勾，哪些不能打勾」。

       这里**不问 Agent**，用真实调用记录算（更准、更快、零 token、可复现）——
       理由写在 wda/permcheck.py 的文档字符串里。 */
    const permAuto = el('div', 'perm-auto');
    const autoBtn = el('button', 'btn', '体检一下：告诉我哪几项该免');
    const autoOut = el('div', 'perm-auto-out');
    permAuto.appendChild(autoBtn);
    permAuto.appendChild(el('div', 'tip',
      '不用一个个勾。点这个，它会看你最近实际用过哪些功能，'
      + '把「拦了也没用」的自动列出来。'
      + '删除文件、运行命令、结束进程这类不可逆操作**永远不会**被建议免掉。'));
    permAuto.appendChild(autoOut);
    // >> 这一行原来写在这里，而 permBox 在 60 行后才 `const` 声明 <<
    // 每次打开设置都抛 "Cannot access 'permBox' before initialization"，
    // 函数当场中断 —— 后面整块权限区不渲染，且用户只看到「设置界面怪怪的」。
    // 插到 permBox 建好之后（见 secPerm.appendChild(permBox) 下方）。

    autoBtn.onclick = async () => {
      autoBtn.disabled = true;
      autoOut.innerHTML = '';
      autoOut.appendChild(el('div', 'tip', '正在看你最近的使用记录…'));
      try {
        const r = await (await fetch('/api/perm/check')).json();
        autoOut.innerHTML = '';
        autoOut.appendChild(el('div', 'note' + (r.n_relax ? ' ok' : ''), esc(r.summary || '')));
        const rows = (r.items || []);
        const relax = rows.filter(x => x.verdict === 'relax');
        const keep = rows.filter(x => x.verdict === 'keep' && x.current);

        if (relax.length) {
          const box = el('div', 'perm-list');
          box.appendChild(el('div', 'perm-list-h', '建议免掉确认（这些拦你只是浪费时间）：'));
          for (const x of relax) {
            const line = el('div', 'perm-line relax');
            line.appendChild(el('b', null, esc(x.action)));
            line.appendChild(el('span', null, esc(x.why)));
            box.appendChild(line);
          }
          const doIt = el('button', 'btn p', '按建议调整');
          doIt.onclick = async () => {
            doIt.disabled = true;
            try {
              const rr = await (await fetch('/api/perm/apply', { method: 'POST' })).json();
              autoOut.appendChild(el('div', 'note ' + (rr.ok ? 'ok' : 'err'),
                rr.message || (rr.ok ? '已调整' : '调整失败')));
              if (rr.ok) { refresh(); renderSettingsView(); }
            } catch (e) {
              autoOut.appendChild(el('div', 'note err', '请求没发出去：' + (e.message || e)));
            } finally { doIt.disabled = false; }
          };
          autoOut.appendChild(doIt);
        }
        if (keep.length) {
          const box = el('div', 'perm-list');
          box.appendChild(el('div', 'perm-list-h', '建议保留（它在拦真问题）：'));
          for (const x of keep) {
            const line = el('div', 'perm-line');
            line.appendChild(el('b', null, esc(x.action)));
            line.appendChild(el('span', null, esc(x.why)));
            box.appendChild(line);
          }
          autoOut.appendChild(box);
        }
        if ((r.always || []).length) {
          autoOut.appendChild(el('div', 'note',
            '以下永远需要确认，开「完全访问」也不免：'
            + '、'.join(r.always)));
        }
      } catch (e) {
        autoOut.innerHTML = '';
        autoOut.appendChild(el('div', 'note err', '体检没跑成：' + (e.message || e)));
      } finally {
        autoBtn.disabled = false;
      }
    };

    const permBox = el('div', 'pv-grid');
    const permCbs = {};
    for (const [key, label, tip] of PERM_DEFS) {
      const c = el('div', 'pv-card');
      const w = el('div', 'inline');
      const cb = el('input'); cb.type = 'checkbox'; cb.id = 'pm-' + key;
      cb.checked = have.has(key);
      permCbs[key] = cb;
      w.appendChild(cb);
      w.appendChild(el('span', null, esc(label)));
      c.appendChild(w);
      if (tip) {
        const t = el('div', 'tag', esc(tip));
        t.style.marginTop = '4px';
        c.appendChild(t);
      }
      permBox.appendChild(c);
    }
    secPerm.appendChild(permBox);
    // 体检卡放在权限卡**上面**（原来写在上方那段代码里，但那时 permBox 还不存在）
    secPerm.insertBefore(permAuto, permBox);

    // 「完全访问」总开关：一开 = 所有操作免二次确认（联动下方复选框）；
    // 一关 = 恢复逐项确认。注意：核心层对"运行命令/删除"仍强制确认
    // （见下方说明），这个开关管的是「其余动作」。
    const bigSw = el('div', 'bigswitch');
    bigSw.innerHTML = '<div class="txt2"><b>完全访问</b>'
      + '<span>开启后所有操作<b>不再二次确认</b>，请注意数据安全，'
      + '建议只执行可信任务。关闭即恢复逐项确认（下方可单独调整）。</span></div>';
    const swEl = el('div', 'sw');
    let allAccess = (sec0.confirm_actions || []).length === 0;
    swEl.classList.toggle('on', allAccess);
    swEl.onclick = () => {
      allAccess = !allAccess;
      swEl.classList.toggle('on', allAccess);
      for (const [key] of PERM_DEFS) permCbs[key].checked = !allAccess;
    };
    bigSw.appendChild(swEl);
    secPerm.insertBefore(bigSw, permBox);
    secPerm.appendChild(el('div', 'tip',
      '删除会进回收站（说「恢复 xxx」能找回来），所以不用每次问。'
      + '**覆盖文件、批量改文件、格式化磁盘这类永远要问** —— '
      + '原内容没了就真没了。'));
    const permSave = el('div', 'mset-actions');
    const psv = el('button', 'btn p', '保存权限'); psv.id = 'pm-save';
    const pout = el('span'); pout.style.cssText = 'font-size:12.5px;color:var(--ink-3)';
    permSave.appendChild(psv); permSave.appendChild(pout);
    secPerm.appendChild(permSave);
    root.appendChild(secPerm);
    /* ---- 系统（2026-10-14）----
     *
     * 用户原话：「在右下角系统那里面，因为 UI 设计原因导致它被挡住了，
     * 设置能给的东西太少了」+ 点了设置界面截图。
     *
     * 三项都是**结构化状态**，不是一行输入框：
     *   自启     —— 要能说清「开着但路径失效了」，不能只给一个开关
     *   链接     —— 只列**本机真装了**的浏览器（实测探测，不是写死清单）
     *   代理     —— 重点是「本机地址永远绕过」，这条做成不可关
     */
    const secSys = el('div', 'mset-section');
    secSys.appendChild(el('h4', null, '系统'));
    const sysRows = el('div', 'set-card');
    sysRows.style.cssText = 'margin:0;padding:0;background:transparent;border:none';
    secSys.appendChild(sysRows);

    const mkRow = (title, desc) => {
      const row = el('div', 'set-row');
      const t = el('div', 'sr-txt');
      t.appendChild(el('b', null, title));
      t.appendChild(el('span', null, desc));
      const c = el('div', 'sr-ctl');
      row.append(t, c);
      sysRows.appendChild(row);
      return { row, desc: t.querySelector('span'), ctl: c };
    };

    // ---- 开机自动启动
    const rAuto = mkRow('开机自动启动',
      '开机后自动运行AgentTeam。开启后每次登录 Windows 都会自己起来。');
    const autoSw = el('div', 'eff-seg');
    const autoBtns = [
      { t: '开启', on: true }, { t: '关闭', on: false },
    ];
    const autoBtnsEls = [];
    for (const o of autoBtns) {
      const b = el('button', 'eff-sg'); b.type = 'button'; b.textContent = o.t;
      b.onclick = () => setAutostart(o.on);
      autoBtnsEls.push([b, o.on]);
      autoSw.appendChild(b);
    }
    const autoNote = el('span'); autoNote.style.cssText = 'font-size:12px;color:var(--ink-3)';
    rAuto.ctl.append(autoSw, autoNote);

    async function loadAppsettings() {
      try {
        const r = await (await fetch('/api/appsettings')).json();
        paintAutostart(r.autostart || {});
        paintLink(r.link || {}, r.link_options || {});
        paintProxy(r.proxy || {});
      } catch (e) {
        rAuto.desc.textContent = '读不到系统设置：' + e.message;
      }
    }
    function paintAutostart(a) {
      autoBtnsEls.forEach(([b, on]) => b.classList.toggle('on', a.enabled === on));
      autoNote.textContent = a.reason || '';
      if (a.supported === false) {
        autoSw.style.opacity = '.4';
        autoSw.style.pointerEvents = 'none';
        rAuto.desc.textContent = a.reason || '这个平台不支持。';
      }
    }
    async function setAutostart(on) {
      autoBtnsEls.forEach(([b, v]) => b.classList.toggle('on', v === on));
      autoNote.textContent = '设置中…';
      try {
        const r = await (await fetch('/api/appsettings/autostart', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: on }),
        })).json();
        // >> 回读服务端状态，不要信前端自己画的开关<<
        // 写注册表可能失败（权限、组策略）。
        // 只把开关翻过去的话，用户会以为开了 —— 然后等不到开机启动。
        paintAutostart(r.state || { enabled: false, reason: r.detail || '' });
        autoNote.textContent = r.detail || autoNote.textContent;
      } catch (e) {
        paintAutostart({ enabled: !on });
        autoNote.textContent = '请求失败：' + e.message;
      }
    }

    // ---- 链接打开方式
    const rLink = mkRow('链接打开方式',
      '聊天里点开一个网址时用哪个浏览器。只列本机真装了的。');
    const linkSel = el('select'); linkSel.id = 'sys-link';
    linkSel.style.minWidth = '190px';
    rLink.ctl.appendChild(linkSel);
    linkSel.onchange = async () => {
      try {
        const r = await (await fetch('/api/appsettings/link', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode: linkSel.value }),
        })).json();
        if (!r.ok) {
          // 选不了（没装）时把下拉退回去，
          // 别让下拉停在一个无效值上——那样下次打开设置还是错的
          paintLink(r.state || {}, r.options || {});
          rLink.desc.textContent = r.detail || '没改成。';
        } else {
          paintLink(r.state || {}, r.options || {});
          rLink.desc.textContent = r.detail || '';
        }
      } catch (e) { rLink.desc.textContent = '请求失败：' + e.message; }
    };
    function paintLink(cur, opts) {
      linkSel.innerHTML = '';
      for (const o of (opts.options || [])) {
        const opt = el('option', null, o.label + (o.installed ? '' : '（没装）'));
        opt.value = o.id;
        opt.disabled = !o.installed;
        linkSel.appendChild(opt);
      }
      if (cur.mode) linkSel.value = cur.mode;
      // 不可用要说清，不能只在下拉里悄悄禁用
      rLink.desc.textContent = cur.usable === false
        ? (cur.note || '') : (cur.note || '聊天里点开网址时用这个。');
    }

    // ---- 网络代理
    const rProxy = mkRow('网络代理',
      '出网是否走代理。本机地址（127.0.0.1）永远绕过，不会被代理转发。');
    const proxyBox = el('div');
    proxyBox.style.cssText = 'display:flex;align-items:center;gap:8px;flex-wrap:wrap';
    const proxyInfo = el('span');
    proxyInfo.style.cssText = 'font-size:12px;color:var(--ink-3)';
    const proxyOff = el('button', 'btn s', '本进程不走代理');
    const proxyRestore = el('button', 'btn s', '恢复');
    const proxyTest = el('button', 'btn s', '测一下');
    // >> 恢复按钮必须和「关掉」并排放<<
    // 后端 `set_env(False)` 会清掉环境变量，而 Agent 自己调模型也靠它们——
    // 误点了会连不上 AI。所以 `set_env` 记下了原值并提供 `restore_env`。
    // 但接口加了就没人调，等于没有 —— 用户看到「想恢复说『恢复代理』」
    // 也不知道该跟谁说。**按钮就在旁边，最省事。**
    proxyRestore.style.display = 'none';
    proxyBox.append(proxyInfo, proxyOff, proxyRestore, proxyTest);
    rProxy.ctl.appendChild(proxyBox);
    function paintProxy(p) {
      const n = Object.keys(p.active || {}).length;
      proxyInfo.textContent = n
        ? '当前 ' + n + ' 个环境变量在走代理'
        : '当前不走代理';
      proxyOff.disabled = !n;
      // 后端说「记下了原值」才显示恢复按钮 —— 别让它永远亮着
      proxyRestore.style.display = (p.can_restore ? '' : 'none');
    }
    proxyRestore.onclick = async () => {
      proxyRestore.disabled = true;
      try {
        const r = await (await fetch('/api/appsettings/proxy/restore', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: '{}',
        })).json();
        rProxy.desc.textContent = r.detail || '';
        await loadAppsettings();
      } catch (e) { rProxy.desc.textContent = '请求失败：' + e.message; }
      finally { proxyRestore.disabled = false; }
    };
    proxyOff.onclick = async () => {
      proxyOff.disabled = true;
      try {
        const r = await (await fetch('/api/appsettings/proxy/off', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: '{}',
        })).json();
        rProxy.desc.textContent = r.detail || '';
        await loadAppsettings();
      } catch (e) { rProxy.desc.textContent = '请求失败：' + e.message; }
      finally { proxyOff.disabled = false; }
    };
    proxyTest.onclick = async () => {
      const url = prompt('测哪个网址？', 'https://api.deepseek.com/v1/models');
      if (!url) return;
      proxyTest.disabled = true; proxyInfo.textContent = '测试中…';
      try {
        const r = await (await fetch('/api/appsettings/proxy/probe', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url }),
        })).json();
        proxyInfo.textContent = r.detail || (r.ok ? '通' : '不通');
      } catch (e) { proxyInfo.textContent = '请求失败：' + e.message; }
      finally { proxyTest.disabled = false; }
    };

    if (secOn('sys')) root.appendChild(secSys);
    loadAppsettings();

    psv.onclick = async () => {
      psv.disabled = true; pout.textContent = '保存中…';
      const confirm_actions = Object.keys(permCbs).filter(k => permCbs[k].checked);
      try {
        const r = await (await fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ security: { confirm_actions } }),
        })).json();
        pout.textContent = r.ok ? '已保存。' : (r.detail || '保存失败');
        if (r.ok) refresh();
      } catch (e) {
        pout.textContent = '请求失败：' + e.message;
      } finally {
        psv.disabled = false;
      }
    };

    /* ---- 功能 ---- */
    const secFeat = el('div', 'mset-section');
    secFeat.appendChild(el('h4', null, '功能'));
    const featGrid = el('div', 'pv-grid');
    const fBrowser = el('div', 'pv-card');
    fBrowser.innerHTML = '<h5>操作浏览器</h5>'
      + '<p style="font-size:12px;color:var(--ink-2);margin-top:4px">'
      + '由浏览器自动化（MCP）提供，接入后生效；当前为关闭。</p>';
    featGrid.appendChild(fBrowser);
    const fUpload = el('div', 'pv-card');
    fUpload.innerHTML = '<h5>上传文件</h5>'
      + '<p style="font-size:12px;color:var(--ink-2);margin-top:4px">'
      + '输入框旁的「+」可把文件传进当前空间，然后在对话里直接说文件名。</p>';
    featGrid.appendChild(fUpload);
    secFeat.appendChild(featGrid);
    root.appendChild(secFeat);

    /* ---- 界面与关于 ---- */
    const secAbout = el('div', 'mset-section');
    secAbout.appendChild(el('h4', null, '界面与关于'));
    const about = el('div', 'about-line');
    about.innerHTML =
      '控制台端口：<b>' + esc(String((s.web || {}).port || 8848)) + '</b>（改动需重启）<br>'
      + '配置文件：<b>' + esc(s.config_path || '') + '</b><br>'
      + '开发者名单：<b>Bo</b>　·　版本：<b>' + esc(($('ver') || {}).textContent || '—') + '</b><br>'
      + '微信消息通道：OpenClaw 官方通道 —— 扫码绑定在「微信」面板里，'
      + '通道由桌面「AgentTeam」图标启动与管理。';
    secAbout.appendChild(about);
    root.appendChild(secAbout);

    /* ---- 数据包 ---- */
    if (secOn('datapack')) root.appendChild(buildDatapackSection());
  }

  /* ================================================== 数据包（记录打包带走）
     用户要求的三件事：
       1 打包并加密（API Key 等隐私加密，附解密工具）
       2 新包不覆盖正在用的旧包
       3 设置里可切换，并且必须写明「任务途中切换会导致模型失控」
  */
  function buildDatapackSection() {
    const sec = el('div', 'mset-section');
    sec.appendChild(el('h4', null, '数据包'));

    // >> 这里原来用多段单引号字符串 + 拼接 <<
    // 换行处特别容易少一个括号，而这种错**语法检查报的行号完全对不上**
    // （一行跨了好几行，报出来指向别处），极难查。
    // 改用模板字符串：一个字面量写完，不可能少括号。
    sec.appendChild(el('p', 'lead', [
      '把「这个 AI 记得什么、遵守什么」打成一个包带走 ——',
      '档案、长期记忆、任务、人格设定，以及模型配置。',
      '工作区里的文件、收件箱、日志默认都不进包：带的是记录，不是文件。',
      'API Key 等隐私会加密，钥匙单独放在包外面。',
    ].join('')));

    /* ---- 一键打包 ---- */
    const bar = el('div', 'dp-bar');
    const mkBtn = el('button', 'btn p', '打包并设为当前');
    const mkBtn2 = el('button', 'btn', '只打包，不切换');
    bar.appendChild(mkBtn);
    bar.appendChild(mkBtn2);
    sec.appendChild(bar);
    sec.appendChild(el('p', 'tip',
      '每点一次生成一个新包。已有的包不会被覆盖 —— 两个可以并存，'
      + '随时切回来。'))

    const out = el('div', 'dp-out');
    sec.appendChild(out);

    // ---- 工作区文件：可选（用户 2026-10-13 补充的要求）
    // 默认一个都不勾 —— 打包默认只带「记录」，
    // 要带走文件必须他**主动勾**。
    const picked = new Set();
    const wsWrap = el('div', 'dp-ws');
    sec.appendChild(wsWrap);

    const wsToggle = el('button', 'btn sm', '选要一起带走的工作区文件');
    sec.appendChild(wsToggle);

    wsToggle.onclick = async () => {
      if (wsWrap.childElementCount) {          // 已展开就收起
        wsWrap.innerHTML = ''; wsToggle.textContent = '选要一起带走的工作区文件';
        return;
      }
      wsToggle.disabled = true;
      wsToggle.textContent = '正在列文件…';
      // >> count 必须在这里声明 <<
      // 原来写在循环后面，但 onchange 回调里要用它。
      // `const` 是块级作用域 + 暂时性死区：
      // 语法检查过得去（所以 vm.Script 编译成功），
      // 一旦用户真的点勾选就 ReferenceError —— **点一下才炸**。
      // 这类错语法检查抓不到，只有真跑才暴露。
      const count = el('div', 'dp-ws-count');
      try {
        const r = await (await fetch('/api/datapack/workspace')).json();
        wsWrap.innerHTML = '';
        wsToggle.textContent = '收起文件选择';
        const files = r.files || [];
        if (!files.length) {
          wsWrap.appendChild(el('div', 'note', '工作区里没有可带的文件。'));
          return;
        }
        wsWrap.appendChild(el('div', 'dp-ws-head',
          '工作区共 ' + files.length + ' 个文件'
          + (r.truncated ? '（只列了前 500 个）' : '')
          + '　默认全不勾。'));

        const box = el('div', 'dp-ws-list');
        for (const f of files) {
          const row = el('label', 'dp-ws-row' + (f.too_big ? ' dim' : ''));
          const cb = el('input');
          cb.type = 'checkbox';
          cb.checked = picked.has(f.path);
          if (f.too_big) {
            // 超限的也列出来，但标出来并禁掉 —— 让用户知道「有，带不了」
            cb.disabled = true;
          }
          cb.onchange = () => {
            if (cb.checked) picked.add(f.path); else picked.delete(f.path);
            count.textContent = picked.size ? ('已选 ' + picked.size + ' 个') : '';
          };
          row.appendChild(cb);
          row.appendChild(el('span', 'dp-ws-name', esc(f.name)));
          row.appendChild(el('span', 'dp-ws-path', esc(f.path)));
          row.appendChild(el('span', 'dp-ws-size',
            esc(String(Math.round(f.size / 1024)) + ' KB' + (f.too_big ? ' · 太大带不了' : ''))))
          box.appendChild(row);
        }
        wsWrap.appendChild(box);
        wsWrap.appendChild(count);
      } catch (e) {
        wsWrap.innerHTML = '';
        wsWrap.appendChild(el('div', 'note err',
          '列不出工作区文件：' + (e.message || e)));
        wsToggle.textContent = '选要一起带走的工作区文件';
      } finally {
        wsToggle.disabled = false;
      }
    };

    const showResult = (r) => {
      out.innerHTML = '';
      if (!r || !r.ok) {
        out.appendChild(el('div', 'note err', (r && r.message) || '打包失败'));
        return;
      }
      const enc = (r.entries || []).filter(e => e.encrypted).length;
      const wsN = (r.entries || []).filter(e => e.kind === '工作区').length;
      out.appendChild(el('div', 'note ok', r.message || '已打包'));
      if (enc) {
        out.appendChild(el('div', 'note',
          '其中 ' + enc + ' 项隐私已加密。'
          + '拿到包的人需要同一把钥匙才能解开 —— 钥匙在包目录下的 钥匙.key。'));
      }
      if (wsN) {
        out.appendChild(el('div', 'note', '另外带了 ' + wsN + ' 个工作区文件。'));
      }
      // >> 跳过的必须说 <<
      // 静默跳过 = 用户以为勾上的文件带上了，实际没有。
      const wsWarn = (r.warnings || []);
      if (wsWarn.length) {
        const w = el('div', 'note err', '有 ' + wsWarn.length + ' 项没能带上：');
        for (const t of wsWarn) w.appendChild(el('div', null, '· ' + t));
        out.appendChild(w);
      }
      load();
    };

    const doMake = async (activate) => {
      mkBtn.disabled = true; mkBtn2.disabled = true;
      mkBtn.textContent = '正在打包…'; mkBtn2.textContent = '正在打包…';
      try {
        const r = await (await fetch('/api/datapack/create', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ activate, include_workspace: [...picked] }),
        })).json();
        showResult(r);
      } catch (e) {
        // >> 不能静默 <<
        // 打包失败用户必须知道 —— 否则点了没反应，
        // 他会以为已经打好而直接把包发出去。
        out.appendChild(el('div', 'note err', '打包请求没发出去：' + (e.message || e)));
      } finally {
        mkBtn.disabled = false; mkBtn2.disabled = false;
        mkBtn.textContent = '打包并设为当前';
        mkBtn2.textContent = '只打包，不切换';
      }
    };
    mkBtn.onclick = () => doMake(true);
    mkBtn2.onclick = () => doMake(false);

    /* ---- 包列表 ---- */
    const list = el('div', 'dp-list');
    sec.appendChild(list);

    async function load() {
      try {
        const r = await (await fetch('/api/datapack')).json();
        list.innerHTML = '';
        const packs = r.packs || [];
        if (!packs.length) {
          list.appendChild(el('div', 'note',
            '还没有数据包。点上面的按钮生成一个。'));
          return;
        }
        list.appendChild(el('div', 'dp-head',
          '共 ' + packs.length + ' 个包　·　当前在用：'
          + esc(r.active || '无')));
        for (const p of packs) list.appendChild(packRow(p));
      } catch (e) {
        list.innerHTML = '';
        list.appendChild(el('div', 'note err', '读不到包列表：' + (e.message || e)));
      }
    }

    function packRow(p) {
      const row = el('div', 'dp-row' + (p.is_active ? ' on' : ''));
      const left = el('div', 'dp-left');
      const t = el('div', 'dp-title');
      t.appendChild(el('b', null, esc(p.pack_id)));
      if (p.is_active) t.appendChild(el('span', 'st on', '使用中'));
      left.appendChild(t);
      const meta = [];
      if (p.created_at) meta.push(esc(p.created_at));
      meta.push(p.files_count + ' 项记录');
      meta.push('大小 ' + esc(p.size_h || '-'));
      if (p.has_secrets) meta.push('含加密隐私');
      if (!p.has_key) meta.push('缺钥匙（解不开隐私）');
      if (p.note) meta.push('备注：' + esc(p.note));
      left.appendChild(el('div', 'dp-meta', meta.join('　·　')));
      row.appendChild(left);

      const acts = el('div', 'dp-acts');
      if (!p.is_active) {
        const sw = el('button', 'btn p sm', '切到这个包');
        sw.onclick = () => doSwitch(p.pack_id, sw);
        acts.appendChild(sw);
      }
      const view = el('button', 'btn sm', '看内容');
      view.onclick = () => showContent(p.pack_id, list);
      acts.appendChild(view);
      const dec = el('button', 'btn sm', '解密工具');
      dec.onclick = () => reveal(p.pack_id, list);
      acts.appendChild(dec);
      if (!p.is_active) {
        const del = el('button', 'btn sm', '删除');
        del.onclick = async () => {
          try {
            const r = await (await fetch('/api/datapack/delete', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ pack_id: p.pack_id }),
            })).json();
            if (!r.ok) { dpToast(r.message || '删除失败'); return; }
            load();
          } catch (e) { dpToast('删除请求没发出去'); }
        };
        acts.appendChild(del);
      }
      row.appendChild(acts);
      return row;
    }

    load();
    return sec;
  }

  /* 切换前的警告 —— 用户明确要求写明的风险，必须弹出来让人看见 */
  async function doSwitch(packId, btn, force) {
    // >> force 必须真的传下去 <<
    // 第一版写成 `doSwitch(packId, btn, true)` 但函数没接第三个参数，
    // 结果点「仍然切」照样被拦 —— 看起来像坏了，实际是参数没传到位。
    const busy = !!(ST.control && ST.control.active);
    if (btn) btn.disabled = true;
    let r = null;
    try {
      r = await (await fetch('/api/datapack/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pack_id: packId, busy, force: !!force }),
      })).json();
    } catch (e) {
      if (btn) btn.disabled = false;
      dpToast('切换请求没发出去：' + (e.message || e));
      return;
    }
    if (btn) btn.disabled = false;

    if (!r.ok && r.blocked) {
      // 任务执行中：明确拦下，并把风险原话说出来
      dpConfirm('现在不能切',
        (r.warning || '切换可能让模型失控。')
        + '\n\n' + (r.detail || ''),
        () => doSwitch(packId, btn, true));
      return;
    }
    if (!r.ok) { dpToast(r.message || '切换失败'); return; }

    const w = (r.warnings || []);
    dpToast(r.message || '已切换'
      + (w.length ? '　注意：' + w.join('；') : ''));
    // 档案和配置都变了，重新拉一遍状态
    refresh();
    await loadSettings();
    // 重画当前这个设置项 —— 数据包列表会变（多了/少了包）
    const form = $('set-form');
    if (form) buildSettingsForm(form, 'datapack');
  }

  async function showContent(packId, host) {
    try {
      const r = await (await fetch('/api/datapack/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pack_id: packId }),
      })).json();
      let old = host.querySelector('.dp-detail');
      if (old) old.remove();
      const d = el('div', 'dp-detail');
      if (!r.ok) { d.appendChild(el('div', 'note err', r.message)); }
      else {
        d.appendChild(el('h5', null, esc(packId) + ' 的内容'));
        for (const e of (r.entries || [])) {
          const line = el('div', 'dp-item');
          line.appendChild(el('span', 'dp-kind', esc(e.kind)));
          line.appendChild(el('span', 'dp-path', esc(e.path)));
          if (e.encrypted) line.appendChild(el('span', 'st bad', '加密'));
          d.appendChild(line);
        }
      }
      host.appendChild(d);
    } catch (e) {
      dpToast('读取失败：' + (e.message || e));
    }
  }

  async function reveal(packId, host) {
    try {
      const r = await (await fetch('/api/datapack/reveal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pack_id: packId }),
      })).json();
      let old = host.querySelector('.dp-secret');
      if (old) old.remove();
      const d = el('div', 'dp-secret');
      d.appendChild(el('h5', null, '解密结果'));
      d.appendChild(el('div', 'note' + (r.ok ? '' : ' err'), esc(r.message)));
      if (r.ok) d.appendChild(el('pre', 'dp-secret-body', esc(r.message)));
      host.appendChild(d);
    } catch (e) {
      dpToast('解密请求没发出去：' + (e.message || e));
    }
  }

