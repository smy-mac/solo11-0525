"""无牵引搭接（tractionless bridge）许可与实报。

受流岗位在离线训练台账中单独记账：弓在段界上搭接两段时，即使中间段无整流器
供电，未隔离段仍能传导，可能把 ``ok`` 电源段接到已隔离段。本模块复用已登记的
弓、导线单元、供电版本和段界，只办理搭接许可、搭接实报和串接（电源—隔离段
连通）认定，不进入既有带槽的过车预核、实绩和磨耗入口。
"""

from . import supply
from .geometry import nonnegative
from .values import ident, parse_fields, require, seconds

# 日常默认办理原则：保住已交付给班组的许可，拒绝后到的冲突申请。
# 另一套 'yield' 原则在班组尚未进入窗口时收回旧单、把窗口让给隔离侧检查。
DEFAULT_POLICY = 'delivered'
POLICIES = ('delivered', 'yield')


def boundary(book, cell, piece):
    """既有过车业务的段界核对：可跨接段界及两侧隔离标志。"""
    other = piece.get('touch')
    if not other:
        return None
    main = cell['section']
    time = piece['interval'][0]
    point = piece['end']
    config = supply.config_at(book, main, time)
    edge = next((r for r in config['boundaries'] if r['other'] == other
                 and r['point'] in (point, piece['start'])), None)
    require(edge and edge['bridge'] and edge['point'] in cell['limits'], 'invalid_boundary_contact')
    states = [supply.state_window(book, section, piece['interval']) for section in (main, other)]
    return dict(edge=edge, states=states, blocked=states[0]['isolated'] != states[1]['isolated'])


def power(book, cell, piece, actual):
    """既有带槽过车预核/实绩的供电与段界上下文。"""
    slot_id = piece['slot']
    start, end = piece['interval']
    if 'condition' in piece:
        require('touch' not in piece, 'independent_boundary_unsupported')
        opening = book.get('opening_conditions', piece['condition'])
        require(opening['cell'] == cell['id'] and opening['cell_version'] == cell['version'] and opening['slot'] == slot_id
                and opening['interval'][0] <= start < end <= opening['interval'][1]
                and all(opening['limits'][0] <= piece[k] <= opening['limits'][1] for k in ('start', 'end')),
                'offline_evidence_mismatch')
        return dict(geometry=opening, slot=opening, reasons=[k for k, passed in
                    [('geometry_unqualified', opening['geometry_ok']), ('voltage_limit', opening['supply_ok'])] if not passed],
                    boundary=None)
    slot = book.get('current_slots', slot_id)
    require(slot['section'] == cell['section'], 'slot_wrong_section')
    require(slot['status'] == 'settled' if actual else slot['status'] in ('planned', 'settled'),
            'slot_unsettled' if actual else 'slot_pending_recheck')
    settled = slot['status'] == 'settled'
    window = slot['actual'] if settled else slot['interval']
    require(window[0] <= start < end <= window[1], 'slot_coverage')
    state = slot['actual_state'] if settled else slot['state']
    config = book.get('supply_versions', f"{slot['section']}/{state['version']}")
    require(cell['id'] in config['cells'] and all(config['limits'][0] <= piece[k] <= config['limits'][1] for k in ('start', 'end')),
            'cell_topology_mismatch')
    from . import geometry
    geo = geometry.current(book, cell['anchor'], start, physical_history=actual)
    assessment = slot['actual_assessment'] if settled else slot['assessment']
    edge = boundary(book, cell, piece)
    reasons = list(assessment['reasons'])
    if not geo['qualified']:
        reasons.append('geometry_unqualified')
    if edge and edge['blocked']:
        reasons.append('isolated_bridge')
    if not actual and not settled and slot['state']['reason'] == 'ok':
        supply.capacity(book, slot, slot['interval'])
    return dict(geometry=geo, slot=slot, reasons=reasons, boundary=edge, topology=config)


PERMIT_FIELDS = dict(permit=ident, bow=ident, cell=ident, main=ident,
                     other=ident, point=nonnegative, interval=supply.interval)
ACTUAL_FIELDS = dict(actual=ident, bow=ident, cell=ident, main=ident,
                     other=ident, point=nonnegative, interval=supply.interval)


