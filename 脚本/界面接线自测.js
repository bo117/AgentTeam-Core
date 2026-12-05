#!/usr/bin/env node
'use strict';
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'wda', 'web', 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(root, 'wda', 'app.py'), 'utf8');
const ws = fs.readFileSync(path.join(root, 'wda', 'adapters', 'local_ws.py'), 'utf8');
const security = fs.readFileSync(path.join(root, 'wda', 'security.py'), 'utf8');
function ok(name, value) { if (!value) throw new Error('FAIL ' + name); console.log('PASS ' + name); }
new Function((html.match(/<script>([\s\S]*?)<\/script>/) || [,''])[1]);
ok('前端脚本语法', true);
ok('operation 事件分支', html.includes("m.type === 'operation'"));
// 2026-10-15 起分组归并交给 RENDER-CORE 的 mergeSteps（单一渲染入口），
// operation 分支只负责把事件转发进 onProgress —— 断言跟着现行为走。
// （旧断言查的 `m.reply_to || op.operation_id` 在那轮改版就已删除，
//   这条红了一个版本没人看 —— 「一条永远失败的测试等于没有测试」。）
ok('operation 事件转发进统一进度入口',
  html.includes("onProgress({ kind: 'note', id: op.seq, text: op.step || m.text || '' })"));
ok('最多 300 条过程',
  // 旧版在 DOM 层裁（operation-card 时代）；现在裁数据层的 pendingSteps
  html.includes('pendingSteps.length > 300'));
ok('确认按钮使用结构化 meta', html.includes('meta.coding_confirmation'));
ok('发送确认编号', html.includes("确认执行 ' + confirmation.confirmation_id"));
ok('控制指示器更新 label', html.includes("what.textContent = '正在操控你的电脑"));
ok('本地发送 operation 事件', ws.includes('payload["type"] == "operation"'));
ok('确认校验 operation_id', app.includes('operation_id=pending.operation_id') && security.includes('pending.operation_id != operation_id'));
ok('过期/取消释放 coding', app.includes('_cancel_coding(coding, msg.session_key)'));
console.log('界面接线自测通过');
