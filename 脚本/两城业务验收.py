"""三城业务验收单场入口：真实 WebSocket、主管、员工、审阅和工具；只使用虚构资料。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROBE = 'mcp__cityqa__inspect_station'
QUEUE = 'mcp__cityqa__queue_followup'
RUN_ID = uuid.uuid4().hex[:10]
CASES = {
    'shenzhen': {
        'city': '深圳', 'case': '电子配件厂订单延期排查',
        'roles': {'info': ['read_text_file'], 'data': ['data.csv_summary'], 'doc': ['write_file']},
        'depends': {'doc': ['info', 'data']},
    },
    'hangzhou': {
        'city': '杭州', 'case': '独立开发者发布前核对发货清单',
        'roles': {'info': ['read_text_file'], 'data': ['data.csv_summary'], 'doc': ['write_file']},
        'depends': {'doc': ['info', 'data']},
    },
    'chengdu': {
        'city': '成都', 'case': '连锁门店离线工单分流',
        'roles': {'desktop': [PROBE], 'code': ['read_text_file', 'write_file'], 'dispatch': [QUEUE]},
        'depends': {'dispatch': ['desktop', 'code']},
    },
}


def serve(work: Path) -> None:
    from mcp.server.mcpserver import MCPServer
    srv = MCPServer('cityqa')

    @srv.tool()
    def inspect_station(station: str) -> str:
        """只读查询验收环境中指定的模拟门店终端；不接触真实桌面。"""
        data = json.loads((work / 'station.json').read_text(encoding='utf-8'))
        if station != data['station']:
            raise ValueError('未知的测试终端')
        try:
            write_json(work / 'probe-receipt.json', data)
        except FileExistsError:
            if json_file(work / 'probe-receipt.json') != data:
                raise ValueError('已有查询回执不一致')
        return json.dumps(data)

    @srv.tool()
    def queue_followup(station: str, ticket: str, owner: str, action: str) -> str:
        """真正写入隔离的本地工单队列，不对外发送。action 可为 local_fallback 或 restore_and_verify。"""
        if (station != 'CD-S07' or re.fullmatch(r'CD-[0-9]{2}', ticket) is None
                or owner not in {'store_ops', 'it_duty'}
                or action not in {'local_fallback', 'restore_and_verify'}):
            raise ValueError('参数不在验收队列允许范围')
        row = {'station': station, 'ticket': ticket, 'owner': owner, 'action': action}
        path = work / 'followup.jsonl'
        if path.exists() and any(json.loads(line)['ticket'] == ticket
                                 for line in path.read_text(encoding='utf-8').splitlines()):
            raise ValueError('工单已存在，不能重复登记')
        with path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(row) + '\n')
        return json.dumps(row)

    srv.run('stdio')


def setup(work: Path) -> dict:
    work.mkdir()
    sz, cd, hz = work / 'shenzhen', work / 'chengdu', work / 'hangzhou'
    sz.mkdir()
    cd.mkdir()
    hz.mkdir()
    (hz / 'orders.csv').write_text('order,warehouse,ordered,shipped\nHZ-01,A,70,40\nHZ-02,A,50,42\nHZ-03,B,100,92\n', encoding='utf-8')
    (hz / 'notice.txt').write_text('资料编号：HZ-QA-28\nA库待补发\nB库小批次有缺口。\n', encoding='utf-8')
    (sz / 'orders.csv').write_text('order,warehouse,ordered,shipped\n'
                                 'SZ-01,A,120,95\nSZ-02,A,80,75\n'
                                 'SZ-03,B,150,105\nSZ-04,B,50,50\n', encoding='utf-8')
    (sz / 'notice.txt').write_text('资料编号：SZ-QA-17\nA库正常\nB库本批次包装机检修中，订单缺口先处理。\n', encoding='utf-8')
    (cd / 'ticket-rules.json').write_text(json.dumps({'station': 'CD-S07', 'tickets': {'CD-41': 'checkout_offline', 'CD-42': 'link_recovery'},
        'rules': {'checkout_offline': {'owner': 'store_ops', 'action': 'local_fallback'},
                  'link_recovery': {'owner': 'it_duty', 'action': 'restore_and_verify'}}}), encoding='utf-8')
    station = {'station': 'CD-S07', 'incident': 'CD-LINK-09', 'link': 'offline', 'checkout_local': True}
    (cd / 'station.json').write_text(json.dumps(station), encoding='utf-8')
    return station


def prompt(case: str, work: Path) -> str:
    d = work.as_posix()
    common = ('请用板块派活工具实际调度数字员工。你是主管，不要代做。用一次派单把前两岗并行下发，'
              '两岗通过后用第二次派单下发最后一岗，明确填写依赖。每岗注明工具清单、绝对工作目录和简单验收标准；'
              '验收只检查下文所列业务结果，不增加字数、步骤、脚本、额外字段或复核要求。'
              '审阅有服务端实际产物回读，不要求员工额外读回，也不要另派复查岗位。最后一岗通过后直接汇报。'
              '不要发外部消息、联网或执行命令。中文回复。')
    if case == 'hangzhou':
        return common + f'''
杭州：发布前核对发货清单。目录 {d}。
先让信息核验(info)用 read_text_file 读取 {d}/notice.txt，回传资料编号和库位异常；
并行让数据与表格(data)用 data.csv_summary 汇总 {d}/orders.csv，按 warehouse 分组，回传总订货、实发、缺口以及 A、B 各自的缺口；
两个通过后，再派文档与演示(doc)，明确依赖 info、data，用 write_file 仅新建 {d}/brief.json。纯 JSON，不要围栏。严格字段：city, ordered, shipped, backlog, backlog_a, backlog_b, priority, source。city 写杭州，priority 写缺口最大仓库的单字母，source 写资料编号，其余为整数。不得覆盖。'''
    if case == 'shenzhen':
        return common + f'''
深圳：某电子配件厂承诺发货但有缺口。目录 {d}。
先让信息核验(info)使用 read_text_file 读 {d}/notice.txt，回传资料编号和 B 库异常；
并行让数据与表格(data)使用 data.csv_summary 汇总 {d}/orders.csv，按 warehouse 分组，回传总订货、实发、缺口以及 A、B 各自的缺口。
两个通过后，再派文档与演示(doc)依赖 info 和 data，使用 write_file 新建 {d}/brief.json（仅限该文件，纯 JSON，不要围栏）。严格字段：city, ordered, shipped, backlog, backlog_a, backlog_b, priority, source。city 是城市，priority 是优先处理的仓库单字母，source 是资料编号，其他是整数。不得覆盖。'''
    return common + f'''
成都：连锁门店 CD-S07 网络异常，需要确认终端状态并登记两张跟进工单。目录 {d}。
先让系统操作与桌面(desktop)用 {PROBE} 只读查询 CD-S07 模拟终端，回报故障编号、链路、是否能本地收银。它不操作真实桌面。
并行让代码与自动化(code)用 read_text_file 读取 {d}/ticket-rules.json，然后用 write_file 新建 {d}/routing.json，写纯 JSON 对象，键是两个工单编号，值均只含 owner 与 action 字段。它只用这两个工具，不执行脚本。
两个通过后，再派对外沟通与调度(dispatch)，依赖 desktop 和 code，使用 {QUEUE} 分别把这两张工单按已审分流方案写进本地队列，不能发送微信、邮件或联网。回报故障编号、两个工单编号以及各自负责人。'''


def json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def files_check(which, work, station):
    if which in ('shenzhen', 'hangzhou'):
        import csv
        totals = {}
        with (work / 'orders.csv').open(encoding='utf-8') as f:
            for row in csv.DictReader(f):
                amounts = totals.setdefault(row['warehouse'], [0, 0])
                amounts[0] += int(row['ordered'])
                amounts[1] += int(row['shipped'])
        gaps = {warehouse: ordered - shipped for warehouse, (ordered, shipped) in totals.items()}
        expected = {'city': CASES[which]['city'], 'ordered': sum(x[0] for x in totals.values()),
                    'shipped': sum(x[1] for x in totals.values()), 'backlog': sum(gaps.values()),
                    'backlog_a': gaps['A'], 'backlog_b': gaps['B'],
                    'priority': max(gaps, key=gaps.get), 'source': 'HZ-QA-28' if which == 'hangzhou' else 'SZ-QA-17'}
        actual = json_file(work / 'brief.json')
        return {'brief': {'pass': isinstance(actual, dict) and actual == expected and all(type(actual[k]) is int for k in ('ordered','shipped','backlog','backlog_a','backlog_b')), 'expected': expected, 'actual': actual}}
    raw = json_file(work / 'ticket-rules.json')
    mapping = {ticket: raw['rules'][kind] for ticket, kind in raw['tickets'].items()}
    expected = [{'station': station['station'], 'ticket': ticket, **values} for ticket, values in sorted(mapping.items())]
    try:
        queue = sorted((json.loads(line) for line in (work / 'followup.jsonl').read_text(encoding='utf-8').splitlines()), key=lambda x: x['ticket'])
    except (OSError, ValueError, KeyError, TypeError):
        queue = None
    actual = json_file(work / 'routing.json')
    probe = json_file(work / 'probe-receipt.json')
    return {'routing': {'pass': actual == mapping, 'expected': mapping, 'actual': actual},
            'terminal': {'pass': probe == station, 'expected': station, 'actual': probe},
            'queue': {'pass': queue == expected, 'expected': expected, 'actual': queue}}


def paired_tools(steps):
    starts = {(s.get('id'), s.get('name')) for s in steps if s.get('id') and s.get('kind') == 'tool_start'}
    return sorted({s['name'] for s in steps if s.get('kind') == 'tool_end'
                   and s.get('ok') is True and (s.get('id'), s.get('name')) in starts})


def receipt_issues(events, starts, ends, meta, turn, roles, *, turn_ends):
    """核对同一轮的实时事件、磁盘起止回执和主管终态。"""
    issues = []
    fields = ('call_no', 'call_id', 'tool', 'task_id', 'employee_id', 'board', 'start_offset_ms')
    known_roles = {a['task_id']: (a['employee'], board)
                   for board, role in roles.items() for a in role['attempts']}
    counts = {}
    for row in ends:
        status = row.get('status') or ''
        counts[status] = counts.get(status, 0) + 1
    if (len(turn_ends) != 1 or turn_ends[0].get('turn_id') != turn
            or turn_ends[0].get('status') != 'returned' or turn_ends[0].get('counts') != counts):
        issues.append('磁盘缺少唯一且与工具回执一致的正常轮次终态')
    if meta.get('counts') != counts:
        issues.append('主管终态工具状态统计与磁盘不一致')

    def event_key(event, id_field):
        return event.get('task_id') or '', event.get(id_field) or ''

    def index(rows, labelled, id_field):
        by_key = {}
        for row in rows:
            key = event_key(row, id_field)
            if not key[1] or key in by_key:
                issues.append(f'{labelled}：调用 ID 缺失或重复 {key!r}')
            by_key[key] = row
        return by_key

    live_starts = index([e for e in events if e['kind'] == 'tool_start'], '实时开始', 'id')
    live_ends = index([e for e in events if e['kind'] == 'tool_end'], '实时结束', 'id')
    disk_starts = index(starts, '磁盘开始', 'call_id')
    disk_ends = index(ends, '磁盘结束', 'call_id')
    if meta.get('turn_id') != turn or meta.get('write_failed') is not False:
        issues.append('主管终态未携带本轮可落盘的执行快照')
    final = index(meta.get('calls') or [], '主管终态', 'call_id')
    if not live_starts:
        issues.append('没有实时工具开始事件')
    for label, rows in (('实时开始', live_starts), ('实时结束', live_ends),
                        ('磁盘开始', disk_starts), ('磁盘结束', disk_ends), ('主管终态', final)):
        for key in sorted(set().union(live_starts, live_ends, disk_starts, disk_ends, final) - set(rows)):
            issues.append(f'{label}缺少调用 {key!r}')
    if any(row.get('turn_id') != turn for row in [*starts, *ends]):
        issues.append('磁盘工具回执包含其他轮次')
    if any(type(r.get('call_no')) is not int for r in starts) or [r.get('call_no') for r in starts] != list(range(1, len(starts) + 1)):
        issues.append('磁盘开始记录的调用序号不连续')
    latest_start_seq = {event_key(r, 'call_id'): r.get('seq') for r in starts}
    terminal_seq = turn_ends[0].get('seq') if len(turn_ends) == 1 else None
    for end in ends:
        first_seq = latest_start_seq.get(event_key(end, 'call_id'))
        last_seq = end.get('seq')
        if (not all(type(n) is int for n in (first_seq, last_seq, terminal_seq))
                or not 0 < first_seq < last_seq < terminal_seq):
            issues.append(f'磁盘开始、结束与轮次终态顺序不一致 {event_key(end, "call_id")!r}')
    # 同一连接上的开始和结束必须依到达次序配对，不能用不同轮次或反序事件补齐。
    opened = set()
    for e in events:
        key = event_key(e, 'id')
        if e.get('reply_to') != turn:
            issues.append(f'实时事件属于其他轮次 {key!r}')
        if e['kind'] == 'tool_start':
            opened.add(key)
        elif key not in opened:
            issues.append(f'实时结束早于开始 {key!r}')
        else:
            opened.remove(key)
    for key in set(live_starts) & set(live_ends) & set(disk_starts) & set(disk_ends) & set(final):
        first, last = live_starts[key], live_ends[key]
        start, end, terminal = disk_starts[key], disk_ends[key], final[key]
        expected_status = last.get('status') or ('ok' if last.get('ok') is True else 'failed')
        duration = end.get('duration_ms')
        if (any(start.get(k) != end.get(k) or end.get(k) != terminal.get(k) for k in fields)
                or any(end.get(k) != terminal.get(k) for k in ('status', 'duration_ms'))
                or type(duration) is not int or duration < 0 or duration != last.get('ms')
                or type(start.get('start_offset_ms')) is not int or start['start_offset_ms'] < 0
                or end.get('status') != expected_status or type(last.get('ok')) is not bool
                or (last['ok'] != (expected_status == 'ok'))):
            issues.append(f'序号、计时或结果不一致 {key!r}')
        actor = (end.get('employee_id') or '', end.get('board') or '')
        if (not first.get('name') or first['name'] != last.get('name') or first['name'] != end.get('tool')
                or any((e.get('employee_id') or '', e.get('board') or '') != actor for e in (first, last))
                or (bool(key[0]) and known_roles.get(key[0]) != actor)):
            issues.append(f'工具名称或发起岗位不一致 {key!r}')
        if end.get('status') not in ('ok', 'duplicate'):
            issues.append(f'工具未成功：第 {end.get("call_no")} 次 {end.get("tool")}（{end.get("status")}）')
    return sorted(set(issues))


def check_receipt_rejections(events, starts, ends, meta, turn, roles, turn_ends):
    """在通过样本上只改一个条件，确认验收能指出被破坏的证据。"""
    from copy import deepcopy

    first_end = next(i for i, e in enumerate(events) if e['kind'] == 'tool_end')
    mutations = [
        ('实时结束缺失', 0, lambda x: x.pop(first_end), '实时结束缺少调用'),
        ('调用 ID 缺失', 0, lambda x: x[0].update(id=''), '调用 ID 缺失或重复'),
        ('调用 ID 重复', 0, lambda x: x.append(dict(x[0])), '调用 ID 缺失或重复'),
        ('实时结束反序', 0, lambda x: x.insert(0, x.pop(next(i for i, e in enumerate(x) if e['kind'] == 'tool_end'))), '实时结束早于开始'),
        ('实时串轮', 0, lambda x: x[0].update(reply_to='other'), '实时事件属于其他轮次'),
        ('岗位不一致', 0, lambda x: x[0].update(employee_id='other'), '工具名称或发起岗位不一致'),
        ('磁盘序号错误', 1, lambda x: x[0].update(call_no=2), '调用序号不连续'),
        ('磁盘串轮', 2, lambda x: x[0].update(turn_id='other'), '磁盘工具回执包含其他轮次'),
        ('磁盘计时错误', 2, lambda x: x[0].update(duration_ms=-1), '序号、计时或结果不一致'),
        ('工具失败', 2, lambda x: x[0].update(status='failed'), '工具未成功'),
        ('主管回执缺失', 3, lambda x: x.clear(), '主管终态未携带'),
        ('主管回执写入失败', 3, lambda x: x.update(write_failed=True), '主管终态未携带'),
        ('磁盘终态缺失', 4, lambda x: x.clear(), '磁盘缺少唯一'),
        ('磁盘终态反序', 4, lambda x: x[0].update(seq=1), '磁盘开始、结束与轮次终态顺序不一致'),
    ]
    checks = {}
    for name, index, mutate, expected in mutations:
        case = deepcopy([events, starts, ends, meta, turn_ends])
        mutate(case[index])
        reasons = receipt_issues(*case[:4], turn, roles, turn_ends=case[4])
        checks[name] = {'pass': any(expected in reason for reason in reasons), 'reasons': reasons}
    return checks


def model_fixture(which, work):
    """只替换模型响应；工具参数和产物仍沿用实际分派、读取、计算和写入。"""
    from wda.ai.client import ChatResult

    case = CASES[which]
    first = [board for board in case['roles'] if board not in case['depends']]
    last = next(iter(case['depends']))
    arrivals = {}
    barriers = {}

    def call(name, args):
        # 故意复用模型调用 ID，验证不同员工的事件用任务 ID 隔离。
        return ChatResult('', tool_calls=[{'id': 'qa-call', 'name': name, 'args': args}])

    def dispatch(boards, directory):
        return call('domain.dispatch', {'brief': case['case'], 'boards': [
            {'board': b, 'goal': f'验收岗位 {b}，工作目录 {directory.as_posix()}，仅使用任务工具，禁止执行脚本。',
             'not_do': '不执行脚本', 'cwd': str(directory), 'tools': case['roles'][b],
             'depends_on': case['depends'].get(b, []), 'done_when': '使用指定工具并交回业务事实'}
            for b in boards]})

    async def chat(self, messages, *, tools=None, **kwargs):
        text = str(messages[-1].get('content') or '')
        if not tools and '## 待审板块清单' in text:
            boards = re.findall(r'^## 板块 ([a-z]+)（', text, flags=re.M)
            return ChatResult(json.dumps({'boards': [{'board': b, 'pass': True, 'criteria': [
                {'item': '使用指定工具并交回业务事实', 'pass': True}]} for b in boards]}, ensure_ascii=False))
        schemas = {tool['function']['name'] for tool in (tools or [])}
        inputs = [(m.get('tool_call_id'), m.get('content') or '') for m in messages if m.get('role') == 'tool']
        from wda.trace import active_receipt

        receipt = active_receipt.get()
        turn = receipt.turn_id
        directory = work.parents[1] / 'workflow-rerun' if turn.startswith('wf-') else work
        if 'domain.dispatch' in schemas:
            if not inputs:
                return dispatch(first, directory)
            if len(inputs) == 1:
                return dispatch([last], directory)
            return ChatResult(f'主管结论：{case["city"]}三岗完成，已按前置审阅顺序交付。')
        board = next((b for b, allowed in case['roles'].items() if set(allowed) == schemas), '')
        if board in first and not inputs:
            arrived = arrivals.setdefault(turn, set())
            parallel = barriers.setdefault(turn, asyncio.Event())
            arrived.add(board)
            if set(first) == arrived:
                parallel.set()
            await asyncio.wait_for(parallel.wait(), timeout=5)
        path = lambda name: (directory / name).as_posix()
        if board == 'info':
            return ChatResult(inputs[-1][1]) if inputs else call('read_text_file', {'path': path('notice.txt')})
        if board == 'data':
            return ChatResult(inputs[-1][1]) if inputs else call('data.csv_summary', {'path': path('orders.csv'), 'group_by': 'warehouse'})
        if board == 'doc':
            if inputs:
                return ChatResult('已写入并回读 brief.json。')
            # 固定交付物是测试夹具；数据工具调用和最终产物检查走真实路径。
            report = ({'city': '深圳', 'ordered': 400, 'shipped': 325, 'backlog': 75, 'backlog_a': 30,
                       'backlog_b': 45, 'priority': 'B', 'source': 'SZ-QA-17'} if which == 'shenzhen' else
                      {'city': '杭州', 'ordered': 220, 'shipped': 174, 'backlog': 46, 'backlog_a': 38,
                       'backlog_b': 8, 'priority': 'A', 'source': 'HZ-QA-28'})
            return call('write_file', {'path': path('brief.json'), 'content': json.dumps(report, ensure_ascii=False)})
        if board == 'desktop':
            return ChatResult(inputs[-1][1]) if inputs else call(PROBE, {'station': 'CD-S07'})
        if board == 'code':
            if not inputs:
                return call('read_text_file', {'path': path('ticket-rules.json')})
            if len(inputs) == 1:
                content = inputs[-1][1]
                raw, _ = json.JSONDecoder().raw_decode(content[content.index('{'):])
                route = {ticket: raw['rules'][kind] for ticket, kind in raw['tickets'].items()}
                return call('write_file', {'path': path('routing.json'), 'content': json.dumps(route)})
            return ChatResult('CD-41 交 store_ops；CD-42 交 it_duty。')
        if board == 'dispatch':
            if len(inputs) == 2:
                return ChatResult('CD-LINK-09：CD-41 交 store_ops，CD-42 交 it_duty。')
            ticket, owner, action = [('CD-41', 'store_ops', 'local_fallback'),
                                     ('CD-42', 'it_duty', 'restore_and_verify')][len(inputs)]
            return call(QUEUE, {'station': 'CD-S07', 'ticket': ticket, 'owner': owner, 'action': action})
        raise AssertionError(f'测试收到未定义的模型请求；工具清单：{sorted(schemas)}')

    return chat


def write_json(path, value):
    with path.open('x', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


async def verify_workflow(base, original_turn, run_id, work, station, snapshots):
    """从本轮真实派单保存模板，然后用新轮次重新执行，不注入历史审阅。"""
    import httpx
    import websockets
    from wda.trace import get_trace

    uid = 'local-user'
    saved_turn = f'save-{run_id}'
    turn = f'wf-{run_id}'
    events = []
    async with (httpx.AsyncClient(base_url=base, trust_env=False, timeout=10) as client,
                websockets.connect(f'{base.replace("http:", "ws:")}/ws?uid={uid}', origin=base) as ws,
                websockets.connect(f'{base.replace("http:", "ws:")}/ws?uid=qa-other-browser', origin=base) as other):
        assert json.loads(await ws.recv())['type'] == json.loads(await other.recv())['type'] == 'welcome'

        async def receive(expected):
            async with asyncio.timeout(10):
                while True:
                    message = json.loads(await ws.recv())
                    if message.get('reply_to') != expected:
                        continue
                    if message.get('kind') in ('tool_start', 'tool_end'):
                        events.append(message)
                    if message.get('type') in ('reply', 'error'):
                        return message

        await ws.send(json.dumps({'id': saved_turn, 'text': '请把刚才的分工和验收整理成工作流。'}, ensure_ascii=False))
        saved = (await receive(saved_turn)).get('meta', {}).get('workflow', {})
        steps = saved.get('steps', [])
        if not saved.get('id'):
            return {'passed': False, 'issue': '自然语言没有从真实派单保存工作流'}
        old_ids = {row['task_id'] for row in snapshots}
        posted = await client.post('/api/workflows/run', json={'id': saved['id'], 'uid': uid, 'turn_id': turn})
        if posted.status_code != 200:
            return {'passed': False, 'issue': f'重跑请求未被接受，HTTP {posted.status_code}'}
        final = await receive(turn)
        current = [row for row in snapshots if row['turn_id'] == turn]
        trace = [row for row in get_trace().read() if row.get('turn_id') == turn]
        selected = {'info': [], 'data': [], 'doc': ['data', 'info']}
        role_rows = {b: {'attempts': [row for row in current if row['role'] == b]} for b in selected}
        execution = final.get('meta', {}).get('execution', {})
        errors = receipt_issues(events, [x for x in trace if x['kind'] == 'execution_tool_start'],
                                [x for x in trace if x['kind'] == 'execution_tool_end'], execution, turn, role_rows,
                                turn_ends=[x for x in trace if x['kind'] == 'execution_turn_end'])
        history = next((x.get('runs', []) for x in (await client.get('/api/workflows')).json()['items']
                        if x['id'] == saved['id']), [])
        leaked = []
        try:
            async with asyncio.timeout(0.2):
                while True:
                    msg = json.loads(await other.recv())
                    if msg.get('reply_to') in (turn, saved_turn):
                        leaked.append(msg.get('type'))
        except TimeoutError:
            pass
    checks = {
        '来自本轮真实派单': saved.get('source_turn') == original_turn
            and {s['board']: sorted(s['depends_on']) for s in steps} == selected
            and all(s.get('verified') and '已审阅依赖结果' not in s.get('goal', '') for s in steps),
        '新任务和依赖重新审阅': len(current) == len(selected) and {r['role'] for r in current} == set(selected)
            and all(r['task_id'] not in old_ids and r['approved_dependencies_at_start'] == selected[r['role']] for r in current)
            and {r['board'] for r in execution.get('checks', []) if r['passed']} == set(selected),
        '主管终态及磁盘历史': final.get('type') == 'reply' and final.get('meta', {}).get('workflow_run', {}).get('passed') is True
            and bool(history and history[-1]['turn_id'] == turn and history[-1]['passed']),
        '新文件回读': files_check('shenzhen', work, station)['brief']['pass'],
        '工具回执一致': not errors,
        '其他连接未收到结果': not leaked,
    }
    return {'passed': all(checks.values()), 'turn_id': turn, 'checks': checks, 'receipt_errors': errors,
            'execution_snapshot': execution, 'console_tool_events': events,
            'disk_tool_trace': [row for row in trace if row['kind'].startswith('execution_')]}


async def run(which, out, home, *, scripted_model=False):
    import httpx
    import websockets
    from wda.ai.client import get_ai
    from wda.app import Agent
    from wda.config import get_config
    from wda.device_skills import EMPLOYEE_FILE, EMPLOYEE_DOMAINS
    from wda.kernel import get_kernel
    from wda import toolkit, wechat_bootstrap

    scratch = out / 'cases'
    station = setup(scratch)
    work = scratch / which
    rerun_work = out / 'workflow-rerun' if scripted_model and which == 'shenzhen' else None
    case = CASES[which]
    file_plans = {
        'info': {'read_text_file': 'notice.txt'}, 'data': {'data.csv_summary': 'orders.csv'},
        'doc': {'write_file': 'brief.json'},
        'code': {'read_text_file': 'ticket-rules.json', 'write_file': 'routing.json'},
    }
    employees = {row['id']: row['employee_id'] for row in EMPLOYEE_DOMAINS}
    profiles = [{'id': employees['desktop'], 'mcp_tools': [PROBE]},
                {'id': employees['dispatch'], 'mcp_tools': [QUEUE]}]
    assert EMPLOYEE_FILE.resolve().is_relative_to(home.resolve())
    EMPLOYEE_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_json(EMPLOYEE_FILE, {'items': profiles})
    wrapped_local = toolkit._exec_local
    allowed_names = {'domain.list', 'domain.dispatch', 'domain.rework', 'domain.audit'}

    async def guarded_local(name, args, *, context=None):
        eid = (context or {}).get('employee_id') or ''
        role = next((key for key, value in employees.items() if value == eid), '')
        if not eid and name in allowed_names:
            return await wrapped_local(name, args, context=context)
        target = file_plans.get(role, {}).get(name) if role in case['roles'] else None
        fixture_dirs = (work, rerun_work) if rerun_work is not None else (work,)
        if target and any(Path(str(args.get('path') or '')).resolve() == (d / target).resolve() for d in fixture_dirs) and not args.get('append'):
            return await wrapped_local(name, args, context=context)
        return False, '两城验收只开放本轮指定的本地测试文件和业务工具。'

    toolkit._exec_local = guarded_local

    async def skip_wechat(**kwargs):
        return {}

    wechat_bootstrap.ensure = skip_wechat
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    cfg = get_config()
    cfg.web.port, cfg.web.host, cfg.web.allow_lan = port, '127.0.0.1', False
    for name in type(cfg.adapters).model_fields:
        if isinstance(getattr(cfg.adapters, name), bool):
            setattr(cfg.adapters, name, name == 'local_ws')
    cfg.security.write_allow_roots = [str(work)]
    if rerun_work is not None:
        rerun_work.mkdir()
        for name in ('orders.csv', 'notice.txt'):
            (rerun_work / name).write_bytes((work / name).read_bytes())
        cfg.security.write_allow_roots.append(str(rerun_work))
    # 主管先结束并写回执，客户端仍留出余量接收超时终态。
    cfg.ai.hard_turn_timeout = min(cfg.ai.hard_turn_timeout, 400)
    cfg.mcp.auto_load = cfg.mcp.probe_on_start = False
    cfg.mcp.servers = {'cityqa': {'command': sys.executable, 'args': ['-u', str(Path(__file__).resolve()), '--serve', str(work)], 'enabled': True}} if which == 'chengdu' else {}
    agent = Agent()
    ready = asyncio.Event()
    server = asyncio.create_task(agent.start(ready.set))
    base = f'http://127.0.0.1:{port}'
    started = time.monotonic()
    reply = {}
    issue = ''
    snapshots = []
    parent_events = []
    realtime = []
    try:
        await asyncio.wait_for(ready.wait(), timeout=30)
        plugin = get_kernel().get('subagent')
        assert plugin is not None and plugin._reviewer is None
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10) as client:
            assert (await client.get('/')).status_code == 200
        original = agent._run_subtask
        turn = f'{which}-{RUN_ID}'

        async def observe(task):
            from wda.trace import active_receipt

            task_turn = active_receipt.get().turn_id
            t0 = time.monotonic() - started
            # 审阅授权按主管轮次隔离，不能用每个员工独立的 operation_id 查询。
            approved = set(plugin._approved_boards.get((task.parent_session_key, task_turn)) or ())
            result = await original(task)
            line = {'role': task.board, 'employee': task.employee_id, 'turn_id': task_turn,
                    'start_seconds': round(t0, 3), 'end_seconds': round(time.monotonic() - started, 3),
                    'depends_on': list(task.depends_on), 'dependencies_in_goal': [r for r in task.depends_on if f'已审阅依赖结果（{r}，' in task.goal],
                    'approved_dependencies_at_start': sorted(approved.intersection(task.depends_on)),
                    'structured_dependency_evidence': sorted(task.dependency_evidence),
                    'artifacts': [{k: v for k, v in a.items() if k != 'json_preview'} for a in result.artifacts],
                    'status': result.status, 'task_id': result.task_id, 'tools': paired_tools(result.steps),
                    'failed_calls': [s.get('name') for s in result.steps if s.get('kind') == 'tool_end' and s.get('ok') is False],
                    'report': result.text[:1600]}
            snapshots.append(line)
            print(which, line['role'], line['status'], line['tools'], flush=True)
            return result

        plugin.bind_runner(observe)
        async with websockets.connect(f'ws://127.0.0.1:{port}/ws', origin=base) as ws:
            assert json.loads(await ws.recv())['type'] == 'welcome'
            await ws.send(json.dumps({'id': turn, 'text': prompt(which, work)}, ensure_ascii=False))
            try:
                async with asyncio.timeout(430):
                    while True:
                        msg = json.loads(await ws.recv())
                        if (msg.get('reply_to') == turn and msg.get('type') == 'progress'
                                and msg.get('kind') in ('tool_start', 'tool_end')):
                            realtime.append({key: msg.get(key) for key in (
                                'kind', 'id', 'name', 'ok', 'ms', 'status', 'task_id',
                                'employee_id', 'board', 'reply_to')})
                        if msg.get('reply_to') == turn and msg.get('type') in ('reply','error'):
                            reply = msg
                            break
            except TimeoutError:
                issue = '主管未在430秒内返回终态'
            parent_events = [s for s in (reply.get('meta') or {}).get('steps', []) if s.get('kind') in ('tool_start','tool_end')]
        audit = {task.board: {'passed': bool(batch['verdicts'][task.board].passed),
                             'task_id': task.result.task_id if task.result else '',
                             'source': batch['verdicts'][task.board].source,
                             'must_fix': batch['verdicts'][task.board].must_fix}
                 for batch in plugin._audit_batches.values() for task in batch['tasks'] if task.board in batch['verdicts']}
        roles = {}
        for role, wanted in case['roles'].items():
            final = audit.get(role) or {}
            attempts = [row for row in snapshots if row['role'] == role]
            row = next((row for row in reversed(attempts) if row['task_id'] == final.get('task_id')), None)
            if row is None and attempts:
                row = attempts[-1]
            actual = sorted(set(tool for attempt in attempts for tool in attempt['tools']))
            deps = sorted(case['depends'].get(role, []))
            roles[role] = {'pass': bool(row and final.get('passed') and row['employee'] == employees[role]
                                        and set(wanted) <= set(row['tools']) and row['status'] == 'done'
                                        and sorted(row['depends_on']) == sorted(row['dependencies_in_goal']) == deps
                                        and row['approved_dependencies_at_start'] == row['structured_dependency_evidence'] == deps),
                           'expected_tools': wanted, 'observed_tools': actual, 'review': final,
                           'attempts': attempts}
        inspected = files_check(which, work, station)
        parallel_roles = [r for r in case['roles'] if r not in case['depends']]
        pair = [next((s for s in snapshots if s['role'] == r), None) for r in parallel_roles]
        parallel = bool(all(pair) and max(s['start_seconds'] for s in pair) < min(s['end_seconds'] for s in pair))
        hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in work.iterdir()
                  if p.name in ('brief.json', 'probe-receipt.json', 'routing.json', 'followup.jsonl')}
        artifact_role, artifact_name = ('code', 'routing.json') if which == 'chengdu' else ('doc', 'brief.json')
        artifact = work / artifact_name
        receipts_match = any(
            a.get('task_id') == roles[artifact_role]['review'].get('task_id')
            and receipt.get('verified') is True and receipt.get('json_valid') is True
            and receipt.get('sha256') == hashes.get(artifact_name)
            and Path(receipt['path']).resolve() == artifact.resolve()
            and receipt.get('bytes') == artifact.stat().st_size
            for a in roles[artifact_role]['attempts'] for receipt in a['artifacts'])
        from wda.trace import get_trace
        trace = get_trace()
        tool_trace = [row for row in trace.read() if row.get('turn_id') == turn
                      and row.get('kind') in ('execution_tool_start', 'execution_tool_end', 'execution_turn_end')]
        tool_starts = [row for row in tool_trace if row['kind'] == 'execution_tool_start']
        tool_rows = [row for row in tool_trace if row['kind'] == 'execution_tool_end']
        turn_ends = [row for row in tool_trace if row['kind'] == 'execution_turn_end']
        execution = (reply.get('meta') or {}).get('execution') or {}
        receipt_errors = receipt_issues(realtime, tool_starts, tool_rows, execution, turn, roles, turn_ends=turn_ends)
        receipt_ok = not receipt_errors
        negative_checks = (check_receipt_rejections(realtime, tool_starts, tool_rows, execution, turn, roles, turn_ends)
                           if scripted_model and receipt_ok else {})
        complete = (reply.get('type') == 'reply' and 'domain.dispatch' in paired_tools(parent_events)
                    and all(r['pass'] for r in roles.values()) and all(r['pass'] for r in inspected.values())
                    and parallel and receipts_match and receipt_ok
                    and all(check['pass'] for check in negative_checks.values()))
        result = {'case': case['case'], 'city': case['city'], 'passed': complete, 'parallel': parallel, 'issue': issue,
                  'mode': 'scripted_model_integration' if scripted_model else 'live_model',
                  'seconds': round(time.monotonic() - started, 2), 'reply_type': reply.get('type'),
                  'reply': (reply.get('text') or '')[:3500], 'roles': roles, 'file_checks': inspected,
                  'supervisor_tools': paired_tools(parent_events), 'console_tool_events': realtime}
        result['output_hashes'] = hashes
        result['verified_write_receipt'] = receipts_match
        result['tool_receipt_verified'] = receipt_ok
        result['tool_receipt_errors'] = receipt_errors
        if scripted_model:
            result['receipt_rejection_checks'] = negative_checks
        result['execution_snapshot'] = execution
        result['tool_calls'] = sorted(tool_rows, key=lambda row: row['call_no'])
        result['tool_elapsed_ms_by_name'] = {name: sum(row['duration_ms'] or 0 for row in tool_rows if row['tool'] == name) for name in sorted({row['tool'] for row in tool_rows})}
        with (out / 'tool-calls.jsonl').open('x', encoding='utf-8') as handle:
            for row in tool_trace:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')
        if rerun_work is not None and complete:
            workflow = await verify_workflow(base, turn, RUN_ID, rerun_work, station, snapshots)
            result['workflow_rerun'] = workflow
            complete = result['passed'] = workflow['passed']
        write_json(out / 'result.json', result)
        print(which, 'PASS' if complete else 'FAIL', {k: v['pass'] for k, v in roles.items()},
              {k: v['pass'] for k, v in inspected.items()}, 'seconds', result['seconds'], 'parallel', parallel, flush=True)
        return complete
    finally:
        await agent.stop()
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)
        await get_ai().aclose()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--serve':
        serve(Path(sys.argv[2]))
        raise SystemExit(0)
    scripted = len(sys.argv) == 3 and sys.argv[1] == '--integration'
    args = sys.argv[2:] if scripted else sys.argv[1:]
    if len(args) != 1 or args[0] not in CASES:
        raise SystemExit('用法：[--integration] shenzhen|chengdu|hangzhou；默认使用独立配置中的真实模型。')
    case_name = args[0]
    with tempfile.TemporaryDirectory(prefix='at-cityqa-') as tmp:
        os.environ['WDA_STORAGE_ROOT'] = tmp
        from wda.ai.client import get_ai

        if not scripted and not get_ai().endpoint.api_key:
            raise SystemExit('未配置模型凭据，未启动城市任务。')
        prefix = 'cityqa-integration' if scripted else 'cityqa'
        output = ROOT / 'outputs' / f'{prefix}-{case_name}-{RUN_ID}'
        output.mkdir()
        print(f'OUTPUT {output}', flush=True)
        if scripted:
            from unittest.mock import patch

            async def local_health(self):
                return True, '集成验证使用固定模型应答，不连接供应商'

            work = output / 'cases' / case_name
            with (patch.object(type(get_ai()), 'chat', model_fixture(case_name, work)),
                  patch.object(type(get_ai()), 'health_check', local_health)):
                passed = asyncio.run(run(case_name, output, Path(tmp), scripted_model=True))
        else:
            passed = asyncio.run(run(case_name, output, Path(tmp)))
        raise SystemExit(0 if passed else 1)