def actual_input(value):
    return parse_fields(value, ACTUAL_FIELDS)


def withdraw_input(value):
    return parse_fields(value, dict(permit=ident, at=seconds))


def policy_input(value):
    # at 为值班员办理时刻（不早于窗口起点即可在窗口前申请）；缺省取窗口起点。
    data = parse_fields(value, PERMIT_FIELDS, dict(policy=ident, at=seconds))
    if 'policy' in data:
        require(data['policy'] in POLICIES, 'unknown_bridge_policy')
    return data


def bridge_edge(book, data, time):
    """核对段界登记：弓存在、主导线单元归属主段、两侧段界均可跨接且搭接点合法。"""
    book.get('pantographs', data['bow'])
    cell = book.get('wire_wear_cells', data['cell'])
    require(cell['section'] == data['main'], 'bridge_cell_section_mismatch')
    config = supply.config_at(book, data['main'], time)
    require(data['cell'] in config['cells'], 'bridge_cell_not_in_section')
    book.get('supply_sections', data['other'])
    edge = next((r for r in config['boundaries']
                 if r['other'] == data['other'] and r['point'] == data['point']), None)
    require(edge and edge['bridge'] and data['point'] in config['limits'],
            'invalid_bridge_boundary')
    reverse = supply.config_at(book, data['other'], time)
    mirror = next((r for r in reverse['boundaries']
                   if r['other'] == data['main'] and r['point'] == data['point']), None)
    require(mirror and mirror['bridge'], 'invalid_bridge_boundary')
    return edge


def state_reason(book, section, time):
    return supply.state_at(book, section, time)['reason']


def timeline(book, tickets):
    """时窗端点与覆盖时段内的供电状态变更点合成有序切点（半开时段）。"""
    windows = [t['interval'] for t in tickets]
    lo, hi = min(w[0] for w in windows), max(w[1] for w in windows)
    sections = {s for t in tickets for s in (t['main'], t['other'])}
    cuts = {lo, hi}
    for ticket in tickets:
        cuts.update(ticket['interval'])
    for section in sections:
        cuts.update(r['effective'] for r in book.rows('rectifier_states')
                    if r['section'] == section and lo < r['effective'] < hi)
    return sorted(cuts), sorted(sections)


def active(tickets, time):
    return [t for t in tickets if t['interval'][0] <= time < t['interval'][1]]


def build_graph(tickets, time):
    """该时刻同时有效的搭接构成的无向邻接表，边记录所用单据。"""
    graph = {}
    for ticket in active(tickets, time):
        graph.setdefault(ticket['main'], []).append((ticket['other'], ticket))
        graph.setdefault(ticket['other'], []).append((ticket['main'], ticket))
    return graph


def walk_chains(graph, reasons, source):
    """自电源段深度优先枚举到隔离段的搭接链（无环、止于隔离段）。"""
    found = []

    def visit(node, visited, chain):
        for neighbor, ticket in graph.get(node, []):
            if neighbor in visited:
                continue
            step = dict(section=neighbor, ticket=ticket['id'], bow=ticket['bow'],
                        interval=list(ticket['interval']))
            if reasons.get(neighbor) == 'isolated':
                found.append((neighbor, chain + [step]))
            elif reasons.get(neighbor) in (None, 'unknown_combination'):
                # 未知组合不能当作可传导段，回溯认定与前瞻保护均在此截止。
                continue
            else:
                visit(neighbor, visited | {neighbor}, chain + [step])

    visit(source, {source}, [])
    return found


def analyze(book, tickets):
    """前瞻：按切点逐时段判电源段到隔离段的连通。

    任一时段出现未知供电组合都不能作为断电依据，立即返回 unknown 由调用方拒绝。
    """
    moments, sections = timeline(book, tickets)
    conflicts = []
    for start, end in zip(moments, moments[1:]):
        reasons = {section: state_reason(book, section, start) for section in sections}
        unknown = sorted(s for s, reason in reasons.items() if reason == 'unknown_combination')
        if unknown:
            return dict(ok=False, unknown=unknown, conflicts=conflicts)
        graph = build_graph(tickets, start)
        for source in sorted(s for s, reason in reasons.items() if reason == 'ok'):
            for target, chain in walk_chains(graph, reasons, source):
                conflicts.append(dict(interval=[start, end], source=source,
                                      isolated=target, chain=chain))
    return dict(ok=not conflicts, unknown=[], conflicts=conflicts)


