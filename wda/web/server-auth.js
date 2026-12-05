(function () {
  'use strict';
  var overlay = null;
  var started = false;
  var authenticated = false;

  function mount(message) {
    if (overlay) {
      var note = document.getElementById('server-auth-note');
      if (note) note.textContent = message || '';
      document.getElementById('server-auth-token').focus();
      return;
    }
    overlay = document.createElement('div');
    overlay.id = 'server-auth-overlay';
    overlay.innerHTML = '<section class="server-auth-card" role="dialog" aria-modal="true" aria-labelledby="server-auth-title">'
      + '<div class="server-auth-mark">AT</div><p class="server-auth-kicker">AGENT TEAM · SERVER</p>'
      + '<h1 id="server-auth-title">登录你的工作台</h1>'
      + '<p class="server-auth-desc">输入部署时设置的访问令牌。令牌仅用于本次登录，不会保存在浏览器存储中。</p>'
      + '<form id="server-auth-form"><label for="server-auth-token">访问令牌</label>'
      + '<input id="server-auth-token" type="password" autocomplete="current-password" minlength="32" required placeholder="至少 32 位">'
      + '<p id="server-auth-note" class="server-auth-note" role="status"></p>'
      + '<button id="server-auth-submit" type="submit">安全登录</button></form>'
      + '<p class="server-auth-foot">HttpOnly 会话 · 12 小时有效 · 仅限 HTTPS 公网部署</p></section>';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483647;display:grid;place-items:center;padding:24px;background:linear-gradient(145deg,#f7fafc,#e8eff5);color:#243444;font-family:Inter,"Microsoft YaHei",sans-serif';
    var style = document.createElement('style');
    style.textContent = 'body>#server-auth-overlay~*{visibility:visible!important}body:has(>#server-auth-overlay)>*:not(#server-auth-overlay){visibility:hidden!important}.server-auth-card{width:min(430px,100%);padding:42px;background:#fff;border:1px solid #dce5ec;border-radius:20px;box-shadow:0 24px 70px rgba(47,69,88,.14)}.server-auth-mark{display:grid;place-items:center;width:48px;height:48px;border-radius:14px;background:#e8f0f7;color:#496a86;font-weight:800;letter-spacing:-1px}.server-auth-kicker{margin:26px 0 8px;color:#7b8d9c;font-size:11px;font-weight:700;letter-spacing:2px}.server-auth-card h1{margin:0;color:#243444;font-size:28px;letter-spacing:-.6px}.server-auth-desc{margin:14px 0 28px;color:#738492;font-size:14px;line-height:1.8}.server-auth-card label{display:block;margin-bottom:9px;color:#465b6d;font-size:13px;font-weight:650}.server-auth-card input{box-sizing:border-box;width:100%;height:48px;padding:0 14px;border:1px solid #cfdbe5;border-radius:10px;outline:none;background:#fbfdff;color:#243444;font-size:15px}.server-auth-card input:focus{border-color:#7e9bb3;box-shadow:0 0 0 3px rgba(105,139,166,.12)}.server-auth-note{min-height:22px;margin:9px 0;color:#a34848!important;font-size:13px}.server-auth-card button{width:100%;height:48px;border:0;border-radius:10px;background:#496a86;color:#fff;font-size:15px;font-weight:650;cursor:pointer}.server-auth-card button:hover{background:#3d5d78}.server-auth-card button:disabled{opacity:.6;cursor:wait}.server-auth-foot{margin:24px 0 0;color:#93a2ae;font-size:11px;text-align:center}@media(max-width:480px){.server-auth-card{padding:28px}}';
    document.head.appendChild(style);
    document.body.appendChild(overlay);
    document.body.style.overflow = 'hidden';
    document.getElementById('server-auth-form').addEventListener('submit', submit);
    document.getElementById('server-auth-token').focus();
  }

  async function submit(event) {
    event.preventDefault();
    var input = document.getElementById('server-auth-token');
    var button = document.getElementById('server-auth-submit');
    var note = document.getElementById('server-auth-note');
    button.disabled = true;
    button.textContent = '正在验证…';
    note.textContent = '';
    try {
      var response = await fetch('/api/auth', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token: input.value})});
      var data = await response.json().catch(function () { return {}; });
      if (!response.ok) throw new Error(data.detail || '登录失败');
      input.value = '';
      authenticated = true;
      overlay.remove();
      overlay = null;
      document.body.style.overflow = '';
      if (!started && window.__agentTeamStart) {
        started = true;
        await window.__agentTeamStart();
      }
    } catch (error) {
      note.textContent = error.message || '无法连接服务器';
    } finally {
      if (button.isConnected) {
        button.disabled = false;
        button.textContent = '安全登录';
      }
    }
  }

  window.startServerAuth = async function (start) {
    window.__agentTeamStart = start;
    var originalFetch = window.fetch.bind(window);
    window.fetch = async function (resource, options) {
      var response = await originalFetch(resource, options);
      var url = typeof resource === 'string' ? resource : (resource && resource.url) || '';
      if (response.status === 401 && url.indexOf('/api/auth') !== 0) {
        mount(authenticated ? '登录已过期，请重新登录。' : '');
      }
      return response;
    };
    try {
      var response = await originalFetch('/api/auth/status', {credentials: 'same-origin', cache: 'no-store'});
      var data = await response.json().catch(function () { return {}; });
      if (data.server_mode && !data.authenticated) {
        authenticated = false;
        mount('');
        return;
      }
      authenticated = !data.server_mode || Boolean(data.authenticated);
      started = true;
      await start();
    } catch (error) {
      started = true;
      await start();
    }
  };
})();
