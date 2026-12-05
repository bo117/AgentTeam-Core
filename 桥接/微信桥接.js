#!/usr/bin/env node
/**
 * wechaty sidecar —— 把 Node 侧的 wechaty 桥接成一条本地 WebSocket。
 *
 * 协议（JSON，行无关）
 *   Node -> Python : {type:"message", from, fromName, text, msgType, room}
 *                    {type:"qrcode",  url}
 *                    {type:"status",  message}
 *                    {type:"error",   message}
 *   Python -> Node : {type:"send", to, text, files[]}
 *
 * 环境变量 PY_CFG（JSON 字符串）：{puppet, token, host, port}
 *
 * 启动方式：由 Python 侧自动拉起，一般不用手动跑。
 * 手动调试：node sidecar/wechaty_bridge.js
 */

'use strict';

const path = require('path');

function loadCfg() {
  const raw = process.env.PY_CFG || '{}';
  try {
    const c = JSON.parse(raw);
    return {
      puppet: c.puppet || 'wechaty-puppet-wechat4u',
      token: c.token || '',
      host: c.host || '127.0.0.1',
      port: Number(c.port) || 8789,
    };
  } catch (e) {
    console.error('[bridge] PY_CFG 解析失败，使用默认值');
    return { puppet: 'wechaty-puppet-wechat4u', token: '', host: '127.0.0.1', port: 8789 };
  }
}

const CFG = loadCfg();

// ------------------------------------------------------------------ 依赖检查

let WebSocketServer, WechatyBuilder;

try {
  ({ WebSocketServer } = require('ws'));
} catch (e) {
  console.error(
    '[bridge] 缺少依赖 ws。请执行：\n' +
    '    npm install -g ws\n' +
    '或在项目根目录：npm init -y && npm install ws'
  );
  process.exit(2);
}

try {
  ({ WechatyBuilder } = require('wechaty'));
} catch (e) {
  console.error(
    '[bridge] 缺少 wechaty。请执行：\n' +
    '    npm install -g wechaty wechaty-puppet-wechat4u\n' +
    '（wechat4u 是免费 puppet，走网页协议，多数新账号登不上；\n' +
    '  付费 puppet 如 padlocal 需要配置 token）'
  );
  process.exit(3);
}

// ------------------------------------------------------------------ WS 服务

const clients = new Set();

const wss = new WebSocketServer({ host: CFG.host, port: CFG.port }, () => {
  console.log(`[bridge] WebSocket 已监听 ws://${CFG.host}:${CFG.port}`);
});

wss.on('connection', (ws) => {
  clients.add(ws);
  console.log(`[bridge] Python 侧已连接（当前 ${clients.size} 个）`);
  send(ws, { type: 'status', message: 'bridge connected' });

  ws.on('message', async (buf) => {
    let msg;
    try {
      msg = JSON.parse(buf.toString('utf8'));
    } catch (e) {
      return;
    }
    if (msg.type === 'send') {
      await handleSend(msg);
    }
  });

  ws.on('close', () => {
    clients.delete(ws);
    console.log(`[bridge] 连接断开（剩余 ${clients.size} 个）`);
  });

  ws.on('error', (e) => console.error('[bridge] ws 错误：', e.message));
});

function send(ws, obj) {
  try {
    if (ws.readyState === 1) ws.send(JSON.stringify(obj));
  } catch (e) { /* 忽略单个连接的错误 */ }
}

function broadcast(obj) {
  for (const ws of clients) send(ws, obj);
}

// ------------------------------------------------------------------ wechaty

let bot = null;

function buildPuppetOptions() {
  const opts = {};
  if (CFG.token) {
    opts.token = CFG.token;
  }
  return opts;
}

try {
  const builder = WechatyBuilder;
  bot = builder.build({
    name: 'wda-bridge',
    puppet: CFG.puppet,
    puppetOptions: buildPuppetOptions(),
  });
} catch (e) {
  console.error('[bridge] 创建 wechaty 实例失败：', e.message);
  broadcast({ type: 'error', message: `wechaty 初始化失败：${e.message}` });
  process.exit(4);
}

