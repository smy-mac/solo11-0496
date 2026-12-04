"""投料口、蓄仓、整车投料凭证、接触观察与异物复检。"""
from . import ledger
import json

from .store import instant, integer, require, text


def bunker(ctx):
    ctx.create(ctx.key, '蓄仓', category=text(ctx.data['category'], '类别'),
               capacity=integer(ctx.data['capacity'], '蓄仓容量', 1))
    return {}


def port(ctx):
    target = ctx.get(ctx.data['bunker'], '蓄仓')
    opening = text(ctx.data['opening'], '门阀读数')
    ctx.create(ctx.key, '投料口', bunker=target['id'], opening=opening)
    return {}


def door(ctx):
    obj = ctx.get(ctx.key, '投料口')
    ctx.update(obj, opening=text(ctx.data['opening'], '门阀读数'))
    return {}


def outstanding(ctx, exclude=None):
    """尚未核销的整车凭证。"""
    return [obj for obj in ctx.all('凭证') if obj['state'] == '未核销' and obj['id'] != (exclude or '')]


def fulfillable(ctx, vouchers, landing=None):
    """全部未核销凭证能否同时兑现。

    每车只能经一个投料口整车落到一个蓄仓，同一仓的多个口只算一处空间；
    仓容按当前实物占用（来源余量）计算，landing 预扣一笔即将落仓的升数。
    """
    if not vouchers:
        return True
    free = {}
    for promise in vouchers:
        for key in promise['bunkers']:
            if key not in free:
                target = ctx.get(key, '蓄仓')
                free[key] = target['capacity'] - ledger.used(ctx, key)
    if landing is not None:
        key, liters = landing
        if key in free:
            free[key] -= liters
    queue = sorted(vouchers, key=lambda promise: (len(promise['bunkers']), -promise['liters']))

    def place(index):
        if index == len(queue):
            return True
        promise = queue[index]
        for key in promise['bunkers']:
            if free[key] >= promise['liters']:
                free[key] -= promise['liters']
                if place(index + 1):
                    return True
                free[key] += promise['liters']
        return False

    return place(0)


def voucher(ctx):
    """签发一次性整车投料凭证：只占用接纳能力，无物料入仓。"""
    category = text(ctx.data['category'], '承诺类别')
    liters = integer(ctx.data['liters'], '承诺升数', 1)
    ports = ctx.data['ports']
    require(isinstance(ports, list) and ports and all(isinstance(key, str) for key in ports),
            '需要非空投料口列表')
    require(len(set(ports)) == len(ports), '投料口列表有重复')
    bunkers = []
    for key in ports:
        inlet = ctx.get(key, '投料口')
        target = ctx.get(inlet['bunker'], '蓄仓')
        require(target['category'] == category, '投料口所通蓄仓类别与承诺类别不符')
        if target['id'] not in bunkers:
            bunkers.append(target['id'])
    promise = {'id': ctx.key, 'liters': liters, 'bunkers': bunkers}
    require(fulfillable(ctx, outstanding(ctx) + [promise]), '未核销凭证将无法同时兑现')
    ctx.create(ctx.key, '凭证', category=category, liters=liters, ports=ports, bunkers=bunkers,
               state='未核销', issued_at=ctx.event['at'])
    return {'承诺': '到场兑现',
            '说明': '接纳承诺而非固定卸料地点：到场时经所列投料口之一整车落仓',
            'category': category, 'liters': liters, 'ports': ports, 'bunkers': bunkers}


