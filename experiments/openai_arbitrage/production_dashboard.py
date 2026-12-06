"""Private Dashboard projections of native ledgers. No execution or account writes."""
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import NamedTemporaryFile
from lib.local_paths import long_io
from lib.workspace_trades import arguments as trade_arguments, filled_group, page as trade_page, recent_fills
from time import time_ns

from nautilus_trader.model.enums import OrderStatus, TimeInForce
from nautilus_trader.model.events import OrderFilled

from integrations.nautilus.phase2.persistence import DurableNativeStore
from lib.fee_cost import PLATFORM_TOKENS, QUOTE_ASSET

from .once_run import BASE, FEE_COMPONENTS_KEY
from .portfolio_accounts import original_flows
from .production_gate_exit import verified_inactive_orders
from .production_journal import ACTIVE, BITGET_MANUAL_QUOTE_DELTA, BUDGET_EPOCH, COMPLETED, HEDGE_ACCEPTED, HEDGE_REACTION, LAST_FINISHED
from .production_policy import MARKETS, ZERO
from .production_run import FEE_MARK
from .venue_execution import SYMBOLS
from .workspace_binding import BINDING


ORDER_LIMIT = 40
EQUITY_INTERVAL_MS = 3_600_000
EQUITY_POINTS = 24 * 30 + 1
ACCOUNT_REFERENCE = 'SHARED_ACCOUNT_REFERENCE'
NET_CHANGE = 'STRATEGY_NET_CHANGE'


def _alias(kind, source, value):
    return f'{kind}-' + sha256(f'{source}:{kind}:{value}'.encode()).hexdigest()[:20]


def _private_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('DASHBOARD_PRIVATE_FILE_UNVERIFIED')
    return path


def _fill(order_id, event):
    return dict(id=_alias('fill',order_id,event.trade_id), atMs=event.ts_event // 1_000_000,
                qty=format(event.last_qty.as_decimal(),'f'), price=format(event.last_px.as_decimal(),'f'))


def _board_fills(entries, native, owner, group):
    for intent in entries:
        order = native[intent['client_order_id']]
        venue = order.instrument_id.venue.value.lower()
        if not intent['dispatch_attempted'] or order.instrument_id != SYMBOLS.get(venue):
            continue
        order_id = _alias('ord','production',intent['client_order_id'])
        for event in order.events:
            if isinstance(event,OrderFilled) and event.ts_event > 0:
                yield dict(_fill(order_id,event), groupId=group, strategyId=owner.get('strategyId'),
                           name=owner.get('name'), venue=venue, instrument=MARKETS[venue], side=order.side.name)


def _decimal(value):
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError('DASHBOARD_NONFINITE_DECIMAL')
    return result


def _fees(components, venue, fill, mark_price):
    rows = components.get(str(fill.trade_id))
    if rows is None:
        return None
    prices = {'USDT': Decimal(1), BASE[venue]: fill.last_px.as_decimal(), PLATFORM_TOKENS[venue]: mark_price}
    return [dict(currency=asset, amount=format(_decimal(amount), 'f'),
                 valueUsdt=None if prices.get(asset) is None else format(_decimal(amount) * prices[asset], 'f'))
            for asset, amount in rows]


