"""中央站接收、压实、换箱和封存称重更正。"""

from . import ledger, relocation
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


def allowance(ctx, target):
    pending = ledger.holdings(ctx, 'place', ledger.PENDING)
    blocked = any(ctx.get(item['batch'], '批次')['original_category'] == target['category'] or
                  ctx.get(item['batch'], '批次')['category'] == target['category'] for item in pending)
    if blocked or active(ctx, target['category']) is None:
        return 0
    return max(0, target['capacity'] - ledger.used(ctx, target['id']) - reserved(ctx, target['id']))


def isolation_place(ctx, liters):
    for target in ctx.all('暂存位'):
        if target['mode'] == '隔离' and target['capacity'] - ledger.used(ctx, target['id']) >= liters:
            return target['id']
    return ledger.PENDING


def isolate(ctx, item, output, state, scope):
    place = isolation_place(ctx, item['liters'])
    return ledger.transfer(ctx, item, place, key=output, grams=item['grams'], liters=item['liters'],
                           received_liters=item['liters'], state=state, scope=scope)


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
    free = stage_obj['capacity'] - ledger.used(ctx, stage_obj['id']) - reserved(ctx, stage_obj['id'], ctx.key)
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
    line = {**result, 'compaction': item['compact'], 'event': ctx.id, 'at': ctx.event['at'], 'evidence_ref': evidence}
    state = '满载' if liters == space else '在用'
    ctx.update(box, manifest=[*box['manifest'], line], state=state)
    return {**line, 'container_state': state}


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


def relocation_plan(ctx):
    """一张转位单恢复一个类别：从当前位置拟出逐步整份搬运顺序。

    事件对象即新转位单 ID（``expect: 0``）。拟单只登记裁定与步骤，
    不移动实物、不占用隔离位、不改变输送额度；办不成也落单并明确答复。
    """
    category = text(ctx.data['category'], '转位目标类别')
    require(relocation.pending_of_category(ctx, category),
            f'{category} 当前没有站端隔离待转份额，无需开立转位单')
    tokens = relocation.normalize_declarations(ctx, ctx.data['items'])
    plan = relocation.build_plan(ctx, category, tokens, strict_coverage=True)
    order_id = ctx.key
    ctx.create(order_id, '转位单', category=category, state=plan['state'],
               feasible=plan['feasible'], answer=plan['answer'], reason=plan.get('reason'),
               blocked=plan.get('diagnosis'), slots=plan['slots'], queue=plan.get('queue'),
               items=_declaration_snapshot(ctx.data['items']),
               steps=plan['steps'], progress=0, policy='single', application=None,
               selected=None, created_at=ctx.event['at'])
    return {'order': order_id, 'category': category, 'feasible': plan['feasible'],
            'state': plan['state'], 'answer': plan['answer'], 'reason': plan.get('reason'),
            'steps': [relocation._public_step(step) for step in plan['steps']],
            'progress': 0, 'total': len(plan['steps']), 'blocked': plan.get('diagnosis'),
            'queue': plan.get('queue'), 'slots': plan['slots']}


def _declaration_snapshot(declarations):
    """把申请清单原样存入转位单对象（规范化校验已在规划阶段完成）。"""
    return [{'share': entry['share'], 'allowed': list(entry['allowed'])} for entry in declarations]


