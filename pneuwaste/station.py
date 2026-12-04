"""中央站接收、压实、换箱和封存称重更正。"""
from fractions import Fraction
from itertools import combinations

from . import ledger
from .store import instant, integer, require, text


def separator(ctx):
    require(not ctx.all('分离器'), '本站已登记分离器')
    ctx.create(ctx.key, '分离器', name=text(ctx.data['name'], '分离器名称'))
    return {}


def press(ctx):
    ctx.create(ctx.key, '压实机', separator=ctx.get(ctx.data['separator'], '分离器')['id'])
    return {}


def stage(ctx):
    mode = ctx.data['mode']
    require(mode in ('正常', '隔离'), '未知暂存用途')
    ctx.create(ctx.key, '暂存位', separator=ctx.get(ctx.data['separator'], '分离器')['id'],
               mode=mode, category=text(ctx.data['category'], '暂存类别') if mode == '正常' else None,
               capacity=integer(ctx.data['capacity'], '暂存容量', 1))
    return {}


def active(ctx, category):
    return next((box for box in ctx.all('容器') if box['category'] == category and box['state'] != '封存'), None)


def reserved(ctx, stage_id, except_cycle=None):
    return ctx.db.execute('SELECT coalesce(sum(liters),0) FROM reservations WHERE stage=? AND cycle<>?',
                          (stage_id, except_cycle or '')).fetchone()[0]


def _reduce(rows):
    """等式组的高斯消元，返回行最简独立行；等式自相矛盾时返回 None。"""
    indep = []
    for coeffs, value in rows:
        coeffs = [Fraction(coeff) for coeff in coeffs]
        value = Fraction(value)
        for pivot, base, base_value in indep:
            if coeffs[pivot]:
                factor = coeffs[pivot]
                coeffs = [term - factor * other for term, other in zip(coeffs, base)]
                value -= factor * base_value
        head = next((i for i, coeff in enumerate(coeffs) if coeff), None)
        if head is None:
            if value:
                return None
            continue
        scale = coeffs[head]
        coeffs = [coeff / scale for coeff in coeffs]
        value /= scale
        for row in indep:
            if row[1][head]:
                factor = row[1][head]
                row[1] = [term - factor * other for term, other in zip(row[1], coeffs)]
                row[2] -= factor * value
        indep.append([head, coeffs, value])
    return indep


def _solve_square(rows, count):
    reduced = _reduce(rows)
    if reduced is None or len(reduced) != count:
        return None
    answer = [Fraction(0)] * count
    for pivot, _, value in reduced:
        answer[pivot] = value
    return answer


def _vertices(caps, equations):
    """逐袋升数可行域（0<=x<=压前升数，且满足全部合计等式）的顶点；有理不可行为空。"""
    count = len(caps)
    rows = [([int(i in subset) for i in range(count)], value) for subset, value in equations]
    indep = _reduce(rows)
    if indep is None:
        return []
    base = [(coeffs, value) for _, coeffs, value in indep]
    bounds = [([int(i == k) for i in range(count)], edge) for k in range(count) for edge in (0, caps[k])]
    vertices = []
    for extra in combinations(bounds, count - len(indep)):
        point = _solve_square(base + list(extra), count)
        if point is not None and all(0 <= point[i] <= caps[i] for i in range(count)):
            vertices.append(point)
    return vertices


def _consistent(caps, equations):
    """全部凭证能否由同一套逐袋非负整数升数同时解释。

    等式组关于总升数化简后只剩单袋与双袋约束：双袋构成链或偶环时顶点必为整数，
    奇环会把相关袋压成唯一定值。因此有理可行且每个定值袋都是整数即存在整数解。
    """
    vertices = _vertices(caps, equations)
    if not vertices:
        return False
    for i in range(len(caps)):
        values = {point[i] for point in vertices}
        if len(values) == 1 and values.pop().denominator != 1:
            return False
    return True