def deposit(ctx):
    inlet = ctx.get(ctx.data['port'], '投料口')
    target = ctx.get(inlet['bunker'], '蓄仓')
    category = text(ctx.data['category'], '投料类别')
    grams = integer(ctx.data['grams'], '质量', 1)
    liters = integer(ctx.data['liters'], '容积', 1)
    foreign = ctx.data.get('foreign', False)
    require(type(foreign) is bool, '异物读数须为布尔值')
    voucher = ctx.get(ctx.data['voucher'], '凭证') if ctx.data.get('voucher') is not None else None
    reason = None
    if foreign:
        reason = '落料前发现异物'
    elif inlet['opening'] != '投料到位':
        reason = '门阀未到位'
    elif category != target['category']:
        reason = '投料类别与蓄仓不符'
    elif voucher is not None and voucher['state'] != '未核销':
        reason = '凭证已核销'
    elif voucher is not None and inlet['id'] not in voucher['ports']:
        reason = '投料口不在凭证所列范围'
    elif voucher is not None and liters > voucher['liters']:
        reason = '实测升数超过凭证签发量'
    elif ledger.used(ctx, target['id']) + liters > target['capacity']:
        reason = '蓄仓容积不足'
    elif not fulfillable(ctx, outstanding(ctx, exclude=voucher['id'] if voucher else None),
                         landing=(target['id'], liters)):
        reason = '核销后其余未核销凭证将无处落仓' if voucher is not None else '须为未核销整车凭证保留空间'
    batch = {'category': category, 'original_category': category, 'port': inlet['id'],
             'bunker': target['id'], 'state': '拒绝' if reason else '接受',
             'accepted_grams': 0 if reason else grams, 'submitted_grams': grams,
             'submitted_liters': liters, 'admission': ctx.id, 'at': ctx.event['at'],
             'door_evidence': inlet['evidence']}
    if voucher is not None:
        batch['voucher'] = voucher['id']
    ctx.create(ctx.key, '批次', **batch)
    if reason:
        result = {'ok': False, 'reason': reason, 'transition': ['待判', '拒绝']}
        if voucher is not None:
            result['voucher'] = voucher['id']
            if voucher['state'] == '未核销':
                result['承诺'] = '到场兑现'
                result['ports'] = voucher['ports']
        return result
    ledger.add(ctx, ctx.data['output'], ctx.key, target['id'], grams, liters)
    result = {'transition': ['待判', '接受'], 'share': ctx.data['output'], 'place': target['id']}
    if voucher is not None:
        ctx.update(voucher, state='已核销', redeemed_by=ctx.id, redeemed_batch=ctx.key,
                   redeemed_liters=liters, redeemed_at=ctx.event['at'])
        result['voucher'] = voucher['id']
        result['核销'] = {'签发升数': voucher['liters'], '实测升数': liters,
                     '剩余升数': voucher['liters'] - liters, '说明': '一次性核销，剩余升数不再保留'}
    return result


