/* ==========================================================================
   97-panels-b.js — 面板：微信/技能/MCP/定时/资料库/档案/工具/用量 + 启动
   取自原 app.js 第 3899-5047 行（连续区间，顺序未改）
 ========================================================================== */
  function panelSettings() {
    const f1 = field('模型供应商');
    const sel = el('select');
    DB.appendChild(sel).id = 'set-provider';
    f1.appendChild(sel);

    const f2 = field('API Key', '从供应商官网申请。保存后立刻生效，不用重启。');
    const inp = el('input'); inp.type = 'password'; inp.id = 'set-key';
    inp.placeholder = '粘贴 Key，留空表示不改';
    f2.appendChild(inp);

    const f3 = field('模型', '留空则用该供应商的推荐模型。');
    const mi = el('input'); mi.type = 'text'; mi.id = 'set-model';
    f3.appendChild(mi);

    const f4 = field('控制台端口', '改了要重启才生效。');
    const pi = el('input'); pi.type = 'number'; pi.id = 'set-port';
    f4.appendChild(pi);

    const f5 = field('通道开关', '打开微信通道后需要重启程序。');
    ['wxauto / 电脑版微信（推荐）', 'wechaty / 独立微信号', 'itchat / 网页版（不推荐）']
      .forEach((label, i) => {
        const k = ['wxauto', 'wechaty', 'itchat'][i];
        const w = el('div', 'inline');
        const cb = el('input'); cb.type = 'checkbox'; cb.id = 'set-ad-' + k;
        w.appendChild(cb);
        w.appendChild(el('span', null, esc(label)));
        w.style.margin = '4px 0';
        f5.appendChild(w);
      });

    const bar = el('div', 'field');
    bar.style.display = 'flex'; bar.style.gap = '9px';
    const save = el('button', 'btn p', '保存');
    save.id = 'set-save';
    const reload = el('button', 'btn s', '重新读取');
    reload.onclick = () => openPanel('settings');
    bar.appendChild(save); bar.appendChild(reload);
    DB.appendChild(bar);

    const out = el('div'); out.id = 'set-out'; DB.appendChild(out);

    const s = ST.settings || {};
    const ai = s.ai || {};
    sel.innerHTML = (s.providers || []).map(p =>
      `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join('');
    sel.value = ai.provider || '';
    mi.value = ai.model || '';
    pi.value = (s.web || {}).port || 8848;
    const ad = s.adapters || {};
    ['wxauto', 'wechaty', 'itchat'].forEach(k => {
      const cb = $('set-ad-' + k); if (cb) cb.checked = !!ad[k];
    });

    if (ai.env_override) {
      note('warn', `环境变量 ${ai.env_override} 正在覆盖配置里的 API Key —— `
        + `在这里填了也不会生效。要么清掉那个环境变量，要么就用它。`);
    }
    if (ai.has_key) note('ok', `已经配好了（${ai.key_masked}）。`);
    else note('warn', '还没配 API Key，现在只能离线应答。填一个就能正常聊天和处理文件。');

    // 快捷申请入口
    const pk = (s.providers || []).find(p => p.id === ai.provider);
    if (pk && pk.key_url) {
      const c = el('div', 'card');
      c.innerHTML = `<h5>去哪拿 Key</h5><p>${esc(pk.label)}</p>`
        + `<div class="code" style="margin-top:9px">${esc(pk.key_url)}</div>`;
      DB.appendChild(c);
    }

    const cfgp = el('div', 'card');
    cfgp.innerHTML = `<h5>配置文件</h5><div class="code">${esc(s.config_path || '')}</div>`
      + `<p style="margin-top:8px">也可以直接编辑这个文件，改完重启。</p>`;
    DB.appendChild(cfgp);

    save.onclick = async () => {
      save.disabled = true; save.textContent = '保存中…';
      const payload = {
        ai: { provider: sel.value, model: mi.value.trim() },
        web: { port: parseInt(pi.value, 10) || 8848 },
        adapters: {
          wxauto: $('set-ad-wxauto').checked,
          wechaty: $('set-ad-wechaty').checked,
          itchat: $('set-ad-itchat').checked,
        },
      };
      const k = inp.value.trim();
      if (k) payload.ai.api_key = k;
      try {
        const r = await (await fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        })).json();
        out.innerHTML = '';
        if (r.ok) {
          out.appendChild(el('div', 'note ok',
            '已保存，立刻生效。' + (payload.web.port !== (s.web || {}).port
              ? '（端口改了，要重启才生效）' : '')));
          inp.value = '';
          refresh();
        } else {
          out.appendChild(el('div', 'note err', r.detail || '保存失败'));
        }
      } catch (e) {
        out.innerHTML = '';
        out.appendChild(el('div', 'note err', '请求失败：' + e.message));
      } finally {
        save.disabled = false; save.textContent = '保存';
      }
    };
  }

  /* ---------------------------------------------------------- 微信扫码（内嵌）
     二维码直接画在面板里，不发外链、不弹窗口。会话在服务端，前端 2 秒轮询。 */
  let qrTimer = null;
  let qrFingerprint = '';
  let qrFails = 0;          // 连续失败次数。0 = 正常。

  function startQrPoll() {
    stopQrPoll();
    qrFails = 0;
    qrTimer = setInterval(pollQr, 2000);
  }
  function stopQrPoll() { if (qrTimer) { clearInterval(qrTimer); qrTimer = null; } }

  async function pollQr() {
    if (PANEL !== 'wechat') { stopQrPoll(); return; }   // 切走就别轮了
    let s;
    // >> 这里原来是最要紧的一处静默失效 <<
    // 原来是 `catch { return; }`：轮询失败就悄悄 return，
    // 二维码永远停在上一帧，用户看到的是「一直不变」，
    // 分不清是「掉线了」还是「确实没变化」——
    // 和 refresh() 那处同一类病。
    // 规矩：连续失败要显式说出来，并且停止轮询（别无限刷错误）。
    try {
      s = await (await fetch('/api/wechat/qr/status')).json();
    } catch (e) {
      qrFails++;
      if (qrFails === 1) {
        renderQr({ status: 'poll_lost', message: '读不到扫码状态：'
          + (e && e.message || e) }, true);
      } else if (qrFails >= 3) {
        stopQrPoll();
        renderQr({ status: 'poll_dead', message: '连着 3 次读不到扫码状态，'
          + '已停止轮询。检查程序窗口是否还在运行，然后重新点「获取二维码」。' }, true);
      }
      return;
    }
    qrFails = 0;
    renderQr(s, false);
    const done = ['binded', 'error', 'idle'].includes(s.status)
      || (s.status === 'confirmed' && s.gateway && s.gateway !== 'restarting');
    if (done) stopQrPoll();
  }

  function renderQr(s, force) {
    const fp = [s.status, s.need_verify ? 1 : 0, s.message, s.gateway, s.account_id].join('|');
    if (!force && fp === qrFingerprint) return;   // 没变化不重绘（保住输入框里的字）
    qrFingerprint = fp;

    const badge = document.getElementById('qr-badge');
    if (!badge) return;
    const msg = document.getElementById('qr-msg');
    const wrap = document.getElementById('qr-img-wrap');
    const img = document.getElementById('qr-img');
    const vw = document.getElementById('qr-verify-wrap');
    const startBtn = document.getElementById('qr-start');
    const stopBtn = document.getElementById('qr-stop');

    const linked = !!s.account_id;
    const inFlight = ['starting', 'wait', 'scaned', 'need_verifycode', 'expired'].includes(s.status);
    // 这两个是前端自己造的「联系不上」状态，后端不会返回。
    // 必须显式分支 —— 落到 else 就显示成「未连接」，
    // 那是**撒谎**：用户会以为微信没绑，而不是程序掉线了。
    const lost = ['poll_lost', 'poll_dead', 'stop_unknown'].includes(s.status);

    if (lost) {
      badge.className = 'st bad';
      badge.textContent = s.status === 'poll_dead' ? '已停止轮询' : '读不到状态';
    } else if (s.status === 'confirmed' || (s.status === 'binded')) {
      badge.className = 'st on'; badge.textContent = '已连接';
    } else if (s.status === 'error') {
      badge.className = 'st bad'; badge.textContent = '出错了';
    } else if (inFlight) {
      badge.className = 'st off'; badge.textContent = '连接中…';
    } else {
      badge.className = 'st ' + (linked ? 'on' : 'off');
      badge.textContent = linked ? '已连接' : '未连接';
    }

    let text = s.message || '';
    if (s.status === 'confirmed') {
      if (s.gateway === 'restarting') text += ' 消息通道正在重启，约 1-2 分钟后可收发消息。';
      else if (s.gateway === 'ready') text += ' 消息通道已就绪。';
      else if (s.gateway === 'failed') text += ' 消息通道没重启成功 —— 重新双击桌面「AgentTeam」即可。';
    } else if (s.status === 'idle' && linked) {
      text = '已连接微信（' + s.account_id + '）。想换绑另一个微信，点「重新扫码」。';
    } else if (s.status === 'idle' && !linked) {
      text = '还没有连接微信。点下面的「扫码连接」，用手机微信扫一扫。';
    }
    msg.textContent = text;

    if (s.qr_image && inFlight) { img.src = s.qr_image; wrap.style.display = ''; }
    else { wrap.style.display = 'none'; img.removeAttribute('src'); }

    vw.style.display = s.need_verify ? '' : 'none';

    startBtn.textContent = linked && !inFlight ? '重新扫码' : '扫码连接';
    stopBtn.style.display = inFlight ? '' : 'none';
  }

  function panelWechat() {
    const w = ST.wechat || {};

    /* ---- 环境自检（启动时在后台查，结果随 state 一起下来）----
       用户 2026-10-20 的原话：「为什么我连接微信要手动？就不能在打开的
       一瞬间自动检查环境然后安装」。检查已经自动化了，这里负责把结论
       说清楚 —— 尤其是「其实不需要装任何东西」这件事。 */
    const su = w.setup || {};
    if (su.phase) {
      const sc = el('div', 'card');
      const good = su.phase === 'ready';
      sc.innerHTML = '<h5>环境自检<span class="st ' + (good ? 'on' : 'off') + '">'
        + (good ? '就绪' : '需要注意') + '</span></h5>'
        + '<p>' + esc(su.detail || '') + '</p>'
        + (su.official
            ? '<p class="tip">微信已经能用了 —— 去微信里给它发句话就行。</p>' : '')
        + (su.phase === 'need_manual'
            ? '<p class="tip">wxauto 已从 PyPI 下架，自动安装走不通；'
              + '直接用下面的「扫码连接」，它不需要装任何东西。</p>' : '');
      DB.appendChild(sc);
    }

    /* ---- 扫码连接卡片 ----
       >> 官方通道已经绑定时，整张卡不渲染 <<
       2026-10-21 实拍：微信连着，面板却写着「连接微信 · 读不到状态」
       加一个「扫码连接」大按钮 —— 用户会以为自己的微信是坏的，
       或者得重新扫一次。扫码只服务于「还没绑」的人。 */
    const bound2 = !!su.official;
    const card = bound2 ? null : el('div', 'card');
    if (card) {
      card.innerHTML = '<h5>连接微信<span class="st off" id="qr-badge">读取中…</span></h5>'
        + '<p id="qr-msg">正在读取连接状态…</p>';
    }

    const imgWrap = el('div');
    imgWrap.id = 'qr-img-wrap';
    imgWrap.style.cssText = 'display:none;margin:12px 0 4px;text-align:center';
    const img = el('img');
    img.id = 'qr-img';
    img.alt = '微信扫码';
    img.style.cssText = 'width:220px;height:220px;border:1px solid var(--line);'
      + 'border-radius:12px;background:#fff;padding:10px';
    imgWrap.appendChild(img);
    if (card) { card.appendChild(imgWrap); }

    const vWrap = el('div');
    vWrap.id = 'qr-verify-wrap';
    vWrap.style.cssText = 'display:none;margin:12px 0 2px';
    const vin = el('input');
    vin.id = 'qr-code';
    vin.placeholder = '手机微信上显示的数字';
    vin.style.cssText = 'width:190px;padding:7px 10px;border:1px solid var(--line);'
      + 'border-radius:8px;background:transparent;color:inherit;margin-right:8px;outline:none';
    const vbtn = el('button', 'btn p', '提交');
    vbtn.id = 'qr-verify-btn';
    vbtn.onclick = async () => {
      vbtn.disabled = true;
      try {
        await fetch('/api/wechat/qr/verify', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: vin.value }),
        });
        qrFingerprint = '';
      } finally { vbtn.disabled = false; }
    };
    vWrap.appendChild(vin);
    vWrap.appendChild(vbtn);
    if (card) { card.appendChild(vWrap); }

    const row = el('div');
    row.style.cssText = 'display:flex;gap:8px;margin-top:12px';
    const startBtn = el('button', 'btn p', '扫码连接');
    startBtn.id = 'qr-start';
    const stopBtn = el('button', 'btn', '停止');
    stopBtn.id = 'qr-stop';
    stopBtn.style.display = 'none';
    startBtn.onclick = async () => {
      startBtn.disabled = true;
      const old = startBtn.textContent;
      startBtn.textContent = '获取二维码中…';
      try {
        const s = await (await fetch('/api/wechat/qr/start', { method: 'POST' })).json();
        renderQr(s, true);
        startQrPoll();
      } catch {
        renderQr({ status: 'error', message: '请求没发出去，再点一次试试。' }, true);
      } finally { startBtn.disabled = false; startBtn.textContent = old; }
    };
    stopBtn.onclick = async () => {
      // >> 三处空吞改成显式失败 <<
      // 原来 stop / 刷新状态都是 `catch {}`：
      // 点「停止」若请求没发出去，界面照样往下走，
      // 最后 renderQr 画出的是旧状态，用户以为停了其实还在等扫码。
      let stopped = true;
      try {
        await fetch('/api/wechat/qr/stop', { method: 'POST' });
      } catch { stopped = false; }
      stopQrPoll();
      qrFingerprint = '';
      let back = null;
      try {
        back = await (await fetch('/api/wechat/qr/status')).json();
      } catch { stopped = false; }
      if (back) renderQr(back, true);
      else renderQr({ status: 'stop_unknown', message: stopped
        ? '已停止轮询，但状态没读回来。重新点一次「获取二维码」。'
        : '停止请求没发出去，扫码可能仍在进行。检查程序窗口是否还在运行。' }, true);
    };
    row.appendChild(startBtn);
    row.appendChild(stopBtn);
    if (card) { card.appendChild(row); }
    if (card) { DB.appendChild(card); }

    // 打开面板时恢复状态：后端若正等着扫码，二维码直接回来
    (async () => {
      try {
        const s = await (await fetch('/api/wechat/qr/status')).json();
        renderQr(s, true);
        const live = ['starting', 'wait', 'scaned', 'need_verifycode', 'expired'];
        if (live.includes(s.status)
            || (s.status === 'confirmed' && s.gateway === 'restarting')) startQrPoll();
      } catch {
        // 读不到也要说话 —— 画个空面板等于骗人：
        // 用户分不清「后端没起来」和「还没开始扫码」。
        renderQr({ status: 'poll_lost', message: '读不到扫码状态：后端可能没起来。'
          + '确认程序窗口还在运行，再点一次「获取二维码」。' }, true);
      }
    })();

    /* ---- 其他通道现状 ----
       >> 原来 4 步说明 + 一整段红色报错平铺在一张卡里 <<
       权重一样 → 眼睛不知道先看哪 → 整块糊成一片。
       改法：报错单独成条（它是最重要的信息，不该埋在小字里）；
       步骤默认收起 —— 没人会主动去读四行安装步骤，
       需要时点标题展开。这跟 WorkBuddy 处理次要信息的方式一致。 */
    // >> 官方通道已经连上时，另外三个通道不许再占屏幕 <<
    // 2026-10-21 用户原话：「用起来极其恶心，反人类」。
    // 实拍：微信已经连着，面板却并列摆 4 张接入卡，还用告警色写着
    // 「还没装 wxauto：.venv\Scripts\pip install ...」—— 用户会以为
    // 自己的微信是坏的。已连上就该只有一张卡，别的收进折叠区。
    const bound = !!su.official;
    let othersBox = null;
    for (const c of (w.channels || [])) {
      const isOfficial = /官方/.test(c.title || '');
      if (bound && !isOfficial) {
        if (!othersBox) {
          othersBox = el('details', 'ch-others');
          othersBox.appendChild(el('summary', '',
            '其他接入方式（你现在用不上，一般不用展开）'));
          const wrap = el('div');
          wrap.id = 'ch-others-wrap';
          othersBox.appendChild(wrap);
          DB.appendChild(othersBox);
        }
      }
      const host = (bound && !isOfficial)
        ? othersBox.querySelector('#ch-others-wrap') : DB;
      const ccard = el('div', 'card');
      // >> 「起不来」这三个字不许再出现在已经绑定的通道上 <<
      // 后端已把文案改成「消息通道正在重连」，但状态徽标还是红的「起不来」——
      // 人先看颜色和那四个字，没人读小字。绑过 = 中性色 + 「重连中」。
      const boundCh = /已绑定/.test(c.summary || '');
      const st = c.running ? 'on'
        : (boundCh ? 'off' : (c.enabled ? 'bad' : 'off'));
      const stt = c.running ? '已连接'
        : (boundCh ? '重连中' : (c.enabled ? '起不来' : '未启用'));
      const steps = (c.steps || []).length;

      ccard.innerHTML = `<h5>${esc(c.title)}<span class="st ${st}">${stt}</span></h5>`
        + `<p>${esc(c.summary)}</p>`;

      // 官方已连着的时候，其他通道的「缺依赖」提示是在说别人的事，
      // 用告警色写出来只会让人慌。降成普通小字。
      if (c.hint) {
        ccard.appendChild(el('div', bound && !isOfficial ? 'ch-hint dim' : 'ch-hint',
                             esc(c.hint)));
      }

      if (steps) {
        const det = el('details', 'ch-steps');
        det.appendChild(el('summary', '',
          `怎么接（${steps} 步）` + (c.running ? '' : ' · 点击展开')));
        const ol = el('ol');
        for (const s of (c.steps || [])) {
          const li = el('li');
          li.textContent = s;
          ol.appendChild(li);
        }
        det.appendChild(ol);
        ccard.appendChild(det);
      }
      host.appendChild(ccard);
    }

    const ans = el('div', 'card');
    ans.innerHTML = '<h5>扫码是在扫什么？</h5>'
      + '<p>上面的二维码是<b>微信官方通道（ClawBot）</b>的绑定码。'
      + '手机微信扫一下，微信的聊天列表里就会出现「微信 ClawBot」——'
      + '以后在外面发消息，也能遥控这台电脑干活。<br><br>'
      + '二维码约 2 分钟过期，会自动换新，不用管它。</p>';
    DB.appendChild(ans);

    const go = el('button', 'btn p', '打开设置去开启通道');
    go.style.marginTop = '4px';
    go.onclick = () => openSettingsModal();
    DB.appendChild(go);
  }

  function panelSkills() {
    const sk = ST.skills || {};
    const items = sk.items || [];

    // ---- 顶部：搜索 + 统计
    const top = el('div', 'sk-top');
    top.innerHTML = `<b>技能</b><span>${items.length} 个已安装</span>`;
    DB.appendChild(top);

    const search = el('input');
    search.type = 'text';
    search.placeholder = '搜索技能（名字、干什么用的、触发词）…';
    search.className = 'sk-search';
    search.oninput = () => renderList(search.value.trim());
    DB.appendChild(search);

    const listBox = el('div', 'sk-list');
    DB.appendChild(listBox);

    function renderList(q) {
      listBox.innerHTML = '';
      const hit = !q ? items : items.filter(k =>
        [k.title, k.description, k.id, ...(k.triggers || [])]
          .some(v => String(v || '').toLowerCase().includes(q.toLowerCase())));
      if (!hit.length) {
        listBox.appendChild(el('div', 'note warn',
          items.length ? '没有匹配的技能。' : '还没装技能。'));
        return;
      }
      for (const k of hit) {
        const c = el('div', 'card sk-card');
        const head = el('div', 'sk-head');
        head.innerHTML = `<h5>${esc(k.title)}</h5>`
          + `<span class="st ${k.builtin ? 'on' : 'off'}">${k.builtin ? '内置' : '已装'}</span>`;
        c.appendChild(head);
        if (k.description) {
          const d = el('p', 'sk-desc');
          d.textContent = k.description;
          c.appendChild(d);
        }
        const meta = el('div', 'sk-meta');
        meta.innerHTML = `<span>${esc(k.kind)}</span><span>v${esc(k.version)}</span>`
          + `<code>${esc(k.id)}</code>`;
        c.appendChild(meta);
        if ((k.triggers || []).length) {
          const t = el('div', 'sk-trig');
          t.innerHTML = '<span class="tl">说这些就能触发</span>'
            + k.triggers.slice(0, 6).map(x => `<span class="tg">${esc(x)}</span>`).join('');
          c.appendChild(t);
        }
        if (k.issues && k.issues.length) {
          const w = el('p', 'sk-issues');
          w.textContent = '审计提示：' + k.issues.join('、');
          c.appendChild(w);
        }
        listBox.appendChild(c);
      }
    }
    renderList('');

    // ---- 安装区：三种方式都能装，别让人去猜命令
    const inst = el('div', 'card sk-install');
    inst.innerHTML = '<h5>安装新技能</h5>'
      + '<p>技能是一个文件夹，里面放一个 <code>SKILL.md</code>。三种装法：</p>';
    DB.appendChild(inst);

    const mk = (label, tip, act, cls) => {
      const b = el('button', 'btn ' + (cls || 'p'), label);
      b.style.marginTop = '9px';
      b.style.marginRight = '7px';
      b.onclick = act;
      inst.appendChild(b);
      const t = el('div', 'tip', tip);
      t.style.marginTop = '5px';
      inst.appendChild(t);
    };

    mk('选文件夹安装', '最省事：点一下选本地的技能文件夹，我审计完装进去。',
      () => { closePanel(); send('安装技能 '); });

    mk('从 GitHub 装', '填仓库地址（github.com / gitee.com 都行），我克隆下来审计。',
      () => {
        const v = prompt('粘贴技能仓库地址（GitHub / Gitee / GitCode 均可）：');
        if (v && v.trim()) { closePanel(); send('安装技能 ' + v.trim()); }
      }, 's');

    mk('看安装说明', '格式要求、安全审计流程、常见问题。',
      () => { closePanel(); send('安装技能 '); }, 's');

    const howto = el('div', 'sk-howto');
    howto.innerHTML = '<h5>什么样的算技能</h5>'
      + '<p>一个文件夹，里面放一个 <code>SKILL.md</code>：'
      + '写清 <code>name</code> / <code>description</code> / <code>triggers</code>（哪些话能触发它）。</p>'
      + '<p>想要它真能干活，再放一个 <code>skill.py</code>，里面定义 <code>run(args)</code>。'
      + '没有 skill.py 的技能只是提示词，有 skill.py 的能真的读写文件、跑命令。</p>';
    DB.appendChild(howto);

    const dir = el('div', 'kv');
    dir.style.marginTop = '14px';
    dir.innerHTML = `<span>技能目录</span><b>${esc(sk.dir || '')}</b>`;
    DB.appendChild(dir);
  }

  function panelMcp() {
    const mc = ST.mcp || {};
    const servers = mc.servers || [];
    const tools = mc.tools || [];

    const top = el('div', 'mk-bar');
    top.innerHTML = `<b style="font-size:14px">MCP 接入</b>`
      + `<span style="font-size:11.5px;color:var(--ink-3);font-family:var(--mono)">`
      + `${servers.length} 个 server · ${mc.tool_count || tools.length} 个工具</span>`;
    DB.appendChild(top);

    DB.appendChild(el('div', 'note',
      'MCP 让你直接用别人写好的工具（GitHub、数据库、浏览器…），不用自己重写。'
      + 'server 会作为子进程在本机运行，装完点下面的按钮真连一次，看它到底能不能干活。'));

    // ---- 一键自测
    const probeBtn = el('button', 'btn p', '自测：连一遍看能不能用');
    probeBtn.style.marginTop = '12px';
    probeBtn.onclick = async () => {
      probeBtn.disabled = true;
      probeBtn.textContent = '正在连…（每个 server 最多等 25 秒）';
      try {
        const r = await (await fetch('/api/mcp/probe', { method: 'POST' })).json();
        renderProbe(r);
      } catch {
        probeBtn.textContent = '自测请求没发出去';
        probeBtn.disabled = false;
      }
    };
    DB.appendChild(probeBtn);

    const result = el('div', 'mcp-probe');
    DB.appendChild(result);

    function renderProbe(r) {
      result.innerHTML = '';
      if (!r || !r.probed) {
        result.innerHTML = '<div class="note warn">还没配置任何 MCP server。<br>'
          + '编辑 <code>配置/配置.yaml</code> 的 <code>mcp.servers</code> 段，加一个再来测。</div>';
        probeBtn.disabled = false;
        probeBtn.textContent = '自测：连一遍看能不能用';
        return;
      }
      const sum = el('div', 'note ' + (r.healthy ? '' : 'warn'));
      sum.innerHTML = esc(r.note || '');
      result.appendChild(sum);
      for (const it of (r.items || [])) {
        const c = el('div', 'card mcp-card' + (it.ok ? '' : ' bad'));
        c.innerHTML = '<div class="mk-card-h">'
          + `<div class="mk-ico" style="background:${it.ok ? '#22b07d' : '#e5484d'}">`
          + `${it.ok ? '✓' : '✕'}</div>`
          + `<div><b>${esc(it.server)}</b><div class="mk-sub">`
          + `${it.ok ? it.tool_count + ' 个工具' : esc(it.detail || '不可用')}</div></div>`
          + '</div>'
          + (it.tools && it.tools.length
            ? '<div class="sk-trig">' + it.tools.slice(0, 8)
                .map(t => `<span class="sk-tag">${esc(t)}</span>`).join('') + '</div>'
            : '');
        result.appendChild(c);
      }
      probeBtn.disabled = false;
      probeBtn.textContent = '再测一次';
    }

    // ---- server 清单（每个带开关）
    if (servers.length) {
      const list = el('div');
      list.style.marginTop = '14px';
      for (const s of servers) {
        const c = el('div', 'card mcp-card');
        const on = !!s.enabled;
        c.innerHTML = `<div class="mk-card-h"><div><b>${esc(s.name)}</b>`
          + `<div class="mk-sub">${esc(s.command || s.url || '')}</div></div></div>`;

        // 开关：点一下就生效，不用重启、不用改文件
        const sw = el('button', 'mcp-toggle ' + (on ? 'on' : 'off'));
        sw.type = 'button';
        sw.setAttribute('aria-pressed', on ? 'true' : 'false');
        sw.textContent = on ? '已开启' : '已关闭';

        // 反馈就地显示。不用 toast：项目里没有这个函数，
        // 凭空造一个不如就地写一行 —— 用户看的是开关那一行。
        const fb = el('div');
        fb.style.cssText = 'font-size:11.5px;margin-top:6px;min-height:0';

        sw.onclick = async () => {
          sw.disabled = true;
          const want = !on;
          sw.textContent = want ? '正在开启…' : '正在关闭…';
          fb.textContent = '';
          try {
            const r = await (await fetch('/api/mcp/toggle', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name: s.name, enabled: want }),
            })).json();
            if (r && r.ok) {
              s.enabled = want;
              sw.className = 'mcp-toggle ' + (want ? 'on' : 'off');
              sw.setAttribute('aria-pressed', want ? 'true' : 'false');
              sw.textContent = want ? '已开启' : '已关闭';
              fb.style.color = 'var(--xb-static-green-500)';
              fb.textContent = r.note || '已切换，立刻生效';
              refresh();
            } else {
              sw.textContent = on ? '已开启' : '已关闭';
              sw.setAttribute('aria-pressed', on ? 'true' : 'false');
              fb.style.color = 'var(--xb-alias-state-error-primary)';
              fb.textContent = (r && (r.error || r.note)) || '切换失败';
            }
          } catch {
            sw.textContent = on ? '已开启' : '已关闭';
            fb.style.color = 'var(--xb-alias-state-error-primary)';
            fb.textContent = '切换请求没发出去';
          }
          sw.disabled = false;
        };
        const row = el('div', 'mk-card-h');
        row.style.marginTop = '9px';
        row.innerHTML = `<span style="font-size:12px;color:var(--ink-3)">`
          + `${on ? '开着就能用它的工具' : '关着不占资源，也不拉子进程'}</span>`;
        row.appendChild(sw);
        c.appendChild(row);
        c.appendChild(fb);
        list.appendChild(c);
      }
      DB.appendChild(list);
    }

    // ---- 预置清单：不给 YAML，让用户点
    //
    // 原来这里教用户手写 YAML，那是**把开发的工作推给用户**。
    // 内置功能要是需要用户会写配置才能用，对普通用户就等于不存在。
    // 现在给的是「点一下就装上并开启」的清单。
    const presetBox = el('div');
    presetBox.style.marginTop = '14px';
    DB.appendChild(presetBox);

    (async () => {
      presetBox.innerHTML = '<div class="note">正在读可接入的清单…</div>';
      let data;
      try {
        data = await (await fetch('/api/mcp/presets')).json();
      } catch {
        presetBox.innerHTML = '<div class="note warn">读不到清单，可能是服务还没起来。</div>';
        return;
      }
      const list = data.presets || [];
      presetBox.innerHTML = '<h5 style="font-size:13px;margin:0 0 8px">想接点什么？点一下就装上并开启</h5>';

      for (const p of list) {
        const c = el('div', 'card mcp-card');
        c.style.marginBottom = '7px';
        c.innerHTML = `<div class="mk-card-h"><div><b>${esc(p.label)}</b>`
          + `<div class="mk-sub">${esc(p.why)}</div></div></div>`;

        const bar = el('div', 'mk-card-h');
        bar.style.marginTop = '9px';
        const fb = el('div');
        fb.style.cssText = 'font-size:11.5px;margin-top:6px';

        if (p.installed) {
          const t = el('span', 'st on');
          t.textContent = '已装上';
          bar.appendChild(t);
          fb.style.color = 'var(--ink-3)';
          fb.textContent = '在上面点开关就能启用或关掉。';
        } else {
          const keyIn = el('input', 'input');
          keyIn.placeholder = p.needs_key ? `需要 ${p.needs_key}` : '';
          keyIn.style.marginRight = '7px';          const btn = el('button', 'btn p', '装上并开启');
          btn.onclick = async () => {
            btn.disabled = true;
            btn.textContent = '正在装…（第一次可能较慢）';
            fb.textContent = '';
            try {
              const r = await (await fetch('/api/mcp/install', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: p.name, api_key: keyIn.value || '' }),
              })).json();
              if (r && r.ok) {
                fb.style.color = 'var(--xb-static-green-500)';
                fb.textContent = r.note || '已装上';
                setTimeout(refresh, 900);
              } else {
                fb.style.color = 'var(--xb-alias-state-error-primary)';
                fb.textContent = (r && (r.error || r.note)) || '装不上';
                btn.disabled = false;
                btn.textContent = '装上并开启';
              }
            } catch {
              fb.style.color = 'var(--xb-alias-state-error-primary)';
              fb.textContent = '请求没发出去';
              btn.disabled = false;
              btn.textContent = '装上并开启';
            }
          };
          bar.appendChild(keyIn);
          bar.appendChild(btn);
          if (p.needs_key) {
            fb.style.color = 'var(--ink-3)';
            fb.textContent = '这个要一个 Key 才能用。';
            if (p.key_url) {
              const a = el('a', '', '去生成 →');
              a.href = p.key_url;
              a.target = '_blank';
              a.style.cssText = 'font-size:11.5px;margin-left:6px';
              fb.appendChild(a);
            }
          }
        }
        c.appendChild(bar);
        c.appendChild(fb);
        presetBox.appendChild(c);
      }
    })();

    const howto = el('div', 'sk-howto');
    howto.innerHTML = '<h5>这面板为什么不给「自己写配置」的入口</h5>'
      + '<p>MCP server 是内置能力，接它不该要求你会写 YAML。'
      + '所以这里只给开关和清单 —— 底层是配置文件还是别的，都不露到界面上。</p>'
      + '<p style="margin-top:7px">已经配好的 server 在上面直接点开关，'
      + '<b>立刻生效，不用重启</b>。</p>';
    DB.appendChild(howto);
  }

  function panelSchedules() {
    const sc = ST.schedules || {};
    if (!(sc.items || []).length) {
      note('warn', '还没有定时任务。到点它会自己跑，结果发到这个会话里。');
    }
    for (const s of (sc.items || [])) {
      const c = el('div', 'card');
      c.innerHTML = `<h5>${esc(s.when)}<span class="st ${s.enabled ? 'on' : 'off'}">`
        + `${s.enabled ? '启用' : '暂停'}</span></h5>`
        + `<p>${esc(s.text)}</p>`
        + (s.runs ? `<p style="margin-top:6px;color:var(--ink-3)">已执行 ${s.runs} 次</p>` : '');
      const bar = el('div'); bar.style.marginTop = '9px'; bar.style.display = 'flex'; bar.style.gap = '7px';
      const t = el('button', 'btn s', s.enabled ? '暂停' : '启用');
      t.onclick = () => { send((s.enabled ? '暂停定时任务 ' : '启用定时任务 ') + s.id); setTimeout(refresh, 600); };
      const d = el('button', 'btn s', '删除');
      d.onclick = () => { send('删除定时任务 ' + s.id); setTimeout(refresh, 600); };
      bar.appendChild(t); bar.appendChild(d);
      c.appendChild(bar);
      DB.appendChild(c);
    }
    const c2 = el('div', 'card');
    c2.innerHTML = '<h5>怎么新建</h5><ol>'
      + '<li>新建定时任务 每天 9:00 汇总昨天的文件</li>'
      + '<li>新建定时任务 每周一 9:00 把销售表按地区汇总</li>'
      + '<li>新建定时任务 10-15 14:00 提醒我交材料</li></ol>'
      + '<p style="margin-top:9px">检查周期 20 秒，程序得开着。</p>';
    DB.appendChild(c2);
    const b = el('button', 'btn p', '新建定时任务');
    b.onclick = () => { prefill('新建定时任务 '); closePanel(); };
    DB.appendChild(b);
  }

  async function panelLibrary() {
    const sp = ST.spaces || {};
    const files = sp.files || [];
    const knowledge = ST.knowledge || {};
    const index = knowledge.index || {};

    const head = el('div', 'card lib-index-card');
    head.innerHTML = '<div class="lib-card-h"><div><h5>本地知识索引</h5>'
      + '<p class="lib-sub">索引绑定当前空间的文件目录，不绑定账号；检索结果会带回来源文件和片段。</p></div>'
      + '<span class="st ' + (index.ready ? 'on' : 'off') + '" id="lib-index-state">'
      + (index.ready ? '已就绪' : '未刷新') + '</span></div>';
    const stats = el('div', 'lib-index-stats');
    stats.id = 'lib-index-stats';
    stats.textContent = '文件 ' + (index.files || 0) + ' · 可检索 ' + (index.indexed || 0)
      + (index.changed ? ' · 最近变更 ' + index.changed : '');
    head.appendChild(stats);
    const actions = el('div', 'lib-actions');
    const refreshBtn = el('button', 'btn s', '刷新索引');
    const refreshHint = el('span', 'tip');
    refreshBtn.onclick = async () => {
      refreshBtn.disabled = true;
      refreshBtn.textContent = '扫描中…';
      refreshHint.textContent = '';
      try {
        const d = await (await fetch('/api/library/index/refresh', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ uid: UID, space_id: knowledge.space_id || sp.active || '' }),
        })).json();
        if (!d.ok) { refreshHint.textContent = d.detail || '索引刷新失败'; return; }
        ST.knowledge = Object.assign({}, ST.knowledge, { space_id: d.space_id, index: d.index });
        const state = $('lib-index-state');
        const summary = $('lib-index-stats');
        if (state) { state.textContent = d.index.ready ? '已就绪' : '未刷新'; state.className = 'st ' + (d.index.ready ? 'on' : 'off'); }
        if (summary) summary.textContent = '文件 ' + (d.index.files || 0) + ' · 可检索 ' + (d.index.indexed || 0)
          + (d.index.added ? ' · 新增 ' + d.index.added : '')
          + (d.index.changed ? ' · 修改 ' + d.index.changed : '')
          + (d.index.removed ? ' · 删除 ' + d.index.removed : '');
        refreshHint.textContent = '已更新：新增 ' + (d.index.added || 0) + '，修改 '
          + (d.index.changed || 0) + '，删除 ' + (d.index.removed || 0) + '。';
        renderLibraryFiles();
      } catch (err) {
        refreshHint.textContent = '刷新失败：' + (err && err.message || err);
      } finally {
        refreshBtn.disabled = false; refreshBtn.textContent = '刷新索引';
      }
    };
    actions.appendChild(refreshBtn); actions.appendChild(refreshHint); head.appendChild(actions);
    DB.appendChild(head);

    const searchCard = el('div', 'card lib-search-card');
    searchCard.innerHTML = '<h5>在当前空间检索</h5>'
      + '<p class="lib-sub">先刷新索引，再输入文件内容、项目名或关键词。</p>';
    const searchRow = el('div', 'lib-search-row');
    const searchInput = el('input', 'input');
    searchInput.placeholder = '搜索当前空间的文件内容…';
    const searchBtn = el('button', 'btn p', '检索');
    const results = el('div', 'lib-results');
    searchRow.appendChild(searchInput); searchRow.appendChild(searchBtn);
    searchCard.appendChild(searchRow); searchCard.appendChild(results);
    DB.appendChild(searchCard);

    const runSearch = async () => {
      const q = searchInput.value.trim();
      if (!q) { results.innerHTML = '<div class="tip">输入关键词后检索。</div>'; return; }
      searchBtn.disabled = true; searchBtn.textContent = '检索中…'; results.innerHTML = '<div class="note">正在查当前空间…</div>';
      try {
        const d = await (await fetch('/api/library/search?uid=' + encodeURIComponent(UID)
          + '&space_id=' + encodeURIComponent(knowledge.space_id || sp.active || '')
          + '&q=' + encodeURIComponent(q) + '&limit=20')).json();
        results.innerHTML = '';
        if (!d.ok || !(d.items || []).length) {
          results.appendChild(el('div', 'note warn', d.detail || '没有找到匹配内容。'));
          return;
        }
        for (const item of d.items) {
          const row = el('div', 'lib-result');
          const source = item.source || {};
          row.innerHTML = '<div class="lib-result-head"><b>' + esc(source.rel || source.name || '未知文件')
            + '</b><span>相关度 ' + Number(item.score || 0) + '</span></div>'
            + '<div class="lib-result-text">' + esc(item.text || '') + '</div>';
          row.title = '把这条来源带入当前对话';
          row.onclick = () => prefill('参考文件 ' + (source.rel || source.name || '') + '：');
          results.appendChild(row);
        }
      } catch (err) {
        results.innerHTML = '<div class="note warn">检索失败：' + esc(err && err.message || err) + '</div>';
      } finally {
        searchBtn.disabled = false; searchBtn.textContent = '检索';
      }
    };
    searchBtn.onclick = runSearch;
    searchInput.onkeydown = e => { if (e.key === 'Enter') runSearch(); };

    const fileTitle = el('div', 'lib-files-title');
    fileTitle.textContent = '当前空间文件';
    DB.appendChild(fileTitle);
    const fileBox = el('div', 'lib-files');
    DB.appendChild(fileBox);
    function renderLibraryFiles() {
      fileBox.innerHTML = '';
      if (!files.length) {
        fileBox.appendChild(el('div', 'note warn', '当前空间还没有文件。把文件发给我，或者放进空间目录里。'));
      }
      for (const f of files) {
        const a = el('a', 'file');
        a.href = '/api/file?path=' + encodeURIComponent(f.rel);
        a.download = f.name; a.target = '_blank';
        a.innerHTML = `<span class="ext">${extOf(f.name)}</span>`
          + `<span class="nm">${esc(f.name)}</span><span class="sz">${fmtSize(f.size)}</span>`;
        a.style.marginBottom = '6px'; fileBox.appendChild(a);
      }
    }
    renderLibraryFiles();
    const c = el('div', 'card');
    c.style.marginTop = '12px';
    c.innerHTML = `<h5>空间目录</h5><div class="code">${esc(knowledge.root || sp.root || '')}</div>`
      + `<p style="margin-top:8px">文件属于空间，不随账号切换；把文件放进去，刷新索引后就能检索。</p>`;
    DB.appendChild(c);
  }

  function panelProfile() {
    const pf = ST.profile || {};
    const entries = pf.entries || [];
    if (!entries.length) note('warn', '档案是空的。写一条规矩，它每次干活前都会读。');
    for (const e of entries) {
      const c = el('div', 'card');
      c.innerHTML = `<h5>${esc(e.text)}<span class="st off">${esc(e.section)}</span></h5>`;
      const b = el('button', 'btn s', '删掉这条');
      b.style.marginTop = '8px';
      b.onclick = () => { send('忘记 ' + e.text.slice(0, 8)); setTimeout(refresh, 600); };
      c.appendChild(b);
      DB.appendChild(c);
    }
    const c2 = el('div', 'card');
    c2.innerHTML = '<h5>怎么写</h5><ol>'
      + '<li>记下 启动方式不要用 .bat，用 .py</li>'
      + '<li>记下 权限 禁止安装软件</li>'
      + '<li>记下 偏好 结论放第一句</li></ol>';
    DB.appendChild(c2);
    DB.appendChild(el('div', 'kv', `<span>档案文件</span><b>${esc(pf.path || '')}</b>`));
    const b = el('button', 'btn p', '记一条规矩');
    b.style.marginTop = '12px';
    b.onclick = () => { prefill('记下 '); closePanel(); };
    DB.appendChild(b);
  }

  async function panelCatalog() {
    DB.innerHTML = '<div class="note">正在读能力清单…</div>';
    let data = null;
    let err = null;
    try { data = await (await fetch('/api/catalog')).json(); }
    catch (e) { err = e; }
    DB.innerHTML = '';
    if (err || !data) {
      // 原来这里 err 都不看就往下走，最后画出个**空面板**——
      // 用户看到的是「工具清单里什么都没有」，其实是没读到。
      DB.appendChild(note('读不到工具清单：' + (err && err.message || err)
        + '。这通常是后端没起来，不是真没有工具。'));
      return;
    }
    if (!data || !data.ok) {
      DB.appendChild(el('div', 'note err', '读不到清单'));
      return;
    }
    const head = el('div', 'card');
    head.innerHTML = `<h5>${esc(data.summary)}</h5>`
      + `<p>能力从代码里自动汇总，不是手写的 —— 所以不会和实际脱节。</p>`;
    DB.appendChild(head);

    for (const g of (data.groups || [])) {
      const c = el('div', 'card');
      c.innerHTML = `<h5>${esc(g.title)}<span class="st on">${g.count} 项</span></h5>`
        + (g.note ? `<p>${esc(g.note)}</p>` : '');
      const list = el('div');
      list.style.marginTop = '9px';
      for (const it of g.items) {
        const row = el('div');
        row.style.cssText = 'padding:5px 0;border-top:1px dashed var(--line-2)';
        row.innerHTML =
          `<div style="font-size:13px;font-family:var(--mono);color:var(--ink)"
             >${it.risky ? '! ' : ''}${esc(it.name)}</div>`
          + `<div style="font-size:12.5px;color:var(--ink-2);line-height:1.6"
             >${esc(it.desc)}</div>`
          + (it.say
              ? `<div style="font-size:12px;color:var(--accent);cursor:pointer;margin-top:2px"
                  >说「${esc(it.say)}」</div>`
              : '');
        if (it.say) {
          row.lastChild.onclick = () => { prefill(it.say); closePanel(); };
        }
        list.appendChild(row);
      }
      c.appendChild(list);
      DB.appendChild(c);
    }
    const tail = el('div', 'card');
    tail.innerHTML = '<h5>说明</h5><p>带 <b>!</b> 的是有副作用的，执行前会先问你一句。'
      + '<br>这些能力在微信和控制台里是同一套，不用记格式。</p>';
    DB.appendChild(tail);
  }

  function panelUsage() {
    const cx = ST.context || {};
    const c = el('div', 'card');
    c.innerHTML = `<h5>上下文</h5>`
      + `<div class="kv"><span>已用</span><b>${cx.percent || 0}%</b></div>`
      + `<div class="kv"><span>窗口</span><b>${fmtNum(cx.window)}</b></div>`
      + `<div class="kv"><span>本次累计</span><b>${fmtNum(cx.session_total)}</b></div>`
      + `<div class="kv"><span>历史消息</span><b>${cx.messages || 0} 条</b></div>`
      + `<div class="kv"><span>已压缩</span><b>${cx.compactions || 0} 次</b></div>`;
    DB.appendChild(c);
    const b = el('button', 'btn p', '压缩上下文');
    b.onclick = () => send('压缩');
    DB.appendChild(b);
    const c2 = el('div', 'card');
    c2.style.marginTop = '12px';
    c2.innerHTML = '<h5>说明</h5><p>占用超过 80% 会自动把较早的对话压成摘要，'
      + '保留最近 8 条。摘要失败时不会删历史 —— 宁可超限报错，'
      + '也不能把你说过的话无声丢掉。</p>';
    DB.appendChild(c2);
  }

  /* -------------------------------------------------------------- 首次引导 */

  /* 一屏讲完，点一下就开始。
     >> 刻意不做成多步向导<<
     Gemini 那种克制的做法是对的：向导的每一步都在问用户替程序做事。
     这里只有一件事要确认 ——「让不让我开始用」，其余全是告知。
     用户说过「内置功能不许要求用户会写配置」，所以插件默认全装、
     不给一堆勾选框让人挑。设置里随时能改。 */
  function showOnboard(st) {
    if ($('ob')) return;                       // 别重复弹
    const box = el('div', 'ob');
    box.id = 'ob';

    const modelOk = !!(ST && ST.ai && ST.ai.provider && ST.ai.model
                      && ST.ai.provider !== 'none');

    const nPlugins = ((st && st.plugins) || {}).total || 0;
    const nOn = ((st && st.plugins) || {}).on || 0;

    box.innerHTML =
      '<div class="ob-card">'
      + '<div class="ob-brand">'
      +   '<svg viewBox="0 0 32 32" aria-hidden="true" role="img"><defs><linearGradient id="xb-brand-gradient-onboard" x1="4" y1="28" x2="28" y2="4" gradientUnits="userSpaceOnUse"><stop stop-color="#123a91"/><stop offset="1" stop-color="#3977f2"/></linearGradient></defs>'
      +     '<rect x="1" y="1" width="30" height="30" rx="9" fill="url(#xb-brand-gradient-onboard)"/>'
      +     '<circle cx="10" cy="8.5" r="2" fill="#9be6bf"/><circle cx="22" cy="8.5" r="2" fill="#bcd4ff"/>'
      +     '<path d="M16 7.2v7.5c0 3.4-1.4 6.4-4.2 9.1M16 14.8c3.4-1.7 6.8-.6 7 1.8.1 2.2-1.7 3.9-4.7 4.2" fill="none" stroke="#fff" stroke-width="2.35" stroke-linecap="round" stroke-linejoin="round"/>'
      +     '<path d="M11.7 25h8.6" stroke="#9be6bf" stroke-width="1.65" stroke-linecap="round"/>'
      +   '</svg><b>AgentTeam</b>'
      + '</div>'
      + '<h2 class="ob-t">装在你电脑上的AgentTeam</h2>'

      + (modelOk
        ? '<p class="ob-s">模型已经配好，随时可以开始。</p>'
        : '<div class="ob-warn"><b>还差一步：还没配模型。</b>'
          + '<span>没有它我说不了话，但你可以先把界面逛一遍。'
          + '点「先去配置」会直接打开设置。</span></div>')

      + '<div class="ob-facts">'
      +   '<div class="ob-fact"><b>文件不出本机</b>'
      +     '<span>Excel、PPT、Word 都由本地程序处理，只有你打的字会发出去。</span></div>'
      +   '<div class="ob-fact"><b>做完什么你看得见</b>'
      +     '<span>思考过程和执行的动作都会显示 —— 看不见就不敢让它跑。</span></div>'
      +   '<div class="ob-fact"><b>删掉的东西能找回</b>'
      +     '<span>删除进回收站；格式化磁盘这类不可逆的操作，任何情况下都不执行。</span></div>'
      + '</div>'

      + '<div class="ob-plug"><b>能力</b>'
      +   '<span>' + (nPlugins
            ? ('已装 ' + nPlugins + ' 个，开着 ' + nOn + ' 个。代码 / 聊天 / 办公默认就有。')
            : '代码 / 聊天 / 办公默认就有，不用你装。')
      +   '</span>'
      + '<a href="#" class="ob-link" id="ob-priv">完整隐私说明</a>'
      + '<a href="#" class="ob-link" id="ob-pl">管理插件</a>'
      + '</div>'

      + '<div class="ob-act">'
      + (modelOk
        ? '<button class="btn p" id="ob-go">开始</button>'
        : '<button class="btn p" id="ob-go">先去配置</button>'
        + '<button class="btn" id="ob-skip">先逛逛</button>')
      + '</div>'
      + '<div class="ob-note">这些都能在设置里改。确认了就不会再问。</div>'
      + '</div>';

    $('main').appendChild(box);

    $('ob-go').onclick = async () => {
      if (!modelOk) {
        box.remove();
        document.body.classList.add('show-settings');
        PANEL = 'settings';
        await refresh();
        // >> 不写 typeof 兜底<<
        // 原来写的是 `if (typeof renderPanel === 'function') renderPanel()`。
        // 那个兜底的真凶就在这里：**函数真不存在时，界面什么都不发生**，
        // 而用户以为点了没用。
        // `renderPanel` 要是没了，那是代码坏了 —— 该炸出来，不是静默跳过。
        renderPanel();
        return;
      }
      await finishOnboard();
    };
    const skip = $('ob-skip');
    if (skip) skip.onclick = () => finishOnboard();
    $('ob-priv').onclick = e => { e.preventDefault(); box.remove(); openPrivacy(); };
    $('ob-pl').onclick = e => {
      e.preventDefault(); box.remove();
      document.body.classList.add('show-settings');
      PANEL = 'plugins';
      refresh().then(() => renderPanel());
    };
  }

  async function finishOnboard() {
    const box = $('ob');
    if (box) box.remove();
    try {
      const r = await (await fetch('/api/onboard/done', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ uid: UID }),
      })).json();
      if (!r.ok) {
        // >> 存不住要说出来<<
        // 否则下次启动又弹一遍，用户会以为这界面坏了。
        // 注意字段名：`Response.error()` 返回的是 `detail`。
        note('引导确认没存上（' + (r.detail || '未知原因') + '），下次启动还会出现。');
      }
    } catch (err) {
      note('引导确认没存上（' + (err && err.message || err) + '），下次启动还会出现。');
    }
    refresh();
  }

  function openPrivacy() {
    document.body.classList.add('show-settings');
    PANEL = 'privacy';
    refresh().then(() => renderPanel());
  }

  /* ---------------------------------------------------- 会话列表（常驻右栏） */
  /* 会话不是只读历史，而是用户可管理的工作上下文：新建、切换、重命名、
     置顶、收藏、归档、复制到空间、分享和删除都走后端 JSON 接口。 */

  async function sessionPost(path, payload) {
    const r = await fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ uid: UID }, payload || {})),
    });
    const data = await r.json();
    if (!r.ok || !data.ok) throw new Error(data.detail || data.error || '会话操作失败');
    return data;
  }

  async function createSession() {
    const btn = $('sess-new');
    if (btn) { btn.disabled = true; btn.textContent = '创建中…'; }
    try {
      const data = await sessionPost('/api/sessions/create', {});
      if (data.session && data.session.session_id) {
        await switchSession(data.session.session_id, true);
      }
      await renderSessions();
    } catch (err) {
      note('新建会话失败：' + (err && err.message || err));
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '新建会话'; }
    }
  }

  async function renameSession(session) {
    const next = prompt('给这个会话起个标题：', session.title || '新会话');
    if (next == null) return;
    const title = next.trim();
    if (!title) { note('标题不能为空'); return; }
    try {
      await sessionPost('/api/sessions/update', { session_id: session.session_id, title });
      await renderSessions();
      note('已重命名。');
    } catch (err) { note('重命名失败：' + (err && err.message || err)); }
  }

  async function updateSessionFlag(session, key, value) {
    try {
      await sessionPost('/api/sessions/update', {
        session_id: session.session_id, [key]: !!value,
      });
      await renderSessions();
    } catch (err) { note('更新会话失败：' + (err && err.message || err)); }
  }

  async function copySession(session) {
    const spaceId = prompt('复制到哪个空间？留空使用当前空间。', session.space_id || '');
    if (spaceId == null) return;
    try {
      const data = await sessionPost('/api/sessions/copy', {
        session_id: session.session_id, space_id: spaceId.trim(),
      });
      await renderSessions();
      if (data.session && data.session.session_id) await switchSession(data.session.session_id, true);
      note('已复制为新的会话。');
    } catch (err) { note('复制失败：' + (err && err.message || err)); }
  }

  async function shareSession(session) {
    try {
      const data = await sessionPost('/api/sessions/share', {
        session_id: session.session_id, shared: !session.shared,
      });
      await renderSessions();
      if (data.shared && data.share_token) {
        const link = location.origin + '/?share=' + encodeURIComponent(data.share_token);
        await copyText(link);
        note('已开启分享，链接已复制。');
      } else {
        note('已取消分享。');
      }
    } catch (err) { note('分享操作失败：' + (err && err.message || err)); }
  }

  async function deleteSession(session) {
    if (!confirm('删除「' + (session.title || '新会话') + '」？历史和会话目录都会移除。')) return;
    try {
      await sessionPost('/api/sessions/delete', { session_id: session.session_id });
      if (session.session_id === ACTIVE_SESSION_ID) {
        ACTIVE_SESSION_ID = '';
        try { localStorage.removeItem('wda_session_id'); } catch (err) { /* 下次会自动修正 */ }
        log.innerHTML = '';
        showEmptyChat();
      }
      await renderSessions();
      note('会话已删除。');
    } catch (err) { note('删除失败：' + (err && err.message || err)); }
  }

  function openSessionMenu(session, event) {
    event.preventDefault();
    event.stopPropagation();
    ctxMenu([
      { title: session.title || '会话' },
      { label: '重命名', icon: CTX_ICO && CTX_ICO.edit || '', run: () => renameSession(session) },
      { label: session.pinned ? '取消置顶' : '置顶会话', icon: CTX_ICO && CTX_ICO.star || '', run: () => updateSessionFlag(session, 'pinned', !session.pinned) },
      { label: session.favorite ? '取消收藏' : '收藏会话', icon: CTX_ICO && CTX_ICO.star || '', run: () => updateSessionFlag(session, 'favorite', !session.favorite) },
      { label: session.archived ? '取消归档' : '归档会话', icon: CTX_ICO && CTX_ICO.box || '', run: () => updateSessionFlag(session, 'archived', !session.archived) },
      { label: '复制到空间', icon: CTX_ICO && CTX_ICO.copy || '', run: () => copySession(session) },
      { label: session.shared ? '取消分享' : '开启分享', icon: CTX_ICO && CTX_ICO.open || '', run: () => shareSession(session) },
      { sep: true },
      { label: '删除会话', icon: CTX_ICO && CTX_ICO.trash || '', danger: true, run: () => deleteSession(session) },
    ], event.clientX, event.clientY);
  }

  async function renderSessions() {
    const box = $('sess-list');
    if (!box) return;
    let items = [], active = '';
    try {
      const r = await fetch('/api/sessions?uid=' + encodeURIComponent(UID)
        + (ACTIVE_SESSION_ID ? '&session_id=' + encodeURIComponent(ACTIVE_SESSION_ID) : ''));
      const d = await r.json();
      items = (d && d.items) || [];
      active = String((d && d.active) || '').trim();
      if (!ACTIVE_SESSION_ID && active) setActiveSession(active, false);
    } catch (err) {
      box.innerHTML = '';
      box.appendChild(el('div', 'sess-empty', '会话列表读不出来：' + (err && err.message || err)));
      return;
    }
    box.innerHTML = '';
    if (!items.length) {
      box.appendChild(el('div', 'sess-empty', '还没有历史对话。新建一个会话，或直接开始说话。'));
      return;
    }
    for (const s of items) {
      const row = el('div', 'sess-row' + (s.session_id === ACTIVE_SESSION_ID ? ' on' : ''));
      const b = el('button', 'sess-item');
      b.type = 'button';
      b.appendChild(el('div', 'sess-t', esc(s.title || '新会话')));
      const bits = [];
      if (s.pinned) bits.push('置顶');
      if (s.favorite) bits.push('收藏');
      if (s.shared) bits.push('已分享');
      if (s.archived) bits.push('已归档');
      if (s.count) bits.push(s.count + ' 条');
      if (s.last_active) bits.push(ago(s.last_active));
      b.appendChild(el('div', 'sess-m', bits.join(' · ')));
      b.title = s.space_id ? ('空间：' + s.space_id + ' · 右侧按钮管理会话') : '右侧按钮管理会话';
      b.onclick = () => switchSession(s.session_id);
      const more = el('button', 'sess-more', '⋯');
      more.type = 'button'; more.title = '会话操作';
      more.onclick = e => openSessionMenu(s, e);
      row.appendChild(b); row.appendChild(more); box.appendChild(row);
    }
  }

  function curSessionKey() {
    return ACTIVE_SESSION_ID || 'local:' + UID;
  }

  function setActiveSession(sessionId, persist) {
    ACTIVE_SESSION_ID = String(sessionId || '').trim();
    window.__activeSessionId = () => ACTIVE_SESSION_ID;
    if (persist !== false) {
      try { localStorage.setItem('wda_session_id', ACTIVE_SESSION_ID); } catch (err) { /* 仅影响下次恢复 */ }
    }
  }

  async function switchSession(sessionId) {
    const id = String(sessionId || '').trim();
    if (!id || id === ACTIVE_SESSION_ID) return;
    try {
      const r = await fetch('/api/sessions/detail?uid=' + encodeURIComponent(UID)
        + '&session_id=' + encodeURIComponent(id));
      const d = await r.json();
      if (!d.ok || !d.session) { note(d.detail || d.error || '会话读不出来'); return; }
      setActiveSession(d.session.session_id || id);
      clearPending();
      pendingSteps = [];
      lastSteps = [];
      log.innerHTML = '';
      for (const message of (d.history || [])) {
        if (!message || !message.content) continue;
        add(message.content, message.role === 'user' ? 'me' : 'bot',
          message.role === 'user' ? '你' : '助手', null, null, d.session.updated_at);
      }
      if (!d.history || !d.history.length) showEmptyChat();
      await renderSessions();
      note('已切换到：' + (d.session.title || '新会话'));
    } catch (err) {
      note('切换会话失败：' + (err && err.message || err));
    }
  }

  function ago(ts) {
    if (!ts) return '';
    const d = Math.max(0, Date.now() / 1000 - ts);
    if (d < 60) return '刚刚';
    if (d < 3600) return Math.floor(d / 60) + ' 分钟前';
    if (d < 86400) return Math.floor(d / 3600) + ' 小时前';
    return Math.floor(d / 86400) + ' 天前';
  }

  /* -------------------------------------------------- 顶栏搜索（点图标或按 /）*/
  function openTopSearch() {
    const box = $('topsearch');
    if (!box) return;
    box.classList.add('on');
    const inp = $('ts-input');
    if (inp && !inp._wired) {
      inp._wired = true;
      inp.onkeydown = (e) => {
        if (e.key !== 'Enter') return;
        const q = inp.value.trim();
        closeTopSearch();
        // >> 走同一个 doSearchIn<<
        // 原来顶栏框和这里各写一遍接线，两处实现。
        // 「同一个功能只有一个渲染入口」—— 逻辑也是。
        if (q) doSearchIn(q);
      };
    }
    if (inp) { inp.value = ''; setTimeout(() => inp.focus(), 10); }
    if (!box._wired) {
      box._wired = true;
      // 点外面关闭
      box.onclick = (e) => { if (e.target === box) closeTopSearch(); };
    }
  }

  function closeTopSearch() {
    const box = $('topsearch');
    if (box) box.classList.remove('on');
  }

  /* -------------------------------------------------------------- 状态 */
  async function refresh() {
    try {
      const d = await (await fetch('/api/state?uid=' + encodeURIComponent(UID))).json();
      // 合并而不是替换 —— 直接 `ST = d` 会把 settings 冲掉，
      // 表现是「打开设置面板，模型下拉是空的」。
      ST = Object.assign({}, ST, d);
      restoreEmployeeMeta(d.employee_id || '');
      if (!d.error) {
        renderSide(d);
        renderControl(d.control);
        renderTopbar();
        if (PANEL) renderPanel();
        if (currentView() === 'market') renderMarketView();
        if (window.__skMarket === true) renderMarket();
        // 正在搜的时候别重画（会把用户输入的词和光标位置冲掉）
        if (window.__skFinder === true && window.__skLoading !== true
            && document.activeElement !== $('sk-q')) {
          renderFinder();
        }
      }
      if (!$('main').querySelector('.entry')) showEmptyChat();
      // 会话列表跟着一起刷新。**放在 refresh 里而不是各调用点**——
      // 每发一条消息就刷一次，靠的是同一个入口。
      renderSessions();
      // >> 首次启动才显示引导<<
      // 判断放在后端状态里而不是存本地：本地那份可能被清掉，
      // 而「该不该再问一次」这事得由真正知道答案的那边决定。
      if (d && d.onboarded !== true) showOnboard(d);
    } catch (err) {
      // >> 这里原来是最要紧的一行bug <<
      // 原来是 `catch { /* 忽略 */ }`。请求失败被静默吞掉，
      // 界面永远停在空骨架 —— 用户看到的就是「点了没反应」，
      // 而日志里什么都没有。**静默 catch 比崩溃更难查**，
      // 至少要让人知道「连不上」和「连上了但没数据」是两回事。
      showConnHint('读不到后端状态：' + (err && err.message || err), true);
    }
  }

  async function loadSettings() {
    // 不能静默吞 —— 设置读不到会影响模型下拉，
    // 而「下拉是空的」和「没配Key」看起来一模一样，排查很浪费时间。
    try { ST.settings = await (await fetch('/api/settings')).json(); }
    catch (err) {
      showConnHint('读不到设置：' + (err && err.message || err), true);
    }
  }

  if (ST && ST.stats && ST.stats.version) $('ver').textContent = 'v' + ST.stats.version;
  setInterval(refresh, 5000);

  //骨架先画出来，不等 API。
  // >> 这里修的是「点了没反应」<<
  // 原来导航栏是空div，**全部内容等 /api/state 回来才渲染**。
  // 那个请求只要失败或慢（比如后端刚起来、端口被占、代理拦截），
  // 左栏就永远是空的 —— **一个按钮都没有，用户看到的就是「点了没反应」**。
  // 骨架 + 出错提示必须**不依赖网络**，保证界面永远可点。
  renderSide({});

  loadSettings()
    .then(() => refresh())
    .catch(() => {})
    .finally(connect);
  // 顶栏权限开关：设置读完之后才知道当前是「受控」还是「完全访问」。
  // 放在 loadSettings 之后接，否则第一次渲染出来是错的默认值。
  loadSettings().then(initPermSwitch).catch(() => {});
  showEmptyChat();
})();
</script>
