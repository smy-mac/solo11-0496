import copy
import json
import io
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

import pneuwaste
from pneuwaste.__main__ import main, read_fixture, run_fixture
from pneuwaste.report import report
from pneuwaste.store import Conflict, Store

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / 'fixtures'
DEMO = ROOT / 'pneuwaste' / 'data'


def event(id, kind, obj, expect=0, **data):
    return {'id': id, 'kind': kind, 'object': obj, 'expect': expect,
            'at': '2026-04-12T08:42:00+08:00', 'data': data}


def cli(*args):
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            status = main(list(map(str, args)))
        except SystemExit as exc:
            status = exc.code
    if status:
        raise AssertionError(f'入口返回 {status}：{output.getvalue()}')
    return output.getvalue()


def index(rows, key='id'):
    return {row[key]: row for row in rows}


def handover_events():
    """24 升暂存位四袋各 6 升，合压总 12 升，补测甲乙 7、乙丙 6，乙单袋 0 升被退，乙装箱实测 2 升。"""
    events = [
        event('交-分离', 'separator', '交-分离器', name='交接演练站'),
        event('交-压实', 'press', '交-压实机', separator='交-分离器'),
        event('交-隔离位', 'stage', '交-隔离位', separator='交-分离器', mode='隔离', capacity=5),
        event('交-暂存位', 'stage', '交-暂存', separator='交-分离器', mode='正常', category='纸类', capacity=24),
        event('交-箱', 'container', '交-箱', category='纸类', capacity=10),
        event('交-仓', 'bunker', '交-仓', category='纸类', capacity=30),
        event('交-口', 'port', '交-口', bunker='交-仓', opening='投料到位'),
        event('交-段1', 'segment', '交-段1', origin='交-仓', target='交-节点',
              group='交-阀组1', expected='开启', actual='开启'),
        event('交-段2', 'segment', '交-段2', origin='交-节点', target='交-分离器',
              group='交-阀组2', expected='开启', actual='开启'),
        event('交-风机', 'fan', '交-风机', state='就绪'),
    ]
    for bag in '甲乙丙丁':
        events.append(event(f'交-投料{bag}', 'deposit', f'交-批{bag}', port='交-口', category='纸类',
                            output=f'交-仓份{bag}', grams=60, liters=6))
    events.append(event('交-开仓', 'door', '交-口', 1, opening='释放到位'))
    events.append(event('交-启动', 'start', '交-周期', bunker='交-仓', path=['交-段1', '交-段2'],
                        stage='交-暂存', fan='交-风机', crew='松组', reserve=24))
    version = 1
    for bag in '甲乙丙丁':
        events.append(event(f'交-释放{bag}', 'release', '交-周期', version, evidence=f'实测-释放{bag}',
                            share=f'交-仓份{bag}', output=f'交-管份{bag}', batch=f'交-批{bag}',
                            grams=60, source_liters=6, liters=6))
        events.append(event(f'交-通过{bag}', 'move', '交-周期', version + 1, evidence=f'实测-通过{bag}',
                            share=f'交-管份{bag}', output=f'交-末份{bag}', batch=f'交-批{bag}',
                            grams=60, source_liters=6, liters=6, target='交-段2'))
        events.append(event(f'交-到达{bag}', 'arrive', '交-周期', version + 2, evidence=f'实测-到达{bag}',
                            share=f'交-末份{bag}', output=f'交-站份{bag}', batch=f'交-批{bag}',
                            grams=60, source_liters=6, liters=6, separator='交-分离器',
                            category='纸类', receipt=f'交-接收{bag}'))
        version += 3
    events.append(event('交-结案', 'finish', '交-周期', version))
    events.append(event('交-合压', 'co_compact', '交-压实机', 1,
                        shares=[f'交-站份{bag}' for bag in '甲乙丙丁'],
                        record='交-合压1', liters=12, evidence='合压凭证-1'))
    events.append(event('交-补测甲乙', 'co_reading', '交-合压1', 1,
                        shares=['交-站份甲', '交-站份乙'], liters=7, evidence='容积仪-甲乙'))
    events.append(event('交-补测乙丙', 'co_reading', '交-合压1', 2,
                        shares=['交-站份乙', '交-站份丙'], liters=6, evidence='容积仪-乙丙'))
    events.append(event('交-补测乙零', 'co_reading', '交-合压1', 3,
                        shares=['交-站份乙'], liters=0, evidence='容积仪-乙'))
    events.append(event('交-装乙', 'load', '交-箱', 1, share='交-站份乙', output='交-箱份乙',
                        batch='交-批乙', liters=2, evidence='装箱实测-乙'))
    return events


