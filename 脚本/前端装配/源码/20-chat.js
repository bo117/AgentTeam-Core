/* ==========================================================================
   20-chat.js — 消息渲染：气泡/步骤/执行过程/队列/发送
   取自原 app.js 第 339-1125 行（连续区间，顺序未改）
 ========================================================================== */
    if (!steps || !steps.length) return [];
    const merged = [];
    for (const s of steps) {
      if (!s) continue;
      if (s.kind === 'tool_end') {
        // >> 按 id 找对应的那次开始，不是「紧挨着的那个」<<
        // 以前写的是 `merged[merged.length - 1]`。那个假设在
        // 「只有思考 + 工具调用」两种事件时成立，
        // 一旦把 note（操作过程那一行）并进同一栏就不成立了：
        // tool_start → note → tool_end 这种顺序很常见
        // （工具跑完引擎立刻 step 一句），
        // 于是配不上，结果被**静默丢掉** ——
        // 用户看到的是「工具执行了但没结果」，最像「功能坏了」的那种沉默。
        let target = null;
        if (s.id) {
          for (let i = merged.length - 1; i >= 0; i--) {
            if (merged[i].kind === 'tool_start' && merged[i].id === s.id) { target = merged[i]; break; }
          }
        }
        // 没有 id 就退回「最后那次还没配对结果的 tool_start」
        if (!target) {
          for (let i = merged.length - 1; i >= 0; i--) {
            const m = merged[i];
            if (m.kind === 'tool_start' && m._done !== true) { target = m; break; }
          }
        }
        if (target) {
          target.ok = s.ok; target.summary = s.summary; target.ms = s.ms; target._done = true;
        }
        // 配不上就丢掉（不凭空造一行）—— 但**不要静默**，
        // 留个痕迹便于排查
        continue;
      }
      const c = Object.assign({}, s);
      if (c.kind === 'tool_start') c._done = false;
      merged.push(c);
    }
    // 思考碎片也合并：同一条 thinking 可能来好几段
    const out = [];
    for (const s of merged) {
      const prev = out[out.length - 1];
      if (s.kind === 'thinking' && prev && prev.kind === 'thinking') {
        prev.text = (prev.text + s.text).trim();
        continue;
      }
      out.push(s);
    }
    for (const s of out) delete s._done;
    return out;
  }

  /* RENDER-CORE-END */

  /* -------------------------------------------------------------- 消息 */
  const EXT = [
    ['.xlsx','XLSX'],['.xlsm','XLSM'],['.csv','CSV'],['.pptx','PPTX'],['.pdf','PDF'],
    ['.docx','DOCX'],['.doc','DOC'],['.png','PNG'],['.jpg','JPG'],['.jpeg','JPG'],
    ['.gif','GIF'],['.txt','TXT'],['.md','MD'],['.json','JSON'],
  ];
  const extOf = n => {
    const s = (n || '').toLowerCase();
    for (const [e, l] of EXT) if (s.endsWith(e)) return l;
    return 'FILE';
  };
  const hhmm = t => new Date((t || Date.now() / 1000) * 1000)
    .toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  const fmtSize = n => n < 1024 ? n + ' B' : n < 1048576
    ? (n / 1024).toFixed(1) + ' KB' : (n / 1048576).toFixed(1) + ' MB';
  const fmtNum = n => (n || 0).toLocaleString('en-US');

  function metaLine(isMe, meta, ts, files) {
    const bits = [hhmm(ts)];
    if (isMe) { if (lastUserChars) bits.push(lastUserChars + ' 字'); }
    else if (meta && Object.keys(meta).length) {
      if (meta.model) bits.push(meta.model);
      if (meta.latency_ms) bits.push((meta.latency_ms / 1000).toFixed(1) + 's');
      if (meta.session_tokens) bits.push('累计 ' + fmtNum(meta.session_tokens) + ' tok');
      if (meta.ctx_percent != null)
        bits.push(`<span${meta.ctx_level === 'critical' ? ' class="warn"' : ''}>上下文 ${meta.ctx_percent}%</span>`);
      if (meta.compactions) bits.push('已压缩 ' + meta.compactions + ' 次');
    }
    if (files && files.length) bits.push(files.length + ' 个文件');
    return `<div class="mline">${bits.join('<i>·</i>')}</div>`;
  }

  function addOperation(m) {
    // >> 这一整个函数已经并进 .steps 了<<
    //
    // 以前这里是**第二套**过程显示：一个独立的 `.operation-card`，
    // 折叠标题写死「操作过程」，每步一行纯文本。
    // 于是用户看到的是两套东西并存 ——
    //   · 普通对话：有「思考 / 执行」可展开的那一栏（.steps）
    //   · coding：有「操作过程」卡片，且**思考栏是空的**
    // 表现成「有时候能展开思考，有时候不能」，
    // 看起来像功能不稳定，其实是**两个入口只各修了一半**。
    //
    // 现在统一走 `.steps`：kind='note' 的事件（原来 on_step 那一路）
    // 直接追加进同一个栏，跟思考和工具执行**按到达顺序排在一起**。
    // 一处渲染、一个折叠标题、一种交互 —— 这才是「融为一体」。
    //
    // 函数保留而不是删掉：`onmessage` 里那个 `m.type === 'operation'`
    // 分支还在走它（后端仍在发 notice，微信那边要这些步骤）。
    // 保留一个转发函数比在onmessage 里内联更好读。
    const op = (m.meta && m.meta.operation) || {};
    onProgress({ kind: 'note', id: op.seq, text: op.step || m.text || '' });
  }

  function add(text, cls, whoLabel, files, meta, ts) {
    const isMe = cls === 'me';
    const e = document.createElement('div');
    e.className = 'entry ' + (cls || 'bot');
    e.dataset.raw = String(text || '').slice(0, 6000);
    if (isMe) e.dataset.me = '1';

    const ava = document.createElement('div');
    ava.className = 'ava';
    ava.innerHTML = cls === 'me' ? '我' : AVATAR;

    const col = document.createElement('div');
    // >> 给它一个类名<<
    // 原来只有内联的 `min-width:0`，**没有 className** ——
    // 于是「用户气泡右对齐」那套 CSS 选不中它（.entry.me .col 匹配不到）。
    // CSS 写了、选择器也对，就是不生效 —— 典型的「看起来写了」。
    col.className = 'col';
    col.style.minWidth = '0';
    const head = document.createElement('div');
    head.className = 'head';
    head.innerHTML = `<b>${esc(whoLabel || '助手')}</b>`;
    head.insertAdjacentHTML('beforeend', metaLine(isMe, meta, ts, files).replace('class="mline"', 'style="margin:0"'));

    const body = document.createElement('div');
    body.className = 'body';
    body.innerHTML = renderMarkdown(text || '');

    // 执行过程：历史消息回看也要看得见。
    // 优先用后端归档（刷新后还在），没有才用本轮实时攒的。
    // 注意排除 ack/err：ack 是「已收到，处理中」，这时才刚开始，
    // 提前把等待区搬走会让用户以为过程没了。
    if (cls === 'bot') {
      const sb = renderSteps((meta && meta.steps) || pendingSteps);
      if (sb) {
        sb.style.marginBottom = '8px';
        body.insertBefore(sb, body.firstChild);
      }
    }
    if (cls === 'bot') pendingSteps = [];

    const confirmation = meta && meta.coding_confirmation;
    if (confirmation) {
      const box = document.createElement('div'); box.className = 'confirm-box';
      box.textContent = '代码操作需要确认：' + (confirmation.action || '高危操作');
      const b = document.createElement('button'); b.textContent = '确认执行';
      b.onclick = () => send('确认执行 ' + confirmation.confirmation_id);
      box.appendChild(b); body.appendChild(box);
    }

    // 询问卡片：AI 不确定时问人。跟「安全确认」不是一回事——
    // 那个是动作危险必须拦，这个是方向不确定先问清楚。
    //
    // **可能是一张，也可能是好几张。**
    // 后端一次问两三个问题是有意义的（「改哪个目录」+「按什么标准改」）。
    // 这里要按数组渲染 —— 只渲染第一张，另外几张会静默消失，
    // 而用户不会知道它们曾经存在过。
    const askRaw = meta && meta.ask;
    if (askRaw) {
      const askList = Array.isArray(askRaw) ? askRaw : [askRaw];
      for (const one of askList) {
        if (!one) continue;
        try {
          // 不写 `typeof renderAskCard === 'function'` 兜底。
          // 那个兜底的真凶就在这里：函数真不存在时，
          // 卡片**整块消失** —— 用户以为没问，模型那边也收不到答案，
          // 一次询问就这样静默蒸发了。宁可显示原始文本。
          body.appendChild(renderAskCard(one));
        } catch (e) {
          const fb = el('div', 'note warn');
          fb.textContent = '询问卡片显示不出来：' + (e && e.message || e);
          fb.appendChild(el('div', '', (one.question || '')
            + ((one.options || []).map(o => o && o.text).filter(Boolean).join('　/　'))));
          body.appendChild(fb);
        }
      }
      if (askList.length > 1) {
        const tip = el('div', 'note');
        tip.textContent = `一共 ${askList.length} 个问题，答完一个这张就会变灰，可以接着答下一个。`;
        body.appendChild(tip);
      }
    }

    if (files && files.length) {
      const box = document.createElement('div');
      box.className = 'files';
      for (const f of files) {
        const a = document.createElement('a');
        a.className = 'file'; a.href = f.url; a.download = f.name; a.target = '_blank';
        a.innerHTML = `<span class="ext">${extOf(f.name)}</span>`
          + `<span class="nm">${esc(f.name)}</span><span class="sz">${fmtSize(f.size)}</span>`;
        if (f.kind === 'image') {
          const img = document.createElement('img');
          img.src = f.url; img.alt = f.name; img.loading = 'lazy';
          a.appendChild(img);
        }
        box.appendChild(a);
      }
      body.appendChild(box);
    }

    col.appendChild(head);

    // 思考过程（推理模型才有）
    //
    // >> 这里的「进行中」不能靠 meta 判<<
    // 我第一版写了 `meta.streaming || meta.pending`，那是**猜的字段** ——
    // 后端从来没发过这两个 key（`meta.reasoning` 是回复结束后才带的，
    // 见 app.py 里那段 meta 组装）。
    // 猜字段的后果：永远取到 undefined，`live` 永远为假，
    // 于是「自动展开」这个功能看起来写了、实际从来没触发过。
    //
    // **只有回复结束才拿得到思考内容**，所以这里只能是「已结束」态：
    // 默认展开（用户要能直接看到），标题写清楚这是过程。
    const reasoning = meta && meta.reasoning;
    if (reasoning && !isMe) {
      const rb = document.createElement('details');
      rb.className = 'thinkbox';
      // >> 默认展开<<
      // 折叠着的思考框等于没有 —— 用户原话
      //「看不到执行过程就不敢让它跑」。
      // 想收起自己点，那是有意识的动作；默认藏起来不是。
      rb.open = true;
      const sm = document.createElement('summary');
      sm.textContent = '思考过程';
      const tb = document.createElement('div');
      tb.className = 'thinkbody';
      tb.textContent = String(reasoning);
      rb.appendChild(sm); rb.appendChild(tb);
      col.appendChild(rb);
    }

    col.appendChild(body);

    // 每条回复的操作条：复制（纯文本）/ 复制 Markdown（悬停出现）
    if (!isMe) {
      const ops = document.createElement('div');
      ops.className = 'entry-ops';
      const raw = String(text || '');
      const plain = raw
        .replace(/^#{1,6}\s*/gm, '')
        .replace(/```[\s\S]*?```/g, m => m.replace(/^```[a-zA-Z0-9_+-]*\n?/, '').replace(/```$/, ''))
        .replace(/\*\*([^*]+)\*\*/g, '$1')
        .replace(/`([^`]+)`/g, '$1');
      const mkOp = (label, getText) => {
        const b = document.createElement('button');
        b.className = 'opbtn';
        b.textContent = label;
        b.onclick = async () => {
          let ok = false;
          try {
            await navigator.clipboard.writeText(getText());
            ok = true;
          } catch {
            try {
              const ta = document.createElement('textarea');
              ta.value = getText();
              document.body.appendChild(ta);
              ta.select();
              document.execCommand('copy');
              ta.remove();
              ok = true;
            } catch { ok = false; }
          }
          b.textContent = ok ? '已复制' : '复制失败';
          if (ok) b.classList.add('done');
          setTimeout(() => { b.textContent = label; b.classList.remove('done'); }, 1400);
        };
        return b;
      };
      ops.appendChild(mkOp('复制', () => plain));
      ops.appendChild(mkOp('复制 Markdown', () => raw));
      col.appendChild(ops);

      // 速度数据一行（这次调用真实测得的：用时 / tokens / tok/s / 首字 / 缓存）
      const lc = meta && meta.llm;
      if (lc && lc.latency_ms) {
        const bits = [`${(lc.latency_ms / 1000).toFixed(1)} 秒`];
        if (lc.completion_tokens) bits.push(`${lc.completion_tokens} tokens`);
        if (lc.tok_per_s) bits.push(`${lc.tok_per_s} tok/s`);
        if (lc.ttft_ms != null) bits.push(`首字 ${(lc.ttft_ms / 1000).toFixed(1)}s`);
        if (lc.cache_hit_rate) bits.push(`缓存命中 ${Math.round(lc.cache_hit_rate * 100)}%`);
        const line = document.createElement('div');
        line.className = 'perf-line';
        line.textContent = bits.join(' · ');
        col.appendChild(line);
      }
    }

    e.appendChild(ava); e.appendChild(col);
    log.appendChild(e);
    scroll();
  }
  const addSys = t => add(t, 'sys', '系统');

  function showEmptyChat() {
    if (log.querySelector('.entry')) return;
    // >> 建档卡片插在欢迎语之前<<
    // 产品地基是「不确定就问你」，而这要求它**先了解你**。
    // 原来档案文件存在却从来没人问过里面该写什么 ——
    // 你直接就能说话，它对使用者一无所知就开始干活。
    const need = !!(ST.onboard && ST.onboard.needed);
    // >> 需要建档时，屏幕上只允许有建档卡 <<
    // 2026-10-21 用户：「用起来极其恶心，反人类」。实拍首屏：
    // 建档卡 + 大标题欢迎语 + 6 个示例 chips + 输入框，四套引导叠在一起，
    // 每套都在喊「看我」。第一次打开的人根本不知道下一步干什么。
    // 规矩：**一屏只给一件当前该做的事**。建档没完成，就别出现欢迎语。
    if (need) {
      log.innerHTML = '<details class="ob-fold" open>'
        + '<summary>先认识一下 · 让AgentTeam更懂你（点开可收起）</summary>'
        + onboardCard() + '</details>';
      wireOnboard();      // >> 必须接上线：空卡比没有卡更糟 <<
      return;
    }
    log.innerHTML =
      `<div class="empty-chat">
      <svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="3">
        <path d="M14 16 L30 32 L14 48" stroke-linecap="round" stroke-linejoin="round"/>
        <rect x="36" y="42" width="16" height="6" rx="2" fill="currentColor" stroke="none"/></svg>
      <h3>直接说要做什么就行</h3>
      <p>不用记命令格式，也不用先选模式。</p>
      <div class="chips">
        <span data-t="截个屏">截个屏</span>
        <span data-t="看看桌面上有什么">看看桌面上有什么</span>
        <span data-t="把销售表按地区汇总">把销售表按地区汇总</span>
        <span data-t="记下 启动方式不要用 .bat">记下一条规矩</span>
        <span data-t="每天 9:00 汇总昨天的文件变动">建个定时任务</span>
        <span data-t="微信">怎么接微信</span>
      </div></div>`;
    log.querySelectorAll('.chips span').forEach(s => {
      s.onclick = () => {
        const t = s.dataset.t;
        if (/^(记下|每天|新建)/.test(t)) prefill(t); else send(t);
      };
    });
    wireOnboard();
  }

  /* 建档卡接线。**抽成函数是因为两条路都要走**：
     空态首屏（只画建档卡）和普通空态（建档卡 + 欢迎语）。
     2026-10-21 踩过：首屏那条路提前 return，把接线整个跳过了 ——
     用户看到一张**空卡**，题目永远不出现。空卡比没有卡更糟。 */
  function wireOnboard() {
    const _ob = $('onb-start');
    // >> 这三个行为原先写在装配脚本的补丁里，2026-10-21 搬进源码 <<
    // 病根（用户实测）：卡片只渲染骨架，题目和按钮接线都在 paintOnboard()，
    // 而空态路径从来没人调它 —— 卡片一直是空壳，点了没反应。
    // 修法：渲染完直接 startOnboard()，题目立刻到位；
    // 右上按钮的语义是「收起这张卡」，不是「开始」也不是「以后再说」。
    if (_ob) _ob.onclick = () => {
      const f = _ob.closest('details'); if (f) f.open = false;
    };
    if (ST.onboard && ST.onboard.needed) startOnboard();
  }

  /* ================================================================
     建档 —— 第一次用它，先了解这个人
     ---------------------------------------------------------------
     >> 不问账号密码，但得先知道几件事<<
     纯本地、不出网、Key 存本机（见 文档/隐私.md）。问的是「答了立刻见效」的四件：
     怎么称呼、主要用途、回答多细、能动电脑到什么程度。

     >> 每题都能跳过，跳过一题不影响后面<<
     逼人回答问题会让人连产品一起不用。
     而「跳过」本身也是信息：他不想被问这么多。

     >> 一步一个提交，不攒着一起发<<
     后端状态在内存里，是「答一题 → 拿下一题」的多轮往返。
     攒着一起发的话，中途刷新页面答案就没了。
     ================================================================ */
  function onboardCard() {
    return `<div class="onboard" id="onboard">
      <div class="ob-head">
        <span class="ob-badge">先认识一下</span>
        <span class="ob-dots" id="ob-dots"></span>
        <button class="ob-later" id="onb-start" title="收起，想填的时候再展开">收起</button>
      </div>
      <div class="ob-q" id="ob-q"></div>
      <div class="ob-opts" id="ob-opts"></div>
      <div class="ob-foot">
        <input class="ob-input" id="ob-input" placeholder="或者直接说你的想法" autocomplete="off">
        <button class="ob-skip" id="ob-skip">跳过这题</button>
      </div>
      <div class="ob-note" id="ob-note"></div>
    </div>`;
  }

  async function startOnboard() {
    try {
      ST.onboard = await post('/api/onboarding/start', {});
      paintOnboard();
    } catch (err) {
      // >> 别把 "Failed to fetch" 怼给用户 <<
      // 2026-10-21 实拍：面板里一条「没能开始建档：Failed to fetch」——
      // 这是浏览器的开发语言。用户该看到的是「出什么事了、现在怎么办」。
      const raw = String((err && err.message) || err || '');
      note(raw.indexOf('fetch') >= 0 || !raw
        ? '建档没连上，稍后会自动重试。也可以直接在下面打字告诉我。'
        : '建档没开始：' + raw);
    }
  }

  function paintOnboard() {
    const o = ST.onboard;
    const box = $('onboard');
    if (!o || !box) return;      // >> 空状态不在页面上就别管<<
    const step = o.step;

    // >> 答完就收起来<<
    // 继续占位置会挡住输入框，而它已经没用了。
    if (!step || o.done) {
      if (o.final) addSys(o.final);
      box.remove();
      ST.onboard = null;
      showEmptyChat();
      return;
    }

    $('ob-q').innerHTML =
      '<div class="ob-step">第 ' + (o.index + 1) + ' 题，共 ' + o.total + ' 题</div>'
      + '<div class="ob-title"></div>'
      + (step.reason ? '<div class="ob-reason"></div>' : '');
    $('ob-q').querySelector('.ob-title').textContent = step.question;
    if (step.reason) $('ob-q').querySelector('.ob-reason').textContent = step.reason;
    if (step.free_hint) {
      const h = document.createElement('div');
      h.className = 'ob-hint'; h.textContent = step.free_hint;
      $('ob-q').appendChild(h);
    }

    const opts = $('ob-opts');
    opts.innerHTML = '';
    (step.options || []).forEach((text, i) => {
      const b = document.createElement('button');
      b.className = 'ob-opt';
      b.innerHTML = '<span class="ob-n"></span><span class="ob-t"></span>';
      b.querySelector('.ob-n').textContent = String(i + 1);
      b.querySelector('.ob-t').textContent = text;
      b.onclick = () => answerOnboard(text);
      opts.appendChild(b);
    });

    // >> 进度点：让「还有几题」一眼看到，不用数已答几条<<
    const dots = $('ob-dots');
    dots.innerHTML = '';
    for (let i = 0; i < o.total; i++) {
      const d = document.createElement('i');
      if (i < o.index) d.className = 'done';
      else if (i === o.index) d.className = 'now';
      dots.appendChild(d);
    }

    const inp = $('ob-input');
    if (inp && !inp._wired) {
      inp._wired = true;
      inp.onkeydown = (e) => {
        if (e.key !== 'Enter') return;
        const t = inp.value.trim();
        if (t) { inp.value = ''; answerOnboard(t); }
      };
    }
    const sk = $('ob-skip');
    if (sk && !sk._wired) {
      sk._wired = true;
      sk.onclick = () => answerOnboard('跳过');
    }
    if (inp) setTimeout(() => inp.focus(), 30);
  }

  async function answerOnboard(text) {
    const n = $('ob-note');
    if (n) n.textContent = '';
    try {
      const r = await post('/api/onboarding/answer', { text: text });
      // >> 后端说没听清就把话还给我，不报红<<
      if (r.ok === false) {
        if (n) n.textContent = r.why || '没听清，再说一句。';
        return;
      }
      ST.onboard = r;
      paintOnboard();
    } catch (err) {
      if (n) n.textContent = '这句没发出去：' + (err && err.message || err);
    }
  }

  let pendingTimer = null;
  //: 本轮已收到的进度步骤（思考文本 / 执行了哪个命令）
  let pendingSteps = [];
  function showPending() {
    clearPending();
    const ab = $('btn-abort');
    if (ab) ab.style.display = '';
    pendingSteps = [];
    pendingEl = document.createElement('div');
    pendingEl.className = 'entry bot';
    pendingEl.innerHTML = `<div class="ava">${AVATAR}</div><div class="body">`
      + `<div class="pending"><i></i><i></i><i></i>`
      + `<span class="ptime" id="pending-time">正在思考…</span></div>`
      + `<div class="steps" id="pending-steps"></div></div>`;
    log.appendChild(pendingEl);
    // 秒表：让它"每一秒都在动"，而不是干等一个不动的圈
    const t0 = Date.now();
    const pt = pendingEl.querySelector('#pending-time');
    pendingTimer = setInterval(() => {
      const s = (Date.now() - t0) / 1000;
      if (pt) pt.textContent = `正在思考…已用 ${s < 10 ? s.toFixed(1) : Math.round(s)}s`;
    }, 150);
    scroll();
  }

  /* 回执文案就改这几行字，不新建元素、不新增 DOM。
     为什么单独一个函数：ack 现在只走「改正在思考那行」这一条路
     （见 onMessage 里 ack 分支）。如果哪次找不到 pendingEl
     ——比如回复已经回来了、思考块已被撤掉——
     就**安静什么都不做**，绝不顺手 add() 一条消息。
     那正是本次要去掉的毛病：给用户留一条永久的「处理中」。 */
  function setPendingNote(text) {
    const pt = pendingEl && pendingEl.querySelector('#pending-time');
    if (!pt || !text) return;
    pt.textContent = text + '…';
    if (pendingTimer) {
      clearInterval(pendingTimer);
      const t0 = Date.now();
      pendingTimer = setInterval(() => {
        const s = (Date.now() - t0) / 1000;
        const cur = pt.textContent || '';
        const base = cur.split('已用')[0].replace(/…$/, '');
        pt.textContent = `${base}已用 ${s < 10 ? s.toFixed(1) : Math.round(s)}s`;
      }, 150);
    }
  }

  /* -------------------------------------------------------------- 进度
   *
   * 用户原话：「我不光看不到思考过程，不能看到它执行哪些命令」。
   *
   * 之前只有一行「正在思考…已用 55s」——
   * 一个会执行命令的 Agent 不交代它干了什么，用户是不敢让它继续跑的。
   * 而 DeepSeek 那种能展开看思考过程的感觉，靠的就是这一层。
   *
   * 实时渲染和历史回看必须走**同一个函数**：
   * 两套代码意味着两套样式两套改法，早晚漂移（渲染测试就是防这个的）。
   */

  /** 一条步骤 -> DOM 节点。归档与实时共用。 */
  function stepNode(step) {
    const kind = step.kind || '';
    if (kind === 'thinking') {
      const d = document.createElement('details');
      d.className = 'step step-think';
      const txt = String(step.text || '').trim();
      d.innerHTML = '<summary><span class="s-ico">思考</span>'
        + `<span class="s-txt">${esc(txt ? txt.slice(0, 60) : '想了一会儿')}</span>`
        + '<span class="s-ms"></span></summary><pre class="s-body"></pre>';
      d.querySelector('.s-body').textContent = txt;
      return d;
    }
    // note = 原来那条「操作过程」的一行。
    // 现在它和思考、工具执行**排在一起**，所以标签写「过程」而不是「执行」——
    // 「看清项目：xxx（281 个文件）」这类不是一次工具调用。
    if (kind === 'note') {
      const txt = String(step.text || '').trim();
      if (!txt) return null;
      const row = document.createElement('div');
      row.className = 'step step-note';
      row.innerHTML = '<span class="s-ico">过程</span>'
        + `<span class="s-txt">${esc(txt)}</span>`;
      return row;
    }
    const row = document.createElement('div');
    row.className = 'step step-run' + (step.ok === false ? ' bad' : step.ok === true ? ' ok' : ' running');
    const ms = (step.summary || '') || (step.ms ? step.ms + ' ms' : '');
    row.innerHTML = `<span class="s-ico">执行</span>`
      + `<span class="s-txt">${esc(step.label || step.name || '…')}</span>`
      + `<span class="s-ms">${esc(step.ok === false ? '失败 ' + (step.summary || '') : (step.summary || ''))}</span>`;
    if (step.ms) row.querySelector('.s-ms').title = step.ms + ' ms';
    else if (!ms) row.querySelector('.s-ms').remove();
    return row;
  }

  /** 整串步骤 -> 一个 .steps 容器。空数组返回 null。
   *
   *  归并逻辑放在 RENDER-CORE 的 mergeSteps 里（纯函数，有测试盯着）。
   */
  function renderSteps(steps) {
    const merged = mergeSteps(steps);
    if (!merged.length) return null;
    const box = document.createElement('div');
    box.className = 'steps';
    // 一个标题概括整栏：原来「操作过程」是另一个卡片的头，
    // 现在合成一个，所以这里数一下有几种、总共几步。
    const thinks = merged.filter(s => s.kind === 'thinking').length;
    const runs = merged.filter(s => s.kind === 'tool_start').length;
    const bits = [];
    if (thinks) bits.push('思考 ' + thinks);
    if (runs) bits.push('执行 ' + runs);
    const hd = document.createElement('div');
    hd.className = 'steps-hd';
    hd.innerHTML = '<b>执行过程</b><span>' + esc(bits.join(' · ')) + '</span>'
      + '<span class="cnt">' + merged.length + ' 条</span>';
    box.appendChild(hd);
    for (const s of merged) {
      const n = stepNode(s);
      if (n) box.appendChild(n);
    }
    return box.childNodes.length ? box : null;
  }

  /** 实时到达一条进度：追加到正在显示的那块里。 */
  function onProgress(ev) {
    // >> 不能因为「没有等待区」就整条丢掉<<
    // 以前第一行就是 `if (!pendingEl) return;`。
    // coding 长任务经常先来一条 note（操作过程），
    // 那时如果等待区还没建起来（或者已经被撤掉），
    // 这条就**静默消失**—— 用户看到的是「过程少了几步」。
    // 所以拆成两段：**先归档**，再决定要不要画。
    pendingSteps.push(ev);
    if (!pendingEl) return;
    const box = pendingEl.querySelector('#pending-steps');
    if (!box) return;

    if (ev.kind === 'note') {
      const t = String(ev.text || '').trim();
      if (!t) return;
      box.appendChild(stepNode({ kind: 'note', text: t }));
      scroll();
      return;
    }

    if (ev.kind === 'thinking') {
      const t = String(ev.text || '').trim();
      if (!t) return;
      // 思考内容是**一段段**来的，合并进同一块，别每次新开一条
      let th = box.querySelector('.step-think');
      if (!th) {
        th = document.createElement('details');
        th.className = 'step step-think';
        th.innerHTML = '<summary><span class="s-ico">思考</span>'
          + '<span class="s-txt">正在想…</span><span class="s-ms"></span></summary>'
          + '<pre class="s-body"></pre>';
        box.appendChild(th);
      }
      const pre = th.querySelector('.s-body');
      pre.textContent = (pre.textContent + t).trim();
      const lab = th.querySelector('.s-txt');
      lab.textContent = pre.textContent.slice(0, 60);
      scroll();
      return;
    }

    if (ev.kind === 'tool_start') {
      const row = stepNode({ kind: 'tool_start', label: ev.label, name: ev.name });
      row.dataset.id = ev.id || '';
      box.appendChild(row);
      scroll();
      return;
    }

    if (ev.kind === 'tool_end') {
      // >> 兜底不能用 `.running:last-of-type` <<
      // note 并进来之后，DOM 里会交错着「过程」行和「执行」行，
      // `:last-of-type` 选的是**最后一个同类兄弟**，不是「最后一个还在跑的」。
      // 于是 note 一插进来，兜底就选错行 ——
      // 结果写到别的工具上，或干脆找不到（`if (!row) return;` 静默退出）。
      // 改成显式遍历，找**最后一个还没配对结果的 .running**。
      let row = null;
      if (ev.id) row = box.querySelector(`.step-run[data-id="${CSS.escape(ev.id)}"]`);
      if (!row) {
        const running = box.querySelectorAll('.step-run.running');
        row = running.length ? running[running.length - 1] : null;
      }
      if (!row) return;
      row.classList.remove('running');
      row.classList.add(ev.ok ? 'ok' : 'bad');
      const ms = row.querySelector('.s-ms');
      if (ms) {
        ms.textContent = (ev.ok ? '' : '失败 ') + (ev.summary || '');
        if (ev.ms) ms.title = ev.ms + ' ms';
      }
      // 同步归档，否则刷新后这条只剩「执行」，看不出结果
      // >> 按 id 回找，不是 pendingSteps[i - 1] <<
      // 那个 `i - 1` 假设 tool_start 紧挨着 tool_end。
      // note 并进来之后就不成立了 —— 中间隔一行就配不上，
      // 于是刷新页面后工具结果消失，而实时看是好的。
      // 「实时有、刷新没了」的典型症状。
      if (ev.id) {
        for (let i = pendingSteps.length - 1; i >= 0; i--) {
          if (pendingSteps[i].kind === 'tool_start' && pendingSteps[i].id === ev.id) {
            pendingSteps[i].ok = ev.ok;
            pendingSteps[i].summary = ev.summary;
            pendingSteps[i].ms = ev.ms;
            break;
          }
        }
      }
      scroll();
    }
  }

  function clearPending() {
    if (pendingTimer) { clearInterval(pendingTimer); pendingTimer = null; }
    const ab2 = $('btn-abort');
    if (ab2) ab2.style.display = 'none';
    if (pendingEl) { pendingEl.remove(); pendingEl = null; }
  }
  function scroll() { const m = $('main'); m.scrollTop = m.scrollHeight; }

  /* -------------------------------------------------------------- 发送 */
  let queuedMsg = null;
  function send(text) {
    text = (text ?? input.value).trim();
    if (!text) return;
    if (!alive) { addSys('还没连上电脑端，稍等片刻。'); return; }
    // 正在生成时又发一条：排队（不打断、不浪费一次调用），它答完自动接上
    if (pendingEl) {
      queuedMsg = text;
      const qh = $('queue-hint');
      if (qh) {
        qh.style.display = '';
        qh.textContent = '1 条消息已排队 —— 它答完这条就自动发送';
      }
      input.value = ''; grow();
      return;
    }
    lastUserChars = text.length;
    add(text, 'me', '你', null, null, Date.now() / 1000);
    ws.send(JSON.stringify({
      text,
      session_id: ACTIVE_SESSION_ID || '',
      meta: window.__employeeMeta || {},
    }));
    input.value = ''; grow(); showPending();
  }
  function flushQueue() {
    if (!queuedMsg) return;
    const q = queuedMsg;
    queuedMsg = null;
    const qh = $('queue-hint');
    if (qh) qh.style.display = 'none';
    setTimeout(() => send(q), 150);
  }
  function prefill(t) { input.value = t; input.focus(); grow(); }
  function grow() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 160) + 'px';
  }
  sendBtn.onclick = () => send();
  input.addEventListener('input', grow);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  /* 「新建任务」统一入口。
   *
   * 用户原话：「我每次点"新建任务"，进入另外一个看板，再点"新建任务"时，
   * 就不会默认回到聊天界面」。
   *
   * 病根不是"没回到聊天"，是**每个入口各写各的**：
   * 顶部按钮 prefill 一下就完事，右侧面板还开着；列表里的 + 也是。
   * 视图和面板都不会收，于是点了像没点。
   * 这里收成一处：先回聊天、关掉右侧面板、清输入框、再聚焦。
   */
  function newTask() {
    if (window.__view !== 'chat') switchView('chat');
    closePanel();
    input.value = '';
    grow();
    prefill('新建任务 ');
    scroll();
  }

  /** 新建空间。同样先回聊天、收面板 —— 别让用户对着别的看板发指令。 */
  function newSpace() {
    if (window.__view !== 'chat') switchView('chat');
    closePanel();
    input.value = '';
    grow();
    prefill('新建空间 ');
    scroll();
  }

  $('btn-newtask').onclick = newTask;
  $('btn-newtask2').onclick = newTask;
  $('btn-attach').onclick = () => openAttachMenu($('btn-attach'));
  $('file-input').onchange = async () => {
    const files = Array.from($('file-input').files || []);
    if (!files.length) return;
    for (const f of files) {
      if (f.size > 30 * 1024 * 1024) { addSys(f.name + ' 超过 30MB，未上传。'); continue; }
      try {
        const b64 = await new Promise((res, rej) => {
          const r = new FileReader();
          r.onload = () => res(String(r.result || ''));
          r.onerror = () => rej(new Error('读取失败'));
          r.readAsDataURL(f);
        });
        const r = await (await fetch('/api/upload', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: f.name, data_b64: b64 }),
        })).json();
        addSys(r.ok ? ('已上传：' + (r.name || f.name) + '　对我说文件名即可处理。')
                    : (r.detail || ('上传失败：' + f.name)));
      } catch (e) {
        addSys('上传失败：' + f.name + '（' + e.message + '）');
      }
    }
    $('file-input').value = '';
  };
  $('chip-model').onclick = ev => { ev.stopPropagation(); openModelPopover($('chip-model')); };
  $('btn-settings').onclick = () => openSettingsModal();
  $('btn-side').onclick = () => side.classList.toggle('open');
  $('d-close').onclick = () => closePanel();
  gauge.onclick = () => openContextPop($('gauge'));
  $('ctx-ring').onclick = ev => { ev.stopPropagation(); openContextPop($('ctx-ring')); };
  $('btn-abort').onclick = () => abortNow();

  /* -------------------------------------------------------------- 图标 */