def observe(ctx):
    from .station import isolate

    batch = ctx.get(ctx.key, '批次')
    require(batch['state'] == '接受', '仅已接受物料可复核')
    observed = instant(ctx.event['at'])
    require(observed >= instant(batch['at']), '观察早于本批次投料')
    actual = text(ctx.data['actual_category'], '观察类别')
    evidence = text(ctx.data['evidence'], '观察证据')
    ranges = ctx.data['ranges']
    require(isinstance(ranges, list) and ranges, '缺少观察接触范围')
    live = {item['id']: item for item in ledger.holdings(ctx, 'batch', ctx.key)}
    updated = []
    resolved = set()
    affected_releases = set()
    for entry in ranges:
        require(isinstance(entry, dict), '接触范围须为对象')
        root = text(entry['share'], '接触份额')
        contact = entry['contact']
        require(contact in ('混入', '待复检'), '未知接触关系')
        scope = text(entry['scope'], '范围编号')
        descendants_included = entry.get('descendants', True)
        require(type(descendants_included) is bool, '下游接触范围须为布尔值')
        ctx.create(scope, '接触范围', batch=ctx.key, root=root, contact=contact,
                   descendants=descendants_included, observation=ctx.id)
        descendants = [row[0] for row in ctx.db.execute('''
            WITH RECURSIVE lineage(id) AS (
                SELECT id FROM holdings WHERE id=? AND batch=?
                UNION ALL SELECT h.id FROM holdings h JOIN lineage l ON h.parent=l.id
            ) SELECT id FROM lineage ORDER BY id''', (root, ctx.key))
            if row[0] in live and (descendants_included or row[0] == root)]
        require(descendants and resolved.isdisjoint(descendants), '接触范围为空或重叠')
        resolved.update(descendants)
        for key in descendants:
            item = live[key]
            ancestor = item
            while ancestor['parent']:
                ancestor = ctx.db.execute('SELECT * FROM holdings WHERE id=?', (ancestor['parent'],)).fetchone()
                affected_releases.add(ancestor['id'])
            affected_releases.add(key)
            if item['state'] in ('混物处置', '在途混物'):
                updated.append({'share': key, 'result': '保持混物处置'})
                continue
            place = ctx.find(item['place'])
            state = '混物处置' if contact == '混入' else '隔离待复检'
            if item['cycle']:
                state = '在途隔离' if contact != '混入' else '在途混物'
            if place and place['kind'] == '暂存位' and place['mode'] == '正常':
                output = f'{scope}/{key}'
                updated.append(isolate(ctx, item, output, state, scope))
            else:
                ledger.mark(ctx, item, state, scope)
                updated.append({'share': key, 'place': item['place'], 'result': state})
    releases = []
    for row in ctx.db.execute("SELECT id,occurred_at,receipt FROM events WHERE kind='release' ORDER BY seq"):
        receipt = json.loads(row['receipt'])
        if receipt.get('share') in affected_releases and instant(row['occurred_at']) >= observed:
            releases.append({'release': row['id'], 'original': receipt, 'review': '观察晚到，维持已确认位置'})
    ctx.create(ctx.data['order'], '隔离单', batch=ctx.key, category=actual, declared=batch['category'],
               ranges=ranges, evidence_ref=evidence, reviews=releases, affected=updated, state='隔离')
    ctx.update(batch, latest_observation=actual)
    return {'affected': updated, 'reviews': releases, 'order': ctx.data['order']}


def correct(ctx):
    batch = ctx.get(ctx.key, '批次')
    require(batch['state'] == '接受', '批次未接纳')
    category = text(ctx.data['category'], '声明新类别')
    ctx.create(ctx.data['record'], '类别更正单', batch=ctx.key, old=batch['category'], new=category,
               observed=batch.get('latest_observation'), reason=text(ctx.data['reason'], '更正理由'))
    ctx.update(batch, category=category)
    return {'old': batch['category'], 'new': category}


def reinspect(ctx):
    batch = ctx.get(ctx.key, '批次')
    item = ledger.share(ctx, ctx.data['share'])
    scope = ctx.get(ctx.data['scope'], '接触范围')
    require(item['batch'] == ctx.key and item['scope'] == scope['id'], '复检范围与份额不符')
    separate = ctx.data['physically_separate']
    clean = ctx.data['unmixed']
    require(type(separate) is bool and type(clean) is bool, '复检读数须为布尔值')
    place = ctx.find(item['place'])
    restored = bool(separate and clean and scope['contact'] == '待复检' and
                    item['state'] == '隔离待复检' and place and place['kind'] == '蓄仓' and
                    place['category'] == batch['category'])
    ctx.create(ctx.data['record'], '复检单', batch=ctx.key, share=item['id'], scope=scope['id'],
               physically_separate=separate, unmixed=clean, restored=restored,
               evidence_ref=text(ctx.data['evidence'], '复检证据'))
    if restored:
        ledger.mark(ctx, item, '正常', scope['id'])
    ctx.update(batch, latest_reinspection=ctx.data['record'])
    return {'ok': restored, 'reason': '复检恢复' if restored else '维持隔离'}


HANDLERS = {'bunker': bunker, 'port': port, 'door': door, 'voucher': voucher, 'deposit': deposit,
            'observe': observe, 'correct': correct, 'reinspect': reinspect}