def _hedge_timing(plan, native, fields, dispatches):
    ids = plan.get('ids', ())
    first = native.get(ids[0]) if ids else None
    if first is None or first.time_in_force != TimeInForce.IOC:
        return None
    hedge_id = next((cid for cid in ids[1:] if cid in dispatches and cid in native
                     and native[cid].time_in_force == TimeInForce.GTC), None)
    first_fill = max((event.ts_event // 1_000_000 for event in first.events
                      if isinstance(event, OrderFilled)), default=None)
    if hedge_id is None:
        return None

    submit = dispatches[hedge_id]
    confirmed = json.loads(fields.get(HEDGE_ACCEPTED + hedge_id, b'null'))
    confirmation = 'PENDING'
    if type(confirmed) is int and confirmed >= submit:
        confirmation = 'SUBMIT_RESPONSE' if 'openai:ack:' + hedge_id in fields else 'ORDER_QUERY'
    observed = confirmation != 'PENDING' or native[hedge_id].venue_order_id is not None
    direct_ack = confirmation == 'SUBMIT_RESPONSE'
    return dict(firstFillAtMs=first_fill, hedgeSubmitAtMs=submit, confirmation=confirmation,
                hedgeConfirmedAtMs=confirmed if confirmation != 'PENDING' else None,
                localFillReportToSubmitMs=json.loads(fields.get(HEDGE_REACTION+hedge_id,b'null')),
                firstFillToSubmitMs=submit-first_fill if observed and first_fill is not None and submit >= first_fill else None,
                submitToAckMs=confirmed-submit if direct_ack else None,
                firstFillToAckMs=confirmed-first_fill if direct_ack and first_fill is not None and submit >= first_fill else None)


def _project_orders(store, source, *, snapshot=None, selected_group=None):
    fields, orders, intentions = snapshot if snapshot is not None else store.load_order_snapshot()
    active = json.loads(fields.get(ACTIVE, b'null'))
    closed = {key.removeprefix(COMPLETED): json.loads(raw)
              for key, raw in fields.items() if key.startswith(COMPLETED)}
    native = {str(cid): order for cid, order in orders.items()}
    inactive = set(verified_inactive_orders(store,fields,native)) if source=='production' else set()
    rows, groups = [], {}
    candidates = intentions if selected_group is None else (row for row in intentions if row['group_id'] == selected_group)
    recent = sorted(candidates, key=lambda row: native[row['client_order_id']].ts_init, reverse=True)
    if selected_group is None:
        recent = recent[:ORDER_LIMIT]
    dispatches = {}
    if source == 'production' and any(key.startswith(HEDGE_ACCEPTED) for key in fields):
        dispatches = {json.loads(row['details'])['client_order_id']: row['at_ns'] // 1_000_000
                      for row in store.audits() if row['code'] == 'submit_attempt_persisted'}
    for intent in recent:
        cid = intent['client_order_id']
        order = native[cid]
        venue = order.instrument_id.venue.value.lower()
        if venue not in SYMBOLS or order.instrument_id != SYMBOLS[venue]:
            continue
        attempted = intent['dispatch_attempted'] == 1
        order_id = _alias('ord', source, cid)
        group = intent['group_id']
        group_id = _alias('grp', source, group) if group else None
        finished = closed.get(group)
        pending = active is not None and active['group'] == group
        mark = json.loads(fields.get(FEE_MARK + cid, b'null'))
        components = json.loads(fields.get(FEE_COMPONENTS_KEY + cid, b'{}'))
        fills = []
        filled, value = ZERO, ZERO
        for event in order.events:
            if not attempted or not isinstance(event, OrderFilled):
                continue
            qty, price = event.last_qty.as_decimal(), event.last_px.as_decimal()
            filled += qty
            value += qty * price
            fills.append(dict(_fill(order_id,event),
                              fees=_fees(components, venue, event, _decimal(mark['price']) if mark else None)))
        fee_rows = [row['fees'] for row in fills]
        confirmed_fees = None if any(row is None for row in fee_rows) else [fee for row in fee_rows for fee in row]
        rows.append(dict(id=order_id, groupId=group_id, venue=venue, instrument=MARKETS[venue],
                         side=order.side.name, type=order.order_type.name, policy=order.time_in_force.name,
                         inactiveVerified=cid in inactive,
                         atMs=order.ts_init // 1_000_000, status=order.status.name, attempted=attempted,
                         exchangeId=_alias('venue', order_id, order.venue_order_id) if order.venue_order_id else None,
                         quantity=str(order.quantity), filledQty=str(order.filled_qty) if attempted else None,
                         limitPrice=str(order.price), averagePrice=format(value / filled, 'f')
                         if filled and filled == order.filled_qty.as_decimal() else None,
                         fills=fills, fees=confirmed_fees if fills else None))
        if group_id and group_id not in groups:
            groups[group_id] = dict(id=group_id, atMs=finished['atMs'] if finished else order.ts_init // 1_000_000,
                                    status=finished['outcome'] if finished else 'RECOVERY_REQUIRED' if pending else None,
                                    realizedPnlUsdt=finished['realizedPnlUsdt'] if finished and finished['outcome']!='OWNER_RETAINED' else None)
            plan = finished or (active if pending else {})
            if 'strategyVersion' in plan:
                groups[group_id]['strategyVersion'] = plan['strategyVersion']
            selection = plan.get('firstLegSelection')
            if selection is not None:
                groups[group_id]['firstLegSelection'] = selection
            timing = _hedge_timing(plan, native, fields, dispatches) if dispatches else None
            if timing is not None:
                groups[group_id]['hedgeTiming'] = timing
    return dict(orders=rows, groups=list(groups.values()), totalOrders=len(intentions)), fields, native