class Operations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print(f'被测试包：{pneuwaste.__file__}', flush=True)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'work.sqlite'

    def assertConserved(self, snapshot):
        self.assertTrue(all(batch['conserved'] for batch in snapshot['批次']))
        totals = {}
        for line in snapshot['实物分录']:
            totals[line['event']] = totals.get(line['event'], 0) + line['grams']
        receipts = index(snapshot['事件'])
        for id, grams in totals.items():
            if receipts[id]['kind'] != 'deposit':
                self.assertEqual(grams, 0, id)

    def test_all_independent_cli_fixtures_and_reopen(self):
        expectations = {
            ('intake', 'normal'): {'投-仓': 110}, ('intake', 'failure'): {},
            ('convey', 'normal'): {'运-仓': 10, '运-暂存': 100},
            ('convey', 'failure'): {'运-仓': 10, '运-段1': 40, '运-段2': 60},
            ('station', 'normal'): {'站-箱1': 110}, ('station', 'failure'): {'站-暂存': 110},
        }
        for (domain, variant), places in expectations.items():
            with self.subTest(domain=domain, variant=variant):
                path = self.path.with_name(f'{domain}-{variant}.sqlite')
                result = json.loads(cli(domain, '--db', path, '--fixture', FIX / f'{domain}-{variant}.json'))
                self.assertGreaterEqual(len(result['回执']), 3)
                output = json.loads(cli('report', '--db', path))
                self.assertEqual({item['place']: item['grams']
                                  for item in output['批次'][0]['positions']}, places)
                self.assertConserved(output)
                self.assertTrue(json.loads(cli('audit', '--db', path))['ok'])
                if domain == 'station' and variant == 'failure':
                    self.assertEqual(index(output['暂存位'])['站-暂存']['occupied'], 6)
                    self.assertEqual(result['回执'][-1]['reason'], '压实机行程未完成')
                if domain == 'convey' and variant == 'failure':
                    self.assertEqual(len(result['回执'][-1]['last_confirmed']), 2)
                    self.assertEqual(result['回执'][-1]['reason'], '堵塞')

    def test_admission_distinct_reasons_and_idempotence_after_reopen(self):
        with Store(self.path) as store:
            original = run_fixture(store, FIX / 'intake-normal.json')['回执'][-1]
            datum = read_fixture(FIX / 'intake-normal.json')[1][-1]
            store.apply(event('closed', 'door', '投-口', 1, opening='未到位'))
            candidates = [('门阀未到位', '纸类', 1), ('投料类别与蓄仓不符', '玻璃类', 1),
                          ('蓄仓容积不足', '纸类', 4)]
            for i, (reason, category, liters) in enumerate(candidates):
                if i == 1:
                    store.apply(event('open', 'door', '投-口', 2, opening='投料到位'))
                receipt = store.apply(event(f'in-{i}', 'deposit', f'批-{i}', port='投-口', category=category,
                                            grams=5, liters=liters, output=f'份额-{i}'))
                self.assertEqual(receipt['reason'], reason)
        with Store(self.path) as reopened:
            snapshot = reopened.snapshot()
            self.assertEqual(reopened.apply(datum), original)
            changed = copy.deepcopy(datum)
            changed['data']['grams'] = 999
            with self.assertRaises(Conflict):
                reopened.apply(changed)
            self.assertEqual(snapshot, reopened.snapshot())
            self.assertEqual(len(snapshot['movements']), 1)
            self.assertEqual(sum(x['grams'] for x in snapshot['holdings']), 110)
            self.assertTrue(reopened.audit()['ok'])

    def test_paths_readings_and_invalid_transfers(self):
        fixture, _ = read_fixture(FIX / 'convey-failure.json')
        start, release, move, _ = fixture['events']
        with Store(self.path) as store:
            for item in fixture['setup']:
                self.assertTrue(store.apply(item)['ok'])
            route = start['data']['path']
            wrong = copy.deepcopy(start)
            wrong['id'] = '反向'
            wrong['data']['path'] = list(reversed(route))
            self.assertEqual(store.apply(wrong)['reason'], '路径不可达')
            store.apply(event('闭阀', 'valve', '运-段2', 1, actual='关闭'))
            self.assertIn('阀不到位', store.apply({**start, 'id': '错阀'})['reason'])
            store.apply(event('开阀', 'valve', '运-段2', 2, actual='开启'))
            store.apply(event('停机', 'fan', '运-风机', 1, state='中断'))
            self.assertIn('风机', store.apply({**start, 'id': '缺风'})['reason'])
            self.assertFalse(store.snapshot()['locks'])
            store.apply(event('复机', 'fan', '运-风机', 2, state='就绪'))
            self.assertTrue(store.apply(start)['ok'])
            self.assertTrue(store.apply(release)['ok'])
            invalid = {**move, 'id': '超余额', 'data': {**move['data'], 'grams': 101}}
            self.assertEqual(store.apply(invalid)['reason'], '上游份额余额不足')
            invalid = {**move, 'id': '跳段', 'data': {**move['data'], 'target': '分离器'}}
            self.assertIn('相邻', store.apply(invalid)['reason'])
            self.assertTrue(store.apply(move)['ok'])
            self.assertEqual(index(report(store)['暂存位'])['运-暂存']['occupied'], 0)
            self.assertConserved(report(store))

    def test_valve_and_fan_interruption_preserve_position(self):
        fixture, _ = read_fixture(FIX / 'convey-failure.json')
        for reason in ('阀不到位', '风机中断'):
            with self.subTest(reason=reason):
                path = self.path.with_name(reason + '.sqlite')
                with Store(path) as store:
                    for item in fixture['setup'] + fixture['events'][:2]:
                        self.assertTrue(store.apply(item)['ok'])
                    if reason == '阀不到位':
                        reading = event('失位', 'valve', '运-段1', 1, actual='关闭')
                    else:
                        reading = event('失速', 'fan', '运-风机', 1, state='中断')
                    self.assertTrue(store.apply(reading)['ok'])
                    interrupt = event('中断', 'interrupt', '运-周期', 2, reason=reason,
                                      segment='运-段1', evidence=reading['id'])
                    receipt = store.apply(interrupt)
                    self.assertEqual(receipt['last_confirmed'][0]['place'], '运-段1')
                    self.assertEqual(receipt['reason'], reason)
                    snapshot = report(store)
                    self.assertEqual({x['resource'] for x in snapshot['设备占用']},
                                     {'管段/运-段1', '互斥组/运-阀组1'})
                    self.assertConserved(snapshot)
                    self.assertTrue(store.audit()['ok'])

    def test_two_connections_compete_for_equipment_or_last_liters(self):
        for resource in ('阀组', '站端'):
            with self.subTest(resource=resource):
                path = self.path.with_name(resource + '.sqlite')
                fixture, _ = read_fixture(FIX / 'convey-failure.json')
                first = fixture['events'][0]
                other = {**first, 'id': 'second', 'object': '周期乙', 'data': {**first['data'], 'crew': '竹组'}}
                with Store(path) as store:
                    for item in fixture['setup']:
                        store.apply(item)
                    if resource == '站端':
                        for obj, origin, target in [('另1', '运-仓', '另节点'), ('另2', '另节点', '分离器')]:
                            self.assertTrue(store.apply(event(obj, 'segment', obj, origin=origin, target=target,
                                                              group=obj, expected='开启', actual='开启'))['ok'])
                        other['data']['path'] = ['另1', '另2']
                        for action in (first, other):
                            action['data']['reserve'] = 20
                barrier = threading.Barrier(2)

                def contend(action):
                    with Store(path) as connection:
                        barrier.wait(timeout=8)
                        return connection.apply(action)

                with ThreadPoolExecutor(2) as pool:
                    results = list(pool.map(contend, (first, other)))
                winner = next(r for r in results if r['ok'])
                loser = next(r for r in results if not r['ok'])
                self.assertIn('互斥设备' if resource == '阀组' else '站端可预留', loser['reason'])
                with Store(path) as store:
                    snapshot = store.snapshot()
                    self.assertEqual({row['cycle'] for row in snapshot['reservations'] + snapshot['locks']},
                                     {winner['object']})
                    self.assertEqual(len(snapshot['locks']), 4)
                    self.assertTrue(store.audit()['ok'])

    def test_late_observation_keeps_past_decision_and_mixed_contact(self):
        _, operations = read_fixture(DEMO / '1-observation.json')
        with Store(self.path) as store:
            for item in operations:
                result = store.apply(item)
                if item['kind'] == 'observe':
                    self.assertEqual(result['reviews'][0]['original']['decision'], '当时放行')
                    self.assertEqual({share['state'] for share in report(store)['批次'][0]['positions']},
                                     {'隔离待复检', '在途混物'})
                if item['kind'] == 'arrive':
                    self.assertFalse(result['accepted_normal'])
                    self.assertEqual(result['to'], '站端隔离待转位')
                if item['id'] == '观察-启动再周期':
                    self.assertFalse(result['ok'])
                if item['kind'] == 'correct':
                    self.assertIn('在途混物', {share['state'] for share in report(store)['批次'][0]['positions']})
            snapshot = report(store)
            self.assertEqual({s['place']: s['state'] for s in snapshot['批次'][0]['positions']},
                             {'观察-仓': '正常', '观察-隔离增补': '混物处置'})
            self.assertTrue(store.audit()['ok'])
            self.assertConserved(snapshot)

    def test_post_arrival_observation_transfers_current_station_balance(self):
        with Store(self.path) as store:
            run_fixture(store, FIX / 'station-failure.json')
            observe = event('观察在站', 'observe', '站-批', 1, actual_category='混类', evidence='模拟留样',
                            order='站复核', ranges=[{'share': '站-仓份', 'scope': '在站范围', 'contact': '混入'}])
            observe['at'] = '2026-04-12T08:03:00+08:00'
            receipt = store.apply(observe)
            self.assertTrue(receipt['ok'])
            self.assertEqual(receipt['affected'][0]['from'], '站-暂存')
            self.assertEqual(receipt['affected'][0]['to'], '站端隔离待转位')
            output = report(store)
            self.assertEqual(index(output['暂存位'])['站-暂存']['occupied'], 0)
            self.assertConserved(output)
            self.assertEqual(index(output['事件'])['站-到达周期']['receipt']['to'], '站-暂存')

    def test_compaction_failure_then_one_success_and_one_load(self):
        with Store(self.path) as store:
            run_fixture(store, FIX / 'station-failure.json')
            before = report(store)
            self.assertEqual(before['批次'][0]['positions'][0]['liters'], 6)
            compact = event('压复', 'compact', '压实机', 2, share='站-站份周期', record='复压记录',
                            success=True, liters=3, evidence='恢复后行程记录')
            self.assertTrue(store.apply(compact)['ok'])
            self.assertTrue(store.apply(compact)['ok'])
            load = event('装复', 'load', '站-箱1', 1, share='站-站份周期', output='站装箱份', batch='站-批',
                         liters=2, evidence='模拟装箱回执')
            self.assertTrue(store.apply(load)['ok'])
            self.assertTrue(store.apply(load)['ok'])
            self.assertFalse(store.apply({**load, 'id': '装重', 'expect': 2})['ok'])
            snapshot = report(store)
            self.assertEqual(len(index(snapshot['容器'])['站-箱1']['manifest']), 1)
            self.assertEqual(len([x for x in snapshot['实物分录'] if x['event'] == '装复']), 2)
            self.assertEqual(index(snapshot['暂存位'])['站-暂存']['occupied'], 0)
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_cross_shift_fault_rollback_and_reopen_before_retry(self):
        _, operations = read_fixture(DEMO / '2-handover.json')
        at_resume = next(i for i, item in enumerate(operations) if item['id'] == '接班-恢复续送')
        resume = operations[at_resume]
        with Store(self.path) as store:
            receipts = [store.apply(item) for item in operations[:at_resume]]
            self.assertEqual(receipts[-2]['reason'], '对象版本过期')
            clean = next(item for item in operations if item['kind'] == 'clean')
            self.assertEqual(store.apply(clean)['grams'], 20)
            repeated = {**clean, 'id': '双重清管', 'expect': 6,
                        'data': {**clean['data'], 'output': '重复回收'}}
            self.assertIn('对象已存在', store.apply(repeated)['reason'])
            before = store.snapshot()
            self.assertEqual({x['resource'] for x in before['locks']}, {'管段/接班-段1', '互斥组/接班-阀组1'})
            checkpoints = []

            def interrupted(checkpoint):
                checkpoints.append(checkpoint)
                raise RuntimeError('模拟提交中断')

            with self.assertRaisesRegex(RuntimeError, '模拟提交中断'):
                store.apply(resume, fault=interrupted)
            self.assertEqual(checkpoints, ['续送登记后、实物分录前'])
            self.assertEqual(store.snapshot(), before)
        with Store(self.path) as reopened:
            self.assertEqual(reopened.snapshot(), before)
            self.assertTrue(reopened.apply(resume)['ok'])
            for item in operations[at_resume + 1:]:
                self.assertTrue(reopened.apply(item)['ok'])
            data = report(reopened)
            self.assertEqual({x['place']: x['grams'] for x in data['批次'][0]['positions']},
                             {'接班-仓': 20, '人工回收': 20, '接班-暂存': 30, '接班-箱1': 30})
            self.assertEqual(len([item for item in data['对象'] if item['kind'] == '清管单']), 1)
            self.assertEqual(len([item for item in data['对象'] if item['kind'] == '分离器接收单']), 2)
            self.assertFalse(data['预留'])
            self.assertConserved(data)
            self.assertTrue(reopened.audit()['ok'])

    def test_exchange_atomicity_and_weighing_responsibility(self):
        _, operations = read_fixture(DEMO / '3-exchange.json')
        # The press is shared by the three demo paths. Run the earlier paths in order.
        with Store(self.path) as store:
            for path in sorted(DEMO.glob('[12]*.json')):
                run_fixture(store, path, demo=True)
            prior = None
            replacement = None
            for item in operations:
                if item['id'] == '换箱-换箱失败':
                    prior = report(store)
                result = store.apply(item)
                if item['id'] == '换箱-换箱失败':
                    after = report(store)
                    self.assertFalse(result['ok'])
                    for key in ('容器', '暂存位', '设备占用', '预留', '实物分录'):
                        self.assertEqual(prior[key], after[key])
                if item['id'] == '换箱-满载拒启':
                    self.assertIn('可预留容积不足', result['reason'])
                if item['id'] == '换箱-换箱提交':
                    self.assertEqual(result['allowance']['换箱-暂存'], 10)
                    replacement = index(report(store)['容器'])['换箱-箱2']
                if item['id'] == '换箱-启动丙':
                    self.assertTrue(result['ok'])
                if item['id'] == '换箱-旧箱迟到称量':
                    self.assertEqual(result['delta'], 4)
            snapshot = report(store)
            boxes = index(snapshot['容器'])
            old = boxes['换箱-箱1']
            self.assertEqual((old['sealed']['grams'], old['sealed']['ledger_grams'], old['grams']), (93, 90, 90))
            self.assertEqual(boxes['换箱-箱2'], replacement)
            self.assertEqual((replacement['generation'], replacement['occupied'], replacement['grams']), (2, 2, 75))
            correction = snapshot['封存更正'][0]
            self.assertEqual((correction['container'], correction['container_generation']), ('换箱-箱1', 1))
            self.assertEqual((correction['responsible'], correction['seal_evidence']), ('虚构值班乙', '换箱-换箱提交'))
            self.assertEqual(index(snapshot['对象'])['换箱-称重3']['state'], '待核')
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_group_compaction_handover_joint_inference_and_replay(self):
        events = handover_events()
        with Store(self.path) as store:
            receipts = index([store.apply(item) for item in events])
            compact = receipts['交-合压']
            self.assertTrue(compact['ok'])
            self.assertEqual((compact['liters'], compact['occupancy'], compact['allowance']), (12, 12, 12))
            self.assertTrue(receipts['交-补测甲乙']['ok'])
            self.assertTrue(receipts['交-补测乙丙']['ok'])
            rejected = receipts['交-补测乙零']
            self.assertFalse(rejected['ok'])
            self.assertIn('无法同时成立', rejected['reason'])
            self.assertIn('交-站份丁', rejected['reason'])
            loaded = receipts['交-装乙']
            self.assertTrue(loaded['ok'])
            self.assertEqual((loaded['grams'], loaded['liters'], loaded['compaction']), (60, 2, '交-合压1'))
            # 联合推算：乙至少占 1 升，余料保留 11 升，合格的 13 升周期可以开办
            self.assertEqual((loaded['occupancy'], loaded['allowance']), (11, 13))
            duplicate = store.apply(event('交-装乙二', 'load', '交-箱', 2, share='交-站份乙',
                                          output='交-箱份乙二', batch='交-批乙', liters=2, evidence='装箱实测-乙二'))
            self.assertFalse(duplicate['ok'])
            stale = store.apply(event('交-补测乙后', 'co_reading', '交-合压1', 4,
                                      shares=['交-站份乙'], liters=1, evidence='容积仪-乙后'))
            self.assertIn('已不在暂存位', stale['reason'])
            cycle13 = event('交-启动13', 'start', '交-周期13', bunker='交-仓', path=['交-段1', '交-段2'],
                            stage='交-暂存', fan='交-风机', crew='松组', reserve=13)
            self.assertEqual(store.apply(cycle13)['reserved'], 13)
            self.assertTrue(store.apply(event('交-结案13', 'finish', '交-周期13', 1))['ok'])
            reading = event('交-补测甲丙丁', 'co_reading', '交-合压1', 4,
                            shares=['交-站份甲', '交-站份丙', '交-站份丁'], liters=9, evidence='容积仪-甲丙丁')
            measured = store.apply(reading)
            self.assertTrue(measured['ok'])
            self.assertEqual((measured['occupancy'], measured['allowance']), (9, 15))
            cycle15 = event('交-启动15', 'start', '交-周期15', bunker='交-仓', path=['交-段1', '交-段2'],
                            stage='交-暂存', fan='交-风机', crew='竹组', reserve=15)
            self.assertEqual(store.apply(cycle15)['reserved'], 15)
            # 原样重交已成功的装箱与补测、被退的读数，均返回已存回执
            self.assertEqual(store.apply(events[-1]), loaded)
            self.assertEqual(store.apply(reading), measured)
            self.assertEqual(store.apply(events[-2]), rejected)
            snapshot = report(store)
            stage = index(snapshot['暂存位'])['交-暂存']
            self.assertEqual((stage['occupied'], stage['reserved'], stage['allowance']), (9, 15, 0))
            box = index(snapshot['容器'])['交-箱']
            self.assertEqual([(line['share'], line['grams'], line['liters'], line['compaction'])
                              for line in box['manifest']], [('交-箱份乙', 60, 2, '交-合压1')])
            batch = index(snapshot['批次'])['交-批乙']
            self.assertEqual([(p['place'], p['grams'], p['liters']) for p in batch['positions']],
                             [('交-箱', 60, 2)])
            group = index(snapshot['合压'])['交-合压1']
            self.assertEqual((group['status'], group['occupancy']), ('正常', 9))
            self.assertEqual([r['liters'] for r in group['readings']], [7, 6, 9])
            self.assertEqual(group['bounds']['交-站份乙'], [3, 3])
            self.assertEqual(group['loaded'][0]['share'], '交-站份乙')
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_group_observation_seals_remaining_bags_in_place(self):
        events = handover_events()
        with Store(self.path) as store:
            for item in events:
                store.apply(item)
            observe = event('交-观察丙', 'observe', '交-批丙', 1, actual_category='疑似混类',
                            evidence='留样-丙', order='交-隔离单丙',
                            ranges=[{'share': '交-站份丙', 'scope': '交-范围丙', 'contact': '待复检'}])
            receipt = store.apply(observe)
            self.assertTrue(receipt['ok'])
            self.assertEqual({entry['share'] for entry in receipt['affected']},
                             {'交-站份甲', '交-站份丙', '交-站份丁'})
            blocked = store.apply(event('交-装甲', 'load', '交-箱', 2, share='交-站份甲',
                                        output='交-箱份甲', batch='交-批甲', liters=3, evidence='装箱实测-甲'))
            self.assertFalse(blocked['ok'])
            self.assertIn('封控', blocked['reason'])
            late = store.apply(event('交-补测封控', 'co_reading', '交-合压1', 5,
                                     shares=['交-站份甲', '交-站份丙', '交-站份丁'], liters=9,
                                     evidence='容积仪-迟到'))
            self.assertFalse(late['ok'])
            snapshot = report(store)
            stage = index(snapshot['暂存位'])['交-暂存']
            self.assertEqual(stage['occupied'], 11)
            group = index(snapshot['合压'])['交-合压1']
            self.assertEqual((group['status'], group['sealed_order'], group['sealed_scope']),
                             ('封控', '交-隔离单丙', '交-范围丙'))
            self.assertEqual(index(snapshot['对象'])['交-隔离单丙']['kind'], '隔离单')
            positions = {p['id']: p for b in snapshot['批次'] for p in b['positions']}
            for bag in '甲丙丁':
                share = positions[f'交-站份{bag}']
                self.assertEqual((share['place'], share['state'], share['scope'], share['compact']),
                                 ('交-暂存', '隔离待复检', '交-范围丙', '交-合压1'))
            box = index(snapshot['容器'])['交-箱']
            self.assertEqual([(line['share'], line['grams'], line['liters']) for line in box['manifest']],
                             [('交-箱份乙', 60, 2)])
            self.assertConserved(snapshot)
            self.assertTrue(store.audit()['ok'])

    def test_swap_attached_load_uses_group_ledger(self):
        events = handover_events()
        with Store(self.path) as store:
            for item in events:
                store.apply(item)
            filled = store.apply(event('换-装甲', 'load', '交-箱', 2, share='交-站份甲',
                                       output='交-箱份甲', batch='交-批甲', liters=8, evidence='装箱实测-甲'))
            self.assertEqual(filled['container_state'], '满载')
            swapped = store.apply(event('换-换箱', 'swap', '交-箱', 3, new='交-箱2',
                                        load={'share': '交-站份丙', 'output': '交-箱份丙',
                                              'batch': '交-批丙', 'liters': 2, 'evidence': '装箱实测-丙'}))
            self.assertTrue(swapped['ok'])
            self.assertEqual(swapped['loading']['group'], '交-合压1')
            self.assertEqual(swapped['loading']['occupancy'], 5)
            group = index(report(store)['合压'])['交-合压1']
            self.assertEqual([entry['share'] for entry in group['loaded']],
                             ['交-站份乙', '交-站份甲', '交-站份丙'])
            self.assertEqual(group['occupancy'], 5)
            self.assertConserved(report(store))
            self.assertTrue(store.audit()['ok'])

    def test_group_compaction_rejects_invalid_bags_and_readings(self):
        events = handover_events()
        head, tail = events[:-5], events[-5:]
        shares = [f'交-站份{bag}' for bag in '甲乙丙丁']
        with Store(self.path) as store:
            for item in head:
                self.assertTrue(store.apply(item)['ok'])

            def co_compact(eid, **data):
                return store.apply(event(eid, 'co_compact', '交-压实机', 1, **data))

            receipt = co_compact('验-少袋', shares=shares[:1], record='验-录1', liters=3, evidence='凭')
            self.assertIn('两到四袋', receipt['reason'])
            receipt = co_compact('验-重袋', shares=[shares[0], shares[0]], record='验-录2', liters=3, evidence='凭')
            self.assertIn('重复', receipt['reason'])
            receipt = co_compact('验-超量', shares=shares, record='验-录3', liters=25, evidence='凭')
            self.assertIn('不可超过', receipt['reason'])
            self.assertTrue(store.apply(tail[0])['ok'])
            receipt = store.apply(event('验-再压', 'co_compact', '交-压实机', 2,
                                        shares=shares[:2], record='验-录4', liters=3, evidence='凭'))
            self.assertIn('不具备合压条件', receipt['reason'])
            single = store.apply(event('验-单压', 'compact', '交-压实机', 2, share='交-站份甲',
                                       record='验-录5', success=True, liters=3, evidence='凭'))
            self.assertFalse(single['ok'])
            outside = store.apply(event('验-补外', 'co_reading', '交-合压1', 1,
                                        shares=['交-站份甲', '交-站份戊'], liters=3, evidence='凭'))
            self.assertIn('不在合压组', outside['reason'])
            clash = store.apply(event('验-补总', 'co_reading', '交-合压1', 1,
                                      shares=shares, liters=11, evidence='凭'))
            self.assertIn('无法同时成立', clash['reason'])
            # 新周期预留与站端实际接收共用同一占用口径：合压后净余 12 升
            store.apply(event('验-闭门', 'door', '交-口', 2, opening='投料到位'))
            store.apply(event('验-投料戊', 'deposit', '交-批戊', port='交-口', category='纸类',
                              output='交-仓份戊', grams=30, liters=12))
            store.apply(event('验-开门', 'door', '交-口', 3, opening='释放到位'))
            started = store.apply(event('验-启动戊', 'start', '交-周期戊', bunker='交-仓',
                                        path=['交-段1', '交-段2'], stage='交-暂存',
                                        fan='交-风机', crew='松组', reserve=12))
            self.assertEqual(started['reserved'], 12)
            store.apply(event('验-释放戊', 'release', '交-周期戊', 1, evidence='实测-释放戊',
                              share='交-仓份戊', output='交-管份戊', batch='交-批戊',
                              grams=30, source_liters=12, liters=12))
            store.apply(event('验-通过戊', 'move', '交-周期戊', 2, evidence='实测-通过戊',
                              share='交-管份戊', output='交-末份戊', batch='交-批戊',
                              grams=30, source_liters=12, liters=12, target='交-段2'))
            arrived = store.apply(event('验-到达戊', 'arrive', '交-周期戊', 3, evidence='实测-到达戊',
                                        share='交-末份戊', output='交-站份戊', batch='交-批戊',
                                        grams=30, source_liters=12, liters=12, separator='交-分离器',
                                        category='纸类', receipt='交-接收戊'))
            self.assertTrue(arrived['accepted_normal'])
            self.assertEqual(arrived['to'], '交-暂存')
            self.assertEqual(index(report(store)['暂存位'])['交-暂存']['occupied'], 24)
            self.assertTrue(store.audit()['ok'])

    def test_demo_help_and_replay_detects_projection_difference(self):
        for domain in ('intake', 'convey', 'station', 'demo', 'report', 'audit'):
            self.assertIn('SQLite 数据库路径', cli(domain, '--help'))
        demo = json.loads(cli('demo', '--db', self.path))
        self.assertEqual(len(demo['演示']), 3)
        self.assertTrue(demo['演示'][1]['恢复验证'][0]['rollback'])
        self.assertTrue(json.loads(cli('audit', '--db', self.path))['ok'])
        with Store(self.path) as store:
            store.db.execute("UPDATE holdings SET liters=liters+1 WHERE id='换箱-仓份丙'")
            self.assertEqual(store.audit()['mismatches'], ['holdings'])


if __name__ == '__main__':
    unittest.main()
