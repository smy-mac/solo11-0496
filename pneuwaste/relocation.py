"""转位单规划与站内取舍。

首版边界（见 README「转位单」一节）：

* 一张转位单只恢复一个类别，该类别在 ``站端隔离待转位`` 的全部整份待转
  份额都必须在申请清单中给出允许落入的隔离位；
* 只搬运清单中列出的有效整份实物：已在隔离位的实物按授权在隔离位之间
  整份迁移，待转份额从 ``站端隔离待转位`` 直接落入隔离位；
* 每一步都要求目的位当前剩余容积放得下整份，落账后才释放来源；
* 不设地面中转、不拆份、不借正常暂存位过渡；
* 清单未列出的隔离位实物（以及任何不在清单中的占用）始终按原位固定
  障碍物计入容积。

规划只读取当前实物账，不写账、不占位；逐步实测核销由
``station.relocation_confirm`` 对着当时的实物再核对一次后才落账。
"""
from collections import deque
from datetime import datetime, timezone

from . import ledger
from .store import instant, require, text

PENDING = ledger.PENDING

_EPOCH_MAX = datetime.max.replace(tzinfo=timezone.utc)

#: 站内取舍策略：等得最久（最早进入待转）的类别先恢复。
POLICY_WAIT_FIRST = 'wait_first'
POLICY_LABELS = {
    POLICY_WAIT_FIRST: '等得最久优先（按待转排队时刻 FIFO，同刻按类别编号稳定排序）',
}

#: 状态空间上限，防止异常大清单把规划拖死；现场单规模远小于此。
STATE_LIMIT = 200000


def category_of(ctx, batch_id):
    batch = ctx.find(batch_id)
    require(batch is not None and batch['kind'] == '批次', f'找不到批次对象：{batch_id}')
    return batch['original_category'] if batch.get('original_category') else batch['category']


def pending_of_category(ctx, category):
    """该类别当前仍在站端隔离待转位、且 grams>0 的全部整份份额。"""
    result = []
    for item in ledger.holdings(ctx, 'place', PENDING):
        if category_of(ctx, item['batch']) == category:
            result.append(item)
    return result


def queue_info(ctx, category):
    """类别待转排队信息：以每份待转份额进入待转位的事件时刻为准。"""
    shares = pending_of_category(ctx, category)
    if not shares:
        return None
    rows = []
    for item in shares:
        row = ctx.db.execute('SELECT seq, occurred_at FROM events WHERE id=?',
                             (item['evidence'],)).fetchone()
        rows.append({'share': item['id'], 'grams': item['grams'], 'liters': item['liters'],
                     'since': row['occurred_at'] if row else None,
                     'seq': row['seq'] if row else None})
    earliest = min(rows, key=lambda r: (
        instant(r['since']) if r['since'] else _EPOCH_MAX,
        r['seq'] if r['seq'] is not None else 1 << 30, r['share']))
    return {'since': earliest['since'], 'seq': earliest['seq'], 'shares': rows}


def isolation_slots(ctx):
    """返回 {隔离位 id: {'capacity': int, 'used': int}}，按对象编号排序。"""
    slots = {}
    for obj in ctx.all('暂存位'):
        if obj['mode'] == '隔离':
            slots[obj['id']] = {'capacity': obj['capacity'], 'used': ledger.used(ctx, obj['id'])}
    return dict(sorted(slots.items()))


def normalize_declarations(ctx, declarations):
    """校验申请清单并规范化为规划令牌。

    每条 ``{"share": 份额id, "allowed": [隔离位id, ...]}`` 描述一份获准
    搬动的有效整份实物，以及它允许放入的隔离位。
    """
    require(isinstance(declarations, list) and declarations, '转位申请须列出可搬动的整份实物')
    tokens = []
    seen = set()
    for raw in declarations:
        require(isinstance(raw, dict), '搬运清单条目须为对象')
        share_id = text(raw.get('share'), '可搬实物份额')
        require(share_id not in seen, f'搬运清单重复列出同一份实物：{share_id}')
        seen.add(share_id)
        allowed_raw = raw.get('allowed')
        require(isinstance(allowed_raw, list) and allowed_raw and
                all(isinstance(x, str) and x.strip() for x in allowed_raw),
                f'{share_id} 须给出至少一个允许放入的隔离位')
        allowed = []
        for slot_id in allowed_raw:
            sid = text(slot_id, f'{share_id} 的允许隔离位')
            require(sid not in allowed, f'{share_id} 的允许去向重复：{sid}')
            stage = ctx.get(sid, '暂存位')
            require(stage['mode'] == '隔离', f'允许去向 {sid} 不是隔离位')
            allowed.append(sid)
        item = ledger.share(ctx, share_id)
        place = item['place']
        if place != PENDING:
            current = ctx.find(place)
            require(current is not None and current['kind'] == '暂存位' and
                    current['mode'] == '隔离',
                    f'可搬实物 {share_id} 当前不在隔离位或待转位：{place}')
        tokens.append({
            'share': item['id'], 'batch': item['batch'],
            'batch_category': category_of(ctx, item['batch']),
            'grams': item['grams'], 'liters': item['liters'],
            'state': item['state'], 'scope': item['scope'],
            'from': place, 'allowed': allowed,
        })
    return tokens