def _reconciled(runtime, now):
    observed = runtime.get('accountObservedAtMs')
    heartbeat = runtime.get('lastSampleAtMs')
    return (type(observed) is int and 0 <= now - observed <= 30_000
            and type(heartbeat) is int and 0 <= now - heartbeat <= 15_000
            and runtime.get('accounts') == dict.fromkeys(MARKETS, '已核对')
            and runtime.get('orders') == 0 and runtime.get('unfinishedPair') is None)


def _valuation_wait(runtime, fields, now):
    if runtime.get('unfinishedPair') or json.loads(fields.get(ACTIVE, b'null')) is not None or runtime.get('orders', 0):
        return 'OPEN_GROUP'
    if (not _reconciled(runtime, now) or runtime.get('exposureUsdt') != '0'
            or json.loads(fields.get(LAST_FINISHED, b'0')) > runtime['accountObservedAtMs']):
        return 'ACCOUNT'
    if (runtime.get('executionState') != 'WAITING' or runtime.get('state') != 'WAITING' or
            any((runtime.get('markets') or {}).get(v, {}).get('state') != 'FRESH' for v in MARKETS)):
        return 'EXECUTION_OR_MARKET'
    return None


def _equity(runtime, fields, now):
    """Legacy M4 account reference using its original opening cash and inventory convention."""
    if _valuation_wait(runtime, fields, now):
        return None
    opening, raw_epoch = fields.get('openai:opening'), fields.get(BUDGET_EPOCH)
    if not opening or not raw_epoch:
        return None
    epoch = json.loads(raw_epoch)
    if (not isinstance(epoch,dict) or epoch.get('openingSha256') != sha256(opening).hexdigest()
            or not isinstance(epoch.get('quoteCaps'),dict) or set(epoch['quoteCaps']) != set(MARKETS)):
        return None
    seed = json.loads(opening)['opening']
    total = ZERO
    for venue in MARKETS:
        book = runtime['markets'][venue]
        bid = _decimal(book['bid'])
        balances = runtime['balances'][venue]
        opening_quote = seed[venue]['balances']['USDT']
        available = _decimal(opening_quote['available'])
        opening_total = _decimal(opening_quote['total'])
        if not ZERO <= available <= opening_total:
            return None
        raw_cap = epoch['quoteCaps'][venue]
        pool = available
        if raw_cap != '':
            cap = _decimal(raw_cap)
            if cap <= ZERO:
                return None
            pool = min(available, cap)
        # With no ceiling only the available opening cash belongs to this pool.
        outside_cash = opening_total - pool
        if venue == 'bitget':
            delta = _decimal(fields.get(BITGET_MANUAL_QUOTE_DELTA,b'0').decode())
            outside_cash = max(ZERO, outside_cash + delta)
        cash = _decimal(balances['USDT']['total']) - outside_cash
        base = _decimal(balances[BASE[venue]]['total'])
        if bid <= ZERO or base < ZERO or cash < ZERO or pool < ZERO or outside_cash < ZERO:
            return None
        total += cash + base * bid
    # Base and quote fees are already in balances. Platform token inventory
    # is outside the strategy; subtract only its confirmed attributed costs.
    for key, raw in fields.items():
        if not key.startswith(FEE_COMPONENTS_KEY):
            continue
        cid = key.removeprefix(FEE_COMPONENTS_KEY)
        venue = cid.rsplit('-', 1)[-1]
        amount = sum((_decimal(amount) for row in json.loads(raw).values() for asset, amount in row
                      if asset == PLATFORM_TOKENS[venue]), ZERO)
        if amount:
            mark = json.loads(fields.get(FEE_MARK + cid, b'null'))
            if not mark or _decimal(mark['amount']) != amount or _decimal(mark['price']) <= ZERO:
                return None
            total -= amount * _decimal(mark['price'])
    return sha256(raw_epoch).hexdigest(), format(total, 'f')