def _forced_violation(caps, equations):
    """等式组独自压出的越界或非整数定值袋，用于退回理由（负数升数最直观，优先报告）。"""
    count = len(caps)
    rows = [([int(i in subset) for i in range(count)], value) for subset, value in equations]
    indep = _reduce(rows)
    if indep is None:
        return None
    violations = []
    for pivot, coeffs, value in indep:
        if all(not coeff for i, coeff in enumerate(coeffs) if i != pivot):
            if value < 0:
                rank = 0
            elif value.denominator != 1:
                rank = 1
            elif value > caps[pivot]:
                rank = 2
            else:
                continue
            violations.append((rank, pivot, value))
    if not violations:
        return None
    _, pivot, value = min(violations)
    return pivot, value


def _max_occupancy(caps, equations, staging):
    """尚未装走各袋在任一一致逐袋分配下合计仍可能占用的最大整数升数。"""
    vertices = _vertices(caps, equations)
    if not vertices:
        return sum(caps[i] for i in staging)  # 凭证采纳前已校验可行，此处仅为防御性保守值
    high = max(sum(point[i] for i in staging) for point in vertices)
    low = min(sum(point[i] for i in staging) for point in vertices)
    candidate = high.numerator // high.denominator
    floor_low = -(-low.numerator // low.denominator)
    for total in range(candidate, floor_low - 1, -1):
        if _consistent(caps, equations + [(frozenset(staging), total)]):
            return total
    return 0  # 凭证一致时不可达


def staging_bags(ctx, group):
    """合压组内仍留在暂存位的袋（按凭证登记顺序）。"""
    bags = []
    for bag in group['bags']:
        row = ctx.db.execute('SELECT grams, place FROM holdings WHERE id=?', (bag['share'],)).fetchone()
        if row and row['grams'] > 0 and row['place'] == group['stage']:
            bags.append(bag)
    return bags


def group_system(ctx, group):
    """合压组的逐袋升数约束：压前升数上限、合压总升数与已采纳补录。"""
    index = {bag['share']: i for i, bag in enumerate(group['bags'])}
    equations = [(frozenset(index.values()), group['total'])]
    for reading in group['readings']:
        equations.append((frozenset(index[share] for share in reading['shares']), reading['liters']))
    staging = [index[bag['share']] for bag in staging_bags(ctx, group)]
    return [bag['cap'] for bag in group['bags']], equations, staging


def group_occupancy(ctx, group):
    caps, equations, staging = group_system(ctx, group)
    return _max_occupancy(caps, equations, staging)


def group_bounds(ctx, group):
    """各袋在当前凭证下的逐袋升数上下界，供台账说明余量依据。"""
    caps, equations, _ = group_system(ctx, group)
    vertices = _vertices(caps, equations)
    bounds = {}
    for i, bag in enumerate(group['bags']):
        if vertices:
            bounds[bag['share']] = [min(point[i] for point in vertices),
                                    max(point[i] for point in vertices)]
        else:
            bounds[bag['share']] = [Fraction(0), Fraction(caps[i])]
    return bounds


def group_of(ctx, item):
    """份额所属的合压凭证；单份压实或未压实份额返回 None。"""
    key = item.get('compact')
    if not key:
        return None
    obj = ctx.find(key)
    return obj if obj and obj['kind'] == '合压批次' else None


def occupied(ctx, place):
    """暂存位占用口径：普通份额实测升数加各合压组余料的保守占用。"""
    total = ledger.used(ctx, place)
    for group in ctx.all('合压批次'):
        if group['stage'] == place:
            total += group_occupancy(ctx, group) - sum(bag['cap'] for bag in staging_bags(ctx, group))
    return total


def allowance(ctx, target):
    pending = ledger.holdings(ctx, 'place', ledger.PENDING)
    blocked = any(ctx.get(item['batch'], '批次')['original_category'] == target['category'] or
                  ctx.get(item['batch'], '批次')['category'] == target['category'] for item in pending)
    if blocked or active(ctx, target['category']) is None:
        return 0
    return max(0, target['capacity'] - occupied(ctx, target['id']) - reserved(ctx, target['id']))


def isolation_place(ctx, liters):
    for target in ctx.all('暂存位'):
        if target['mode'] == '隔离' and target['capacity'] - ledger.used(ctx, target['id']) >= liters:
            return target['id']
    return ledger.PENDING


def isolate(ctx, item, output, state, scope):
    place = isolation_place(ctx, item['liters'])
    return ledger.transfer(ctx, item, place, key=output, grams=item['grams'], liters=item['liters'],
                           received_liters=item['liters'], state=state, scope=scope)


def seal_group(ctx, group, state, scope, order):
    """观察要求隔离时就地封控整组未装走物料，继续占用当前暂存容量。"""
    updated = []
    for bag in group['bags']:
        row = ctx.db.execute('SELECT grams, place FROM holdings WHERE id=?', (bag['share'],)).fetchone()
        if row and row['grams'] > 0 and row['place'] == group['stage']:
            ctx.db.execute('UPDATE holdings SET state=?, scope=?, evidence=? WHERE id=?',
                           (state, scope, ctx.id, bag['share']))
            updated.append({'share': bag['share'], 'place': group['stage'], 'result': '就地封控'})
    if group['status'] != '封控':
        ctx.update(group, status='封控', sealed_scope=scope, sealed_order=order, sealed_evidence=ctx.id)
    return updated


def arrive(ctx):
    cycle = ctx.get(ctx.key, '周期')
    require(cycle['state'] == '运行', '周期未运行')
    item = ledger.share(ctx, ctx.data['share'])
    require(item['cycle'] == ctx.key and item['place'] == cycle['path'][-1], '无末段实物可接收')
    stage_obj = ctx.get(cycle['stage'], '暂存位')
    require(ctx.data['separator'] == stage_obj['separator'], '分离器不匹配')
    category = text(ctx.data['category'], '到达实测类别')
    evidence = text(ctx.data['evidence'], '到达实测凭证')
    liters = integer(ctx.data['liters'], '到达升数')
    quota = ctx.db.execute('SELECT liters FROM reservations WHERE cycle=?', (ctx.key,)).fetchone()[0]
    free = stage_obj['capacity'] - occupied(ctx, stage_obj['id']) - reserved(ctx, stage_obj['id'], ctx.key)
    batch = ctx.get(item['batch'], '批次')
    mixed = category != cycle['category'] or item['state'] in ('在途混物', '混物处置')
    rejected = mixed or item['state'] != '正常' or batch['category'] != category
    reason = '正常线拒收：错类或在途隔离' if rejected else None
    if rejected:
        place = isolation_place(ctx, liters)
        state = '混物处置' if mixed else '站内隔离'
    elif liters > free or liters > quota:
        place, state = ledger.PENDING, '到站超额待转'
        reason = '实测到达超过可用预留'
    else:
        place, state = stage_obj['id'], '正常'
    receipt = ctx.data['receipt']
    ctx.create(receipt, '分离器接收单', cycle=ctx.key, incoming=item['id'], share=ctx.data['output'],
               separator=stage_obj['separator'], category=category, declared=batch['category'],
               disposition=place, evidence_ref=evidence, reason=reason)
    result = ledger.measured(ctx, item, place, state=state)
    ctx.db.execute('UPDATE reservations SET liters=max(0,liters-?) WHERE cycle=?', (liters, ctx.key))
    ctx.update(cycle)
    return {**result, 'accepted_normal': reason is None, 'reason': reason, 'receipt': receipt}


def place_pending(ctx):
    target = ctx.get(ctx.key, '暂存位')
    require(target['mode'] == '隔离', '待转实物仅可转入隔离位')
    item = ledger.share(ctx, ctx.data['share'])
    require(item['place'] == ledger.PENDING, '实物不在隔离待转位')
    liters = integer(ctx.data['liters'], '隔离实测升数')
    require(ledger.used(ctx, ctx.key) + liters <= target['capacity'], '隔离位余量不足')
    text(ctx.data['evidence'], '隔离转位证据')
    result = ledger.measured(ctx, item, ctx.key)
    ctx.update(target)
    return result


def compact(ctx):
    machine = ctx.get(ctx.key, '压实机')
    item = ledger.share(ctx, ctx.data['share'])
    stage_obj = ctx.get(item['place'], '暂存位')
    require(stage_obj['separator'] == machine['separator'] and stage_obj['mode'] == '正常' and
            item['state'] == '正常' and not item['compact'], '份额不具备压实条件')
    batch = ctx.get(item['batch'], '批次')
    require(stage_obj['category'] == batch['category'], '当前类别与正常暂存位不符')
    success = ctx.data['success']
    require(type(success) is bool, '压实结果须为布尔值')
    evidence = text(ctx.data['evidence'], '压实凭证')
    liters = integer(ctx.data['liters'], '压实后容积') if success else item['liters']
    require(liters <= item['liters'], '压实后容积不可增加')
    record = ctx.data['record']
    reason = None if success else text(ctx.data['reason'], '压实失败原因')
    ctx.create(record, '压实批次', machine=ctx.key, share=item['id'], success=success, grams=item['grams'],
               before=item['liters'], after=liters, evidence_ref=evidence, reason=reason)
    if success:
        ledger.revolume(ctx, item, liters, record)
    ctx.update(machine, latest=record)
    return {'ok': success, 'record': record, 'reason': reason, 'liters': liters}


def co_compact(ctx):
    """同一正常暂存位的两到四袋同类整份合压，凭证只记总升数。"""
    machine = ctx.get(ctx.key, '压实机')
    shares = ctx.data['shares']
    require(isinstance(shares, list) and all(isinstance(share, str) for share in shares) and
            2 <= len(shares) <= 4, '合压需要同一正常暂存位的两到四袋')
    require(len(set(shares)) == len(shares), '合压袋重复')
    items = [ledger.share(ctx, share) for share in shares]
    stage_obj = ctx.get(items[0]['place'], '暂存位')
    require(stage_obj['separator'] == machine['separator'] and stage_obj['mode'] == '正常',
            '合压袋须在同一正常暂存位')
    bags = []
    for item in items:
        require(item['place'] == stage_obj['id'], '合压袋须在同一正常暂存位')
        require(item['state'] == '正常' and not item['compact'], '份额不具备合压条件')
        batch = ctx.get(item['batch'], '批次')
        require(batch['category'] == stage_obj['category'], '当前类别与正常暂存位不符')
        bags.append({'share': item['id'], 'batch': item['batch'], 'grams': item['grams'], 'cap': item['liters']})
    total = integer(ctx.data['liters'], '合压总升数')
    require(total <= sum(bag['cap'] for bag in bags), '合压总升数不可超过压前合计')
    record = ctx.data['record']
    ctx.create(record, '合压批次', machine=ctx.key, stage=stage_obj['id'], category=stage_obj['category'],
               bags=bags, total=total, evidence_ref=text(ctx.data['evidence'], '合压凭证'),
               readings=[], loaded=[], status='正常')
    for item in items:
        ctx.db.execute('UPDATE holdings SET compact=?, evidence=? WHERE id=?', (record, ctx.id, item['id']))
    ctx.update(machine, latest=record)
    return {'ok': True, 'record': record, 'liters': total, 'shares': shares,
            'occupancy': occupied(ctx, stage_obj['id']), 'allowance': allowance(ctx, stage_obj)}


def co_reading(ctx):
    """补录仍在暂存位的指定袋组合计读数，与已采纳凭证矛盾即退回。"""
    group = ctx.get(ctx.key, '合压批次')
    require(group['status'] == '正常', '合压组已封控，暂停补录')
    shares = ctx.data['shares']
    require(isinstance(shares, list) and shares and all(isinstance(share, str) for share in shares),
            '补录须指定袋组')
    require(len(set(shares)) == len(shares), '补录袋重复')
    index = {bag['share']: i for i, bag in enumerate(group['bags'])}
    require(all(share in index for share in shares), '补录袋不在合压组')
    staging = {bag['share'] for bag in staging_bags(ctx, group)}
    require(all(share in staging for share in shares), '补录袋已不在暂存位')
    liters = integer(ctx.data['liters'], '补录升数')
    evidence = text(ctx.data['evidence'], '补录凭证')
    caps, equations, _ = group_system(ctx, group)
    candidate = equations + [(frozenset(index[share] for share in shares), liters)]
    if not _consistent(caps, candidate):
        violation = _forced_violation(caps, candidate)
        if violation is not None:
            pivot, value = violation
            require(False, f"补录与已采纳凭证无法同时成立：{group['bags'][pivot]['share']}将被压到{value}升")
        require(False, '补录与已采纳凭证无法同时成立')
    reading = {'shares': shares, 'liters': liters, 'evidence_ref': evidence,
               'event': ctx.id, 'at': ctx.event['at']}
    ctx.update(group, readings=[*group['readings'], reading])
    stage_obj = ctx.get(group['stage'], '暂存位')
    return {'ok': True, 'record': ctx.key, 'reading': reading,
            'occupancy': occupied(ctx, group['stage']), 'allowance': allowance(ctx, stage_obj)}


def new_box(ctx, key, category, capacity, generation, opened_at):
    ctx.create(key, '容器', category=category, capacity=integer(capacity, '容器容量', 1),
               generation=generation, state='空箱', opened_at=opened_at, manifest=[])


def container(ctx):
    require(bool(ctx.all('分离器')), '须先登记本站分离器')
    category = text(ctx.data['category'], '容器类别')
    require(active(ctx, category) is None and not any(box['category'] == category for box in ctx.all('容器')),
            '该类别已有容器历史，须通过换箱登记')
    require(ctx.generation == 1, '首箱代次须为 1')
    new_box(ctx, ctx.key, category, ctx.data['capacity'], 1, ctx.event['at'])
    return {}


def load_into(ctx, box, data):
    require(box['state'] in ('空箱', '在用'), '容器不可装箱')
    require(instant(ctx.event['at']) >= instant(box['opened_at']), '装箱早于容器启用')
    item = ledger.share(ctx, data['share'])
    group = group_of(ctx, item)
    if group is not None:
        require(group['status'] == '正常', '合压组已封控，停止正常装箱')
    require(item['compact'] and item['state'] == '正常', '份额未合格压实')
    require(data['batch'] == item['batch'], '父批次不匹配')
    category = ctx.get(item['batch'], '批次')['category']
    require(category == box['category'], '容器类别不符')
    liters = integer(data['liters'], '装箱实测升数', 1)
    space = box['capacity'] - ledger.used(ctx, box['id'])
    require(liters <= space, '容器余量不足')
    evidence = text(data['evidence'], '装箱证据')
    result = ledger.transfer(ctx, item, box['id'], key=data['output'], grams=item['grams'],
                             liters=item['liters'], received_liters=liters, state='箱内')
    if group is not None:
        loaded = [*group['loaded'], {'share': item['id'], 'batch': item['batch'], 'grams': item['grams'],
                                     'liters': liters, 'event': ctx.id, 'at': ctx.event['at']}]
        ctx.update(group, loaded=loaded)
    line = {**result, 'compaction': item['compact'], 'event': ctx.id, 'at': ctx.event['at'], 'evidence_ref': evidence}
    state = '满载' if liters == space else '在用'
    ctx.update(box, manifest=[*box['manifest'], line], state=state)
    receipt = {**line, 'container_state': state}
    if group is not None:
        stage_obj = ctx.get(group['stage'], '暂存位')
        receipt.update(group=group['id'], occupancy=occupied(ctx, group['stage']),
                       allowance=allowance(ctx, stage_obj))
    return receipt


def load(ctx):
    return load_into(ctx, ctx.get(ctx.key, '容器'), ctx.data)


def swap(ctx):
    box = ctx.get(ctx.key, '容器')
    require(box['state'] == '满载', '仅满载容器可以换箱')
    now = instant(ctx.event['at'])
    require(now >= instant(box['opened_at']), '封存早于启用')
    require(all(now >= instant(line['at']) for line in box['manifest']), '封存早于已知装箱')
    known = [item for item in ctx.all('称重') if item.get('container') == ctx.key and item['state'] == '在用称重']
    require(all(now >= instant(item['measured_at']) for item in known), '封存早于已知称重')
    known.sort(key=lambda item: (instant(item['measured_at']), item['arrival']))
    ledger_grams = sum(line['grams'] for line in box['manifest'])
    baseline = known[-1]['grams'] if known else ledger_grams
    sealed = {'manifest': box['manifest'], 'known_weights': [item['id'] for item in known],
              'grams': baseline, 'ledger_grams': ledger_grams, 'weighing_delta': baseline - ledger_grams,
              'liters': ledger.used(ctx, ctx.key)}
    ctx.update(box, state='封存', sealed_at=ctx.event['at'], sealed=sealed)
    ctx.checkpoint('旧箱封存后、新箱启用前')
    new_id = ctx.data['new']
    new_box(ctx, new_id, box['category'], box['capacity'], box['generation'] + 1, ctx.event['at'])
    loading = ctx.data.get('load')
    require(loading is None or isinstance(loading, dict), '换箱联动作业须为对象')
    result = load_into(ctx, ctx.get(new_id, '容器'), loading) if loading is not None else None
    return {'sealed': sealed, 'new': new_id, 'new_generation': box['generation'] + 1, 'loading': result,
            'allowance': {target['id']: allowance(ctx, target) for target in ctx.all('暂存位')
                          if target['mode'] == '正常' and target['category'] == box['category']}}


def weigh(ctx):
    measured = instant(ctx.data['measured_at'])
    require(measured <= instant(ctx.event['at']), '称量时刻晚于登记时刻')
    grams = integer(ctx.data['grams'], '称量克数')
    responsible = text(ctx.data['responsible'], '称重责任人')
    evidence = text(ctx.data['evidence'], '称重证据')
    category = text(ctx.data['category'], '称重类别')
    reference = ctx.data.get('container')
    generation = ctx.data.get('container_generation')
    if reference is not None:
        text(reference, '容器引用')
    if generation is not None:
        integer(generation, '容器代次', 1)
    candidates = [box for box in ctx.all('容器') if box['category'] == category and
                  (reference is None or box['id'] == reference) and
                  (generation is None or box['generation'] == generation) and
                  instant(box['opened_at']) <= measured and
                  ('sealed_at' not in box or measured <= instant(box['sealed_at']))]
    arrival = ctx.db.execute('SELECT coalesce(max(seq),0)+1 FROM events').fetchone()[0]
    data = {'grams': grams, 'measured_at': ctx.data['measured_at'], 'responsible': responsible,
            'evidence_ref': evidence, 'category': category, 'arrival': arrival}
    if len(candidates) != 1:
        ctx.create(ctx.key, '称重', **data, state='待核', candidates=[box['id'] for box in candidates])
        return {'state': '待核', 'reason': '称重无法唯一绑定容器代次'}
    box = candidates[0]
    data.update(container=box['id'], container_generation=box['generation'])
    if box['state'] != '封存':
        ctx.create(ctx.key, '称重', **data, state='在用称重')
        return {'state': '在用称重', 'container': box['id'], 'container_generation': box['generation']}
    delta = grams - box['sealed']['grams']
    reason = text(ctx.data['reason'], '迟到称重更正理由')
    ctx.create(ctx.key, '称重', **data, state='封存迟到')
    record = ctx.data['correction']
    ctx.create(record, '封存更正单', **data, delta=delta, baseline=box['sealed']['grams'],
               reason=reason, weight=ctx.key, seal_evidence=box['evidence'], sealed_version=box['version'])
    return {'state': '封存迟到', 'correction': record, 'delta': delta,
            'container': box['id'], 'container_generation': box['generation']}


HANDLERS = {'separator': separator, 'press': press, 'stage': stage, 'arrive': arrive,
            'place_pending': place_pending, 'compact': compact, 'co_compact': co_compact,
            'co_reading': co_reading, 'container': container, 'load': load, 'swap': swap, 'weigh': weigh}
