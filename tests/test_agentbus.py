"""Run from source with Python 3.12+: unittest discover -s tests -p test_agentbus.py."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wda import agentbus, enterprise
from wda.webapp import MiniApp


class AgentBusTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        patches = [patch.object(agentbus, 'DATA_DIR', Path(root.name)), patch.object(agentbus, 'time')]
        for mock in patches:
            mock.start()
            self.addCleanup(mock.stop)
        self.now = 1_800_000_000
        agentbus.time.time.side_effect = lambda: self.now
        self.group = agentbus.host('owner', 'create', {'title':'发布评审', 'topic':'核对交付项'})['group']['id']

    def host(self, action, **values):
        return agentbus.host('owner', action, {'group_id': self.group, **values})

    def invite(self, name):
        result = self.host('invite', name=name, platform='兼容客户端')
        return result['token'], next(a['id'] for a in result['group']['members'].values() if a['name'] == name)

    @staticmethod
    def poll(token):
        return agentbus.worker(token, 'poll', {})['task']

    @staticmethod
    def reply(token, task, text):
        return agentbus.worker(token, 'reply', {'task_id':task['task_id'], 'receipt':task['receipt'], 'text':text})

    def test_handoff_and_approval(self):
        a, aid = self.invite('分析'); b, bid = self.invite('复核'); c, cid = self.invite('负责人')
        self.host('configure', approval=True, steps=[{'name':'分析复核','agents':[aid,bid]}, {'name':'交付','agents':[cid]}])
        self.host('start')
        with self.assertRaises(LookupError):
            agentbus.host('other-owner', 'detail', {'group_id': self.group})
        self.assertIsNone(self.poll(c))
        ta, tb = self.poll(a), self.poll(b)
        with self.assertRaises(LookupError):
            self.reply(b, ta, '不是本人的任务')
        self.reply(a, ta, '分析产物'); self.assertIsNone(self.poll(c))
        self.reply(b, tb, '复核产物')
        tc = self.poll(c)
        self.assertIn('分析产物', tc['prompt']); self.assertIn('复核产物', tc['prompt'])
        self.assertEqual(self.reply(c, tc, '最终交付')['status'], 'waiting_approval')
        self.assertIsNone(self.poll(c))
        self.assertEqual(self.host('approve', approved=True)['group']['result'], '最终交付')
        self.assertEqual(self.reply(c, tc, '最终交付')['status'], 'complete')
        self.assertEqual(len(self.host('detail')['group']['messages']), 3)
        self.assertIsNone(self.poll(a)); self.assertIsNone(self.poll(b)); self.assertIsNone(self.poll(c))

    def start_one(self, **values):
        token, aid = self.invite('负责人')
        self.host('configure', steps=[{'name':'交付','agents':[aid]}], **values)
        self.host('start')
        return token, aid

    def test_concurrency(self):
        token, _ = self.start_one()
        with ThreadPoolExecutor(max_workers=20) as pool:
            jobs = list(pool.map(lambda _: self.poll(token), range(40)))
            leased = [job for job in jobs if job]
            self.assertEqual(len(leased), 1)
            replies = list(pool.map(lambda _: self.reply(token, leased[0], '完成'), range(40)))
        self.assertTrue(all(r['status'] == 'complete' and r['accepted'] for r in replies))
        self.assertEqual(len(self.host('detail')['group']['messages']), 1)

    def test_timeout(self):
        token, _ = self.start_one(timeout_minutes=1)
        task = self.poll(token); self.now += 61
        self.assertFalse(self.reply(token, task, '超时提交')['accepted'])
        self.assertIsNone(self.poll(token))
        self.assertEqual(self.host('detail')['group']['end_reason'], 'timeout')

    def test_retry_limit(self):
        token, _ = self.start_one()
        first = self.poll(token); self.now += agentbus.LEASE + 1
        second = self.poll(token)
        self.assertNotEqual(first['receipt'], second['receipt'])
        with self.assertRaises(ValueError):
            self.reply(token, first, '旧结果')
        self.now += agentbus.LEASE + 1
        self.assertIsNone(self.poll(token))
        self.assertEqual(self.host('detail')['group']['end_reason'], 'retry_limit')

    def test_revoked_and_invalid_flow(self):
        a, aid = self.invite('分析'); b, bid = self.invite('复核')
        with self.assertRaises(ValueError):
            self.host('configure', steps=[{'name':'交付','agents':[aid,bid]}])
        self.host('configure', steps=[{'name':'交付','agents':[aid]}]); self.host('start'); self.poll(a)
        self.assertEqual(self.host('revoke', agent_id=aid)['group']['end_reason'], 'incomplete_step')
        with self.assertRaises(PermissionError):
            self.poll(a)
        self.assertIsNone(self.poll(b))

    def test_http(self):
        async def run():
            with patch.dict(os.environ, {'WDA_SERVER_MODE':'1', 'WDA_WEB_TOKEN':'Z' * 40}), patch.object(enterprise, 'enabled', return_value=True):
                app = MiniApp()
                async def post(path, data, headers=(), scheme='https'):
                    sent = []
                    async def send(message):
                        sent.append(message)
                    async def receive():
                        return {'type':'http.request', 'body':json.dumps(data).encode()}
                    await app({'type':'http', 'method':'POST', 'path':path, 'scheme':scheme,
                               'client':('192.0.2.1', 1000), 'headers':[(b'host', b'agentteam.test'), *headers]}, receive, send)
                    return sent[0], json.loads(sent[-1]['body'])
                control = '/api/agentbus/host'; poll = '/api/agentbus/poll'
                self.assertEqual((await post(control, {'action':'list'}))[0]['status'], 401)
                login, _ = await post('/api/auth', {'token':'Z' * 40})
                cookie = dict(login['headers'])[b'set-cookie'].split(b';')[0]
                auth = [(b'cookie',cookie)]
                _, created = await post(control, {'action':'create','title':'群','topic':'测试'}, auth)
                gid = created['group']['id']
                invitation, invited = await post(control, {'action':'invite','group_id':gid,'name':'设备','platform':'Linux'}, auth)
                self.assertEqual(dict(invitation['headers'])[b'cache-control'], b'no-store')
                bearer = [(b'authorization', f"Bearer {invited['token']}".encode())]
                self.assertEqual((await post(poll, {}, bearer, scheme='http'))[0]['status'], 403)
                self.assertEqual((await post(poll, {}, bearer + [(b'origin',b'https://other.test')]))[0]['status'], 403)
                self.assertEqual((await post(poll, {}, bearer))[1]['status'], 'open')
                self.assertEqual((await post(control, {'action':'list'}, bearer))[0]['status'], 401)
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