def _equity_owner(runtime, fields):
    binding = json.loads(fields.get(BINDING, b'null')) or {}
    observed = (runtime.get('operator') or {}).get('workspaceStrategy') or {}
    spec = binding.get('spec') or {}
    key, revision = observed.get('id'), observed.get('revision')
    if (binding.get('phase') == 'ACTIVE' and isinstance(key, str) and re.fullmatch(r'ls-[a-f0-9]{32}', key)
            and type(revision) is int and revision > 0 and (spec.get('id'), spec.get('revision')) == (key, revision)
            and binding.get('decision') and observed.get('strategyVersion') == binding['decision']):
        return dict(id=key, revision=revision)
    return None


def _trade_owner(fields, decision):
    from .production_controls import RECEIPT, read_control
    if not isinstance(decision,str) or not re.fullmatch('[a-f0-9]{32}',decision):
        return None
    receipt = read_control(fields,RECEIPT+decision) or {}
    request, result = receipt.get('request',{}),receipt.get('result',{})
    spec, proof = request.get('spec',{}),result.get('evidence',{})
    if (request.get('action') == result.get('action') and request.get('action') in ('workspace-bind','paired-bind')
            and request.get('id') == result.get('id') == proof.get('strategyVersion') == decision
            and result.get('status') == 'DONE' and isinstance(spec.get('id'),str)
            and re.fullmatch('ls-[0-9a-f]{32}',spec['id']) and spec['id'] == proof.get('strategyId')
            and type(spec.get('revision')) is int and spec['revision'] == proof.get('strategyRevision')):
        owner = dict(strategyId=spec['id'],strategyRevision=spec['revision'],name=spec['name'])
        origin = spec.get('origin')
        if (isinstance(origin,dict) and origin.get('kind')=='MONITOR' and isinstance(origin.get('id'),str)
                and re.fullmatch('m-[a-f0-9]{32}',origin['id']) and type(origin.get('version')) is int):
            owner['origin'] = dict(kind='MONITOR',id=origin['id'],version=origin['version'])
        return owner
    return None


