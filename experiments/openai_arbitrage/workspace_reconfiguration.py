"""Native evidence for changing an execution installation while it is idle."""
from collections import Counter
from decimal import Decimal, localcontext
from integrations.nautilus.cash_balances import exchange_cash_balances
from hashlib import sha256
import re

from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.events import OrderFilled

from .once_run import BASE, FEE_COMPONENTS_KEY, FOK_REJECTION_KEY, _position_recheck, _verified_fok_rejection
from .production_controls import COMMAND, MANUAL_GROUP, PREFERENCE, RECEIPT, STRATEGY_TEST, read_control
from .production_gate_exit import verified_inactive_orders
from .production_journal import ACTIVE, COMPLETED, HALT, RECOVERED, _TERMINAL
from .production_risk import optional_total, within_cap
from .venue_execution import SYMBOLS
from .workspace_binding import BINDING, PAIR_TEMPLATE, native_settings, specification


def _settled_group(store, fields, receipt, orders, intents, inactive, fills, fees):
    ids = receipt['ids']
    if (not isinstance(ids, list) or not ids or len(ids) != len(set(ids)) or set(ids) != set(intents)
            or type(receipt['atMs']) is not int or receipt['atMs'] <= 0
            or not Decimal(receipt['realizedPnlUsdt']).is_finite()):
        return False
    exposure, attempts = Decimal(0), 0
    filled_legs = []
    for cid in ids:
        order, intent = orders[cid], intents[cid]
        if (str(order.client_order_id) != cid or order.instrument_id not in SYMBOLS.values()
                or intent['order_sha256'] != sha256(store.serializer.serialize(order.events[0])).hexdigest()
                or intent['dispatch_attempted'] not in (0, 1) or intent['cancel_attempted'] not in (0, 1)):
            return False
        venue = str(order.instrument_id.venue).lower()
        attempted = intent['dispatch_attempted']
        attempts += attempted
        executed = [e for e in order.events if isinstance(e, OrderFilled)]
        components = read_control(fields, FEE_COMPONENTS_KEY + cid)
        if (set(components or {}) != {str(e.trade_id) for e in executed}
                or order.filled_qty.as_decimal() != sum(e.last_qty.as_decimal() for e in executed)):
            return False
        if not attempted or cid in inactive:
            if (order.status != OrderStatus.INITIALIZED or executed or order.venue_order_id is not None
                    or intent['cancel_attempted']):
                return False
            continue
        if order.status not in _TERMINAL or (order.status == OrderStatus.FILLED and not executed):
            return False
        if order.venue_order_id is None:
            rejection = read_control(fields, FOK_REJECTION_KEY + cid)
            if venue != 'gate' or order.status != OrderStatus.REJECTED or not _verified_fok_rejection(rejection):
                return False
        if executed:
            filled_legs.append((venue, order.side))
        for fill in executed:
            trade = str(fill.trade_id)
            if (trade in fees[venue] or order.venue_order_id is None or fill.venue_order_id != order.venue_order_id
                    or fill.client_order_id != order.client_order_id or fill.instrument_id != order.instrument_id
                    or fill.order_side != order.side or fill.last_qty.as_decimal() <= 0):
                return False
            amounts = [(asset, Decimal(amount)) for asset, amount in components[trade]]
            if not amounts or any(not amount.is_finite() for _, amount in amounts):
                return False
            fees[venue][trade] = amounts
            fills[store.serializer.serialize(fill)] += 1
            exposure += fill.last_qty.as_decimal() * (1 if order.side == OrderSide.BUY else -1)
            exposure -= sum(amount for asset, amount in amounts if asset == BASE[venue])
    outcome = receipt['outcome']
    if outcome == 'NEVER_DISPATCHED':
        return not attempts and not filled_legs
    if outcome == 'VERIFIED_ZERO_FILL':
        return len(ids) == attempts == 1 and not filled_legs and orders[ids[0]].status in _TERMINAL - {OrderStatus.FILLED}
    return (outcome in ('PAIRED', 'BITGET_COVERED', 'FIRST_VENUE_CLOSED') and exposure == 0
            and {side for _, side in filled_legs} == {OrderSide.BUY, OrderSide.SELL}
            and (outcome == 'FIRST_VENUE_CLOSED' or {venue for venue, _ in filled_legs} == set(BASE)))


def _legacy_paused(fields):
    if PREFERENCE in fields:
        return read_control(fields, PREFERENCE) == 'PAUSED'
    # Pausing a never-started service leaves the default preference absent.
    command = read_control(fields, COMMAND) or {}
    identifier = command.get('id')
    if (command.get('action') != 'pause' or command.get('status') != 'DONE'
            or not isinstance(identifier, str) or not re.fullmatch('[a-f0-9]{32}', identifier)):
        return False
    receipt = read_control(fields, RECEIPT + identifier) or {}
    expected = {'action':'pause', 'id':identifier}
    if 'previousJob' in command:
        expected['previousJob'] = command['previousJob']
    result = receipt.get('result') or {}
    return (receipt.get('request') == expected and result.get('id') == identifier
            and result.get('action') == 'pause' and result.get('status') == 'DONE')