def merge_intervals(intervals):
    merged = []
    for interval in sorted(intervals):
        if merged and interval[0] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], interval[1])
        else:
            merged.append(list(interval))
    return merged


def finding_id(source, target, actual_ids):
    return 'finding:' + source + '->' + target + ':' + '+'.join(actual_ids)


def recompute_findings(book):
    """按全部已受理实报重算串接认定，并与账上旧认定逐键对账。

    只使用物理时刻可证实的供电状态：未知组合不传导，许可不参与（许可仅用于
    审批前瞻）。认定键由电源段、隔离段和链上全部实报组成，迟到实报会改变
    受影响的既有认定；不再成立的旧认定置 obsolete，查询快照仍保留其历史。
    """
    actuals = book.rows('bridge_actuals')
    previous = {row['id']: row for row in book.rows('bridge_findings')}
    if not actuals:
        for row in previous.values():
            book.put('bridge_findings', row['id'], dict(row, obsolete=True))
        return []
    tickets = [dict(a, id=a['actual']) for a in actuals]
    moments, sections = timeline(book, tickets)
    grouped = {}
    for start, end in zip(moments, moments[1:]):
        reasons = {section: state_reason(book, section, start) for section in sections}
        graph = build_graph(tickets, start)
        for source in sorted(s for s, reason in reasons.items() if reason == 'ok'):
            for target, chain in walk_chains(graph, reasons, source):
                actual_ids = tuple(sorted({step['ticket'] for step in chain}))
                grouped.setdefault((source, target, actual_ids), []).append([start, end])
    current = {}
    for (source, target, actual_ids), intervals in sorted(grouped.items()):
        key = finding_id(source, target, list(actual_ids))
        current[key] = dict(id=key, source=source, isolated=target,
                            actuals=list(actual_ids),
                            intervals=merge_intervals(intervals), obsolete=False)
    for key, row in previous.items():
        if key not in current:
            book.put('bridge_findings', key, dict(row, obsolete=True))
    results = []
    for key, row in current.items():
        old = previous.get(key)
        if old is None or any(old[k] != row[k] for k in
                              ('source', 'isolated', 'actuals', 'intervals', 'obsolete')):
            book.put('bridge_findings', key, row)
        results.append(row)
    return sorted(results, key=lambda r: r['id'])


def conflict_detail(analysis):
    """把冲突时段和连到隔离段的搭接链整理进拒绝/收回回执。"""
    first = analysis['conflicts'][0]
    chain = [dict(section=step['section'], permit=step['ticket'], bow=step['bow'],
                  interval=step['interval']) for step in first['chain']]
    return dict(conflict_interval=first['interval'], source=first['source'],
                isolated=first['isolated'], chain=chain, conflicts=analysis['conflicts'])


