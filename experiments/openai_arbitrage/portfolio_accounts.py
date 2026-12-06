"""Reconcile shared spot wallets using only original, authenticated native order reports."""
from collections import defaultdict
from contextlib import closing
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
import json
import sqlite3
from time import perf_counter_ns

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId

from integrations.nautilus.phase2.persistence import DurableNativeStore
from lib.fee_cost import QUOTE_ASSET
from lib.local_paths import long_io
from .once_run import BASE
from .mac_readonly import INSTRUMENTS
from .production_journal import ACTIVE
from .production_risk import require
from .workspace_binding import canonical


MOVEMENT = 'workspace:verified-wallet-order:'
BASELINE = 'workspace:peer-wallet-checkpoint'
ZERO = Decimal(0)


def _wait():
    from .production_run import MarketPause
    raise MarketPause('WORKSPACE_PEER_RECONCILIATION_PENDING')


def original_flows(venue, order, components):
    """Exact fill and commission amounts, including fees in a currency different from the trade."""
    with localcontext() as precision:
        precision.prec = 80
        flows = defaultdict(Decimal)
        sign = 1 if order.side == OrderSide.BUY else -1
        events = [e for e in order.events if isinstance(e,OrderFilled)]
        ids = {str(e.trade_id) for e in events}
        if (order.side not in (OrderSide.BUY,OrderSide.SELL) or not isinstance(components,dict)
                or len(ids)!=len(events) or ids!=components.keys()
                or sum((e.last_qty.as_decimal() for e in events),ZERO)!=order.filled_qty.as_decimal()):
            raise ValueError('WORKSPACE_ORIGINAL_FILLS_UNVERIFIED')
        for fill in events:
            quantity = fill.last_qty.as_decimal()
            flows[BASE[venue]] += sign * quantity
            flows[QUOTE_ASSET] -= sign * quantity * fill.last_px.as_decimal()
            for currency, amount in components[str(fill.trade_id)]:
                cost = Decimal(amount)
                if not cost.is_finite():
                    raise ValueError('WORKSPACE_ORIGINAL_FILLS_UNVERIFIED')
                flows[currency] -= cost
        return flows


def record_original(store, group, venue, uid, order, components):
    """Write inside the same native transaction as the verified order and multi-asset commissions."""
    with localcontext() as precision:
        precision.prec = 80
        flows = original_flows(venue,order,components)
        sign = 1 if order.side == OrderSide.BUY else -1
        working = None
        if order.is_open:
            require(order.venue_order_id is not None, 'PRODUCTION_ORIGINAL_ORDER_OPEN')
            asset = QUOTE_ASSET if sign == 1 else BASE[venue]
            leaves = order.leaves_qty.as_decimal()
            amount = leaves * (order.price.as_decimal() if sign == 1 else 1)
            working = dict(id=str(order.venue_order_id), leaves=str(leaves), asset=asset, amount=str(amount),
                           price=str(order.price.as_decimal()),side='buy' if sign==1 else 'sell',market=INSTRUMENTS[venue])
            prior=json.loads(store.load().get(MOVEMENT + str(order.client_order_id), b'{}')).get('working')
            if prior and prior.get('verifiedLock') and all(prior.get(k)==working[k] for k in ('id','leaves','price','side','market')):
                working['amount'],working['verifiedLock']=prior['amount'],True
        record = dict(group=group, venue=venue, uid=uid, flows={asset:str(n) for asset,n in flows.items()},
                      working=working)
        store.add(MOVEMENT + str(order.client_order_id), canonical(record))


def confirm_lock(store, order, locks):
    key=MOVEMENT+str(order.client_order_id)
    with store.transaction():
        record=json.loads(store.load()[key])
        working=record['working']
        require(working['id']==str(order.venue_order_id) and Decimal(working['leaves'])==order.leaves_qty.as_decimal(),
                'WORKSPACE_PEER_EVIDENCE_CONFLICT')
        working.update(verifiedLock=True,amount=str(locks[(record['venue'],working['asset'])]))
        store.add(key,canonical(record))


