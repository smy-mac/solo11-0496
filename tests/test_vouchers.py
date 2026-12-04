import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pneuwaste.__main__ import main
from pneuwaste.report import report
from pneuwaste.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / 'fixtures'
AT = '2026-04-12T09:00:00+08:00'


def event(id, kind, obj, expect=0, at=AT, **data):
    return {'id': id, 'kind': kind, 'object': obj, 'expect': expect, 'at': at, 'data': data}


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


def vouchers(snapshot):
    return {item['id']: item for item in snapshot['凭证']}


class Vouchers(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'work.sqlite'

    def setup_bunker(self, store, key, category='纸类', capacity=10):
        self.assertTrue(store.apply(event(f'设-{key}', 'bunker', key,
                                          category=category, capacity=capacity))['ok'])

    def setup_port(self, store, key, bunker, opening='投料到位'):
        self.assertTrue(store.apply(event(f'设-{key}', 'port', key,
                                          bunker=bunker, opening=opening))['ok'])

    def issue(self, store, key, liters, ports, category='纸类'):
        return store.apply(event(f'签-{key}', 'voucher', key, category=category,
                                 liters=liters, ports=ports))

    def deposit(self, store, id, batch, port, liters, grams=50, share=None, voucher=None):
        data = {'port': port, 'category': '纸类', 'output': share or f'份-{batch}',
                'grams': grams, 'liters': liters}
        if voucher is not None:
            data['voucher'] = voucher
        return store.apply(event(id, 'deposit', batch, **data))

    def test_issuance_requires_simultaneous_fulfillment(self):
        with Store(self.path) as store:
            self.setup_bunker(store, '仓-甲')
            self.setup_bunker(store, '仓-乙')
            self.setup_port(store, '口-甲', '仓-甲')
            self.setup_port(store, '口-乙', '仓-乙')
            first = self.issue(store, '证-1', 6, ['口-甲', '口-乙'])
            self.assertTrue(first['ok'])
            self.assertEqual(first['承诺'], '到场兑现')
            self.assertIn('非固定卸料地点', first['说明'])
            self.assertEqual(first['bunkers'], ['仓-甲', '仓-乙'])
            self.assertTrue(self.issue(store, '证-2', 6, ['口-甲', '口-乙'])['ok'])
            # 合计余量 20 升大于三车 18 升，按升拆开也能排下，但整车不可分仓
            third = self.issue(store, '证-3', 6, ['口-甲', '口-乙'])
            self.assertFalse(third['ok'])
            self.assertEqual(third['reason'], '未核销凭证将无法同时兑现')
            self.assertNotIn('证-3', {row['id'] for row in store.snapshot()['objects']})
            # 承诺之外的余量仍可供日常投料
            walkin = self.deposit(store, '投-余', '批-余', '口-甲', 4)
            self.assertTrue(walkin['ok'])
            # 再挤 2 升就会让两张凭证之一无仓可落
            squeezed = self.deposit(store, '投-挤', '批-挤', '口-甲', 2)
            self.assertFalse(squeezed['ok'])
            self.assertEqual(squeezed['reason'], '须为未核销整车凭证保留空间')
        with Store(self.path) as reopened:
            snapshot = report(reopened)
            self.assertEqual({key for key, item in vouchers(snapshot).items()
                              if item['state'] == '未核销'}, {'证-1', '证-2'})
            self.assertTrue(reopened.audit()['ok'])

    def test_issuance_validation_and_same_bunker_ports(self):
        with Store(self.path) as store:
            self.setup_bunker(store, '仓-甲')
            self.setup_bunker(store, '仓-玻', category='玻璃类')
            self.setup_port(store, '口-甲', '仓-甲')
            self.setup_port(store, '口-甲二', '仓-甲')
            self.setup_port(store, '口-玻', '仓-玻')
            self.assertEqual(self.issue(store, '证-空', 6, [])['reason'], '需要非空投料口列表')
            self.assertEqual(self.issue(store, '证-重', 6, ['口-甲', '口-甲'])['reason'], '投料口列表有重复')
            self.assertEqual(self.issue(store, '证-无', 6, ['口-无'])['reason'], '找不到投料口对象：口-无')
            self.assertEqual(self.issue(store, '证-类', 6, ['口-玻'])['reason'],
                             '投料口所通蓄仓类别与承诺类别不符')
            # 同一仓的两个口只算一处空间：仓-甲 10 升放不下两张 6 升凭证
            issued = self.issue(store, '证-双口', 6, ['口-甲', '口-甲二'])
            self.assertTrue(issued['ok'])
            self.assertEqual(issued['bunkers'], ['仓-甲'])
            second = self.issue(store, '证-再', 6, ['口-甲'])
            self.assertFalse(second['ok'])
            self.assertEqual(second['reason'], '未核销凭证将无法同时兑现')
            self.assertTrue(store.audit()['ok'])

    def test_handover_promise_redeemable_on_arrival(self):
        with Store(self.path) as store:
            self.setup_bunker(store, '甲')
            self.setup_bunker(store, '乙')
            self.setup_port(store, '甲口', '甲')
            self.setup_port(store, '乙口', '乙')
            self.assertTrue(store.apply(event('设-分离器', 'separator', '分离器', name='青苇模拟站'))['ok'])
            self.assertTrue(store.apply(event('设-暂存', 'stage', '暂存位', separator='分离器',
                                              mode='正常', category='纸类', capacity=20))['ok'])
            self.assertTrue(store.apply(event('设-箱', 'container', '箱-1',
                                              category='纸类', capacity=10))['ok'])
            self.assertTrue(store.apply(event('设-段1', 'segment', '段-1', origin='甲', target='节点',
                                              group='阀组-1', expected='开启', actual='开启'))['ok'])
            self.assertTrue(store.apply(event('设-段2', 'segment', '段-2', origin='节点', target='分离器',
                                              group='阀组-2', expected='开启', actual='开启'))['ok'])
            self.assertTrue(store.apply(event('设-风机', 'fan', '风机', state='就绪'))['ok'])
            # 甲已满、乙为空
            self.assertTrue(self.deposit(store, '投-满', '批-满', '甲口', 10, grams=100)['ok'])
            # 6 升凭证列出两仓的口，签发时只有乙能接
            issued = self.issue(store, '证-1', 6, ['甲口', '乙口'])
            self.assertTrue(issued['ok'])
            self.assertEqual(issued['承诺'], '到场兑现')
            # 到乙口的 5 升散客投料应退回
            blocked = self.deposit(store, '投-散1', '批-散1', '乙口', 5)
            self.assertFalse(blocked['ok'])
            self.assertEqual(blocked['reason'], '须为未核销整车凭证保留空间')
            # 交班：经原输送入口从甲实测离仓，来源扣减 6 升、进管实测 2 升
            self.assertTrue(store.apply(event('门-放', 'door', '甲口', 1, opening='释放到位'))['ok'])
            self.assertTrue(store.apply(event('启-1', 'start', '周期-1', bunker='甲',
                                              path=['段-1', '段-2'], stage='暂存位', fan='风机',
                                              crew='松组', reserve=6))['ok'])
            released = store.apply(event('放-1', 'release', '周期-1', 1, share='份-批-满',
                                         output='份-管', batch='批-满', grams=60,
                                         source_liters=6, liters=2, evidence='实测-放-1'))
            self.assertTrue(released['ok'])
            self.assertEqual((released['source_liters'], released['liters']), (6, 2))
            # 同一笔 5 升散客投料以新事件提交：按来源余量甲腾出 6 升，散客在乙落仓
            walkin = self.deposit(store, '投-散2', '批-散2', '乙口', 5)
            self.assertTrue(walkin['ok'])
            self.assertEqual(walkin['place'], '乙')
            # 司机到乙口试卸：乙实物余量不足，凭证仍有效并指引所列投料口
            attempt = self.deposit(store, '投-车1', '批-车1', '乙口', 6, grams=66, voucher='证-1')
            self.assertFalse(attempt['ok'])
            self.assertEqual(attempt['reason'], '蓄仓容积不足')
            self.assertEqual(attempt['voucher'], '证-1')
            self.assertEqual(attempt['承诺'], '到场兑现')
            self.assertEqual(attempt['ports'], ['甲口', '乙口'])
            self.assertEqual(vouchers(report(store))['证-1']['state'], '未核销')
            # 司机改在甲口凭券卸料，核销成功
            self.assertTrue(store.apply(event('门-投', 'door', '甲口', 2, opening='投料到位'))['ok'])
            redeemed = self.deposit(store, '投-车2', '批-车2', '甲口', 6, grams=66, voucher='证-1')
            self.assertTrue(redeemed['ok'])
            self.assertEqual(redeemed['place'], '甲')
            self.assertEqual(redeemed['核销']['签发升数'], 6)
            self.assertEqual(redeemed['核销']['实测升数'], 6)
            self.assertEqual(redeemed['核销']['剩余升数'], 0)
        with Store(self.path) as reopened:
            snapshot = report(reopened)
            voucher = vouchers(snapshot)['证-1']
            self.assertEqual(voucher['state'], '已核销')
            self.assertEqual(voucher['redeemed_batch'], '批-车2')
            self.assertEqual(voucher['redeemed_liters'], 6)
            # 已入仓实物：来源扣减 6 升、进管实测 2 升都按实入账
            batches = {item['id']: item for item in snapshot['批次']}
            self.assertEqual({p['place']: (p['grams'], p['liters']) for p in batches['批-满']['positions']},
                             {'甲': (40, 4), '段-1': (60, 2)})
            self.assertEqual({p['place']: p['grams'] for p in batches['批-散2']['positions']}, {'乙': 50})
            self.assertEqual({p['place']: p['grams'] for p in batches['批-车2']['positions']}, {'甲': 66})
            self.assertTrue(all(item['conserved'] for item in snapshot['批次']))
            self.assertTrue(reopened.audit()['ok'])

    def test_redemption_single_use_and_failed_attempts(self):
        with Store(self.path) as store:
            self.setup_bunker(store, '仓-丙')
            self.setup_port(store, '口-丙', '仓-丙')
            self.setup_bunker(store, '仓-其')
            self.setup_port(store, '口-其', '仓-其')
            self.assertTrue(self.issue(store, '证-丙', 6, ['口-丙'])['ok'])
            # 凭证未知、口不符、实测超签发量：均退回且不消耗凭证
            unknown = self.deposit(store, '投-未', '批-未', '口-丙', 4, voucher='证-无')
            self.assertEqual(unknown['reason'], '找不到凭证对象：证-无')
            offlist = self.deposit(store, '投-口错', '批-口错', '口-其', 4, voucher='证-丙')
            self.assertEqual(offlist['reason'], '投料口不在凭证所列范围')
            over = self.deposit(store, '投-超', '批-超', '口-丙', 7, voucher='证-丙')
            self.assertEqual(over['reason'], '实测升数超过凭证签发量')
            self.assertEqual(vouchers(report(store))['证-丙']['state'], '未核销')
            # 门阀未到位的 4 升投料失败，不花掉凭证
            self.assertTrue(store.apply(event('门-关', 'door', '口-丙', 1, opening='未到位'))['ok'])
            failed = self.deposit(store, '投-1', '批-1', '口-丙', 4, grams=40, voucher='证-丙')
            self.assertFalse(failed['ok'])
            self.assertEqual(failed['reason'], '门阀未到位')
            self.assertEqual(failed['voucher'], '证-丙')
            self.assertEqual(vouchers(report(store))['证-丙']['state'], '未核销')
            # 门阀到位后以新事件提交：只入账 4 升，剩余 2 升不再保留
            self.assertTrue(store.apply(event('门-开', 'door', '口-丙', 2, opening='投料到位'))['ok'])
            done = self.deposit(store, '投-2', '批-2', '口-丙', 4, grams=40, voucher='证-丙')
            self.assertTrue(done['ok'])
            self.assertEqual(done['核销'], {'签发升数': 6, '实测升数': 4, '剩余升数': 2,
                                       '说明': '一次性核销，剩余升数不再保留'})
            # 不能凭同一凭证再接收另一笔投料
            reuse = self.deposit(store, '投-3', '批-3', '口-丙', 2, grams=20, voucher='证-丙')
            self.assertFalse(reuse['ok'])
            self.assertEqual(reuse['reason'], '凭证已核销')
            self.assertNotIn('ports', reuse)
            # 剩余升数不再为这张凭证保留，日常投料沿用原有裁定
            self.assertTrue(self.deposit(store, '投-4', '批-4', '口-丙', 6, grams=60)['ok'])
            # 同一笔成功投料原样重交：拿回原回执，实物账只记一次
            again = self.deposit(store, '投-2', '批-2', '口-丙', 4, grams=40, voucher='证-丙')
            self.assertEqual(again, done)
            snapshot = store.snapshot()
            self.assertEqual(len([m for m in snapshot['movements'] if m['event'] == '投-2']), 1)
            self.assertEqual(sum(h['grams'] for h in snapshot['holdings']), 100)
            self.assertTrue(store.audit()['ok'])

    def test_redemption_keeps_room_for_remaining_vouchers(self):
        with Store(self.path) as store:
            self.setup_bunker(store, '仓-子')
            self.setup_bunker(store, '仓-丑')
            self.setup_port(store, '口-子', '仓-子')
            self.setup_port(store, '口-丑', '仓-丑')
            self.assertTrue(self.issue(store, '证-子', 6, ['口-子', '口-丑'])['ok'])
            self.assertTrue(self.issue(store, '证-丑', 6, ['口-丑'])['ok'])
            # 证-子若落在仓-丑，证-丑将无处落仓：核销被拒，不能只给当前这车找空仓
            wrong = self.deposit(store, '投-错', '批-错', '口-丑', 6, grams=60, voucher='证-子')
            self.assertFalse(wrong['ok'])
            self.assertEqual(wrong['reason'], '核销后其余未核销凭证将无处落仓')
            self.assertEqual(wrong['ports'], ['口-子', '口-丑'])
            self.assertEqual(vouchers(report(store))['证-子']['state'], '未核销')
            # 改在仓-子核销，证-丑随后正常兑现
            self.assertTrue(self.deposit(store, '投-对', '批-对', '口-子', 6, grams=60, voucher='证-子')['ok'])
            self.assertTrue(self.deposit(store, '投-末', '批-末', '口-丑', 6, grams=60, voucher='证-丑')['ok'])
            self.assertEqual({item['state'] for item in report(store)['凭证']}, {'已核销'})
            self.assertTrue(store.audit()['ok'])

    def test_cli_fixture_report_and_audit_after_reopen(self):
        result = json.loads(cli('intake', '--db', self.path, '--fixture', FIX / 'intake-voucher.json'))
        receipts = {item['id']: item for item in result['回执']}
        self.assertEqual(receipts['凭-签1']['承诺'], '到场兑现')
        self.assertFalse(receipts['凭-签3']['ok'])
        self.assertEqual(receipts['凭-签3']['reason'], '未核销凭证将无法同时兑现')
        self.assertEqual(receipts['凭-散1']['reason'], '须为未核销整车凭证保留空间')
        self.assertTrue(receipts['凭-车1']['ok'])
        self.assertEqual(receipts['凭-车1']['核销']['剩余升数'], 0)
        self.assertTrue(receipts['凭-散2']['ok'])
        self.assertEqual(receipts['凭-散3']['reason'], '须为未核销整车凭证保留空间')
        self.assertTrue(receipts['凭-车2']['ok'])
        # 原样重跑同一夹具返回已存回执
        again = json.loads(cli('intake', '--db', self.path, '--fixture', FIX / 'intake-voucher.json'))
        self.assertEqual(again['回执'], result['回执'])
        snapshot = json.loads(cli('report', '--db', self.path))
        states = {item['id']: item['state'] for item in snapshot['凭证']}
        self.assertEqual(states, {'凭-证1': '已核销', '凭-证2': '已核销'})
        places = {item['id']: {p['place']: p['grams'] for p in item['positions']}
                  for item in snapshot['批次']}
        self.assertEqual(places['凭-批2'], {'凭-仓1': 60})
        self.assertEqual(places['凭-批5'], {'凭-仓2': 66})
        self.assertTrue(json.loads(cli('audit', '--db', self.path))['ok'])


if __name__ == '__main__':
    unittest.main()