def _public_step(step):
    return {key: step[key] for key in (
        'index', 'kind', 'share', 'batch', 'grams', 'liters', 'from', 'to', 'allowed')}


def build_plan(ctx, category, tokens, *, strict_coverage):
    """从当前实物位置做确定性 BFS，求最短可执行搬运序列。

    ``strict_coverage=True`` 时，目标类别每份待转份额都必须在令牌清单中，
    且清单中的待转令牌必须属于目标类别；违例抛 ``Reject``（申请本身不成立）。
    批次调度对每个候选类别调用时用 ``strict_coverage=False``，把覆盖不全
    记为该候选单 ``feasible=False`` 的裁定。
    """
    target_pending = pending_of_category(ctx, category)
    target_pending_ids = {item['id'] for item in target_pending}
    pending_tokens = [t for t in tokens if t['from'] == PENDING]
    for token in pending_tokens:
        if token['batch_category'] != category:
            require(not strict_coverage,
                    f'转位单目标类别为 {category}，清单却列入 {token["batch_category"]} 的待转份额 {token["share"]}')
    declared_pending = {t['share'] for t in pending_tokens}
    missing = sorted(target_pending_ids - declared_pending)
    if strict_coverage:
        require(not missing,
                f'{category} 尚有 {len(missing)} 份待转份额未列入申请（都得有去处）：' + '、'.join(missing))

    slots = isolation_slots(ctx)
    queue_info_map = queue_info(ctx, category)

    def infeasible(reason, first_moves=None):
        answer = f'本次转位办不成：{reason}。实物原位与 {category} 待转余额照旧，拟单不占隔离位、不恢复输送。'
        return {'feasible': False, 'state': '办不成', 'steps': [], 'reason': reason,
                'answer': answer,
                'diagnosis': {'first_moves': first_moves or [], 'missing_pending': missing},
                'slots': slots, 'queue': queue_info_map,
                'relocations': 0, 'pending_steps': 0}

    # 调度对每个候选类别用宽松模式：清单没覆盖到的待转份额直接裁定该单办不成，
    # 不能因为目标令牌缺失而把「空目标」误判成 0 步可行。
    if missing:
        return infeasible(f'{category} 的待转份额未全部列入本申请（都得有去处）：' + '、'.join(missing))

    # 基础占用 = 各隔离位当前占用减去清单内令牌自身的初始体积；
    # 搜索状态里再按令牌位置叠加，避免把可搬走的实物算成固定障碍。
    base_load = {sid: info['used'] for sid, info in slots.items()}
    for token in tokens:
        if token['from'] in base_load:
            base_load[token['from']] -= token['liters']

    n = len(tokens)
    sizes = [t['liters'] for t in tokens]
    allowed = [t['allowed'] for t in tokens]
    start = tuple(t['from'] for t in tokens)
    goal_indices = [i for i, t in enumerate(tokens) if t['share'] in target_pending_ids]

    def load_at(pos, slot):
        return base_load[slot] + sum(sizes[i] for i, p in enumerate(pos) if p == slot)

    def is_goal(pos):
        return all(pos[i] != PENDING for i in goal_indices)

    parent = {start: None}
    queue = deque([start])
    goal_state = None
    expanded = 0
    while queue:
        pos = queue.popleft()
        if is_goal(pos):
            goal_state = pos
            break
        expanded += 1
        require(expanded <= STATE_LIMIT, '搬运规划状态空间过大，请缩小一次申请的实物范围')
        for i in range(n):
            for destination in allowed[i]:
                if destination == pos[i] or destination not in slots:
                    continue
                if load_at(pos, destination) + sizes[i] > slots[destination]['capacity']:
                    continue
                nxt = list(pos)
                nxt[i] = destination
                nxt = tuple(nxt)
                if nxt in parent:
                    continue
                parent[nxt] = (pos, i, destination)
                queue.append(nxt)

    if goal_state is None:
        first_moves = []
        for i, token in enumerate(tokens):
            for destination in token['allowed']:
                if destination == start[i]:
                    continue
                capacity = slots[destination]['capacity']
                free = capacity - load_at(start, destination)
                need = token['liters']
                first_moves.append({
                    'share': token['share'], 'grams': token['grams'], 'need_liters': need,
                    'from': start[i], 'to': destination, 'free_liters': free,
                    'fits': free >= need, 'shortage_liters': max(0, need - free),
                })
        fit_first = [m for m in first_moves if m['fits']]
        if not fit_first:
            blocked = [m for m in first_moves if not m['fits']]
            detail = '；'.join(
                f"{m['share']}（{m['from']}→{m['to']}，整份 {m['need_liters']} 升）"
                f"目的位仅剩 {m['free_liters']} 升" for m in blocked)
            reason = '没有可执行的第一步：每笔候选搬运的目的位都放不下整份'
            if detail:
                reason += '（' + detail + '）'
        else:
            reason = '虽有放得下的首步，但在不拆份、不中转、不借用正常暂存位的前提下，无法为全部目标待转份额凑出连续去处'
        return infeasible(reason, first_moves)

    # 回溯最短路径并按执行顺序重建每一步的真实来源（兼容一份实物连搬两次）。
    edges = []
    cur = goal_state
    while parent[cur] is not None:
        prev, index, destination = parent[cur]
        edges.append((prev, cur, index, destination))
        cur = prev
    edges.reverse()
    pos = start
    steps = []
    relocation_count = 0
    pending_count = 0
    for number, (_prev, _nxt, index, destination) in enumerate(edges, start=1):
        token = tokens[index]
        source = pos[index]
        is_pending_step = source == PENDING
        kind = '待转份额入隔离位' if is_pending_step else '隔离实物转位'
        if is_pending_step:
            pending_count += 1
        else:
            relocation_count += 1
        steps.append({
            'index': number, 'kind': kind, 'share': token['share'], 'batch': token['batch'],
            'grams': token['grams'], 'liters': token['liters'],
            'from': source, 'to': destination, 'allowed': list(token['allowed']),
            'status': 'pending',
        })
        updated = list(pos)
        updated[index] = destination
        pos = tuple(updated)

    answer = (f'拟单可行：{category} 共 {len(steps)} 步'
              f'（隔离位间翻动已隔离实物 {relocation_count} 步，待转整份落入隔离位 {pending_count} 步）；'
              '须按序号逐笔提交实测凭证，每笔核对来源、整份读数、允许去向与剩余容积，'
              '全部核销后该类别待转份额清零，方可重新申请新周期。')
    return {'feasible': True, 'state': '可执行', 'steps': steps, 'reason': None,
            'answer': answer, 'diagnosis': None, 'slots': slots, 'queue': queue_info_map,
            'relocations': relocation_count, 'pending_steps': pending_count}