bot.on('scan', (qrcode, status) => {
  const url = `https://wechaty.js.org/qrcode/${encodeURIComponent(qrcode)}`;
  console.log('='.repeat(56));
  console.log('请用微信扫描下面的二维码登录：');
  console.log(url);
  console.log('='.repeat(56));
  broadcast({ type: 'qrcode', url, status: String(status) });
});

bot.on('login', (user) => {
  console.log(`[bridge] 已登录：${user.name()}`);
  broadcast({ type: 'status', message: `logged in as ${user.name()}` });
});

bot.on('logout', (user, reason) => {
  console.log(`[bridge] 已登出：${reason || '未知原因'}`);
  broadcast({ type: 'status', message: `logged out: ${reason || ''}` });
});

bot.on('error', (e) => {
  console.error('[bridge] 错误：', e.message);
  broadcast({ type: 'error', message: e.message });
});

bot.on('message', async (message) => {
  try {
    if (message.self()) return;

    const room = message.room();
    let text = message.text();
    const type = message.type();

    // 只转发文本；其他类型给出占位提示，避免用户以为消息丢了
    const TYPE = { 7: '文本', 6: '图片', 5: '表情', 8: '语音', 14: '文件', 15: '视频' };
    if (type !== bot.Message.Type.Text) {
      text = text || `[${TYPE[type] || '非文本消息'}]`;
    }

    const talker = message.talker();
    const fromName = talker ? talker.name() : '未知';
    const fromId = talker ? talker.id : 'unknown';

    console.log(`[bridge] 收到 ${fromName}：${String(text).slice(0, 60)}`);

    broadcast({
      type: 'message',
      from: room ? room.id : fromId,
      fromName: room ? await room.topic() : fromName,
      text: String(text),
      msgType: TYPE[type] || 'text',
      room: room ? room.id : '',
    });
  } catch (e) {
    console.error('[bridge] 处理消息失败：', e.message);
  }
});

// ------------------------------------------------------------------ 出站

async function handleSend(msg) {
  if (!bot || !bot.isLoggedIn) {
    console.error('[bridge] 尚未登录，无法发送');
    return;
  }

  try {
    const contact = await bot.Contact.find({ id: msg.to });
    const room = await bot.Room.find({ id: msg.to });
    const target = contact || room;

    if (!target) {
      console.error(`[bridge] 找不到会话 ${msg.to}`);
      broadcast({ type: 'error', message: `找不到会话 ${msg.to}` });
      return;
    }

    if (msg.text) {
      // 长文本分条，微信单条太长体验差
      const LIMIT = 1500;
      const text = String(msg.text);
      for (let i = 0; i < text.length; i += LIMIT) {
        await target.say(text.slice(i, i + LIMIT));
        await new Promise((r) => setTimeout(r, 350));
      }
    }

    for (const f of msg.files || []) {
      try {
        const abs = path.isAbsolute(f) ? f : path.resolve(process.cwd(), f);
        const fileBox = require('file-box').FileBox.fromFile(abs);
        await target.say(fileBox);
        await new Promise((r) => setTimeout(r, 600));
      } catch (e) {
        console.error(`[bridge] 发送文件失败 ${f}：${e.message}`);
      }
    }
  } catch (e) {
    console.error('[bridge] 发送失败：', e.message);
    broadcast({ type: 'error', message: `发送失败：${e.message}` });
  }
}

// ------------------------------------------------------------------ 启动

console.log(`[bridge] puppet = ${CFG.puppet}${CFG.token ? '（含 token）' : '（无 token）'}`);

bot.start()
  .then(() => console.log('[bridge] wechaty 已启动'))
  .catch((e) => {
    console.error('[bridge] wechaty 启动失败：', e.message);
    broadcast({ type: 'error', message: `启动失败：${e.message}` });
  });

process.on('SIGTERM', async () => {
  console.log('[bridge] 收到 SIGTERM，正在停止…');
  try { await bot.stop(); } catch (e) { /* 忽略 */ }
  process.exit(0);
});
