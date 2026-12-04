"""转位单与逐步实测核销的现场回归（临时 SQLite 库）。

覆盖任务中的四个现场条件：

1. 两个 8 升隔离位互相授权、外加只能进乙的 4 升待转料：纸面可对调，
   实际无第一步，拟单必须明确答复办不成且账目照旧；
2. 甲(10) 内 6 升可移到空的乙(6)，纸类 10 升只能进甲（早排队）、
   玻璃 6 升只能进乙（晚排队）：站内按「等得最久优先」选定纸类，
   执行后纸类新周期放行、玻璃新周期仍被拦；
3. 纸类搬运中途交接：第一步确认后别班用旧 place_pending 向甲放入无关
   4 升，纸类最后一步因甲仅剩 6 升被退回；账目完整、纸类仍待转、
   新周期仍拦、重新拟单从当前位置算起；
4. 成功确认原样重交幂等，audit 重放核对克数/升数/进度只入账一次；
   旧单笔待转操作与旧夹具由 test_operations 全量回归覆盖。
"""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pneuwaste import ledger
from pneuwaste.__main__ import main
from pneuwaste.report import report
from pneuwaste.store import Store

T0 = '2026-04-12T08:00:00+08:00'
PENDING = ledger.PENDING


def ts(hour, minute):
    return f'2026-04-12T{hour:02d}:{minute:02d}:00+08:00'


def ev(eid, kind, obj, expect=0, at=T0, **data):
    return {'id': eid, 'kind': kind, 'object': obj, 'expect': expect,
            'generation': 1, 'at': at, 'data': data}


def apply_ok(store, event):
    receipt = store.apply(event)
    assert receipt['ok'], f"{event['id']} 被拒：{receipt.get('reason')}"
    return receipt


def cli_json(*args):
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            status = main(list(map(str, args)))
        except SystemExit as exc:
            status = exc.code
    if status not in (0, None):
        raise AssertionError(f'CLI {args} 返回 {status}：{output.getvalue()}')
    return json.loads(output.getvalue())


def index(rows, key='id'):
    return {row[key]: row for row in rows}


def object_row(store, oid):
    row = store.db.execute('SELECT data,kind,version FROM objects WHERE id=?', (oid,)).fetchone()
    assert row is not None, f'对象不存在：{oid}'
    return {**json.loads(row['data']), 'id': oid, 'kind': row['kind'], 'version': row['version']}


def provision_line(store, tag, category, *, bunker, port, seg1, seg2, node, stage, box,
                   normal_capacity=20, box_capacity=10):
    """配齐一条类别输送线：蓄仓、投料口、两段管段、正常暂存位、容器。"""
    apply_ok(store, ev(f'{tag}-建仓', 'bunker', bunker, 0, category=category, capacity=30))
    apply_ok(store, ev(f'{tag}-建口', 'port', port, 0, bunker=bunker, opening='投料到位'))
    apply_ok(store, ev(f'{tag}-建段1', 'segment', seg1, 0, origin=bunker, target=node,
                       group=f'{tag}-阀组1', expected='开启', actual='开启'))
    apply_ok(store, ev(f'{tag}-建段2', 'segment', seg2, 0, origin=node, target='分离器',
                       group=f'{tag}-阀组2', expected='开启', actual='开启'))
    apply_ok(store, ev(f'{tag}-建暂存', 'stage', stage, 0, separator='分离器', mode='正常',
                       category=category, capacity=normal_capacity))
    apply_ok(store, ev(f'{tag}-建箱', 'container', box, 0, category=category, capacity=box_capacity))


def seed_pending(store, *, tag, category, batch, pending_share, grams, liters, line,
                 times):
    """走完整投料-输送-实测到达，因预留额度只有 1 升而把整份压到待转位。"""
    bunker, port, seg1, seg2, stage = line
    t_deposit, t_door, t_start, t_release, t_move, t_arrive, t_finish = times
    apply_ok(store, ev(f'{tag}-投料', 'deposit', batch, 0, at=t_deposit, port=port,
                       category=category, output=f'{batch}-仓份', grams=grams, liters=liters))
    apply_ok(store, ev(f'{tag}-开门', 'door', port, 1, at=t_door, opening='释放到位'))
    cycle = f'{tag}-周期'
    apply_ok(store, ev(f'{tag}-启动', 'start', cycle, 0, at=t_start, bunker=bunker,
                       path=[seg1, seg2], stage=stage, fan='站-风机', crew='回归造数班', reserve=1))
    apply_ok(store, ev(f'{tag}-释放', 'release', cycle, 1, at=t_release,
                       evidence=f'{tag}-释放证据', share=f'{batch}-仓份',
                       output=f'{cycle}-管份', batch=batch, grams=grams,
                       source_liters=liters, liters=liters))
    apply_ok(store, ev(f'{tag}-通过', 'move', cycle, 2, at=t_move,
                       evidence=f'{tag}-通过证据', share=f'{cycle}-管份',
                       output=f'{cycle}-末份', batch=batch, grams=grams,
                       source_liters=liters, liters=liters, target=seg2))
    arrival = store.apply(ev(f'{tag}-到达', 'arrive', cycle, 3, at=t_arrive,
                              evidence=f'{tag}-到达证据', share=f'{cycle}-末份',
                              output=pending_share, batch=batch, grams=grams,
                              source_liters=liters, liters=liters, separator='分离器',
                              category=category, receipt=f'{tag}-接收单'))
    assert arrival['ok'] and arrival['reason'] == '实测到达超过可用预留', arrival
    apply_ok(store, ev(f'{tag}-结案', 'finish', cycle, 4, at=t_finish))
    return arrival


