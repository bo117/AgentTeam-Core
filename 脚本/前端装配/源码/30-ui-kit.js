/* ==========================================================================
   30-ui-kit.js — UI 原件：el/ICO/导航行/分组/提示
   取自原 app.js 第 1126-1208 行（连续区间，顺序未改）
 ========================================================================== */
  const ICO = {
    chat:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2.5 3.5h11v8h-6l-3 2.5v-2.5h-2z" stroke-linejoin="round"/></svg>',
    wechat:'<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2.5 3.5h11v8h-6l-3 2.5v-2.5h-2z" stroke-linejoin="round"/><path d="M5.5 7h5M5.5 9h3" stroke-linecap="round"/></svg>',
    skill: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="2.5" width="11" height="11" rx="2.5"/><path d="M6 6h4v4H6z" stroke-linejoin="round"/></svg>',
    clock: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="5.8"/><path d="M8 4.6V8l2.4 1.4" stroke-linecap="round"/></svg>',
    lib:   '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3.5 2.5h6l3 3v8h-9z" stroke-linejoin="round"/><path d="M9.5 2.5v3h3" stroke-linejoin="round"/></svg>',
    task:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="2.5" width="11" height="11" rx="2.5"/><path d="M5.6 8.2l1.8 1.8 3.2-3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    space: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2 4.2h4.2l1.3 1.8H14v6.8H2z" stroke-linejoin="round"/></svg>',
    profile:'<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3.5 2.5h9v11h-9z" stroke-linejoin="round"/><path d="M5.8 6h4.4M5.8 8.4h4.4M5.8 10.8h2.8" stroke-linecap="round"/></svg>',
    tool:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M9.8 2.6a3.2 3.2 0 0 0 4.2 4.2l-6 6a1.4 1.4 0 0 1-2-2z" stroke-linejoin="round"/></svg>',
    cog:   '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="2.3"/><path d="M8 1.6v2M8 12.4v2M1.6 8h2M12.4 8h2M3.5 3.5l1.4 1.4M11.1 11.1l1.4 1.4M12.5 3.5l-1.4 1.4M4.9 11.1l-1.4 1.4" stroke-linecap="round"/></svg>',
    code:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M5.5 3.5 2.5 8l3 4.5M10.5 3.5l3 4.5-3 4.5M9 2.5 7 13.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    check:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M3.5 8.4l3 3 6-6.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    search: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.6 10.6L13.5 13.5" stroke-linecap="round"/></svg>',
    key:    '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="5.5" cy="5.5" r="2.8"/><path d="M7.6 7.6L13 13M10.5 10.5l1.4-1.4M12 12l1.3-1.3" stroke-linecap="round"/></svg>',
    model:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="4" width="11" height="7" rx="1.6"/><path d="M5 13.5h6M8 11v2.5" stroke-linecap="round"/></svg>',
    win:    '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="3" width="11" height="10" rx="1.6"/><path d="M2.5 6.5h11M6 6.5V13" stroke-linecap="round"/></svg>',
    shield: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 2.5l4.5 1.6v3.6c0 2.7-1.9 5-4.5 5.8-2.6-.8-4.5-3.1-4.5-5.8V4.1z" stroke-linejoin="round"/><path d="M6 8l1.5 1.5L10.2 6.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    info:   '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="5.6"/><path d="M8 7.2v4" stroke-linecap="round"/><circle cx="8" cy="5.1" r=".85" fill="currentColor" stroke="none"/></svg>',
    plug:  '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M5.5 2.5v3M10.5 2.5v3" stroke-linecap="round"/><path d="M4 5.5h8v2a4 4 0 0 1-4 4 4 4 0 0 1-4-4z"/><path d="M8 11.5v2" stroke-linecap="round"/></svg>',
    star:  '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.2L8 11.5l-3.8 2 .7-4.2-3.1-3 4.3-.6z" stroke-linejoin="round"/></svg>',
  };

  /* -------------------------------------------------------------- 左栏 */
  function el(tag, cls, html) {
    const d = document.createElement(tag);
    if (cls) d.className = cls;
    if (html != null) d.innerHTML = html;
    return d;
  }
  function navRow(icon, label, right, onclick, isDot) {
    const r = el('div', 'navrow');
    r.innerHTML = (ICO[icon] || '') + `<span>${esc(label)}</span>`;
    if (right != null) r.appendChild(el('span', 'rt' + (isDot ? ' dot' : ''),
      isDot ? '' : esc(String(right))));
    if (isDot && right) r.querySelector('.rt').classList.add('on');
    r.onclick = onclick;
    return r;
  }
  function group(parent, title, count, onPlus, plusTip) {
    const g = el('div', 'grp');
    const h = el('h4');
    h.innerHTML = `<span>${esc(title)}</span>`;
    if (onPlus) {
      const p = el('span', 'plus', '+'); p.title = plusTip || '新建';
      p.onclick = e => { e.stopPropagation(); onPlus(); };
      h.appendChild(p);
    } else if (count != null) {
      h.appendChild(el('b', null, '(' + count + ')'));
    }
    g.appendChild(h);
    parent.appendChild(g);
    return g;
  }
  function row(opts) {
    const r = el('div', 'row' + (opts.cls ? ' ' + opts.cls : ''));
    if (opts.title) r.title = opts.title;
    let h = '';
    if (opts.box) h += '<span class="bx"></span>';
    else if (opts.mk != null) h += `<span class="mk">${esc(opts.mk)}</span>`;
    h += `<span class="tx">${esc(opts.text)}</span>`;
    if (opts.tag) h += `<span class="tag${opts.tagB ? ' b' : ''}">${esc(opts.tag)}</span>`;
    if (opts.right) h += `<span class="rt">${esc(opts.right)}</span>`;
    r.innerHTML = h;
    if (opts.onclick) r.onclick = opts.onclick;
    return r;
  }
  function hint(parent, parts) {
    const d = el('div', 'hint');
    d.innerHTML = parts.map(p => p.a ? `<a>${esc(p.a)}</a>` : esc(p.after || p.t || '')).join('');
    d.querySelectorAll('a').forEach((a, i) => {
      const act = parts.filter(p => p.a)[i];
      if (act && act.go) a.onclick = act.go;
    });
    parent.appendChild(d);
    return d;
  }
  function addRow(parent, text, onclick) {
    const a = el('div', 'addrow', esc(text));
    a.onclick = onclick; parent.appendChild(a);
    return a;
  }

