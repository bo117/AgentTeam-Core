/* ==========================================================================
   80-popovers.js — 模型弹层/思考强度/附件/上下文
   取自原 app.js 第 2345-2679 行（连续区间，顺序未改）
 ========================================================================== */
  function openModelPopover(anchor) {
    let p = $('mpop-root');
    if (!p) {
      p = el('div', 'mpop'); p.id = 'mpop-root';
      document.body.appendChild(p);
      document.addEventListener('click', ev => {
        if (!ev.target.closest('#mpop-root') && !ev.target.closest('#chip-model')) {
          p.classList.remove('open');
        }
      }, true);
      window.addEventListener('blur', () => p.classList.remove('open'));
      window.addEventListener('resize', () => p.classList.remove('open'));
    }
    const s = ST.settings || {};
    const ai = s.ai || {};
    const provs = s.providers || [];
    const curProvider = ai.provider || (provs[0] ? provs[0].id : '');
    // 思考强度：**5 档，用字点选，不用滑动块**（用户明确要求）。
// 滑动块的毛病：拖到哪一档全凭手感，而且看不见全部档位，
// 想确认「我现在是第几档」得来回拖。字点选一眼看全、一击即中。
//
// 后端只认 low/medium/high 三值（local_ws 会把其它值清空），
// 所以 xhigh/max 是**界面的说法**，映射见 EFF_SEND。
const EFF = ['', 'low', 'medium', 'high', 'xhigh', 'max'];
const EFF_LABEL = ['跟随默认', '低', '中', '高', '超高', '极致'];
const EFF_SEND = ['', 'low', 'medium', 'high', 'high', 'high'];
// 界面上要显示的简短解释 —— 光一个词说不清代价
const EFF_DESC = [
  '由模型自己决定',
  '更快更省，适合日常琐事',
  '平衡速度与效果',
  '更用力推理，明显变慢',
  '只给支持的模型；否则等同高',
  '只给支持的模型；否则等同高',
];
    let curModel = ai.model || '';
    let curEff = String(ai.reasoning_effort || '').toLowerCase();

    function render() {
      const prov = provs.find(x => x.id === curProvider) || null;
      const ms = ((prov && prov.models) || []).map(m => (typeof m === 'string' ? { id: m } : m));
      const det = ms.find(m => m.id === curModel) || null;
      const ctxOverride = Number(ai.context_window_override || 0);
      // 用户手钉过就显示钉的值，别还显示清单里的 —— 否则界面在说假话
      const ctxText = ctxOverride ? fmtCtx(ctxOverride)
        : ((det && det.context_window) ? fmtCtx(det.context_window) : '—');
      const chev = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6">'
        + '<path d="M6 3.5L10.5 8L6 12.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      p.innerHTML =
        '<div class="mpop-grid">'
        + '<div class="mpop-col" id="mp-list"></div>'
        + '<div class="mpop-detail">'
        +   '<h5>' + esc(det ? det.id : (curModel || '跟随默认推荐')) + '</h5>'
        +   '<div class="mpop-kv">'
        +     (det && det.vision ? '支持图片 · ' : '')
        +     (det && det.recommended ? '官方推荐 · ' : '')
        +     '上下文 ' + ctxText
        +     (!det && !curModel ? '将使用该供应商的默认推荐模型。' : '')
        +   '</div>'
        +   '<div style="margin-top:9px" id="mp-rows">'
        +     '<div class="mpop-row" id="mp-eff-row">'
        +       '<span>思考强度</span>'
        +       '<span class="v"><b id="mp-eff-label">跟随默认</b>' + chev + '</span>'
        +     '</div>'
        +     '<div class="mpop-opts" id="mp-eff-slider" style="display:none"></div>'
        +     '<div class="mpop-opts" id="mp-eff-opts" style="display:none"></div>'
        +     '<div class="mpop-row" id="mp-ctx-row">'
        +       '<span>上下文窗口</span>'
        +       '<span class="v"><b id="mp-ctx-label">' + ctxText + '</b>' + chev + '</span>'
        +     '</div>'
        +     '<div class="mpop-opts" id="mp-ctx-opts" style="display:none"></div>'
        +   '</div>'
        +   '<div style="flex:1 1 auto"></div>'
        +   '<button class="btn p" id="mp-apply" style="width:100%;margin-top:10px">应用</button>'
        +   '<button class="btn s" id="mp-more" style="width:100%;margin-top:6px">更多设置…</button>'
        + '</div>'
        + '</div>';

      const lst = p.querySelector('#mp-list');
      const head = el('div', 'mpop-kv');
      head.style.marginBottom = '4px';
      head.textContent = (prov ? prov.label : '') + ' · 模型';
      lst.appendChild(head);
      const it0 = el('div', 'mpop-item' + (!curModel ? ' on' : ''));
      it0.textContent = '（跟随默认推荐）';
      it0.onclick = () => { curModel = ''; render(); };
      lst.appendChild(it0);
      for (const m of ms) {
        const it = el('div', 'mpop-item' + (m.id === curModel ? ' on' : ''));
        it.textContent = m.id + (m.recommended ? '　· 推荐' : '');
        it.onclick = () => { curModel = m.id; render(); };
        lst.appendChild(it);
      }

      // 思考强度：行式（点击展开档位 + 滑块，参照图样式）
      let curEffIdx = Math.max(0, EFF.indexOf(curEff));
      const effRow = p.querySelector('#mp-eff-row');
      const effLabel = p.querySelector('#mp-eff-label');
      const effOpts = p.querySelector('#mp-eff-opts');
      const effSlider = p.querySelector('#mp-eff-slider');
      // 字点选的一段（代替原来的 range 滑动块）
      const effSeg = p.querySelector('#mp-eff-slider');
      function drawEff() {
        effLabel.textContent = EFF_LABEL[curEffIdx];
        // 一段式：像 WorkBuddy 设置里「小 / 默认 / 大」那样，字列出来直接点
        effSeg.innerHTML = '<div class="eff-seg">' + EFF_LABEL.map((t, i) =>
          '<button type="button" class="eff-sg' + (i === curEffIdx ? ' on' : '') +
          '" data-i="' + i + '" title="' + esc(EFF_DESC[i]) + '">' + esc(t) + '</button>'
        ).join('') + '</div>'
          + '<div class="eff-desc">' + esc(EFF_DESC[curEffIdx]) + '</div>';
        effSeg.querySelectorAll('.eff-sg').forEach(b => {
          b.onclick = (ev) => { ev.stopPropagation(); curEffIdx = Number(b.dataset.i); drawEff(); };
        });
        effOpts.innerHTML = '';
      }
      drawEff();
      effRow.onclick = () => {
        const show = effSeg.style.display === 'none' || !effSeg.style.display;
        effSeg.style.display = show ? '' : 'none';
        effOpts.style.display = 'none';
      };

      // ---- 上下文窗口：可调 ----
      // 为什么要给手动钉值：清单会过期（厂商悄悄调窗口、新模型没收录），
      // 而上限算错的后果**不对称** —— 算大了会被静默截断、用户只看到
      // 「它答非所问」；算小了会白白触发压缩、白丢历史。所以让人自己选。
      const CTX_OPTS = [
        { v: 0, label: '自动', desc: '按模型清单查，问不到就用 128K' },
        { v: 128_000, label: '128K', desc: '老模型常见的窗口' },
        { v: 256_000, label: '256K' },
        { v: 512_000, label: '512K' },
        { v: 1_000_000, label: '1M', desc: 'deepseek-flash / V4-Pro 官方就是 1M' },
        { v: 2_000_000, label: '2M', desc: '确认厂商支持再选，否则会被截断' },
      ];
      const ctxRow = p.querySelector('#mp-ctx-row');
      const ctxLabel = p.querySelector('#mp-ctx-label');
      const ctxOpts = p.querySelector('#mp-ctx-opts');
      let curCtx = Number(ai.context_window_override || 0);
      // 存的值不在档位里（比如手填过 700_000），补一个「当前值」选项，
      // 否则用户看到自己设的值不见了，会以为没保存上。
      if (curCtx && !CTX_OPTS.some(o => o.v === curCtx)) {
        CTX_OPTS.splice(1, 0, { v: curCtx, label: fmtCtx(curCtx) + '（自定）' });
      }
      let curCtxIdx = Math.max(0, CTX_OPTS.findIndex(o => o.v === curCtx));
      function drawCtx() {
        const cur = CTX_OPTS[curCtxIdx];
        ctxLabel.textContent = cur.v ? fmtCtx(cur.v) : '自动';
        ctxOpts.innerHTML = '<div class="eff-seg">' + CTX_OPTS.map((o, i) =>
          '<button type="button" class="eff-sg' + (i === curCtxIdx ? ' on' : '') +
          '" data-i="' + i + '" title="' + esc(o.desc || '') + '">' + esc(o.label) + '</button>'
        ).join('') + '</div>'
          + '<div class="eff-desc">' + esc(cur.desc || '') + '</div>';
        ctxOpts.querySelectorAll('.eff-sg').forEach(b => {
          b.onclick = (ev) => { ev.stopPropagation(); curCtxIdx = Number(b.dataset.i); drawCtx(); };
        });
      }
      drawCtx();
      ctxRow.onclick = () => {
        const show = ctxOpts.style.display === 'none' || !ctxOpts.style.display;
        ctxOpts.style.display = show ? '' : 'none';
        effSeg.style.display = 'none';
        effOpts.style.display = 'none';
      };

      p.querySelector('#mp-apply').onclick = async () => {
        const btn = p.querySelector('#mp-apply');
        btn.disabled = true; btn.textContent = '保存中…';
        const payload = {
          ai: {
            provider: curProvider,
            model: curModel,
            reasoning_effort: EFF_SEND[curEffIdx] || '',
            context_window_override: CTX_OPTS[curCtxIdx].v,
          },
        };
        try {
          const r = await (await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          })).json();
          if (r.ok) {
            addSys('模型已切换：' + (curModel || '默认推荐')
              + '　思考强度：' + EFF_LABEL[curEffIdx]
              + '　上下文窗口：' + ctxLabel.textContent);
            p.classList.remove('open');
            refresh();
          } else {
            btn.textContent = r.detail || '保存失败';
            btn.disabled = false;
          }
        } catch (e) {
          btn.textContent = '失败：' + e.message;
          btn.disabled = false;
        }
      };
      p.querySelector('#mp-more').onclick = () => {
        p.classList.remove('open');
        openSettingsModal();
      };
    }

    render();
    p.style.left = '0px'; p.style.top = '0px';
    p.classList.add('open');
    const r = anchor.getBoundingClientRect();
    const w = p.offsetWidth, h = p.offsetHeight;
    p.style.left = Math.max(10, Math.min(r.left, innerWidth - w - 10)) + 'px';
    p.style.top = Math.max(10, r.top - h - 10) + 'px';
  }

  /* ---------------------------------------------------- 「+」菜单 */
  // 照参照图：添加文件 / 引用对话中的文件 + 最近文件列表。
  function openAttachMenu(anchor) {
    let m = $('amenu-root');
    if (!m) {
      m = el('div', 'amenu'); m.id = 'amenu-root';
      document.body.appendChild(m);
      document.addEventListener('click', ev => {
        if (!ev.target.closest('#amenu-root') && ev.target !== anchor) {
          m.classList.remove('open');
        }
      }, true);
      window.addEventListener('blur', () => m.classList.remove('open'));
      window.addEventListener('resize', () => m.classList.remove('open'));
    }
    const files = ((ST.spaces || {}).files || []).slice(0, 6);
    m.innerHTML =
      '<div class="aitem" id="am-add"><span class="ai">＋</span>添加文件'
      + '<span class="ar">›</span></div>'
      + '<div class="aitem" id="am-ref" style="cursor:default"><span class="ai">@</span>'
      + '引用对话中的文件<span class="ar"></span></div>'
      + (files.length
        ? files.map((f, i) =>
            `<div class="aitem asub" data-i="${i}"><span class="ai"></span>`
            + `<span class="nm2">${esc(f.name)}</span><span class="ar"></span></div>`).join('')
        : '<div class="aitem asub" style="cursor:default">（当前空间还没有文件）</div>')
      + '<div class="asep"></div>'
      + '<div class="aitem" style="cursor:default"><span class="ai"></span>'
      + '把文件拖进窗口也行，对我说文件名即可<span class="ar"></span></div>';
    m.querySelector('#am-add').onclick = () => {
      m.classList.remove('open');
      $('file-input').click();
    };
    m.querySelectorAll('.asub[data-i]').forEach(sub => {
      sub.onclick = () => {
        const f = files[Number(sub.dataset.i)];
        m.classList.remove('open');
        prefill('处理文件 ' + f.name + ' ');
      };
    });
    m.classList.add('open');
    const r = anchor.getBoundingClientRect();
    const w = m.offsetWidth;
    m.style.left = Math.max(12, Math.min(r.left, innerWidth - w - 12)) + 'px';
    m.style.top = 'auto';
    m.style.bottom = (innerHeight - r.top + 8) + 'px';
  }

  /* ---------------------------------------------------- 上下文用量浮层 */
  // 照参照图：大百分比 + 彩色分段条 + 明细行；外加两项「最准」的实时统计
  // （缓存命中率 / 输出速度）—— 数据来自流式实测（wda/ai/client.py）。
  const CTX_COLORS = ['#4f7cff', '#22b07d', '#f2a437', '#9a67ea', '#e5484d',
                      '#12a5b0', '#c76b98', '#7a8698'];

  function openContextPop(anchor) {
    let p = $('cpop-root');
    if (!p) {
      p = el('div', 'cpop'); p.id = 'cpop-root';
      document.body.appendChild(p);
      document.addEventListener('click', ev => {
        if (!ev.target.closest('#cpop-root') && !ev.target.closest('#gauge')
            && !ev.target.closest('#ctx-ring') && !ev.target.closest('.usage')) {
          p.classList.remove('open');
        }
      }, true);
      window.addEventListener('blur', () => p.classList.remove('open'));
      window.addEventListener('resize', () => p.classList.remove('open'));
    }
    renderContextPop();
    p.classList.add('open');
    const r = anchor.getBoundingClientRect();
    p.style.left = 'auto';
    p.style.right = Math.max(12, innerWidth - r.right) + 'px';
    p.style.top = (r.bottom + 8) + 'px';
  }

  function renderContextPop() {
    const p = $('cpop-root');
    if (!p) return;
    const cx = ST.context || {};
    const llm = (ST.llm || {}).last || null;
    const parts = (cx.parts || []).slice(0, 8);
    const total = (cx.used || 0) || 1;

    const segs = parts.map((r, i) =>
      `<i style="width:${Math.max(0.6, (r.tokens || 0) / total * 100)}%;`
      + `background:${CTX_COLORS[i % CTX_COLORS.length]}"></i>`).join('');
    const rows = parts.map((r, i) =>
      `<div class="cpop-row"><span class="dot" style="background:${CTX_COLORS[i % CTX_COLORS.length]}"></span>`
      + `${esc(r.label)}<b>${r.percent}%</b></div>`).join('');

    let live = '';
    if (llm) {
      const hit = llm.cache_hit_rate == null ? '—' : (llm.cache_hit_rate * 100).toFixed(1) + '%';
      const spd = llm.tok_per_s == null ? '—' : llm.tok_per_s + ' token/s';
      const ttft = llm.ttft_ms == null ? '—' : Math.round(llm.ttft_ms) + ' ms';
      live = '<div class="cpop-sect">最近一次调用 · 实测</div>'
        + `<div class="cpop-row"><span class="dot" style="background:#4f7cff"></span>缓存命中率<b>${hit}</b></div>`
        + `<div class="cpop-row"><span class="dot" style="background:#22b07d"></span>输出速度<b>${spd}</b></div>`
        + `<div class="cpop-row"><span class="dot" style="background:#f2a437"></span>首字延迟<b>${ttft}</b></div>`
        + `<div class="cpop-row"><span class="dot" style="background:#9a67ea"></span>输出 tokens<b>${llm.completion_tokens || 0}</b>`
        + `<span class="sub">思考 ${llm.reasoning_tokens || 0}</span></div>`;
    } else {
      live = '<div class="cpop-sect">最近一次调用</div>'
        + '<div class="cpop-row">还没有调用记录 —— 发一条消息后再来看。</div>';
    }

    p.innerHTML =
      '<div class="cpop-head"><b>上下文用量</b><button class="x" title="关闭">&times;</button></div>'
      + `<div class="cpop-big">${cx.percent || 0}%`
      + `<span>已使用 ${fmtNum(cx.used || 0)} / ${fmtNum(cx.window || 0)} tokens</span></div>`
      + `<div class="cpop-bar">${segs}</div>`
      + (rows || '<div class="cpop-row">暂无明细</div>')
      + live
      + '<div class="cpop-foot">'
      + `<span id="cpop-compact">压缩上下文</span>　·　历史 ${cx.messages || 0} 条`
      + `　·　本次已用 ${fmtNum(cx.session_total || 0)} tokens</div>`;

    p.querySelector('.x').onclick = () => p.classList.remove('open');
    const cp = p.querySelector('#cpop-compact');
    if (cp) cp.onclick = () => { p.classList.remove('open'); send('压缩'); };
  }

  /* ---------------------------------------------------- 设置（居中大弹窗） */