def _settled_ledger(store, *, require_pause=True):
    fields, native, intentions = store.load_order_snapshot()
    if (require_pause and not _legacy_paused(fields)) or any(read_control(fields, key) is not None for key in (ACTIVE, HALT, MANUAL_GROUP)):
        return False
    for key, terminal in ((COMMAND, {'DONE', 'BLOCKED', 'INTERRUPTED'}), (STRATEGY_TEST, {'DONE', 'STOPPED'})):
        record = read_control(fields, key)
        if record is not None and record['status'] not in terminal:
            return False
    orders = {str(cid): order for cid, order in native.items()}
    grouped = {}
    for intent in intentions:
        grouped.setdefault(intent['group_id'], {})[intent['client_order_id']] = intent
    closed = {key[len(COMPLETED):]: read_control(fields, key) for key in fields if key.startswith(COMPLETED)}
    if (set(closed) != set(grouped) or len(orders) != len(intentions)
            or set(orders) != {r['client_order_id'] for r in intentions}):
        return False
    fills, fees = Counter(), {venue: {} for venue in BASE}
    inactive = set(verified_inactive_orders(store, fields, orders))
    for group, receipt in closed.items():
        if not group or not _settled_group(store, fields, receipt, orders, grouped[group], inactive, fills, fees):
            return False
    positions = store.load_positions()
    position_fills = Counter(store.serializer.serialize(fill) for position in positions.values() for fill in position.events)
    if fills != position_fills or any(pos.instrument_id not in SYMBOLS.values() for pos in positions.values()):
        return False
    accounts = {str(key): account for key, account in store.load_accounts().items()}
    if not accounts and 'openai:opening' not in fields:
        return not orders and not positions
    opening = read_control(fields, 'openai:opening')['opening']
    if (set(opening) != set(BASE)
            or set(accounts) != {venue.upper()+'-'+opening[venue]['account_id'] for venue in BASE}):
        return False
    fresh = {}
    for venue, initial in opening.items():
        account = accounts[venue.upper()+'-'+initial['account_id']]
        fresh[venue] = {'balances': exchange_cash_balances(account)}
    legs = [(str(order.instrument_id.venue).lower(), order) for order in orders.values()]
    match, _, _, _, _ = _position_recheck(opening, legs, fresh, fees)
    return all(match[venue][base] and fresh[venue]['balances'][base][2] == 0 for venue, base in BASE.items())


def legacy_service_idle(store):
    """Accept a paused native ledger only if every order and its fee-adjusted group are settled."""
    try:
        # Read-only DurableNativeStore already holds a single SQLite read snapshot.
        with store.lock, localcontext() as context:
            context.prec = 80
            return _settled_ledger(store)
    except Exception:
        # Corrupt, unrecognized or incomplete local evidence leaves the old service in place.
        return False


def preparation_state(store):
    fields = store.load()
    if (any(read_control(fields, key) for key in (ACTIVE, HALT, MANUAL_GROUP))
            or any(key.startswith((COMPLETED, RECOVERED)) for key in fields)
            or store.intentions() or store.load_orders() or store.load_positions()):
        return 'IN_USE'
    command = read_control(fields, COMMAND)
    bound = read_control(fields, BINDING)
    preference = read_control(fields, PREFERENCE)
    if command is None and bound is None and preference in (None, 'PAUSED'):
        return 'UNSTARTED'
    if (preference in (None, 'PAUSED') and isinstance(bound, dict) and bound.get('phase') == 'PENDING'
            and isinstance(command, dict) and _declined_capital_receipts(fields, bound, command)
            and 'openai:opening' in fields and _settled_ledger(store, require_pause=False)):
        return 'DECLINED_EMPTY'
    if preference != 'PAUSED' or not isinstance(bound, dict) or bound.get('phase') != 'ACTIVE':
        return 'IN_USE'
    from .paired_workflow import CONTROL
    decision=bound.get('decision')
    if not isinstance(decision,str) or not re.fullmatch('[0-9a-f]{32}',decision):
        return 'IN_USE'
    control=read_control(fields,CONTROL+decision)
    if control:
        pause=control.get('id')
        if control.get('operation') not in ('PAUSE','STOP'):
            return 'IN_USE'
    elif isinstance(command,dict) and command.get('action')=='pause' and command.get('status')=='DONE':
        pause=command.get('id')
    else:
        return 'IN_USE'
    if not all(isinstance(i, str) and re.fullmatch('[0-9a-f]{32}', i) for i in (decision, pause)):
        return 'IN_USE'
    bind='paired-bind' if bound['spec'].get('templateId')==PAIR_TEMPLATE else 'workspace-bind'
    for key, action in ((decision,bind),(pause,'paired-control' if control else 'pause')):
        saved = read_control(fields, RECEIPT + key) or {}
        result, request = saved.get('result') or {}, saved.get('request') or {}
        if (request.get('action')!=action or request.get('id')!=key or result.get('id')!=key
                or result.get('status')!=('COMPLETED' if action=='paired-control' else 'DONE')
                or action!='pause' and request.get('spec')!=bound.get('spec')
                or action=='paired-control' and request.get('operation')!=control['operation']):
            return 'IN_USE'
    return 'PAUSED_EMPTY'