def grant_permit(book, payload, policy, applied_at):
    bridge_edge(book, payload, applied_at)
    # 已收回的许可不能凭原内容（即使换新申请号）重新发出：班组须凭原回执重新办理。
    for old in book.rows('bridge_permits'):
        if old['status'] != 'withdrawn':
            continue
        same_shape = all(old[k] == payload[k] for k in ('bow', 'cell', 'main', 'other', 'point'))
        covered = old['interval'][0] <= payload['interval'][0] and payload['interval'][1] <= old['interval'][1]
        if same_shape and covered:
            require(False, 'bridge_permit_revoked', permit=old['permit'],
                    superseded_by=old.get('superseded_by'), withdrawn_at=old.get('withdrawn_at'))
    granted = [dict(p, id=p['permit']) for p in book.rows('bridge_permits')
               if p['status'] == 'granted']
    trial = granted + [dict(payload, id=payload['permit'])]
    analysis = analyze(book, trial)
    if analysis['unknown']:
        require(False, 'bridge_supply_unknown', sections=analysis['unknown'])
    if analysis['ok']:
        permit = book.add('bridge_permits', payload['permit'],
                          dict(payload, status='granted', granted_at=applied_at,
                               applied_at=applied_at, policy=policy, displaced=[]))
        return dict(permit=permit, withdrawn=[], policy=policy)
    detail = conflict_detail(analysis)
    if policy == 'delivered':
        require(False, 'bridge_conflict', **detail)
    # yield 原则：只收回尚未进入自身窗口、且出现在冲突链上的旧许可。
    # 许可一旦进入自己的窗口，不能为新申请被追溯收回。
    revoke_ids = {step['ticket'] for item in analysis['conflicts'] for step in item['chain']
                  if step['ticket'] != payload['permit']}
    rows = {p['permit']: p for p in book.rows('bridge_permits')}
    for permit_id in sorted(revoke_ids):
        require(applied_at < rows[permit_id]['interval'][0], 'bridge_permit_window_entered',
                permit=permit_id, entered=rows[permit_id]['interval'][0], **detail)
    withdrawn = []
    for permit_id in sorted(revoke_ids):
        old = rows[permit_id]
        withdrawn.append(book.put('bridge_permits', permit_id,
                                  dict(old, status='withdrawn', superseded_by=payload['permit'],
                                       withdrawn_at=applied_at, withdrawal_reason='yield_policy',
                                       withdrawal_detail=detail)))
    permit = book.add('bridge_permits', payload['permit'],
                      dict(payload, status='granted', granted_at=applied_at, applied_at=applied_at,
                           policy=policy, displaced=[p['permit'] for p in withdrawn]))
    return dict(permit=permit, withdrawn=withdrawn, policy=policy)


def apply_permit(book, data, evidence=None):
    policy = data.get('policy', DEFAULT_POLICY)
    applied_at = data.get('at', data['interval'][0])
    require(applied_at <= data['interval'][0], 'bridge_application_time')
    return grant_permit(book, {k: data[k] for k in PERMIT_FIELDS}, policy, applied_at)


def withdraw(book, data, evidence=None):
    row = book.get('bridge_permits', data['permit'])
    require(row['status'] == 'granted', 'bridge_permit_not_active', status=row['status'])
    require(data['at'] < row['interval'][0], 'bridge_permit_window_entered',
            entered=row['interval'][0])
    return book.put('bridge_permits', row['permit'],
                    dict(row, status='withdrawn', withdrawn_at=data['at'],
                         withdrawal_reason='manual'))


def record_actual(book, data, evidence):
    bridge_edge(book, data, data['interval'][0])
    require(evidence['time'] >= data['interval'][1], 'bridge_actual_early')
    matching = [p['permit'] for p in book.rows('bridge_permits')
                if p['status'] == 'granted' and p['bow'] == data['bow']
                and p['main'] == data['main'] and p['other'] == data['other']
                and p['point'] == data['point']
                and max(p['interval'][0], data['interval'][0]) < min(p['interval'][1], data['interval'][1])]
    # 实际搭接即使未取得许可也须受理，仅标注许可对照结果。
    row = book.add('bridge_actuals', data['actual'],
                   dict(data, status='recorded', evidence=evidence, permits=matching))
    return dict(actual=row, findings=recompute_findings(book))


ACTIONS = {
    ('register', 'bridge_permit'): (apply_permit, policy_input, False),
    ('register', 'bridge_withdrawal'): (withdraw, withdraw_input, False),
    ('execute', 'bridge_actual'): (record_actual, actual_input, True),
}


def refresh_receipt(book, receipt):
    """同号同文重送时把回执刷新到当前账本状态。

    许可可能在后续冲突办理中被收回，班组持原回执回来时必须被告知；刷新逻辑是
    账本快照的纯函数，审计在空账重放到同一序号时得到完全相同的回执。
    """
    if receipt.get('kind') != 'bridge_permit' or receipt.get('status') != 'accepted':
        return receipt
    stored = book.get('bridge_permits', receipt['result']['permit']['permit'], True)
    if stored is None:
        return receipt
    refreshed = dict(receipt)
    refreshed['result'] = dict(receipt['result'], permit=stored)
    if stored['status'] == 'withdrawn':
        refreshed['status'] = 'denied'
        refreshed['reason'] = 'bridge_permit_revoked'
        refreshed['details'] = dict(permit=stored['permit'],
                                    superseded_by=stored.get('superseded_by'),
                                    withdrawn_at=stored.get('withdrawn_at'),
                                    withdrawal_reason=stored.get('withdrawal_reason'))
    return refreshed