def relocation_dispatch(ctx):
    """同一份现场申请对多个待转类别分别拟单，并按站内稳定取舍选定先恢复线。

    事件对象是新的「转位申请」ID；可为每个类别用 ``order_ids`` 指定转位单 ID。
    每个候选类别都生成一张安全拟单（可行或办不成），回执的 ``selection``
    说明选定规则、各候选排队时刻与步数，值班员据此看清为何该类先恢复。
    """
    policy = ctx.data.get('policy', relocation.POLICY_WAIT_FIRST)
    require(policy in relocation.POLICY_LABELS, '未知站内取舍策略')
    declarations = ctx.data['items']
    tokens_all = relocation.normalize_declarations(ctx, declarations)
    raw_categories = ctx.data.get('categories')
    if raw_categories is None:
        categories = sorted({relocation.category_of(ctx, item['batch'])
                             for item in ledger.holdings(ctx, 'place', ledger.PENDING)})
    else:
        require(isinstance(raw_categories, list) and raw_categories, '候选类别列表须非空')
        categories = [text(category, '候选类别') for category in raw_categories]
    order_ids = ctx.data.get('order_ids') or {}
    require(isinstance(order_ids, dict), 'order_ids 须为类别到转位单编号的对象')

    candidates = []
    plans = {}
    for category in categories:
        category_pending = {item['id'] for item in relocation.pending_of_category(ctx, category)}
        tokens = [token for token in tokens_all
                  if token['from'] != ledger.PENDING or token['share'] in category_pending]
        plan = relocation.build_plan(ctx, category, tokens, strict_coverage=False)
        order_id = text(order_ids.get(category) or f'{ctx.key}/转位单/{category}', '转位单编号')
        plans[category] = (plan, order_id)
        candidates.append(relocation.candidate_summary(category, plan, order_id))

    chosen = relocation.select_wait_first(candidates) if policy == relocation.POLICY_WAIT_FIRST else None
    reason = relocation.selection_reason(policy, chosen, candidates)
    chosen_category = chosen['category'] if chosen else None

    application_id = ctx.key
    ctx.create(application_id, '转位申请', policy=policy, categories=categories,
               items=_declaration_snapshot(declarations), selection_policy=policy,
               selected_category=chosen_category, selected_order=chosen['order'] if chosen else None,
               selection_reason=reason,
               candidates=[{key: candidate[key] for key in
                            ('category', 'order', 'feasible', 'state', 'queue', 'step_count',
                             'relocations', 'pending_steps', 'answer', 'reason')}
                           for candidate in candidates],
               created_at=ctx.event['at'])
    orders = []
    for category in categories:
        plan, order_id = plans[category]
        selected = chosen_category == category
        ctx.create(order_id, '转位单', category=category,
                   state='选定待执行' if selected and plan['feasible'] else
                   ('拟成备选' if plan['feasible'] else '办不成'),
                   feasible=plan['feasible'], answer=plan['answer'], reason=plan.get('reason'),
                   blocked=plan.get('diagnosis'), slots=plan['slots'], queue=plan.get('queue'),
                   items=_declaration_snapshot(declarations), steps=plan['steps'],
                   progress=0, policy=policy, application=application_id, selected=selected,
                   created_at=ctx.event['at'])
        order_obj = ctx.find(order_id)
        orders.append({'order': order_id, 'category': category, 'version': order_obj['version'],
                       'feasible': plan['feasible'], 'state': '选定待执行' if selected and plan['feasible'] else
                       ('拟成备选' if plan['feasible'] else '办不成'),
                       'selected': selected, 'step_count': len(plan['steps']),
                       'relocations': plan['relocations'], 'pending_steps': plan['pending_steps'],
                       'steps': [relocation._public_step(step) for step in plan['steps']],
                       'answer': plan['answer'], 'reason': plan.get('reason'),
                       'queue': plan.get('queue'), 'slots': plan['slots']})
    return {'application': application_id, 'policy': policy, 'selection_reason': reason,
            'selected_category': chosen_category,
            'selected_order': chosen['order'] if chosen else None,
            'selection': {'policy': policy, 'rule': relocation.POLICY_LABELS[policy],
                          'selected_category': chosen_category,
                          'selected_order': chosen['order'] if chosen else None,
                          'candidates': [{key: candidate[key] for key in
                                          ('category', 'order', 'feasible', 'state', 'queue',
                                           'steps', 'step_count', 'relocations', 'pending_steps',
                                           'answer', 'reason')}
                                         for candidate in candidates]},
            'orders': orders}