def _declined_capital_receipts(fields, bound, command):
    """A signed-off, pending or untraceable decision keeps the installed authority intact."""
    decision = bound.get('decision')
    if not isinstance(decision, str) or not re.fullmatch('[0-9a-f]{32}', decision):
        return False
    if command.get('id') != decision and not (command.get('action') == 'pause' and command.get('status') == 'DONE'):
        return False
    for key in fields:
        if not key.startswith(RECEIPT):
            continue
        identifier = key[len(RECEIPT):]
        receipt = read_control(fields, key) or {}
        request, result = receipt.get('request') or {}, receipt.get('result') or {}
        if (request.get('id') != identifier or result.get('id') != identifier
                or request.get('action') != result.get('action')):
            return False
        bind='paired-bind' if bound['spec'].get('templateId')==PAIR_TEMPLATE else 'workspace-bind'
        if (request.get('action'), result.get('status')) not in ((bind,'BLOCKED'), ('pause','DONE')):
            return False
        if identifier == decision and (request.get('action') != bind or request.get('spec') != bound.get('spec')
                or request.get('scopeToken') != bound.get('scopeToken') or result.get('reason') not in
                ('PRODUCTION_STRATEGY_CAPITAL_LIMIT', 'PRODUCTION_CAPITAL_LIMIT')):
            return False
        if identifier == command.get('id') and (command.get('status') != result.get('status')
                or command.get('action') != request.get('action') or command.get('reason') != result.get('reason')):
            return False
    return RECEIPT+decision in fields and RECEIPT+str(command.get('id')) in fields


def replacement_state(store, candidate):
    state = preparation_state(store)
    if state not in ('PAUSED_EMPTY', 'DECLINED_EMPTY'):
        return state
    prior = read_control(store.load(), BINDING)['spec']
    if state == 'PAUSED_EMPTY':
        return state if rotation_allowed(prior, candidate) else 'IN_USE'
    prior, candidate = specification(prior), specification(candidate)
    if candidate['templateId']!=prior['templateId']:
        return 'IN_USE'
    if candidate['templateId']==PAIR_TEMPLATE:
        before,after=prior['settings'],candidate['settings']
        if ({k:v for k,v in before.items() if k!='limits'}!={k:v for k,v in after.items() if k!='limits'} or
                {k:v for k,v in before['limits'].items() if k!='totalUsdt'}!={k:v for k,v in after['limits'].items() if k!='totalUsdt'}
                or candidate.get('origin')!=prior.get('origin')):
            return 'IN_USE'
    old, new = native_settings(prior), native_settings(candidate)
    fixed = {key for key in old.keys() | new.keys() if key not in ('totalCapitalUsdt','quoteByVenue')}
    if (prior['id'] == candidate['id'] and candidate['revision'] > prior['revision']
            and candidate['legs'] == prior['legs'] and all(old.get(key)==new.get(key) for key in fixed)
            and all(within_cap(optional_total(new['quoteByVenue'][v]),optional_total(old['quoteByVenue'][v])) for v in BASE)
            and old != new):
        return state
    return 'IN_USE'


def rotation_allowed(prior, candidate):
    """Only the exact same markets, local accounts, directions and limits may receive a new credential."""
    prior, candidate = specification(prior), specification(candidate)
    if (prior['settings']!=candidate['settings'] or prior.get('hedgePolicy')!=candidate.get('hedgePolicy')
            or prior['templateId']!=candidate['templateId'] or candidate.get('origin')!=prior.get('origin')):
        return False
    if prior['templateId']==PAIR_TEMPLATE and [(l['marketId'],l['side']) for l in prior['legs']]!=[
            (l['marketId'],l['side']) for l in candidate['legs']]:
        return False
    old_legs = {leg['venue']:leg for leg in prior['legs']}
    changed = False
    for leg in candidate['legs']:
        old = old_legs[leg['venue']]
        if any(old[key] != leg[key] for key in ('accountId', 'product', 'symbol')):
            return False
        if old['credentialId'] == leg['credentialId'] and leg['generation'] < old['generation']:
            return False
        changed |= (old['credentialId'], old['generation']) != (leg['credentialId'], leg['generation'])
    return changed