def _strategy_change(runtime, snapshot, owner, now):
    """Value the strategy's own original fills and commissions from a zero capital-change baseline."""
    fields, orders, intents = snapshot
    if _valuation_wait(runtime, fields, now) or not owner:
        return None
    binding = json.loads(fields[BINDING])
    proof = _trade_owner(fields, binding['decision'])
    if not proof or (proof['strategyId'], proof['strategyRevision']) != (owner['id'], owner['revision']):
        return None
    groups, versions = set(), {binding['decision']:True}
    for key, raw in fields.items():
        if key.startswith(COMPLETED):
            version = json.loads(raw).get('strategyVersion')
            if version not in versions:
                source = _trade_owner(fields,version)
                versions[version] = bool(source and (source['strategyId'],source['strategyRevision'])==(owner['id'],owner['revision']))
            if versions[version]:
                groups.add(key.removeprefix(COMPLETED))
    originals = {str(cid):order for cid,order in orders.items()}
    inventory = dict.fromkeys(MARKETS, ZERO)
    with localcontext() as precision:
        precision.prec = 80
        quote = ZERO
        for intent in intents:
            if intent['group_id'] not in groups or not intent['dispatch_attempted']:
                continue
            cid = intent['client_order_id']
            order = originals[cid]
            venue = order.instrument_id.venue.value.lower()
            if order.instrument_id != SYMBOLS.get(venue):
                return None
            components = json.loads(fields.get(FEE_COMPONENTS_KEY+cid, b'{}'))
            try:
                flows = original_flows(venue,order,components)
            except ValueError:
                return None
            if flows.keys() - {BASE[venue],QUOTE_ASSET,PLATFORM_TOKENS[venue]}:
                return None
            inventory[venue] += flows[BASE[venue]]
            quote += flows[QUOTE_ASSET]
            platform_fee = -flows[PLATFORM_TOKENS[venue]]
            if platform_fee:
                mark = json.loads(fields.get(FEE_MARK+cid,b'null'))
                if not mark or _decimal(mark['amount']) != platform_fee or _decimal(mark['price']) <= ZERO:
                    return None
                quote -= platform_fee * _decimal(mark['price'])
        for venue, net in inventory.items():
            if net:
                # Positive inventory can be sold at the bid; replacing net sales costs the ask.
                price = _decimal(runtime['markets'][venue]['bid' if net > ZERO else 'ask'])
                if price <= ZERO:
                    return None
                quote += net * price
        return format(quote, 'f') if quote else '0'