def open_quantities(venue, response):
    """A partial/paged list cannot prove the absence of another order."""
    if venue == 'bitget':
        if response.get('cursor') not in (None, ''):
            return None
        orders = response['list']
    else:
        if any(row['total'] != len(row['orders']) for row in response):
            return None
        orders = [item for row in response for item in row['orders']]
    result = {}
    for order in orders:
        try:
            identifier = str(order['orderId' if venue == 'bitget' else 'id'])
            leaves = (Decimal(order['qty']) - Decimal(order['cumExecQty']) if venue == 'bitget'
                      else Decimal(order['left']))
            price=Decimal(order['price'])
            side,market=order['side'],order['symbol' if venue=='bitget' else 'currency_pair']
            if (not identifier.isascii() or not identifier.isdigit() or identifier in result or not leaves.is_finite()
                    or leaves<=0 or not price.is_finite() or price<=0 or side not in ('buy','sell') or not isinstance(market,str)):
                return None
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None
        result[identifier] = (leaves, price, side, market)
    return result


class PeerAccounts:
    def __init__(self, ids, peer_ledgers):
        self.ids, self.peer_ledgers = ids, peer_ledgers
        self.current = None

    def fee_status(self, directory, uid, read, wait, interval):
        """All workers share Bitget's deduction-status quota for one authenticated UID."""
        from .production_run import MarketPause
        require(uid==self.ids['bitget'], 'PRODUCTION_ACCOUNT_ID_CHANGED')
        key = sha256(('bitget:deduct-info:'+uid).encode()).hexdigest()
        path = directory / ('fee-status-'+key[:32]+'.sqlite3')
        minimum = int(interval * 1_000_000_000)
        try:
            # Keep this UID's short read lock across signing, transport and response. Order funds use a separate DB.
            with closing(sqlite3.connect(long_io(path),timeout=4,isolation_level=None)) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS quota (id INTEGER PRIMARY KEY CHECK (id=1), finished INTEGER NOT NULL)')
                row = db.execute('SELECT finished FROM quota WHERE id=1').fetchone()
                now = perf_counter_ns()
                elapsed = now-row[0] if row and now>=row[0] else minimum
                while elapsed<minimum:
                    if wait((minimum-elapsed)/1_000_000_000):
                        raise MarketPause('PRODUCTION_WORKER_STOPPING')
                    elapsed=perf_counter_ns()-row[0]
                try:
                    return read()
                finally:
                    db.execute('INSERT OR REPLACE INTO quota VALUES(1,?)',(perf_counter_ns(),))
                    db.commit()
        except sqlite3.Error as error:
            raise MarketPause('WORKSPACE_ACCOUNT_READ_PENDING') from error

    def snapshot(self):
        """Each peer file is read at one immutable SQLite snapshot including its checksummed manifest."""
        records = {}
        for path in self.peer_ledgers():
            with closing(DurableNativeStore(path, read_only=True)) as store:
                fields = store.load()
                seed = json.loads(fields.get('openai:opening', b'null'))
                if not seed:
                    continue
                shared = {v for v, uid in self.ids.items() if seed['opening'][v]['account_id'] == uid}
                if not shared:
                    continue
                active = json.loads(fields.get(ACTIVE, b'null')) or {}
                if active:
                    for intent in store.intentions():
                        cid = intent['client_order_id']
                        if (intent['group_id'] == active['group'] and intent['dispatch_attempted']
                                and MOVEMENT + cid not in fields):
                            original=store.load_order(ClientOrderId(cid))
                            require(original is not None, 'WORKSPACE_PEER_EVIDENCE_CONFLICT')
                            venue=original.instrument_id.venue.value.lower()
                            require(venue in BASE and original.instrument_id.symbol.value==INSTRUMENTS[venue],
                                    'WORKSPACE_PEER_EVIDENCE_CONFLICT')
                            if venue in shared:
                                _wait()
                for key, raw in fields.items():
                    if not key.startswith(MOVEMENT):
                        continue
                    record = json.loads(raw)
                    venue = record['venue']
                    if venue not in shared:
                        continue
                    require(record['uid'] == self.ids[venue] and key not in records, 'WORKSPACE_PEER_EVIDENCE_CONFLICT')
                    records[key] = record
        return records

    def observe(self, before, rows, working):
        if before != self.snapshot():
            _wait()
        with localcontext() as precision:
            precision.prec = 80
            for venue, row in rows.items():
                peer_open, balances, groups, unproven = {}, {}, {}, set()
                for record in before.values():
                    if record['venue'] != venue:
                        continue
                    flows = groups.setdefault(record['group'], {})
                    for asset, amount in record['flows'].items():
                        balances.setdefault(asset, [ZERO, ZERO])[0] += Decimal(amount)
                        flows[asset] = flows.get(asset, ZERO) - Decimal(amount)
                    if live := record['working']:
                        require(live['id'] not in peer_open, 'WORKSPACE_PEER_EVIDENCE_CONFLICT')
                        peer_open[live['id']] = (Decimal(live['leaves']),Decimal(live['price']),live['side'],live['market'])
                        asset, amount = live['asset'], Decimal(live['amount'])
                        if not live.get('verifiedLock'):
                            unproven.add(asset)
                        balances.setdefault(asset, [ZERO, ZERO])[1] += amount
                        flows[asset] = flows.get(asset, ZERO) + amount
                if peer_open:
                    actual = row['open_quantities']
                    require(actual is not None, 'PRODUCTION_OPEN_ORDERS_REMAIN')
                    if any(actual.get(identifier) != qty for identifier, qty in peer_open.items()):
                        _wait()
                    own = ({str(working.venue_order_id)} if working is not None
                           and working.instrument_id.venue.value.lower() == venue else set())
                    require(set(actual) == own | set(peer_open) and not own.intersection(peer_open),
                            'PRODUCTION_OPEN_ORDERS_REMAIN')
                    row['no_open_orders'] = not own
                    row['only_expected_open'] = bool(own)
                row['peer_flows'] = {a:[str(n) for n in pair] for a,pair in balances.items()}
                row['peer_debits'] = groups
                row['peer_locks_pending'] = unproven
        self.current = {v:row['peer_flows'] for v,row in rows.items()}

    def checkpoint(self, store, rows):
        facts=canonical({v:row['peer_flows'] for v,row in rows.items()})
        store.add(BASELINE,facts)

    def opening(self, store, saved):
        """Translate only the expected account state. Sizing always uses raw exchange availability."""
        if self.current is None:
            return saved
        prior = json.loads(store.load().get(BASELINE, b'{}'))
        with localcontext() as precision:
            precision.prec = 80
            for venue, item in saved.items():
                current, baseline = self.current.get(venue, {}), prior.get(venue, {})
                for asset in current.keys() | baseline.keys():
                    t, l = map(Decimal, current.get(asset, (0, 0)))
                    old_t, old_l = map(Decimal, baseline.get(asset, (0, 0)))
                    total, locked = t - old_t, l - old_l
                    if not total and not locked:
                        continue
                    require(asset in item['balances'], 'WORKSPACE_PEER_EVIDENCE_CONFLICT')
                    values = item['balances'][asset]
                    for key, delta in [('total', total), ('available', total - locked), ('locked', locked)]:
                        values[key] = str(Decimal(values[key]) + delta)
        return saved

    def pending_locks(self, rows, differences):
        # A short retry is justified only by a known order, an unresolved per-order lock, and exact cash totals.
        if differences and all(asset in rows[v]['peer_locks_pending'] and Decimal(delta['total'])==0
                for v, assets in differences.items() for asset,delta in assets.items()):
            _wait()

    def reflected(self, key, rows):
        venue, uid, pool, asset = key
        require(uid == self.ids[venue] and pool == 'SPOT', 'WORKSPACE_PEER_EVIDENCE_CONFLICT')
        return {group:max(ZERO, debits.get(asset, ZERO)) for group,debits in rows[venue]['peer_debits'].items()}