def relocation_confirm(ctx):
    """值班员逐笔提交实测凭证，对着当前实物核销转位单的下一步。

    核对顺序：单号与状态 → 步骤序号必须是下一笔 → 份额/来源/目的/允许
    去向 → 当前实物位置与整份克数、升数读数 → 目的位剩余容积。全部通过
    才走 ledger 双边分录并推进单上进度；任一不符整体回滚，进度不动。
    同一事件 ID 原样重交由 Store 幂等返回原回执，不会二次入账。
    """
    order = ctx.get(ctx.key, '转位单')
    require(order.get('feasible'), '该转位单已裁定办不成，没有可核销的搬运步骤')
    step_no = integer(ctx.data['step'], '步骤序号', 1)
    steps = order['steps']
    require(1 <= step_no <= len(steps), '步骤序号超出转位单范围')
    step = steps[step_no - 1]
    require(step['status'] == 'pending', f'第 {step_no} 步已核销，不得重复入账')
    require(step_no == order['progress'] + 1, '只能按拟单顺序核销当前下一笔')
    require(order['state'] != '完成', '转位单已全部核销完成')

    share_id = text(ctx.data['share'], '确认份额')
    require(share_id == step['share'], '实测份额与拟单步骤不一致')
    source = text(ctx.data['source'], '来源位')
    destination = text(ctx.data['destination'], '目的位')
    require(source == step['from'], '实测来源位与拟单步骤不一致')
    require(destination == step['to'] and destination in step['allowed'],
            '实测目的位不在该笔获准去向或与拟单不符')

    item = ledger.share(ctx, share_id)
    require(item['place'] == source, f'实物当前不在申报来源位：实际在 {item["place"]}')
    batch = text(ctx.data['batch'], '父批次')
    require(batch == item['batch'] == step['batch'], '父批次与实物谱系不符')
    grams = integer(ctx.data['grams'], '整份克数', 1)
    source_liters = integer(ctx.data['source_liters'], '来源整份升数', 1)
    liters = integer(ctx.data['liters'], '目的整份升数', 1)
    require(grams == item['grams'],
            f'整份克数读数与当前实物不符：凭证 {grams} 克，账上 {item["grams"]} 克')
    require(source_liters == item['liters'],
            f'来源整份升数读数与当前实物不符：凭证 {source_liters} 升，账上 {item["liters"]} 升')

    target = ctx.get(destination, '暂存位')
    require(target['mode'] == '隔离', '转位目的位必须是隔离位')
    free_liters = target['capacity'] - ledger.used(ctx, destination)
    require(liters <= free_liters,
            f'目的位剩余容积不足：{destination} 容量 {target["capacity"]} 升、'
            f'当前仅剩 {free_liters} 升，本笔整份读数 {liters} 升')
    evidence = text(ctx.data['evidence'], '实测凭证')
    text(ctx.data['output'], '目的新份额')

    result = ledger.measured(ctx, item, destination)

    done_step = {**step, 'status': 'done', 'confirmed_at': ctx.event['at'],
                 'evidence_ref': evidence, 'event': ctx.id, 'ledger': result}
    new_steps = [done_step if index == step_no - 1 else item_step
                 for index, item_step in enumerate(steps)]
    progress = order['progress'] + 1
    state = '完成' if progress == len(steps) else '执行中'
    ctx.update(order, steps=new_steps, progress=progress, state=state,
               last_confirm={'event': ctx.id, 'step': step_no, 'at': ctx.event['at'],
                             'evidence_ref': evidence})
    return {**result, 'order': ctx.key, 'step': step_no, 'progress': progress,
            'total': len(steps), 'order_state': state, 'evidence_ref': evidence,
            'destination_capacity': target['capacity'],
            'destination_free_after': target['capacity'] - ledger.used(ctx, destination)}


HANDLERS = {'separator': separator, 'press': press, 'stage': stage, 'arrive': arrive,
            'place_pending': place_pending, 'compact': compact, 'container': container,
            'load': load, 'swap': swap, 'weigh': weigh,
            'relocation_plan': relocation_plan, 'relocation_dispatch': relocation_dispatch,
            'relocation_confirm': relocation_confirm}