def place_isolated(store, *, tag, stage_id, expect, pending_share, output_share, batch,
                   grams, liters, at):
    """用既有 place_pending 把一份待转整份放进隔离位（造数 / 别班交接共用）。"""
    return apply_ok(store, ev(f'{tag}-隔离转位', 'place_pending', stage_id, expect, at=at,
                              evidence=f'{tag}-实测凭证', share=pending_share,
                              output=output_share, batch=batch, grams=grams,
                              source_liters=liters, liters=liters))


class RelocationRegression(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'relocation.sqlite'

    def open_store(self):
        return Store(self.path)

    def assertConserved(self, store):
        snapshot = report(store)
        self.assertTrue(all(batch['conserved'] for batch in snapshot['批次']),
                        [b['id'] for b in snapshot['批次'] if not b['conserved']])

    # ---- 场景一：纸面可对调，实际连第一步都办不成 -------------------------

    def test_impossible_swap_plan_answers_no_execution_and_keeps_balances(self):
        with self.open_store() as store:
            apply_ok(store, ev('换-分离', 'separator', '分离器', 0, name='转位回归站'))
            apply_ok(store, ev('换-风机', 'fan', '站-风机', 0, state='就绪'))
            apply_ok(store, ev('换-建甲', 'stage', '甲', 0, separator='分离器', mode='隔离', capacity=8))
            apply_ok(store, ev('换-建乙', 'stage', '乙', 0, separator='分离器', mode='隔离', capacity=8))
            # 三条类别线分别承载甲内 4 升、乙内 6 升和纸类 4 升待转的造数周期。
            provision_line(store, '混线', '混类', bunker='混仓', port='混口', seg1='混段1',
                           seg2='混段2', node='混节点', stage='混正常', box='混箱')
            provision_line(store, '金线', '金属类', bunker='金仓', port='金口', seg1='金段1',
                           seg2='金段2', node='金节点', stage='金正常', box='金箱')
            provision_line(store, '纸线', '纸类', bunker='纸仓', port='纸口', seg1='纸段1',
                           seg2='纸段2', node='纸节点', stage='纸正常', box='纸箱')

            seed_pending(store, tag='换甲种', category='混类', batch='换甲-批',
                         pending_share='换甲-待转', grams=400, liters=4, line=('混仓', '混口', '混段1', '混段2', '混正常'),
                         times=(ts(7, 50), ts(7, 51), ts(7, 52), ts(7, 53), ts(7, 54), ts(7, 55), ts(7, 56)))
            place_isolated(store, tag='换甲入甲', stage_id='甲', expect=1,
                           pending_share='换甲-待转', output_share='换甲-隔份', batch='换甲-批',
                           grams=400, liters=4, at=ts(7, 57))
            seed_pending(store, tag='换乙种', category='金属类', batch='换乙-批',
                         pending_share='换乙-待转', grams=600, liters=6, line=('金仓', '金口', '金段1', '金段2', '金正常'),
                         times=(ts(7, 58), ts(7, 59), ts(8, 0), ts(8, 1), ts(8, 2), ts(8, 3), ts(8, 4)))
            place_isolated(store, tag='换乙入乙', stage_id='乙', expect=1,
                           pending_share='换乙-待转', output_share='换乙-隔份', batch='换乙-批',
                           grams=600, liters=6, at=ts(8, 5))
            seed_pending(store, tag='换纸种', category='纸类', batch='纸-批',
                         pending_share='纸-待转份', grams=400, liters=4,
                         line=('纸仓', '纸口', '纸段1', '纸段2', '纸正常'),
                         times=(ts(8, 6), ts(8, 7), ts(8, 8), ts(8, 9), ts(8, 10), ts(8, 11), ts(8, 12)))

            rep = report(store)
            slots = index(rep['暂存位'])
            self.assertEqual((slots['甲']['occupied'], slots['乙']['occupied']), (4, 6))
            self.assertEqual([(h['id'], h['grams'], h['liters'])
                               for h in store.snapshot()['holdings']
                               if h['place'] == PENDING and h['grams'] > 0],
                             [('纸-待转份', 400, 4)])
            movements_before = len(store.snapshot()['movements'])

            plan = ev('换-拟单', 'relocation_plan', '转位单-换', 0, at=ts(8, 40),
                      category='纸类', items=[
                          {'share': '换甲-隔份', 'allowed': ['乙']},
                          {'share': '换乙-隔份', 'allowed': ['甲']},
                          {'share': '纸-待转份', 'allowed': ['乙']},
                      ])
            receipt = store.apply(plan)
            self.assertTrue(receipt['ok'], receipt)
            self.assertFalse(receipt['feasible'])
            self.assertEqual(receipt['state'], '办不成')
            self.assertEqual(receipt['steps'], [])
            self.assertIn('办不成', receipt['answer'])
            moves = {m['share']: m for m in receipt['blocked']['first_moves']}
            self.assertEqual((moves['换甲-隔份']['from'], moves['换甲-隔份']['to']), ('甲', '乙'))
            self.assertEqual((moves['换甲-隔份']['free_liters'], moves['换甲-隔份']['need_liters'],
                             moves['换甲-隔份']['shortage_liters'], moves['换甲-隔份']['fits']),
                             (2, 4, 2, False))
            self.assertEqual((moves['换乙-隔份']['free_liters'], moves['换乙-隔份']['need_liters'],
                             moves['换乙-隔份']['shortage_liters'], moves['换乙-隔份']['fits']),
                             (4, 6, 2, False))
            self.assertEqual((moves['纸-待转份']['free_liters'], moves['纸-待转份']['need_liters'],
                             moves['纸-待转份']['fits']), (2, 4, False))

            # 拟单不写账、不占位：分录数与各处余额原样。
            self.assertEqual(len(store.snapshot()['movements']), movements_before)
            rep = report(store)
            slots = index(rep['暂存位'])
            self.assertEqual((slots['甲']['occupied'], slots['乙']['occupied']), (4, 6))
            pending = [h for h in store.snapshot()['holdings']
                       if h['place'] == PENDING and h['grams'] > 0]
            self.assertEqual([(h['id'], h['liters']) for h in pending], [('纸-待转份', 4)])
            order = object_row(store, '转位单-换')
            self.assertEqual((order['feasible'], order['progress'], order['steps']), (False, 0, []))

            # 办不成的单不能进入逐步核销。
            forced = store.apply(ev('换-强确认', 'relocation_confirm', '转位单-换', 1,
                                     step=1, share='换甲-隔份', source='甲', destination='乙',
                                     grams=400, source_liters=4, liters=4, output='x',
                                     batch='换甲-批', evidence='不应发生'))
            self.assertFalse(forced['ok'])
            self.assertIn('办不成', forced['reason'])
            self.assertConserved(store)
            self.assertTrue(store.audit()['ok'])

    # ---- 场景二：FIFO 选定纸类，两类新周期申请核对差别 -------------------

    def build_paper_glass_world(self, store, *, with_unrelated=False):
        apply_ok(store, ev('选-分离', 'separator', '分离器', 0, name='取舍回归站'))
        apply_ok(store, ev('选-风机', 'fan', '站-风机', 0, state='就绪'))
        apply_ok(store, ev('选-建甲', 'stage', '甲', 0, separator='分离器', mode='隔离', capacity=10))
        apply_ok(store, ev('选-建乙', 'stage', '乙', 0, separator='分离器', mode='隔离', capacity=6))
        provision_line(store, '纸线', '纸类', bunker='纸仓', port='纸口', seg1='纸段1',
                       seg2='纸段2', node='纸节点', stage='纸正常', box='纸箱')
        provision_line(store, '玻线', '玻璃类', bunker='玻仓', port='玻口', seg1='玻段1',
                       seg2='玻段2', node='玻节点', stage='玻正常', box='玻箱')
        provision_line(store, '混线', '混类', bunker='混仓', port='混口', seg1='混段1',
                       seg2='混段2', node='混节点', stage='混正常', box='混箱')
        # 甲内已有一份 6 升已隔离实物（混类废料），获准只移到空的乙位。
        seed_pending(store, tag='隔废种', category='混类', batch='隔废-批',
                     pending_share='隔废-待转', grams=600, liters=6,
                     line=('混仓', '混口', '混段1', '混段2', '混正常'),
                     times=(ts(7, 50), ts(7, 51), ts(7, 52), ts(7, 53), ts(7, 54), ts(7, 55), ts(7, 56)))
        place_isolated(store, tag='隔废入甲', stage_id='甲', expect=1,
                       pending_share='隔废-待转', output_share='甲-隔份', batch='隔废-批',
                       grams=600, liters=6, at=ts(7, 57))
        # 较早排队的纸类 10 升待转，只能进甲。
        seed_pending(store, tag='纸种', category='纸类', batch='纸-批',
                     pending_share='纸-待转份', grams=1000, liters=10,
                     line=('纸仓', '纸口', '纸段1', '纸段2', '纸正常'),
                     times=(ts(8, 5), ts(8, 6), ts(8, 7), ts(8, 8), ts(8, 9), ts(8, 10), ts(8, 11)))
        # 较晚排队的玻璃 6 升待转，只能进乙。
        seed_pending(store, tag='玻种', category='玻璃类', batch='玻-批',
                     pending_share='玻-待转份', grams=600, liters=6,
                     line=('玻仓', '玻口', '玻段1', '玻段2', '玻正常'),
                     times=(ts(8, 15), ts(8, 16), ts(8, 17), ts(8, 18), ts(8, 19), ts(8, 20), ts(8, 21)))
        q_id = None
        if with_unrelated:
            provision_line(store, '织线', '织物类', bunker='织仓', port='织口', seg1='织段1',
                           seg2='织段2', node='织节点', stage='织正常', box='织箱')
            seed_pending(store, tag='织种', category='织物类', batch='织-批',
                         pending_share='织-待转份', grams=400, liters=4,
                         line=('织仓', '织口', '织段1', '织段2', '织正常'),
                         times=(ts(8, 22), ts(8, 23), ts(8, 24), ts(8, 24), ts(8, 25), ts(8, 25), ts(8, 26)))
            q_id = '织-待转份'
        return {'paper': '纸-待转份', 'glass': '玻-待转份', 'isolated': '甲-隔份', 'q': q_id}

    def test_fifo_dispatch_selects_paper_and_new_cycles_show_difference(self):
        with self.open_store() as store:
            self.build_paper_glass_world(store)
            before = report(store)
            self.assertEqual(index(before['暂存位'])['甲']['occupied'], 6)
            self.assertEqual(index(before['暂存位'])['乙']['occupied'], 0)
            # 拟单之前两类正常位额度都被待转份额压为 0。
            self.assertEqual(index(before['暂存位'])['纸正常']['allowance'], 0)
            self.assertEqual(index(before['暂存位'])['玻正常']['allowance'], 0)

            dispatch = ev('取舍-申请', 'relocation_dispatch', '转位申请-现场', 0, at=ts(8, 30),
                          policy='wait_first', categories=['纸类', '玻璃类'],
                          order_ids={'纸类': '转位单-纸', '玻璃类': '转位单-玻'},
                          items=[{'share': '甲-隔份', 'allowed': ['乙']},
                                 {'share': '纸-待转份', 'allowed': ['甲']},
                                 {'share': '玻-待转份', 'allowed': ['乙']}])
            decision = store.apply(dispatch)
            self.assertTrue(decision['ok'], decision)
            self.assertEqual(decision['policy'], 'wait_first')
            self.assertEqual(decision['selected_category'], '纸类')
            self.assertEqual(decision['selected_order'], '转位单-纸')
            self.assertIn('等得最久优先', decision['selection']['rule'])
            candidates = {c['category']: c for c in decision['selection']['candidates']}
            self.assertEqual(candidates['纸类']['queue']['since'], '2026-04-12T08:10:00+08:00')
            self.assertEqual(candidates['玻璃类']['queue']['since'], '2026-04-12T08:20:00+08:00')
            self.assertEqual([(s['index'], s['share'], s['from'], s['to'], s['liters'])
                              for s in candidates['纸类']['steps']],
                             [(1, '甲-隔份', '甲', '乙', 6),
                              (2, '纸-待转份', PENDING, '甲', 10)])
            self.assertEqual((candidates['纸类']['step_count'], candidates['纸类']['relocations']), (2, 1))
            self.assertEqual([(s['index'], s['share'], s['from'], s['to'], s['liters'])
                              for s in candidates['玻璃类']['steps']],
                             [(1, '玻-待转份', PENDING, '乙', 6)])
            self.assertEqual(candidates['玻璃类']['relocations'], 0)
            self.assertIn('纸类', decision['selection_reason'])
            self.assertIn('08:10', decision['selection_reason'])
            self.assertIn('转位单-纸', decision['selection_reason'])

            orders = {o['category']: o for o in decision['orders']}
            self.assertTrue(orders['纸类']['selected'])
            self.assertFalse(orders['玻璃类']['selected'])
            self.assertEqual(object_row(store, '转位单-纸')['state'], '选定待执行')
            self.assertEqual(object_row(store, '转位单-玻')['state'], '拟成备选')
            # 拟单本身不占隔离位、不提前恢复输送。
            mid = report(store)
            self.assertEqual((index(mid['暂存位'])['甲']['occupied'],
                              index(mid['暂存位'])['乙']['occupied']), (6, 0))
            self.assertEqual(index(mid['暂存位'])['纸正常']['allowance'], 0)

            # 逐笔实测核销纸类获选顺序。
            confirm1 = ev('纸单-确认1', 'relocation_confirm', '转位单-纸', 1, at=ts(8, 35),
                          step=1, share='甲-隔份', source='甲', destination='乙',
                          grams=600, source_liters=6, liters=6, output='乙-隔份',
                          batch='隔废-批', evidence='实测-甲6升整份搬至乙')
            r1 = store.apply(confirm1)
            self.assertTrue(r1['ok'], r1)
            self.assertEqual((r1['step'], r1['progress'], r1['total'], r1['order_state']),
                             (1, 1, 2, '执行中'))
            self.assertEqual((r1['share'], r1['from'], r1['to'], r1['grams'],
                              r1['source_liters'], r1['liters']),
                             ('乙-隔份', '甲', '乙', 600, 6, 6))
            confirm2 = ev('纸单-确认2', 'relocation_confirm', '转位单-纸', r1['version'],
                          at=ts(8, 36), step=2, share='纸-待转份', source=PENDING,
                          destination='甲', grams=1000, source_liters=10, liters=10,
                          output='甲-纸份', batch='纸-批', evidence='实测-纸类10升整份入甲')
            r2 = store.apply(confirm2)
            self.assertTrue(r2['ok'], r2)
            self.assertEqual((r2['progress'], r2['order_state'], r2['destination_free_after']),
                             (2, '完成', 0))
            order = object_row(store, '转位单-纸')
            self.assertEqual((order['progress'], order['state']), (2, '完成'))
            self.assertTrue(all(s['status'] == 'done' for s in order['steps']))

            holdings = {h['id']: h for h in store.snapshot()['holdings']}
            self.assertEqual((holdings['乙-隔份']['place'], holdings['乙-隔份']['grams'],
                              holdings['乙-隔份']['liters'], holdings['乙-隔份']['parent'],
                              holdings['乙-隔份']['batch'], holdings['乙-隔份']['state']),
                             ('乙', 600, 6, '甲-隔份', '隔废-批', '到站超额待转'))
            self.assertEqual((holdings['甲-纸份']['place'], holdings['甲-纸份']['grams'],
                              holdings['甲-纸份']['liters'], holdings['甲-纸份']['parent'],
                              holdings['甲-纸份']['batch']),
                             ('甲', 1000, 10, '纸-待转份', '纸-批'))
            self.assertEqual((holdings['甲-隔份']['grams'], holdings['甲-隔份']['liters']), (0, 0))
            self.assertEqual(holdings['玻-待转份']['place'], PENDING)

            after = report(store)
            slots = index(after['暂存位'])
            self.assertEqual((slots['甲']['occupied'], slots['乙']['occupied']), (10, 6))
            self.assertConserved(store)

            # 实际提交两类的新周期申请，核对差别。
            paper_cycle = store.apply(ev('纸-新周期', 'start', '纸-新周期', 0, at=ts(8, 40),
                                         bunker='纸仓', path=['纸段1', '纸段2'],
                                         stage='纸正常', fan='站-风机', crew='恢复三班', reserve=1))
            self.assertTrue(paper_cycle['ok'], paper_cycle)
            glass_cycle = store.apply(ev('玻-新周期', 'start', '玻-新周期', 0, at=ts(8, 41),
                                         bunker='玻仓', path=['玻段1', '玻段2'],
                                         stage='玻正常', fan='站-风机', crew='恢复三班', reserve=1))
            self.assertFalse(glass_cycle['ok'])
            self.assertIn('隔离待转物料', glass_cycle['reason'])
            # 纸类新周期确实登记了预留与设备占用。
            self.assertEqual([r['cycle'] for r in store.snapshot()['reservations']], ['纸-新周期'])
            self.assertTrue(store.audit()['ok'])

    # ---- 场景三：中途交接后最后一步被退回，重拟从当前位置算起 -------------

    def test_dispatch_with_uncovered_candidate_marks_it_infeasible(self):
        with self.open_store() as store:
            self.build_paper_glass_world(store)
            # 同一份申请只覆盖纸类待转，未列玻璃待转份额。
            decision = store.apply(ev('覆盖-申请', 'relocation_dispatch', '转位申请-覆盖', 0,
                                      at=ts(8, 30), categories=['纸类', '玻璃类'],
                                      order_ids={'纸类': '转位单-覆盖纸'},
                                      items=[{'share': '甲-隔份', 'allowed': ['乙']},
                                             {'share': '纸-待转份', 'allowed': ['甲']}]))
            self.assertTrue(decision['ok'], decision)
            self.assertEqual(decision['selected_category'], '纸类')
            by_cat = {o['category']: o for o in decision['orders']}
            self.assertTrue(by_cat['纸类']['feasible'])
            self.assertEqual(by_cat['纸类']['state'], '选定待执行')
            self.assertFalse(by_cat['玻璃类']['feasible'])
            self.assertEqual(by_cat['玻璃类']['state'], '办不成')
            self.assertIn('未全部列入', by_cat['玻璃类']['reason'])
            glass_order = object_row(store, '转位申请-覆盖/转位单/玻璃类')
            self.assertFalse(glass_order['feasible'])
            self.assertEqual(glass_order['steps'], [])
            self.assertTrue(store.audit()['ok'])

    def test_midway_handover_external_placement_blocks_last_confirm_and_replan(self):
        with self.open_store() as store:
            world = self.build_paper_glass_world(store, with_unrelated=True)
            plan = store.apply(ev('交接-拟单', 'relocation_plan', '交接-转位单-纸', 0, at=ts(8, 30),
                                  category='纸类', items=[
                                      {'share': world['isolated'], 'allowed': ['乙']},
                                      {'share': world['paper'], 'allowed': ['甲']}]))
            self.assertTrue(plan['ok'], plan)
            self.assertTrue(plan['feasible'])
            self.assertEqual([(s['index'], s['share'], s['from'], s['to']) for s in plan['steps']],
                             [(1, '甲-隔份', '甲', '乙'), (2, '纸-待转份', PENDING, '甲')])

            c1 = store.apply(ev('交接-确认1', 'relocation_confirm', '交接-转位单-纸', 1, at=ts(8, 35),
                               step=1, share='甲-隔份', source='甲', destination='乙',
                               grams=600, source_liters=6, liters=6, output='交接-乙隔份',
                               batch='隔废-批', evidence='实测-甲6升已搬到乙'))
            self.assertTrue(c1['ok'], c1)
            self.assertEqual(c1['progress'], 1)

            # 另一个班组通过原有 place_pending 向甲搬入无关的 4 升织物待转实物。
            jia_version = store.db.execute(
                "SELECT version FROM objects WHERE id='甲'").fetchone()[0]
            handover = store.apply(ev('交接-别班放Q', 'place_pending', '甲', jia_version, at=ts(8, 38),
                                     evidence='别班实测-无关织物4升进甲', share='织-待转份',
                                     output='甲-织份', batch='织-批', grams=400,
                                     source_liters=4, liters=4))
            self.assertTrue(handover['ok'], handover)

            # 纸类最后一步对着当前实物核对：甲仅剩 6 升，放不下 10 升整份，退回。
            c2_bad = store.apply(ev('交接-确认2退回', 'relocation_confirm', '交接-转位单-纸',
                                    c1['version'], at=ts(8, 39), step=2, share='纸-待转份',
                                    source=PENDING, destination='甲', grams=1000,
                                    source_liters=10, liters=10, output='甲-纸份',
                                    batch='纸-批', evidence='纸类10升入甲实测'))
            self.assertFalse(c2_bad['ok'])
            self.assertIn('剩余容积不足', c2_bad['reason'])
            self.assertIn('当前仅剩 6 升', c2_bad['reason'])

            # 退回不留账、不推进进度。
            order = object_row(store, '交接-转位单-纸')
            self.assertEqual((order['progress'], order['state']), (1, '执行中'))
            self.assertEqual(order['steps'][1]['status'], 'pending')
            failed_movements = [m for m in store.snapshot()['movements']
                                if m['event'] == '交接-确认2退回']
            self.assertEqual(failed_movements, [])
            holdings = {h['id']: h for h in store.snapshot()['holdings']}
            self.assertNotIn('甲-纸份', holdings)
            # 已搬到乙的 6 升、后来搬进甲的 4 升都仍在；纸类 10 升完整待转。
            self.assertEqual((holdings['交接-乙隔份']['place'], holdings['交接-乙隔份']['liters'],
                              holdings['交接-乙隔份']['parent']), ('乙', 6, '甲-隔份'))
            self.assertEqual((holdings['甲-织份']['place'], holdings['甲-织份']['grams'],
                              holdings['甲-织份']['liters'], holdings['甲-织份']['parent'],
                              holdings['甲-织份']['batch']),
                             ('甲', 400, 4, '织-待转份', '织-批'))
            self.assertEqual((holdings['纸-待转份']['place'], holdings['纸-待转份']['grams'],
                              holdings['纸-待转份']['liters']), (PENDING, 1000, 10))
            slots = index(report(store)['暂存位'])
            self.assertEqual((slots['甲']['occupied'], slots['乙']['occupied']), (4, 6))
            self.assertConserved(store)

            # 再办纸类新周期仍被拦下。
            paper_cycle = store.apply(ev('交接-纸新周期', 'start', '交接-纸周期', 0, at=ts(8, 42),
                                         bunker='纸仓', path=['纸段1', '纸段2'], stage='纸正常',
                                         fan='站-风机', crew='核查班', reserve=1))
            self.assertFalse(paper_cycle['ok'])
            self.assertIn('隔离待转物料', paper_cycle['reason'])

            # 按当前位置重新拟单：清单未列甲内 4 升（仍占原位），乙内 6 升的
            # 新份额只获准留在乙，纸类只能进甲 → 办不成，且诊断用的是现存量。
            replan = store.apply(ev('交接-重拟', 'relocation_plan', '交接-重拟单', 0, at=ts(8, 43),
                                    category='纸类', items=[
                                        {'share': '交接-乙隔份', 'allowed': ['乙']},
                                        {'share': '纸-待转份', 'allowed': ['甲']}]))
            self.assertTrue(replan['ok'], replan)
            self.assertFalse(replan['feasible'])
            moves = {m['share']: m for m in replan['blocked']['first_moves']}
            self.assertEqual(set(moves), {'纸-待转份'})
            self.assertEqual((moves['纸-待转份']['from'], moves['纸-待转份']['to'],
                              moves['纸-待转份']['free_liters'], moves['纸-待转份']['need_liters'],
                              moves['纸-待转份']['fits']),
                             (PENDING, '甲', 6, 10, False))
            self.assertEqual(replan['slots']['甲'], {'capacity': 10, 'used': 4})
            self.assertEqual(replan['slots']['乙'], {'capacity': 6, 'used': 6})
            self.assertIn('办不成', replan['answer'])
            self.assertTrue(store.audit()['ok'])

    # ---- 场景四：成功确认原样重交幂等，audit 重放只入账一次 ---------------

    def test_confirm_resubmit_is_idempotent_and_audit_replays_once(self):
        with self.open_store() as store:
            self.build_paper_glass_world(store)
            store.apply(ev('幂等-申请', 'relocation_dispatch', '转位申请-幂等', 0,
                           categories=['纸类'], order_ids={'纸类': '转位单-幂等纸'},
                           items=[{'share': '甲-隔份', 'allowed': ['乙']},
                                  {'share': '纸-待转份', 'allowed': ['甲']}]))
            confirm1 = ev('幂等-确认1', 'relocation_confirm', '转位单-幂等纸', 1, at=ts(8, 35),
                          step=1, share='甲-隔份', source='甲', destination='乙',
                          grams=600, source_liters=6, liters=6, output='幂等-乙隔份',
                          batch='隔废-批', evidence='实测-6升搬乙')
            r1 = store.apply(confirm1)
            self.assertTrue(r1['ok'], r1)
            confirm2 = ev('幂等-确认2', 'relocation_confirm', '转位单-幂等纸', r1['version'],
                          at=ts(8, 36), step=2, share='纸-待转份', source=PENDING,
                          destination='甲', grams=1000, source_liters=10, liters=10,
                          output='幂等-甲纸份', batch='纸-批', evidence='实测-10升纸入甲')
            r2 = store.apply(confirm2)
            self.assertTrue(r2['ok'], r2)
            order_version = object_row(store, '转位单-幂等纸')['version']

            # 同一笔成功确认原样重交（同事件 ID、同内容）：返回原回执，不二次入账。
            repeat = store.apply(copy.deepcopy(confirm1))
            self.assertEqual(repeat, r1)
            event_rows = store.db.execute(
                'SELECT count(*) c FROM events WHERE id=?', ('幂等-确认1',)).fetchone()['c']
            self.assertEqual(event_rows, 1)
            movements = [dict(row) for row in store.db.execute(
                'SELECT * FROM movements WHERE event=? ORDER BY seq', ('幂等-确认1',))]
            self.assertEqual(len(movements), 2)
            source_line = next(m for m in movements if m['place'] == '甲')
            dest_line = next(m for m in movements if m['place'] == '乙')
            self.assertEqual((source_line['share'], source_line['grams'], source_line['liters']),
                             ('甲-隔份', -600, -6))
            self.assertEqual((dest_line['share'], dest_line['grams'], dest_line['liters']),
                             ('幂等-乙隔份', 600, 6))
            order = object_row(store, '转位单-幂等纸')
            self.assertEqual((order['progress'], len([s for s in order['steps'] if s['status'] == 'done'])),
                             (2, 2))

            # 换一个事件 ID 重提同一笔：版本按当前单版本，业务层按步骤已核销拒绝，
            # 也不产生分录。
            duplicate = {**confirm1, 'id': '幂等-确认1-新凭证', 'expect': order_version,
                          'data': {**confirm1['data'], 'evidence': '重复提交的另一张凭证'}}
            dup_receipt = store.apply(duplicate)
            self.assertFalse(dup_receipt['ok'])
            self.assertIn('已核销', dup_receipt['reason'])
            self.assertEqual(len([m for m in store.snapshot()['movements']
                                 if m['event'] == '幂等-确认1-新凭证']), 0)

            # audit 在内存空库按事件顺序重放，全表一致；CLI audit 退出码 0。
            audit = store.audit()
            self.assertTrue(audit['ok'], audit)
        audited = cli_json('audit', '--db', self.path)
        self.assertTrue(audited['ok'], audited)
        self.assertGreater(audited['events'], 20)
        output = cli_json('report', '--db', self.path)
        orders = index(output['转位单'])
        self.assertIn('转位单-幂等纸', orders)
        self.assertEqual(orders['转位单-幂等纸']['progress'], 2)
        self.assertTrue(all(batch['conserved'] for batch in output['批次']))

    # ---- 新事件类型经 station CLI 夹具入口可用，旧域校验不受影响 ----------

    def test_relocation_kinds_registered_in_station_domain(self):
        from pneuwaste.__main__ import DOMAINS
        for kind in ('relocation_plan', 'relocation_dispatch', 'relocation_confirm'):
            self.assertIn(kind, DOMAINS['station'])

    def test_cli_station_relocation_fixture_with_duplicate_confirm_and_audit(self):
        fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'station-relocation.json'
        result = cli_json('station', '--db', self.path, '--fixture', fixture)
        receipts = result['回执']
        self.assertEqual(len(receipts), 48)  # 44 条造数 + 4 条作业（末条为同 ID 重交）
        dispatch = next(r for r in receipts if r['id'] == '夹具-申请')
        self.assertTrue(dispatch['ok'])
        self.assertEqual(dispatch['selected_category'], '纸类')
        c1_receipts = [r for r in receipts if r['id'] == '夹具-确认1']
        self.assertEqual(len(c1_receipts), 2)
        # 原样重交返回同一张幂等回执（首次核销时进度为 1）。
        self.assertEqual(c1_receipts[1], c1_receipts[0])
        self.assertEqual(c1_receipts[0]['progress'], 1)
        c2 = next(r for r in receipts if r['id'] == '夹具-确认2')
        self.assertEqual((c2['progress'], c2['order_state']), (2, '完成'))

        audited = cli_json('audit', '--db', self.path)
        self.assertTrue(audited['ok'], audited)
        self.assertEqual(audited['events'], 47)  # 重复 ID 不新增事件行
        output = cli_json('report', '--db', self.path)
        orders = index(output['转位单'])
        paper_order = orders['夹具-转位单-纸']
        glass_order = orders['夹具-转位单-玻']
        self.assertEqual((paper_order['progress'], paper_order['state'], paper_order['selected']),
                         (2, '完成', True))
        self.assertEqual((glass_order['state'], glass_order['feasible'], glass_order['progress']),
                         ('拟成备选', True, 0))
        slots = index(output['暂存位'])
        self.assertEqual((slots['甲']['occupied'], slots['乙']['occupied']), (10, 6))
        movements = [m for m in output['实物分录'] if m['event'] == '夹具-确认1']
        self.assertEqual(sorted((m['place'], m['grams'], m['liters']) for m in movements),
                         [('乙', 600, 6), ('甲', -600, -6)])
        self.assertTrue(all(batch['conserved'] for batch in output['批次']))


if __name__ == '__main__':
    unittest.main()