def plan_for_category(ctx, category, declarations, *, strict_coverage=True):
    tokens = normalize_declarations(ctx, declarations)
    return build_plan(ctx, category, tokens, strict_coverage=strict_coverage)


def candidate_summary(category, plan, order_id):
    return {
        'category': category, 'order': order_id,
        'feasible': plan['feasible'], 'state': plan['state'],
        'queue': plan['queue'], 'steps': [_public_step(s) for s in plan['steps']],
        'step_count': len(plan['steps']),
        'relocations': plan['relocations'], 'pending_steps': plan['pending_steps'],
        'answer': plan['answer'], 'reason': plan.get('reason'),
    }


def select_wait_first(candidates):
    """稳定选择：可行候选中待转排队最早者；时刻相同按事件序、再按类别编号。"""
    feasible = [c for c in candidates if c['feasible'] and c.get('queue')]
    if not feasible:
        return None
    return min(feasible, key=lambda c: (
        instant(c['queue']['since']) if c['queue'].get('since') else _EPOCH_MAX,
        c['queue'].get('seq') or 1 << 30, c['category']))


def selection_reason(policy, chosen, candidates):
    if policy != POLICY_WAIT_FIRST or chosen is None:
        return '没有可行的类别拟单，站内不选定恢复线。'
    timeline = '；'.join(
        f"{c['category']}最早待转 {c['queue']['since']}（排队凭证事件序 {c['queue']['seq']}）"
        if c.get('queue') else f"{c['category']}无待转排队信息"
        for c in candidates)
    rest = [c for c in candidates if c['category'] != chosen['category']]
    rest_text = '；'.join(
        f"{c['category']}拟单{'可行' if c['feasible'] else '办不成'}"
        f"（{c['step_count']} 步，翻动隔离实物 {c['relocations']} 次）"
        for c in rest) or '无其他候选'
    return (f'站内取舍规则：{POLICY_LABELS[policy]}。排队次序：{timeline}。'
            f'候选比对：{rest_text}。空间只够恢复一条线时，选定 {chosen["category"]} '
            f'转位单 {chosen["order"]} 先按序搬运（{chosen["step_count"]} 步，'
            f'其中翻动已隔离废料 {chosen["relocations"]} 次）；'
            '回执与转位单对象均记录本裁定，值班员可凭排队时刻与步数核对为何该类先恢复。'
            '其余类别转位单保留为安全备选，其待转份额继续挂账，输送额度仍为 0。')