class DashboardLedger:
    def __init__(self, directory, historical=None, *, private_file=None):
        self.production = directory / 'openai-production-native.sqlite3'
        self.historical = historical
        self.private_file = _private_file if private_file is None else private_file
        self.history = directory / 'dashboard-strategy-equity.json'
        self.attributed = directory / 'dashboard-attributed-change.json'

    def trades(self, scope, cursor=None, group=None):
        """Read the full native ledger independently of the recent activity window used by the monitor."""
        trade_arguments(scope,cursor,group)
        with DurableNativeStore.open_order_snapshot(self.private_file(self.production)) as (store, snapshot):
            fields, orders, intents = snapshot
            active = json.loads(fields.get(ACTIVE,b'null')) or {}
            native = {str(cid):order for cid,order in orders.items()}
            closed = {key.removeprefix(COMPLETED):json.loads(raw) for key,raw in fields.items() if key.startswith(COMPLETED)}
            by_group = {}
            for intent in intents:
                key = intent.get('group_id')
                if key:
                    by_group.setdefault(key,[]).append(intent)
            for key in closed:
                by_group.setdefault(key,[])
            if active.get('group'):
                by_group.setdefault(active['group'],[])
            rows, incomplete = [],False
            overview = scope == 'all' and cursor is None and group is None
            latest_fills, recent_groups, settlements = [], [], []
            owners = {}
            for key,entries in by_group.items():
                public_id = _alias('grp','production',key)
                if group and group != public_id:
                    continue
                settled = closed.get(key)
                plan = settled or (active if active.get('group') == key else {})
                decision = plan.get('strategyVersion')
                if not isinstance(decision,str):
                    decision = None
                if decision not in owners:
                    owners[decision] = _trade_owner(fields,decision) or {}
                owner = owners[decision]
                if scope != 'all' and (not owner or owner['strategyId'] != scope):
                    continue
                known = [entry for entry in entries if entry['client_order_id'] in native]
                ids = {item['client_order_id'] for item in entries}
                expected = plan.get('ids')
                missing = not known or len(known)!=len(entries) or expected is not None and ids!=set(expected)
                if settled and settled.get('outcome')=='NEVER_DISPATCHED':
                    # A run can lose a price or its lease after preparing a local order.
                    # Preserve anything ambiguous, including a conflicting send or an absent original.
                    if not missing and expected and all(
                            item['dispatch_attempted']==0 and item['cancel_attempted']==0 and
                            native[item['client_order_id']].status==OrderStatus.INITIALIZED and
                            native[item['client_order_id']].venue_order_id is None for item in entries):
                        continue
                    missing = True
                stamps = [native[item['client_order_id']].ts_init // 1_000_000 for item in known]
                stamp = min((t for t in stamps if t>0),default=None)
                time_source = 'ORIGINAL'
                if stamp is None:
                    for key_name,time_source in (('startedAtMs','GROUP_STARTED'),('atMs','GROUP_CLOSED')):
                        if type(plan.get(key_name)) is int and plan[key_name]>0:
                            stamp = plan[key_name]
                            break
                    else:
                        time_source = 'UNKNOWN'
                    missing = True
                if missing:
                    settled = None
                    incomplete = True
                status = settled.get('outcome') if settled else 'RECOVERY_REQUIRED' if plan or missing else 'UNKNOWN'
                row = dict(id=public_id,atMs=stamp,status=status,markets=list(MARKETS.values()),
                           **(owner or dict(strategyId=None,name='来源待核对')))
                if missing:
                    row['evidenceStatus'] = 'INCOMPLETE'
                    row['timeSource'] = time_source
                if settled and settled['outcome']!='OWNER_RETAINED' and settled.get('realizedPnlUsdt') is not None:
                    row['realizedPnlUsdt'] = settled['realizedPnlUsdt']
                if overview:
                    fills = list(_board_fills(known,native,owner,public_id))
                    latest_fills.extend(recent_fills(fills))
                    if display_group := filled_group(row,fills):
                        recent_groups.append(display_group)
                    if settled and settled.get('outcome') not in ('NEVER_DISPATCHED','OWNER_RETAINED'):
                        settlements.append((settled.get('atMs'),settled.get('realizedPnlUsdt'),owner))
                if group:
                    projection,_,_ = _project_orders(store,'production',snapshot=(fields,orders,known),selected_group=key)
                    row['orders'] = sorted(projection['orders'],key=lambda o:o['atMs'])
                rows.append(row)
            result = dict(trade_page(rows,cursor),coverage='UNAVAILABLE' if incomplete else 'AVAILABLE')
            if overview:
                from lib.settled_returns import summarize
                result['recentFills'] = recent_fills(latest_fills)
                result['recentGroups'] = recent_fills(recent_groups)
                if not incomplete:
                    result['performance'] = summarize(settlements, attributed=True)
            return result

    @classmethod
    def for_installation(cls, directory, protected_root, acceptance_ledger):
        # Only a legacy installation can include its separate one-shot records.
        # An unreadable or incomplete workspace marker must keep that source closed.
        try:
            (protected_root / 'workspace-install.json').lstat()
        except FileNotFoundError:
            return cls(directory, acceptance_ledger)
        except OSError:
            pass
        return cls(directory)

    def _history(self, path=None):
        try:
            return json.loads(long_io(self.private_file(path or self.history)).read_bytes())
        except FileNotFoundError:
            return {}

    def _series(self, epoch=None, point=None, owner=None, *, path=None):
        path = path or self.history
        saved = self._history(path)
        points = saved.get('points', [])
        if point is None:
            return [dict(atMs=p['atMs'], valueUsdt=p['valueUsdt']) for p in points]
        if saved.get('epoch') != epoch:
            points = []
        if points:
            elapsed = point['atMs'] - points[-1]['atMs']
            if elapsed <= 0 or (elapsed < EQUITY_INTERVAL_MS and points[-1].get('owner') == owner):
                return
        if owner:
            point = dict(point, owner=owner)
        points = [*points, point][-EQUITY_POINTS:]
        output = NamedTemporaryFile(dir=long_io(path.parent), prefix='.dashboard-equity-', delete=False)
        temporary = Path(output.name)
        try:
            with output:
                output.write(json.dumps(dict(epoch=epoch, points=points), separators=(',', ':')).encode())
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, long_io(path))
        finally:
            temporary.unlink(missing_ok=True)

    def sample_equity(self, runtime):
        now = time_ns() // 1_000_000
        if not _reconciled(runtime, now):
            return
        try:
            with DurableNativeStore.open_order_snapshot(self.private_file(self.production)) as (_, snapshot):
                fields = snapshot[0]
                result = _equity(runtime, fields, now)
                owner = _equity_owner(runtime, fields)
                change = _strategy_change(runtime, snapshot, owner, now)
            if result:
                epoch, value = result
                self._series(epoch, dict(atMs=runtime['lastSampleAtMs'], valueUsdt=value, basis=ACCOUNT_REFERENCE), owner)
            if change is not None:
                epoch = f"{NET_CHANGE}:{owner['id']}:{owner['revision']}"
                self._series(epoch, dict(atMs=runtime['lastSampleAtMs'], valueUsdt=change), owner, path=self.attributed)
        except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, ArithmeticError):
            # Optional chart sampling must leave a gap when its ledger or price evidence is unavailable.
            return

    def collect(self, stop, status):
        while not stop.is_set():
            try:
                self.sample_equity(status())
            except Exception:
                # Missing valuation evidence leaves a gap in the series.
                pass
            stop.wait(60)

    def snapshot(self, runtime):
        now = time_ns() // 1_000_000
        result = dict(schema=1, source='M4_PROTECTED_NATIVE_DASHBOARD', sourceRevision=runtime['sourceRevision'],
                      production=None, acceptance=None, reservedUsdt=None, equity=[], equityBasis=ACCOUNT_REFERENCE)
        sources = [('production', self.production)]
        if self.historical is not None:
            sources.append(('acceptance', self.historical))
        else:
            result['ledgerScope'] = 'CURRENT_WORKSPACE'
        for source, path in sources:
            try:
                with DurableNativeStore.open_order_snapshot(self.private_file(path)) as (store, snapshot):
                    projected, fields, native = _project_orders(store, source, snapshot=snapshot)
                result[source] = projected
                if (source == 'production' and _reconciled(runtime, now)
                        and json.loads(fields.get(ACTIVE, b'null')) is None
                        and not any(order.is_open for order in native.values())):
                    result['reservedUsdt'] = '0'
                if source == 'production':
                    history = self._history()
                    points = history.get('points', [])
                    result['equity'] = [dict(atMs=p['atMs'], valueUsdt=p['valueUsdt']) for p in points]
                    owner = _equity_owner(runtime, fields)
                    if owner:
                        net = self._history(self.attributed)
                        epoch = f"{NET_CHANGE}:{owner['id']}:{owner['revision']}"
                        scoped = [dict(atMs=p['atMs'], valueUsdt=p['valueUsdt']) for p in net.get('points',[])
                                  if net.get('epoch')==epoch and p.get('owner')==owner]
                        wait = _valuation_wait(runtime, fields, now)
                        curve = dict(**owner, basis=NET_CHANGE, points=scoped, waitingFor=wait or (
                            'ORIGINAL_OR_FEES' if not scoped and _strategy_change(runtime,snapshot,owner,now) is None else None))
                        old = [p for p, raw in zip(result['equity'],points) if 'basis' not in raw and raw.get('owner')==owner]
                        if old:
                            curve['reference'] = dict(basis=ACCOUNT_REFERENCE,points=old)
                        result['strategyEquity'] = curve
            except Exception:
                # A Dashboard read must not affect execution, recovery, or the other dataset.
                continue
        return result
