"""Durable continuous group and halt controls on the native Nautilus store."""
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import re
from time import monotonic_ns, time_ns

from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId

from .once_run import FOK_REJECTION_KEY
from .production_policy import COOLDOWN_SECONDS, MAX_LEG, MAX_QUANTITY, MIN_LEG, PRICE_GRID, QUANTITY_GRID, ZERO
from .production_cover import cover_originals, is_cover
from .production_remainder import original_pair
from .production_risk import ApprovedLimits, DEPTH_FIRST_HEDGE, RealizedLossPolicy, hedge_floor_bp, optional_total, require
from .venue_execution import SYMBOLS


ACTIVE = 'openai:production:active'
HALT = 'openai:production:halt'
LEASE_TIMEOUT = 'WORKSPACE_LEASE_EXPIRED'
VENUE_UNCONFIRMED = 'VENUE_REQUEST_UNCONFIRMED'
OWNER_CHECK_HALTS = frozenset((LEASE_TIMEOUT, VENUE_UNCONFIRMED))
ACCOUNT_LEDGER_HALT = 'PRODUCTION_ACCOUNT_LEDGER_MISMATCH'
BITGET_MANUAL_QUOTE_DELTA = 'openai:production:bitget-manual-quote-delta'
BITGET_MANUAL_ASSETS = frozenset({'BGB', 'USDT'})
RECOVERED = 'openai:production:recovered:'
COMPLETED = 'openai:production:closed:'
PROFIT_SHORTFALL = 'openai:production:profit-shortfall-usdt'
PROFIT_SHORTFALL_LIMIT = Decimal('5')
PROFIT_SHORTFALL_HALT = 'PRODUCTION_HEDGE_SHORTFALL_LIMIT'
HEDGE_ACCEPTED = 'openai:production:hedge-accepted:'
HEDGE_REACTION = 'openai:production:fill-reaction-ms:'
LAST_FINISHED = 'openai:production:last-finished-ms'
BUDGET_EPOCH = 'openai:production:budget-epoch'
LOSS_PAUSE_UNTIL = 'openai:production:loss-pause-until-ms'
HEDGE_TERMS_HALT = 'PRODUCTION_HEDGE_TERMS_REJECTED'
HEDGE_TERMS_FAILURE = 'openai:production:hedge-terms-failure'
ENDED_HEDGE_HALT = 'PRODUCTION_HEDGE_ORDER_ENDED'
_TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _load(fields, key):
    return json.loads(fields[key]) if key in fields else None


def idle_account_read_venue(store, seq, event, halt_ns):
    if event.get('reason')!=VENUE_UNCONFIRMED or event.get('activeGroup') is not False:
        return None
    if 'accountReadVenue' in event:
        venue=event['accountReadVenue']
        return venue if isinstance(venue,str) and venue in SYMBOLS else None
    # Old workers audited the request immediately before freezing the gate. Only those
    # neighbouring rows can identify the cause; later healthy/failed reads cannot.
    before=store.db.execute('SELECT code,details,at_ns FROM audit WHERE seq BETWEEN ? AND ? ORDER BY seq',
                            (seq-2,seq-1)).fetchall()
    if len(before)!=2 or before[0][0]!='production_request_failure' or before[1][0]!='gate_frozen':
        return None
    failure=json.loads(before[0][1])
    if (not 0<=halt_ns-before[0][2]<=1_000_000_000 or json.loads(before[1][1])!={'reason':VENUE_UNCONFIRMED}
            or failure.get('accountSnapshot') is not True or failure.get('method')!='GET'
            or failure.get('failure')!='UNVERIFIED_RESPONSE' or failure.get('httpStatus') is not None
            or failure.get('retryableRead') is not False):
        return None
    # Routes used by the legacy account snapshot. Current workers instead record its
    # provenance on the halt itself.
    accounts={'bitget':('/api/v3/account/info','/api/v3/account/assets','/api/v3/account/fee-rate',
                        '/api/v3/account/deduct-info','/api/v3/trade/unfilled-orders'),
              'gate':('/api/v4/spot/accounts','/api/v4/spot/fee','/api/v4/spot/open_orders')}
    venue=failure.get('venue')
    return venue if isinstance(venue,str) and failure.get('endpoint') in accounts.get(venue,()) else None


def _scope(order, *, side, group, venue, time_in_force=TimeInForce.FOK):
    require(venue in SYMBOLS and order.instrument_id == SYMBOLS[venue]
            and str(order.client_order_id) == group+'-'+venue and order.side == side
            and order.order_type == OrderType.LIMIT and order.time_in_force == time_in_force
            and not order.is_post_only and not order.is_reduce_only and not order.is_quote_quantity,
            'PRODUCTION_NATIVE_ORDER_SCOPE')
    qty, price = order.quantity.as_decimal(), order.price.as_decimal()
    require(ZERO < qty <= MAX_QUANTITY and not qty % QUANTITY_GRID and not price % PRICE_GRID[venue]
            and MIN_LEG <= qty*price <= MAX_LEG, 'PRODUCTION_NATIVE_ORDER_LIMIT')


