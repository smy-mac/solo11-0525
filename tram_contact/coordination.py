from . import geometry, supply
from .values import require


def boundary(book, cell, piece):
    other = piece.get('touch')
    if not other:
        return None
    main = cell['section']
    time = piece['interval'][0]
    point = piece['end']
    config = supply.config_at(book, main, time)
    edge = next((r for r in config['boundaries'] if r['other'] == other and r['point'] in (point, piece['start'])), None)
    require(edge and edge['bridge'] and edge['point'] in cell['limits'], 'invalid_boundary_contact')
    states = [supply.state_window(book, section, piece['interval']) for section in (main, other)]
    return dict(edge=edge, states=states, blocked=states[0]['isolated'] != states[1]['isolated'])


def power(book, cell, piece, actual):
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
                    [('geometry_unqualified', opening['geometry_ok']), ('voltage_limit', opening['supply_ok'])] if not passed], boundary=None)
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
    geo = geometry.current(book, cell['anchor'], start, physical_history=actual)
    assessment = slot['actual_assessment'] if settled else slot['assessment']
    edge = boundary(book, cell, piece)
    reasons = list(assessment['reasons'])
    location = None
    if actual and settled:
        table = book.get('location_tables', slot_id, True)
        if table is not None:
            # 收表后，电流/电压改按经过窗口在整槽相容排法上联合判定；
            # 待定位只记录结论，不产生硬越限原因。未收表的槽仍用整槽结论。
            location = supply.assess_window(slot, table, piece['interval'])
            reasons = [code for code in reasons if code not in supply.LIMIT_CODES]
            reasons.extend(code for code in supply.LIMIT_CODES
                           if location['verdicts'][code]['verdict'] == 'violation')
    if not geo['qualified']:
        reasons.append('geometry_unqualified')
    if edge and edge['blocked']:
        reasons.append('isolated_bridge')
    if not actual and not settled and slot['state']['reason'] == 'ok':
        supply.capacity(book, slot, slot['interval'])
    context = dict(geometry=geo, slot=slot, reasons=reasons, boundary=edge, topology=config)
    if location is not None:
        context['location'] = location
    return context