class ProductionJournal:
    """Persist only the group workflow. Orders, fills and reports remain native.

    Startup never reloads the in-process send authority of a prior cycle. A
    restarted session may inspect attempted original orders for reconciliation.
    """
    def __init__(self, store):
        self.store = store
        self._started_here = None
        self._startup_reconciled = False

    def confirm_startup(self, *, balances_match, no_open_orders):
        """Record only the fresh process's reconciliation fact, never write authority."""
        require(balances_match is True and no_open_orders is True
                and not self.active() and not self.halt_reason(), 'PRODUCTION_STARTUP_RECONCILIATION_REQUIRED')
        self._startup_reconciled = True

    def active(self, *, fields=None):
        return _load(self.store.load() if fields is None else fields, ACTIVE)

    def halt_reason(self, *, fields=None):
        return _load(self.store.load() if fields is None else fields, HALT)

    def require_operator_for_unfinished(self):
        plan = self.active()
        if plan is not None and not plan.get('operatorContinuation'):
            with self.store.transaction():
                plan['operatorContinuation'] = True
                self.store.add(ACTIVE,_json(plan))
                self.store.audit('production_unfinished_pair_requires_operator',dict(group=plan['group']))

    def loss_pause_until(self, *, fields=None):
        return _load(self.store.load() if fields is None else fields, LOSS_PAUSE_UNTIL) or 0

    def cooldown_active(self, at_ms, *, fields=None):
        finished = _load(self.store.load() if fields is None else fields, LAST_FINISHED)
        return finished is not None and at_ms - finished < COOLDOWN_SECONDS * 1000

    def bind_budget_epoch(self, limits, *, create=True, reconciled_quote=None):
        """Bind caps to the signed opening, with an explicit change before the first intent."""
        require(type(limits) is ApprovedLimits, 'PRODUCTION_FUNDS_AUTHORIZATION_REQUIRED')
        with self.store.transaction():
            fields = self.store.load()
            opening = fields.get('openai:opening')
            require(opening is not None, 'PRODUCTION_BUDGET_OPENING_REQUIRED')
            opening_balances = json.loads(opening)['opening']
            caps = {'bitget':limits.bitget_quote,'gate':limits.gate_quote}
            digest = sha256(opening).hexdigest()
            saved = _load(fields,BUDGET_EPOCH)
            change = limits.replace_unused_budget and create
            if change:
                opening_quote = {venue:Decimal(row['balances']['USDT']['available'])
                                 for venue,row in opening_balances.items()}
                require(reconciled_quote==caps==opening_quote and not _load(fields,ACTIVE) and not _load(fields,HALT)
                        and not self.store.intentions(), 'PRODUCTION_BUDGET_CHANGE_UNVERIFIED')
            quote_caps = {venue:'' if value is None else str(value) for venue,value in caps.items()}
            if saved is None:
                require(not self.store.intentions(), 'PRODUCTION_BUDGET_EPOCH_MISSING')
                if create:
                    self.store.add(BUDGET_EPOCH,_json(dict(openingSha256=digest,quoteCaps=quote_caps)))
            else:
                require(saved['openingSha256']==digest, 'PRODUCTION_BUDGET_EPOCH_CHANGED')
                if caps!={venue:optional_total(amount) for venue,amount in saved['quoteCaps'].items()}:
                    require(change, 'PRODUCTION_BUDGET_EPOCH_CHANGED')
                    self.store.add(BUDGET_EPOCH,_json(dict(openingSha256=digest,quoteCaps=quote_caps)))
                    self.store.audit('production_unused_budget_changed',
                                     dict(previousQuoteCaps=saved['quoteCaps'],quoteCaps=quote_caps))
        return opening_balances,caps

    def freeze(self, code, *, account_read_venue=None):
        require(type(code) is str and re.fullmatch('[A-Z][A-Z0-9_]{1,95}',code), 'PRODUCTION_HALT_CODE_INVALID')
        self._started_here = None
        self._startup_reconciled = False
        with self.store.transaction():
            previous=self.halt_reason()
            replace=previous is None or previous==LEASE_TIMEOUT and code!=LEASE_TIMEOUT
            if previous==VENUE_UNCONFIRMED and code not in OWNER_CHECK_HALTS:
                latest=self.store.db.execute("SELECT seq,details,at_ns FROM audit WHERE code='production_halt' ORDER BY seq DESC LIMIT 1").fetchone()
                replace=bool(latest and idle_account_read_venue(self.store,latest[0],json.loads(latest[1]),latest[2]))
            if replace:
                active = bool(self.active())
                self.store.add(HALT,_json(code))
                self.store.set_gate(False,code)
                incident = dict(reason=code,activeGroup=active)
                if code==VENUE_UNCONFIRMED:
                    # The same error code also covers order and cancel acknowledgements.
                    incident['accountReadVenue'] = account_read_venue if not active else None
                self.store.audit('production_halt',incident)

    def suspend_original(self, code, *, require_operator=False):
        """Leave the original group recoverable without retaining its send authority."""
        if self._started_here is not None or require_operator:
            with self.store.transaction():
                if self._started_here is not None:
                    self.store.set_gate(False,code)
                if require_operator:
                    self.require_operator_for_unfinished()
        self._started_here = None
        self._startup_reconciled = False

    def release_halt_read_only(self, *, reason, request_id, at_ms):
        require(re.fullmatch('[a-f0-9]{32}', request_id) is not None and type(at_ms) is int,
                'PRODUCTION_RECOVERY_REQUEST_INVALID')
        with self.store.transaction():
            require(self.halt_reason()==reason and not self.active() and RECOVERED+request_id not in self.store.load(),
                    'PRODUCTION_RECOVERY_HALT_CHANGED')
            evidence = dict(reason=reason,requestId=request_id,atMs=at_ms,writeEnabled=False)
            self.store.add(RECOVERED+request_id,_json(evidence))
            self.store.add(HALT,b'null')
            self.store.set_gate(False,'PRODUCTION_FRESH_ACTIVATION_REQUIRED')
            self.store.audit('production_halt_released_read_only',evidence)
        self._startup_reconciled = False

    def _native(self, cid):
        order = self.store.load_order(ClientOrderId(cid))
        require(order is not None, 'PRODUCTION_NATIVE_ORDER_MISSING')
        return order

    def recovery_orders(self):
        with self.store.verified_read():
            plan = self.active()
            if not plan:
                return ()
            group = plan['group']
            require(isinstance(group,str) and re.fullmatch('[0-9a-f]{32}',group), 'PRODUCTION_DURABLE_GROUP_MISMATCH')
            by_id = {row['client_order_id']: row for row in self.store.intentions(group_id=group)}
            ids = plan['ids']
            require(len(by_id)==len(ids) and by_id.keys()==set(ids), 'PRODUCTION_DURABLE_GROUP_MISMATCH')
            return tuple(self._native(cid) for cid in ids if by_id[cid]['dispatch_attempted'])

    def stopped_remainder(self, plan, attempted, *, fields=None):
        """Only our recorded pre-process stop can establish that these exact bytes never left."""
        record = (plan or {}).get('recoveryBuy') or {}
        if (not record.get('dispatchBlocked') or len(attempted)!=3
                or not original_pair(plan,attempted[:2]) or not re.fullmatch('[0-9a-f]{64}',record.get('wireSha256',''))
                or not re.fullmatch('[0-9a-f]{32}',record.get('requestId',''))):
            return None
        order = attempted[2]
        cid = str(order.client_order_id)
        expected = sha256(('remainder:'+plan['group']).encode()).hexdigest()[:32]
        fields = self.store.load() if fields is None else fields
        if (record.get('approval')!=expected or cid!=expected+'-'+plan['buy'] or record.get('orderId')!=cid
                or record.get('originalOrderId')!=str(attempted[1].client_order_id) or plan['ids'][-1]!=cid
                or order.status!=OrderStatus.INITIALIZED or order.venue_order_id is not None
                or order.filled_qty.as_decimal()!=ZERO or 'openai:ack:'+cid in fields
                or FOK_REJECTION_KEY+cid in fields):
            return None
        return record

    def is_bounded_hedge(self, order, *, fields=None):
        if order.time_in_force != TimeInForce.GTC:
            return False
        plan = self.active(fields=fields)
        return bool(plan and plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE
                    and str(order.client_order_id) in plan['ids'][1:])

    def ended_hedge_needs_decision(self, plan, order):
        cid = str(order.client_order_id)
        if (plan.get('hedgePolicy') != DEPTH_FIRST_HEDGE or cid not in plan['ids'][1:]
                or cid == plan.get('reviewedEndedHedge') or cid in plan.get('reviewedEndedHedges', ())
                or order.time_in_force != TimeInForce.GTC or order.venue_order_id is None
                or order.status not in (OrderStatus.CANCELED, OrderStatus.EXPIRED)
                or order.filled_qty.as_decimal() >= order.quantity.as_decimal()):
            return False
        return any(row['client_order_id'] == cid and row['group_id'] == plan['group']
                   and row['dispatch_attempted'] and not row['cancel_attempted'] for row in self.store.intentions())

    def continue_ended_hedge(self, *, group, order, exposure, request_id):
        from .production_controls import order_alias

        with self.store.transaction():
            plan = self.active()
            require(plan and plan['group'] == group and self.halt_reason() == ENDED_HEDGE_HALT,
                    'PRODUCTION_HEDGE_REVIEW_CHANGED')
            originals = self.recovery_orders()
            require(originals and all(item.status in _TERMINAL for item in originals),
                    'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
            ended = next((item for item in originals[1:] if self.ended_hedge_needs_decision(plan, item)), None)
            require(ended is not None and order_alias(ended) == order
                    and (exposure > ZERO if ended.side == OrderSide.SELL else exposure < ZERO),
                    'PRODUCTION_HEDGE_REVIEW_CHANGED')
            previous = plan.get('reviewedEndedHedge')
            reviewed = plan.setdefault('reviewedEndedHedges', [previous] if previous else [])
            reviewed.append(str(ended.client_order_id))
            plan.update(reviewedEndedHedge=str(ended.client_order_id), operatorContinuation=True)
            self.store.add(ACTIVE, _json(plan))
            self.store.add(HALT, b'null')
            self.store.set_gate(False, 'PRODUCTION_HEDGE_RECOVERY_ACTIVE')
            self.store.audit('production_ended_hedge_reviewed', dict(group=group, order=order, requestId=request_id,
                status=ended.status.name, filled=str(ended.filled_qty), remainingExposure=str(exposure)))

    def is_first_venue_close(self, order, *, fields=None):
        plan = self.active(fields=fields)
        return bool(order.time_in_force==TimeInForce.FOK and plan and plan.get('hedgePolicy')==DEPTH_FIRST_HEDGE
                    and str(order.client_order_id) in plan.get('firstVenueCloseIds',()))

    def lifecycle_cancel(self, order):
        return self._cancel_control(order, self.store.load()) is not None

    def _cancel_control(self, order, fields, orders=None):
        from .strategy_lifecycle import marker
        plan = self.active(fields=fields) or {}
        state = marker(fields,plan.get('strategyVersion'))
        if state and state['phase'] in ('CHECK','CANCEL','SETTLING'):
            attempted = self.recovery_orders() if orders is None else orders
            if any(item.client_order_id == order.client_order_id for item in attempted):
                return state
        return None

    def is_owner_finish(self, order, *, fields=None):
        plan = self.active(fields=fields) or {}
        spec = plan.get('ownerFinishOrders',{}).get(str(order.client_order_id))
        return bool(spec and order.time_in_force==TimeInForce.FOK and order.side.name==spec['side'] and
                    order.instrument_id==SYMBOLS[spec['venue']] and order.quantity.as_decimal()==Decimal(spec['quantity'])
                    and order.price.as_decimal()==Decimal(spec['limit']))

    def is_bounded_completion(self, order):
        return self.is_bounded_hedge(order) or self.is_first_venue_close(order) or self.is_owner_finish(order)

    def legacy_gate_limit(self, *, fields=None):
        """Only a confirmed sell and Gate intents with no wire attempt can enter automatic recovery."""
        from .production_controls import group_alias

        fields = self.store.load() if fields is None else fields
        plan = _load(fields,ACTIVE)
        if (not plan or _load(fields,HALT)!=HEDGE_TERMS_HALT or 'hedgePolicy' in plan or 'coverBuy' in plan
                or (plan['sell'],plan['buy'])!=('bitget','gate') or 'hedgeEnvelope' not in plan):
            return None
        group = plan['group']
        alias = group_alias(group)
        if _load(fields,HEDGE_TERMS_FAILURE)!=dict(
                group=alias,venue='gate',checks=['DEPTH_INSUFFICIENT']):
            return None
        first_id, original_id = group+'-bitget',group+'-gate'
        ids = [first_id,original_id]
        recovery = plan.get('recoveryBuy')
        if recovery is not None:
            if recovery.get('unsentOrderId')!=original_id:
                return None
            ids.append(recovery['orderId'])
        intents = {row['client_order_id']:row for row in self.store.intentions() if row['group_id']==group}
        if (plan['ids']!=ids or set(intents)!=set(ids) or intents[first_id]['dispatch_attempted']!=1
                or any(row['cancel_attempted'] for row in intents.values())
                or any(intents[cid]['dispatch_attempted'] or 'openai:ack:'+cid in fields for cid in ids[1:])):
            return None
        qty = Decimal(plan['hedgeEnvelope']['quantity'])
        limit = Decimal(plan['hedgeEnvelope']['limit'])
        first = self._native(first_id)
        if (first.status!=OrderStatus.FILLED or first.venue_order_id is None or first.side!=OrderSide.SELL
                or first.instrument_id!=SYMBOLS['bitget'] or first.time_in_force!=TimeInForce.FOK
                or not ZERO<qty==first.filled_qty.as_decimal()==Decimal(plan['firstFilled'])
                or not ZERO<limit or limit%PRICE_GRID['gate']):
            return None
        for cid in ids[1:]:
            order = self._native(cid)
            if (order.instrument_id!=SYMBOLS['gate'] or order.side!=OrderSide.BUY or order.time_in_force!=TimeInForce.FOK
                    or order.status!=OrderStatus.INITIALIZED or order.venue_order_id is not None
                    or order.quantity.as_decimal()!=qty or order.price.as_decimal()!=limit):
                return None
        return limit

    def adopt_legacy_gate_hedge(self, *, group, exposure, limits, request_id):
        with self.store.transaction():
            limit = self.legacy_gate_limit()
            plan = self.active()
            require(limit is not None and plan['group']==group and exposure==-Decimal(plan['firstFilled'])
                    and limits.hedge_policy==DEPTH_FIRST_HEDGE, 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            plan.update(hedgePolicy=DEPTH_FIRST_HEDGE,firstVenue='bitget',firstSide='SELL',legacyGateLimit=str(limit),
                        lossBudgetUsdt=str(min(limits.max_round_loss,Decimal(plan['lossBounds']['roundUsdt']))))
            plan.pop('operatorContinuation',None)
            self.store.add(ACTIVE,_json(plan))
            self.store.add(HALT,b'null')
            self.store.set_gate(False,'PRODUCTION_HEDGE_RECOVERY_ACTIVE')
            self.store.audit('production_original_gate_limit_adopted',dict(group=group,limit=str(limit),
                requestId=request_id,previousHalt=HEDGE_TERMS_HALT,writeEnabled=False))

    def remaining_profit_shortfall(self, *, fields=None):
        fields = self.store.load() if fields is None else fields
        used = Decimal(_load(fields,PROFIT_SHORTFALL) or '0')
        require(used.is_finite() and used>=ZERO,'PRODUCTION_HEDGE_SHORTFALL_UNVERIFIED')
        with localcontext() as context:
            context.prec = 80
            return max(ZERO,PROFIT_SHORTFALL_LIMIT-used)

    def is_planned_entry(self, order):
        plan = self.active()
        return bool(plan and 'plannedHedge' in plan and order.time_in_force==TimeInForce.IOC
                    and str(order.client_order_id)==plan['ids'][0])

    def hedge_accepted_at(self, order):
        return _load(self.store.load(),HEDGE_ACCEPTED+str(order.client_order_id))

    def record_hedge_accepted(self, order, at_ms):
        fields = self.store.load()
        if ('plannedHedge' in (self.active(fields=fields) or {}) and self.is_bounded_hedge(order,fields=fields)
                and _load(fields,HEDGE_ACCEPTED+str(order.client_order_id)) is None):
            self.store.add(HEDGE_ACCEPTED+str(order.client_order_id),_json(at_ms))

    def prepare_first(self, group, order, *, sell_venue, buy_venue, limits, risk, at_ms, funnel=None,
                      hedge_terms=None, first_venue=None, expected_profit=None, strategy_version=None, max_leg=None,
                      strategy_settings=None):
        require(self._startup_reconciled, 'PRODUCTION_STARTUP_RECONCILIATION_REQUIRED')
        require(type(at_ms) is int and at_ms>0, 'PRODUCTION_RISK_CLOCK_INVALID')
        require(type(group) is str and re.fullmatch('[0-9a-f]{32}',group), 'PRODUCTION_GROUP_ID_INVALID')
        require({sell_venue,buy_venue} == set(SYMBOLS), 'PRODUCTION_DIRECTION_INVALID')
        require(type(limits) is ApprovedLimits and type(risk) is dict
                and risk.get('buy_venue')==buy_venue, 'PRODUCTION_FUNDS_AUTHORIZATION_REQUIRED')
        require(first_venue is None or first_venue in (sell_venue, buy_venue)
                and limits.hedge_policy == DEPTH_FIRST_HEDGE and hedge_terms is not None,
                'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED')
        side = OrderSide.BUY if first_venue == buy_venue else OrderSide.SELL
        time_in_force = order.time_in_force
        require(time_in_force==TimeInForce.FOK or time_in_force==TimeInForce.IOC and first_venue is not None
                and expected_profit is not None, 'PRODUCTION_NATIVE_ORDER_SCOPE')
        _scope(order,side=side,group=group,venue=first_venue or sell_venue,time_in_force=time_in_force)
        limits.check(**risk)
        notional = risk['buy_notional' if side == OrderSide.BUY else 'sell_notional']
        require(notional>=order.quantity.as_decimal()*order.price.as_decimal(),
                'PRODUCTION_RISK_FACTS_UNVERIFIED')
        plan = dict(group=group,ids=[str(order.client_order_id)],sell=sell_venue,buy=buy_venue,
                    firstFilled=None,startedAtMs=at_ms)
        if strategy_version is not None:
            plan['strategyVersion'] = strategy_version
        plan['lossBounds'] = dict(roundUsdt=str(limits.max_round_loss),dailyUsdt=str(limits.max_daily_loss),
                                  policy=None if limits.realized_loss_policy is None else limits.realized_loss_policy.document())
        if expected_profit is not None:
            require(expected_profit.is_finite() and expected_profit>=ZERO,'PRODUCTION_HEDGE_PROFIT_UNVERIFIED')
            plan['expectedNetProfitUsdt'] = str(expected_profit)
        if funnel is not None:
            plan['funnel'] = funnel
        if hedge_terms is not None:
            plan['hedgeEnvelope'] = dict(quantity=str(hedge_terms.buy_quantity),limit=str(hedge_terms.buy_price))
            plan['hedgeSizingBasis'] = 'GROSS_FILL'
        if time_in_force==TimeInForce.IOC:
            plan['plannedHedge'] = dict(
                limit=str(hedge_terms.sell_price if first_venue==buy_venue else hedge_terms.buy_price),
                quantity=str(hedge_terms.sell_quantity if first_venue==buy_venue else hedge_terms.buy_quantity),
                netQuantity=str(hedge_terms.canonical_quantity), floorBp=hedge_floor_bp(strategy_settings),
            )
            if hedge_terms.sizing:
                plan['pairedSizing']=hedge_terms.sizing
                plan['plannedHedge']['netQuantity']=hedge_terms.sizing['secondGross']
            if max_leg is not None:
                require(MIN_LEG <= max_leg <= MAX_LEG and risk['resulting_exposure']<=max_leg,
                        'PRODUCTION_EXPOSURE_LIMIT')
                plan['plannedHedge']['maxLegUsdt'] = str(max_leg)
        if first_venue is not None:
            plan.update(hedgePolicy=DEPTH_FIRST_HEDGE, firstVenue=first_venue, firstSide=side.name)
        with self.store.transaction():
            fields = self.store.load()
            require(not _load(fields,ACTIVE) and not _load(fields,HALT)
                    and COMPLETED+group not in fields, 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            require(self.remaining_profit_shortfall(fields=fields)>ZERO,PROFIT_SHORTFALL_HALT)
            require(not self.cooldown_active(at_ms, fields=fields), 'PRODUCTION_COOLDOWN_ACTIVE')
            require(at_ms>=(_load(fields,LOSS_PAUSE_UNTIL) or 0), 'PRODUCTION_REALIZED_LOSS_PAUSE')
            require(risk['realized_daily_loss']==self.daily_losses(at_ms, fields=fields),
                    'PRODUCTION_DAILY_LOSS_EVIDENCE_CHANGED')
            require(not any(row['group_id']==group for row in self.store.intentions()), 'PRODUCTION_GROUP_ALREADY_CONSUMED')
            self.store.record_intent(order,group)
            self.store.add(ACTIVE,_json(plan))
        self._started_here = group

    def prepare_hedge(self, order, *, canonical_first_fill, expected_hedge_net=None, fill_proof=None):
        with self.store.transaction():
            plan = self.active()
            require(plan is not None and self._started_here == plan['group'] and not self.halt_reason()
                    and len(plan['ids'])==1, 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            attempted = self.recovery_orders()
            require(len(attempted)==1,'PRODUCTION_FIRST_LEG_TERMINAL_REQUIRED')
            first = attempted[0]
            if fill_proof is None:
                require(first.status in _TERMINAL,'PRODUCTION_FIRST_LEG_TERMINAL_REQUIRED')
                filled=first.filled_qty.as_decimal()
            else:
                self._check_fok_dispatch(plan,order,first,fill_proof)
                filled=Decimal(fill_proof['filled'])
                plan['grossDispatch']={str(order.client_order_id):fill_proof}
            require(isinstance(canonical_first_fill,Decimal) and canonical_first_fill.is_finite()
                    and ZERO < canonical_first_fill <= MAX_QUANTITY
                    and ZERO < filled, 'PRODUCTION_FIRST_LEG_FILL_REQUIRED')
            _scope(order,side=OrderSide.BUY,group=plan['group'],venue=plan['buy'])
            hedge_net = order.quantity.as_decimal() if expected_hedge_net is None else expected_hedge_net
            require(canonical_first_fill==hedge_net and (expected_hedge_net is not None
                    or canonical_first_fill==filled), 'PRODUCTION_HEDGE_SIZE_MUST_MATCH_ACTUAL_FILL')
            self.store.record_intent(order,plan['group'])
            plan['ids'].append(str(order.client_order_id))
            plan['firstFilled']=str(filled)
            plan['hedgeQuantity']=str(order.quantity.as_decimal())
            self.store.add(ACTIVE,_json(plan))

    def _check_observation(self, plan, first, proof, venue):
        fields=self.store.load()
        ack=fields.get('openai:ack:'+str(first.client_order_id))
        opening=json.loads(fields['openai:opening'])['opening'][venue]
        require(plan.get('hedgeSizingBasis')=='GROSS_FILL' and self._started_here==plan['group']
                and self._startup_reconciled and first.instrument_id==SYMBOLS[venue]
                and proof['client']==plan['ids'][0]==str(first.client_order_id)
                and ack==proof['venueOrder'].encode('ascii')
                and proof['account']==first.instrument_id.venue.value+'-'+str(opening['account_id'])
                and proof['status'] in ('FILLED','CANCELED','EXPIRED','PARTIALLY_FILLED')
                and 0<Decimal(proof['filled'])<=first.quantity.as_decimal(),
                'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
        return fields

    def _check_fok_dispatch(self,plan,order,first,proof):
        self._check_observation(plan,first,proof,plan['sell'])
        require(first.time_in_force==order.time_in_force==TimeInForce.FOK and first.side==OrderSide.SELL
                and order.side==OrderSide.BUY and order.instrument_id==SYMBOLS[plan['buy']]
                and proof['status'] in ('FILLED','CANCELED','EXPIRED')
                and order.quantity.as_decimal()==Decimal(proof['filled'])<=Decimal(plan['hedgeEnvelope']['quantity'])
                and order.price.as_decimal()==Decimal(plan['hedgeEnvelope']['limit']),
                'PRODUCTION_HEDGE_SIZE_MUST_MATCH_ACTUAL_FILL')

    def _check_fill_dispatch(self, plan, order, orders, proof):
        from .paired_sizing import check_fill_progress, gross_hedge_target
        first=orders[0]
        fields=self._check_observation(plan,first,proof,plan['firstVenue'])
        require(first.time_in_force==TimeInForce.IOC,'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
        prior=plan.get('grossDispatch',{})
        reserved=ZERO
        filled=Decimal(proof['filled'])
        value=None if proof['value'] is None else Decimal(proof['value'])
        for earlier in orders[1:]:
            cid=str(earlier.client_order_id)
            require(cid in prior and fields.get('openai:ack:'+cid)
                    and prior[cid]['venueOrder']==proof['venueOrder']
                    and earlier.side==order.side and earlier.instrument_id==order.instrument_id,
                    'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
            check_fill_progress(first,prior[cid],filled,value)
            reserved+=earlier.quantity.as_decimal()
        target=gross_hedge_target(plan,filled,value)
        require(reserved+order.quantity.as_decimal()==target<=Decimal(plan['plannedHedge']['quantity'])
                and order.price.as_decimal()==Decimal(plan['plannedHedge']['limit']),
                'PRODUCTION_HEDGE_SIZE_MUST_MATCH_ACTUAL_FILL')

    def prepare_bounded_hedge(self, order, *, group, exposure, bound, close_at_first_venue=False, fill_proof=None):
        with self.store.transaction():
            plan = self.active()
            require(plan and plan['group'] == group and plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE
                    and not self.halt_reason(), 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            orders = self.recovery_orders()
            if fill_proof is None:
                require(orders and all(row.status in _TERMINAL for row in orders)
                        and orders[0].filled_qty.as_decimal() > ZERO, 'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
            else:
                require(orders and not close_at_first_venue and len(orders)==len(plan['ids']),
                        'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
                self._check_fill_dispatch(plan,order,orders,fill_proof)
            venue = plan['sell'] if plan['firstSide'] == 'BUY' else plan['buy']
            side = OrderSide.SELL if plan['firstSide'] == 'BUY' else OrderSide.BUY
            if close_at_first_venue:
                venue = plan['firstVenue']
            _scope(order,side=side,group=f"{group}.{len(plan['ids'])}",venue=venue,
                   time_in_force=TimeInForce.FOK if close_at_first_venue else TimeInForce.GTC)
            qty, price = order.quantity.as_decimal(), order.price.as_decimal()
            require(qty == bound.quantity == (exposure if side == OrderSide.SELL else -exposure)
                    and bound.minimum <= price <= bound.maximum
                    and (close_at_first_venue or 'legacyGateLimit' not in plan
                         or price<=Decimal(plan['legacyGateLimit']))
                    and bound.minimum_pnl>=ZERO,
                    'PRODUCTION_HEDGE_SIZE_MUST_MATCH_ACTUAL_FILL')
            self.store.record_intent(order,group)
            plan['ids'].append(str(order.client_order_id))
            if close_at_first_venue:
                plan.setdefault('firstVenueCloseIds',[]).append(str(order.client_order_id))
            plan['firstFilled'] = fill_proof['filled'] if fill_proof else str(orders[0].filled_qty.as_decimal())
            if fill_proof:
                plan.setdefault('grossDispatch',{})[str(order.client_order_id)]=fill_proof
            if 'plannedHedge' in plan and len(orders)==1:
                cap=(plan['pairedSizing']['firstGross'] if close_at_first_venue and 'pairedSizing' in plan
                     else plan['plannedHedge']['netQuantity'])
                require(abs(exposure)<=Decimal(cap),
                        'PRODUCTION_HEDGE_SIZE_MUST_MATCH_ACTUAL_FILL')
                plan['firstNetQuantity'] = str(abs(exposure))
            self.store.add(ACTIVE,_json(plan))
            self.store.audit('production_bounded_hedge_prepared',dict(group=group,venue=venue,side=side.name,
                remainingQty=str(qty),limitPrice=str(price),minimumNetProfitUsdt=str(bound.minimum_pnl),
                closeAtFirstVenue=close_at_first_venue))

    def record_wire_attempt(self, order, *, require_running=False, first_leg_selection=None, validate_entry=None):
        """Called only at the final send boundary, before the transport starts."""
        with self.store.transaction():
            from .production_controls import COMMAND, PREFERENCE, read_control
            fields = self.store.load()
            if require_running:
                require(read_control(fields,PREFERENCE)=='RUN','PRODUCTION_OPERATOR_PAUSED')
            plan = self.active(fields=fields)
            cid = str(order.client_order_id)
            from .strategy_lifecycle import marker
            state = marker(fields,(plan or {}).get('strategyVersion'))
            permit = (plan or {}).get('ownerFinishOrders',{}).get(cid)
            if state or permit:
                require(state and state['phase']=='SETTLING' and permit and state['id']==permit['control'] and time_ns()//1_000_000<permit['expiresAt'] and
                        (read_control(fields,COMMAND) or {}).get('id')==permit['command'] and self.is_owner_finish(order),
                        'PRODUCTION_OPERATOR_PAUSED')
            bounded = self.is_bounded_completion(order)
            require(plan is not None and (self._started_here==plan['group'] or bounded) and not self.halt_reason(fields=fields)
                    and cid in plan['ids'], 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            orders = self.recovery_orders()
            if not orders:
                require(self.remaining_profit_shortfall(fields=fields)>ZERO,PROFIT_SHORTFALL_HALT)
            proof=plan.get('grossDispatch',{}).get(cid)
            if proof and self._started_here==plan['group']:
                require(cid==plan['ids'][-1] and len(orders)==len(plan['ids'])-1,
                        'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
                if bounded:
                    self._check_fill_dispatch(plan,order,orders,proof)
                else:
                    require(len(orders)==1,'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
                    self._check_fok_dispatch(plan,order,orders[0],proof)
            elif bounded:
                require(cid == plan['ids'][-1] and orders and all(row.status in _TERMINAL for row in orders),
                        'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
            else:
                require(len(orders)==plan['ids'].index(cid), 'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
            by_id = {row['client_order_id']:row for row in self.store.intentions(group_id=plan['group'])}
            raw = self.store.serializer.serialize(order.events[0])
            require(by_id[cid]['order_sha256']==sha256(raw).hexdigest(), 'PRODUCTION_NATIVE_ORDER_CHANGED')
            if orders and (not proof or self._started_here!=plan['group']):
                require(orders[0].status in _TERMINAL
                        and orders[0].filled_qty.as_decimal()==Decimal(plan['firstFilled']),
                        'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
            if first_leg_selection is not None:
                require(not orders and not bounded and plan.get('firstVenue')==first_leg_selection['venue'],
                        'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
                plan['firstLegSelection'] = first_leg_selection
                self.store.add(ACTIVE,_json(plan))
            self.store.mark_dispatch_attempt(cid)
            if proof and self._started_here==plan['group']:
                elapsed=(monotonic_ns()-proof['receivedMonoNs'])//1_000_000
                require(elapsed>=0,'PRODUCTION_RISK_CLOCK_INVALID')
                self.store.add(HEDGE_REACTION+cid,_json(elapsed))
            if validate_entry is not None:
                validate_entry()

    def record_bounded_cancel(self, order, report):
        with self.store.transaction():
            cid = str(order.client_order_id)
            original = self._native(cid)
            fields = self.store.load()
            plan = self.active(fields=fields)
            reason = 'PRODUCTION_HEDGE_CANCEL_UNVERIFIED'
            require(plan and report.venue_order_id is not None
                    and report.order_status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED)
                    and report.client_order_id == original.client_order_id and report.instrument_id == original.instrument_id
                    and report.order_side == original.side and report.time_in_force == original.time_in_force
                    and report.quantity == original.quantity and report.price == original.price, reason)
            orders = self.recovery_orders()
            state = self._cancel_control(original,fields,orders)
            earlier_slice=cid in plan.get('grossDispatch',{}) and any(
                row.client_order_id==order.client_order_id for row in orders[1:-1])
            require(state or self.is_bounded_hedge(original,fields=fields) and orders
                    and (orders[-1].client_order_id == original.client_order_id or earlier_slice), reason)
            ack = fields.get('openai:ack:' + cid)
            require(ack is None or ack == str(report.venue_order_id).encode('ascii'), reason)
            projected = (original.is_open and original.venue_order_id == report.venue_order_id
                         and original.filled_qty == report.filled_qty)
            if not projected:
                # The authenticated original may have filled since the last local ledger update.
                # Cancel only its remaining quantity; settlement still verifies each trade and fee.
                require(state and state['mode'] == 'FINISH', reason)
                venue = original.instrument_id.venue.value
                opening = _load(fields, 'openai:opening') or {}
                account = opening.get('opening', {}).get(venue.lower(), {}).get('account_id')
                require(not original.is_closed and original.filled_qty <= report.filled_qty < original.quantity
                        and account is not None and str(report.account_id) == venue + '-' + str(account)
                        and (original.venue_order_id is not None or ack is not None)
                        and (original.venue_order_id is None or original.venue_order_id == report.venue_order_id), reason)
            self.store.mark_dispatch_attempt(cid,cancel=True)

    def prepare_recovery_buy(self, order, *, group, original, exposure, approval):
        with self.store.transaction():
            plan = self.active()
            first_id = group+'-'+plan['sell'] if plan is not None else None
            unsent_id = None if original is None else str(original.client_order_id)
            cover = is_cover(approval)
            key = 'coverBuy' if cover else 'recoveryBuy'
            ids = cover_originals(self.store,plan)[0] if cover else [first_id]+([] if unsent_id is None else [unsent_id])
            require(plan is not None and plan['group']==group and self.halt_reason()==approval.get('halt',HEDGE_TERMS_HALT)
                    and key not in plan and plan['ids']==ids,
                    'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
            attempted = self.recovery_orders()
            remainder = approval.get('review')
            require(original_pair(plan, attempted) if remainder else len(attempted)==1,
                    'PRODUCTION_RECOVERY_BUY_ORIGINALS_UNVERIFIED')
            first = attempted[0]
            qty = order.quantity.as_decimal()
            _scope(order,side=OrderSide.BUY,group=approval['orderPrefix'],venue=plan['sell'] if cover else plan['buy'])
            require((remainder or original is None or original.status==OrderStatus.INITIALIZED and original.venue_order_id is None)
                    and first.status in _TERMINAL and first.venue_order_id is not None
                    and first.filled_qty.as_decimal()>ZERO and exposure<ZERO and qty==Decimal(approval['quantity'])
                    and str(order.client_order_id) not in plan['ids'], 'PRODUCTION_RECOVERY_BUY_ORIGINALS_UNVERIFIED')
            self.store.record_intent(order,group)
            plan['ids'].append(str(order.client_order_id))
            plan['firstFilled'] = str(first.filled_qty.as_decimal())
            if remainder:
                require(original is not None and str(attempted[1].client_order_id)==unsent_id
                        and qty<=original.quantity.as_decimal()-original.filled_qty.as_decimal()
                        and order.price.as_decimal()<=original.price.as_decimal(),'PRODUCTION_HEDGE_REVIEW_CHANGED')
                plan[key] = dict(approval=approval['id'],orderId=str(order.client_order_id),review=remainder,
                                 originalOrderId=unsent_id,quantity=approval['quantity'],limit=approval['limit'],
                                 halt=approval['halt'])
            else:
                plan['hedgeQuantity'] = str(qty)
                plan[key] = dict(approval=approval['id'],orderId=str(order.client_order_id),unsentOrderId=unsent_id)
            self.store.add(ACTIVE,_json(plan))
            self.store.audit('production_recovery_buy_prepared',dict(group=group,**plan[key]))

    def record_recovery_buy_attempt(self, order, approval, wire, *, dispatch_checks):
        with self.store.transaction():
            plan = self.active()
            cid = str(order.client_order_id)
            cover = is_cover(approval)
            recovery = None if plan is None else plan.get('coverBuy' if cover else 'recoveryBuy')
            ids = cover_originals(self.store,plan)[0]+[cid] if cover else None
            attempted = self.recovery_orders()
            stopped = self.stopped_remainder(plan,attempted) if recovery and recovery.get('dispatchBlocked') else None
            body_digest = sha256(wire.body).hexdigest()
            if stopped:
                require(stopped['requestId']!=approval['requestId'] and stopped['review']!=approval['review']
                        and approval.get('previousRequest')==stopped['requestId'] and stopped['wireSha256']==body_digest,
                        'PRODUCTION_HEDGE_REVIEW_CHANGED')
                attempted = attempted[:2]
            if recovery and recovery.get('review'):
                require((stopped or recovery['review']==approval.get('review')) and original_pair(plan,attempted)
                        and recovery['quantity']==str(order.quantity) and Decimal(recovery['limit'])==order.price.as_decimal(),
                        'PRODUCTION_HEDGE_REVIEW_CHANGED')
                ids = [str(original.client_order_id) for original in attempted]+[cid]
            else:
                require(len(attempted)==1,'PRODUCTION_RECOVERY_BUY_ALREADY_ATTEMPTED')
            require(recovery is not None and self.halt_reason()==approval.get('halt',HEDGE_TERMS_HALT)
                    and recovery['approval']==approval['id']
                    and plan['ids']==(ids if ids else [value for value in (
                        plan['group']+'-'+plan['sell'],recovery['unsentOrderId'],cid) if value is not None])
                    and recovery['orderId']==cid,
                    'PRODUCTION_RECOVERY_BUY_ALREADY_ATTEMPTED')
            row = next(row for row in self.store.intentions() if row['client_order_id']==cid)
            require(row['order_sha256']==sha256(self.store.serializer.serialize(order.events[0])).hexdigest(),
                    'PRODUCTION_NATIVE_ORDER_CHANGED')
            if stopped:
                # The immutable native intent remains marked throughout. Consume the local stop
                # in this transaction before any network call, so a crash now permits only lookup.
                self.store.audit('production_remainder_stop_consumed',dict(group=plan['group'],orderId=cid,
                    previousRequest=stopped['requestId'],request=approval['requestId'],bodySha256=body_digest))
                del recovery['dispatchBlocked']
            else:
                self.store.mark_dispatch_attempt(cid)
            if recovery.get('review'):
                recovery.update(requestId=approval['requestId'],review=approval['review'],wireSha256=body_digest,
                                originalSecondFilled=str(attempted[1].filled_qty),
                                dispatchChecks={key:dispatch_checks[key] for key in
                                    ('depth','maxNotionalUsdt','feeCurrency','takerRate','gtTakerRate')
                                    if key in dispatch_checks})
                self.store.add(ACTIVE,_json(plan))
            self.store.audit('production_recovery_buy_wire',dict(group=plan['group'],orderId=cid,
                method=wire.method,url=wire.url,bodySha256=body_digest))

    def block_remainder_dispatch(self, approval, reason):
        with self.store.transaction():
            plan = self.active()
            record = (plan or {}).get('recoveryBuy') or {}
            if (plan and plan['group']==approval['group'] and record.get('review')==approval['review']
                    and record.get('requestId')==approval['requestId']):
                record['dispatchBlocked'] = reason
                self.store.add(ACTIVE,_json(plan))
                self.store.audit('production_remainder_dispatch_blocked',dict(group=plan['group'],reason=reason,
                                 request=approval['requestId'],orderId=record['orderId'],bodySha256=record['wireSha256']))

    def complete(self, *, reconciled, exposure, realized_pnl, at_ms, paired_movements=None, paired_notional=None,
                 paired_accounting=None):
        """Close a confirmed pair after exchange-native reconciliation and fee valuation."""
        with self.store.transaction():
            plan = self.active()
            require(plan is not None, 'PRODUCTION_NATIVE_GROUP_REQUIRED')
            orders = self.recovery_orders()
            require(reconciled is True and isinstance(exposure,Decimal) and exposure.is_finite()
                    and isinstance(realized_pnl,Decimal) and realized_pnl.is_finite()
                    and type(at_ms) is int and at_ms>=plan['startedAtMs'], 'PRODUCTION_SETTLEMENT_UNVERIFIED')
            cover = plan.get('coverBuy')
            if cover is not None:
                cover_originals(self.store,plan)
            recovery = cover or plan.get('recoveryBuy')
            require(all(order.status in _TERMINAL for order in orders) and exposure==ZERO,
                    'PRODUCTION_OPEN_EXPOSURE_REMAINS')
            if plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                require(len(orders) >= 2 and str(orders[0].client_order_id) == plan['ids'][0]
                        and orders[0].filled_qty.as_decimal() > ZERO
                        and all(self.is_bounded_completion(order) for order in orders[1:])
                        and any(order.filled_qty.as_decimal() > ZERO for order in orders[1:]),
                        'PRODUCTION_OPEN_EXPOSURE_REMAINS')
            elif plan.get('ownerFinishOrders') and self.is_owner_finish(orders[-1]):
                require(len(orders)>=2 and str(orders[0].client_order_id)==plan['ids'][0] and
                        orders[0].filled_qty.as_decimal()>ZERO and orders[-1].status==OrderStatus.FILLED and
                        all(self.is_owner_finish(o) or str(o.client_order_id) in plan['ids'][:2] for o in orders),
                        'PRODUCTION_OPEN_EXPOSURE_REMAINS')
            elif recovery and recovery.get('review'):
                require(not recovery.get('dispatchBlocked'),'PRODUCTION_LOCAL_DISPATCH_CONFLICT')
                require(len(orders)==3 and original_pair(plan,orders[:2])
                        and [str(o.client_order_id) for o in orders]==plan['ids']
                        and str(orders[1].client_order_id)==recovery['originalOrderId']
                        and str(orders[2].client_order_id)==recovery['orderId'] and orders[2].status==OrderStatus.FILLED
                        and orders[2].filled_qty.as_decimal()==Decimal(recovery['quantity'])
                        and orders[1].filled_qty.as_decimal()+orders[2].filled_qty.as_decimal()<=Decimal(plan['hedgeQuantity']),
                        'PRODUCTION_OPEN_EXPOSURE_REMAINS')
            else:
                quantities = [sum((event.last_qty.as_decimal() for event in order.events
                                   if isinstance(event,OrderFilled)), ZERO) for order in orders]
                expected = (plan['ids'] if recovery is None else [plan['ids'][0],recovery['orderId']])
                require(len(orders)==2 and [str(order.client_order_id) for order in orders]==expected
                        and (recovery is None or recovery['unsentOrderId'] is None
                             or self._native(recovery['unsentOrderId']).status==OrderStatus.INITIALIZED)
                        and quantities==[Decimal(plan['firstFilled']),Decimal(plan['hedgeQuantity'])]
                        and all(quantity>ZERO for quantity in quantities), 'PRODUCTION_OPEN_EXPOSURE_REMAINS')
            first_venue_closed = any(self.is_first_venue_close(order) and order.filled_qty.as_decimal()>ZERO
                                     for order in orders[1:])
            loss = self._settlement_loss(plan,realized_pnl,at_ms) if realized_pnl<ZERO else None
            previous_halt = self.halt_reason()
            outcome = 'BITGET_COVERED' if cover is not None else 'FIRST_VENUE_CLOSED' if first_venue_closed else 'PAIRED'
            if plan.get('hedgeSizingBasis')=='GROSS_FILL':
                from .once_run import BASE, FEE_COMPONENTS_KEY
                fields=self.store.load()
                base_fees=dict.fromkeys(BASE,ZERO)
                for order in orders:
                    if order.filled_qty.as_decimal()==ZERO:
                        continue
                    venue=order.instrument_id.venue.value.lower()
                    components=json.loads(fields[FEE_COMPONENTS_KEY+str(order.client_order_id)])
                    base_fees[venue]+=sum((Decimal(n) for parts in components.values() for asset,n in parts
                                          if asset==BASE[venue]),ZERO)
                plan['baseAssetFees']={v:str(n) for v,n in base_fees.items()}
            if 'pairedAction' in plan:
                require(isinstance(paired_movements,dict) and set(paired_movements)=={plan['buy'],plan['sell']}
                        and paired_movements[plan['buy']]>=ZERO and paired_movements[plan['sell']]<=ZERO,
                        'PAIRED_OWNERSHIP_UNVERIFIED')
                if 'pairedSizing' in plan:
                    require(type(paired_accounting) is dict and paired_accounting.keys()=={'inventoryCost','roundingQuantity'}
                            and Decimal(paired_accounting['roundingQuantity'])>=0,'PAIRED_OWNERSHIP_UNVERIFIED')
                    from .paired_sizing import verify_closed_lots
                    verify_closed_lots(plan,orders,self.store.load(),paired_movements,Decimal(paired_accounting['roundingQuantity']))
                    plan.update(paired_accounting)
                else:
                    residual=sum((Decimal(n) for n in plan.get('baseAssetFees',{}).values()),ZERO)
                    require(paired_movements[plan['buy']]+paired_movements[plan['sell']]==-residual,
                            'PAIRED_OWNERSHIP_UNVERIFIED')
                plan['pairedMovements'] = {venue:format(amount,'f') for venue,amount in paired_movements.items()}
                require(isinstance(paired_notional,dict) and paired_notional.keys()==paired_movements.keys(),'PAIRED_CAPITAL_UNVERIFIED')
                plan['pairedNotionalUsdt']=paired_notional
            if loss is not None:
                if first_venue_closed and loss['halt'] is None:
                    loss.update(category='FIRST_VENUE_CLOSE_LOSS',halt='PRODUCTION_FIRST_VENUE_CLOSE_REALIZED_LOSS',pauseUntilMs=None)
                if cover is None and (plan.get('hedgePolicy')==DEPTH_FIRST_HEDGE or 'expectedNetProfitUsdt' in plan):
                    loss.update(halt=loss['halt'] or 'PRODUCTION_HEDGE_NET_LOSS',pauseUntilMs=None)
            self._close(plan,at_ms,realized_pnl,outcome)
            if loss is not None:
                self.store.audit('production_realized_loss_classified',loss)
            if loss is not None and loss['halt'] is not None:
                code = loss['halt']
                if previous_halt is None or recovery is not None:
                    self.store.add(HALT,_json(code))
                self.store.set_gate(False,code)
                self.store.audit('production_realized_loss_halt',{'reason':code})
            elif loss is not None and loss['pauseUntilMs'] is not None:
                self.store.add(LOSS_PAUSE_UNTIL,_json(loss['pauseUntilMs']))
        self._started_here = None
        if loss is not None and loss['halt'] is not None:
            self._startup_reconciled = False

    def _settlement_loss(self, plan, pnl, at_ms):
        bounds = plan.get('lossBounds')
        round_limit = Decimal(bounds['roundUsdt']) if bounds else None
        daily_limit = Decimal(bounds['dailyUsdt']) if bounds else None
        policy = RealizedLossPolicy.parse(bounds['policy'],round_limit) if bounds and bounds['policy'] is not None else None
        settled = sorted((json.loads(raw) for key,raw in self.store.load().items() if key.startswith(COMPLETED)),
                         key=lambda row:row['atMs'],reverse=True)
        streak = 1
        for row in settled:
            if row['outcome'] not in ('PAIRED','FIRST_VENUE_CLOSED'):
                continue
            if Decimal(row['realizedPnlUsdt'])>=ZERO:
                break
            streak += 1
        with localcontext() as context:
            context.prec = 80
            amount = -pnl
            daily = self.daily_losses(at_ms)+amount
            near_daily = daily_limit is not None and daily_limit-daily<=round_limit
        if daily_limit is not None and daily>=daily_limit:
            category, halt = 'DAILY_LIMIT','PRODUCTION_REALIZED_DAILY_LIMIT'
        elif round_limit is not None and amount>=round_limit:
            category, halt = 'ROUND_LIMIT','PRODUCTION_REALIZED_ROUND_LIMIT'
        elif policy is not None and streak>=policy.max_consecutive_losses:
            category, halt = 'CONSECUTIVE_LOSSES','PRODUCTION_CONSECUTIVE_REALIZED_LOSSES'
        elif policy is not None and amount<=policy.small_loss:
            category, halt = 'SMALL_LOSS_PAUSE',None
        elif (plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE
              and amount <= Decimal(plan.get('lossBudgetUsdt','0'))):
            category, halt = 'IN_BUDGET_HEDGE_LOSS',None
        else:
            category, halt = 'IN_BUDGET_LOSS','PRODUCTION_REALIZED_NET_LOSS'
        if policy is None and plan.get('hedgePolicy') != DEPTH_FIRST_HEDGE:
            halt = 'PRODUCTION_REALIZED_NET_LOSS'
        return dict(atMs=at_ms,lossUsdt=str(amount),dailyLossUsdt=str(daily),category=category,
                    consecutiveLosses=streak,nearDailyLimit=near_daily,halt=halt,
                    pauseUntilMs=at_ms+policy.pause_seconds*1000 if category == 'SMALL_LOSS_PAUSE' else None,
                    policy=None if policy is None else policy.document())

    def close_zero_fill(self, *, reconciled, at_ms):
        """End a single attempted leg only after original-order and balance reconciliation."""
        with self.store.transaction():
            plan = self.active()
            orders = self.recovery_orders()
            require(plan is not None and reconciled is True and len(plan['ids'])==len(orders)==1
                    and orders[0].status in _TERMINAL-{OrderStatus.FILLED}
                    and orders[0].filled_qty.as_decimal()==ZERO
                    and not any(isinstance(event,OrderFilled) for event in orders[0].events)
                    and type(at_ms) is int and at_ms>=plan['startedAtMs'], 'PRODUCTION_ZERO_FILL_UNVERIFIED')
            self._close(plan,at_ms,ZERO,'VERIFIED_ZERO_FILL')
        self._started_here = None

    def close_unsent(self, *, reconciled, at_ms):
        with self.store.transaction():
            plan = self.active()
            require(plan is not None and reconciled is True and not self.recovery_orders()
                    and type(at_ms) is int and at_ms>=plan['startedAtMs'], 'PRODUCTION_UNSENT_UNVERIFIED')
            self._close(plan,at_ms,ZERO,'NEVER_DISPATCHED')
        self._started_here = None

    def _close(self, plan, at_ms, realized_pnl, outcome):
        closed = dict(ids=plan['ids'],atMs=at_ms,outcome=outcome,realizedPnlUsdt=str(realized_pnl))
        if outcome=='OWNER_RETAINED':
            closed['ownerRemainder']=plan['ownerRemainder']
        if 'baseAssetFees' in plan:
            closed.update(hedgeSizingBasis=plan['hedgeSizingBasis'],baseAssetFees=plan['baseAssetFees'])
        if 'strategyVersion' in plan:
            closed['strategyVersion'] = plan['strategyVersion']
        if 'pairedAction' in plan:
            movements = plan.get('pairedMovements') or {venue:'0' for venue in (plan['buy'],plan['sell'])}
            closed.update(pairedAction=plan['pairedAction'],pairedCommand=plan['pairedCommand'],
                          pairedQuantity=movements[plan['buy']],pairedMovements=movements,
                          pairedNotionalUsdt=plan.get('pairedNotionalUsdt') or dict.fromkeys(movements,'0'))
            if 'inventoryCost' in plan:
                closed.update(inventoryCost=plan['inventoryCost'],roundingQuantity=plan['roundingQuantity'])
        if 'pairedAction' in plan or plan.get('sharedWalletReservation'):
            from .paired_workflow import RELEASE
            self.store.add(RELEASE,_json(dict(group=plan['group'],outcome=outcome,atMs=at_ms)))
        if 'recoveryBuy' in plan:
            closed['recoveryBuy'] = plan['recoveryBuy']
        if 'coverBuy' in plan:
            closed['coverBuy'] = plan['coverBuy']
        if 'firstVenueCloseIds' in plan:
            closed['firstVenueCloseIds'] = plan['firstVenueCloseIds']
        if 'firstLegSelection' in plan:
            closed['firstLegSelection'] = plan['firstLegSelection']
        if 'funnel' in plan:
            closed['funnel'] = plan['funnel']
        if 'expectedNetProfitUsdt' in plan and outcome in ('PAIRED','FIRST_VENUE_CLOSED'):
            fields = self.store.load()
            require(COMPLETED+plan['group'] not in fields,'PRODUCTION_GROUP_ALREADY_CONSUMED')
            with localcontext() as context:
                context.prec = 80
                expected = Decimal(plan['expectedNetProfitUsdt'])
                if 'pairedSizing' in plan:
                    first=self._native(plan['ids'][0])
                    expected *= first.filled_qty.as_decimal()/Decimal(plan['pairedSizing']['firstGross'])
                elif 'plannedHedge' in plan:
                    expected *= Decimal(plan['firstNetQuantity']) / Decimal(plan['plannedHedge']['netQuantity'])
                shortfall = max(ZERO,expected-realized_pnl)
                accumulated = Decimal(_load(fields,PROFIT_SHORTFALL) or '0')+shortfall
            closed.update(expectedNetProfitUsdt=str(expected),profitShortfallUsdt=str(shortfall),
                          accumulatedProfitShortfallUsdt=str(accumulated))
            self.store.add(PROFIT_SHORTFALL,_json(str(accumulated)))
            if accumulated>=PROFIT_SHORTFALL_LIMIT and not _load(fields,HALT):
                self.store.add(HALT,_json(PROFIT_SHORTFALL_HALT))
                self.store.set_gate(False,PROFIT_SHORTFALL_HALT)
                self.store.audit('production_profit_shortfall_halt',dict(group=plan['group'],atMs=at_ms,
                    accumulatedUsdt=str(accumulated),limitUsdt=str(PROFIT_SHORTFALL_LIMIT)))
        self.store.add(COMPLETED+plan['group'],_json(closed))
        self.store.add(LAST_FINISHED,_json(at_ms))
        self.store.add(ACTIVE,b'null')

    def daily_losses(self, at_ms, *, fields=None):
        require(type(at_ms) is int and at_ms>0, 'PRODUCTION_RISK_CLOCK_INVALID')
        day = at_ms//86_400_000
        fields = self.store.load() if fields is None else fields
        closed = (json.loads(raw) for key,raw in fields.items() if key.startswith(COMPLETED))
        with localcontext() as context:
            context.prec = 80
            return sum((max(ZERO,-Decimal(row['realizedPnlUsdt'])) for row in closed
                        if row['atMs']//86_400_000==day), ZERO)

    def last_round_loss(self):
        settled = (json.loads(raw) for key,raw in self.store.load().items() if key.startswith(COMPLETED))
        latest = max((row for row in settled if row.get('outcome')!='OWNER_RETAINED'),key=lambda row:row['atMs'],default=None)
        return ZERO if latest is None else max(ZERO,-Decimal(latest['realizedPnlUsdt']))
