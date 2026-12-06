"""OpenAI production sizing and the owner-approved dynamic inventory BP."""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction

from experiments.strategy_platform.inventory import DEFAULT_BP_POLICY, exceeds_bp
from experiments.two_leg.market import CALC_PRECISION

from .legacy_strategy.core import Book, Level, analyze_cross


ZERO = Decimal(0)
ONE = Decimal(1)
BP = Decimal(10_000)
VENUES = ('bitget', 'gate')
MARKETS = {'bitget': 'PREOPAIUSDT', 'gate': 'OPENAI_USDT'}
DIRECTIONS = (('bitget', 'gate'), ('gate', 'bitget'))
MIN_LEG = Decimal(5)
MAX_LEG = Decimal(200)
MAX_QUANTITY = Decimal('0.3')
POLL_SECONDS = 2
COOLDOWN_SECONDS = 10
HISTORICAL_TAKER_BP = {'bitget': Decimal(20), 'gate': Decimal('8.6')}
HISTORICAL_FEE_ASSET = {'bitget': {'buy': 'base', 'sell': 'quote'}, 'gate': {'buy': 'third', 'sell': 'third'}}
PRICE_GRID = {'bitget': Decimal('0.01'), 'gate': Decimal('0.1')}
QUANTITY_GRID = Decimal('0.0001')


def declared_rules():
    return {
        'markets': MARKETS.copy(), 'minLegUsdt': str(MIN_LEG), 'maxLegUsdt': str(MAX_LEG),
        'maxCanonicalQuantity': str(MAX_QUANTITY), 'profitThreshold':'DYNAMIC_INVENTORY_BP',
        'dynamicInventoryBp': {name: str(getattr(DEFAULT_BP_POLICY, name)) for name in
                               ('min_bp','max_bp','reserve_ratio','curve_power')},
        'orderType': 'LIMIT FOK', 'pollSeconds': POLL_SECONDS, 'cooldownSeconds': COOLDOWN_SECONDS,
        'maxMarketAgeMs': 2000, 'bpWaiver': False,
    }


@dataclass(frozen=True)
class Fee:
    bps: Decimal
    asset: str

    def __post_init__(self):
        if not self.bps.is_finite() or not ZERO <= self.bps < BP or self.asset not in ('base', 'quote', 'third'):
            raise ValueError('FEE_MODEL_INVALID')

    def factor(self, side):
        if self.asset != 'base':
            return ONE
        return ONE + (-self.bps if side == 'buy' else self.bps) / BP

    @property
    def quote_bps(self):
        return ZERO if self.asset == 'base' else self.bps


@dataclass(frozen=True)
class Inventory:
    """Strategy-available amounts, after reserves and authorized allocation."""
    base: Decimal
    quote: Decimal
    owned_base: Decimal | None = None

    def __post_init__(self):
        if self.owned_base is None:
            object.__setattr__(self,'owned_base',self.base)
        if (not all(amount.is_finite() and amount >= ZERO for amount in (self.base,self.quote,self.owned_base))
                or self.base>self.owned_base):
            raise ValueError('INVENTORY_MODEL_INVALID')


@dataclass(frozen=True)
class OrderTerms:
    buy_quantity: Decimal
    sell_quantity: Decimal
    buy_price: Decimal
    sell_price: Decimal
    buy_notional: Decimal
    sell_notional: Decimal
    estimated_quote_cost: Decimal
    estimated_quote_proceeds: Decimal
    inventory_threshold_bp: Decimal
    canonical_quantity: Decimal
    sizing: dict | None = None

    def comparable_cash(self):
        if self.sizing is None:
            return self.estimated_quote_proceeds,self.estimated_quote_cost
        bought=self.buy_quantity*Decimal(self.sizing['buyFactor'])
        sold=self.sell_quantity*Decimal(self.sizing['sellFactor'])
        matched=min(bought,sold)
        return self.estimated_quote_proceeds*matched/sold,self.estimated_quote_cost*matched/bought

    @property
    def passes_profit(self):
        proceeds,cost=self.comparable_cash()
        return exceeds_bp(proceeds,cost,self.inventory_threshold_bp)

    @property
    def net_edge_bp(self):
        with localcontext() as context:
            context.prec = CALC_PRECISION
            proceeds,cost=self.comparable_cash()
            return (proceeds/cost-ONE)*BP


def allocated_quote(opening_available, current_available, cap, manual_quote_delta=ZERO):
    """Exclude outside cash and reserve only funds the venue still reports available."""
    if cap is None:
        return opening_available, max(ZERO, current_available-max(ZERO, manual_quote_delta))
    opening_pool = min(opening_available,cap)
    outside = max(ZERO,opening_available-opening_pool+manual_quote_delta)
    return opening_pool,min(cap,max(ZERO,current_available-outside))


def books_from_snapshot(snapshot):
    if not snapshot['execution_fresh'] or set(snapshot['markets']) != set(VENUES):
        raise ValueError('MARKET_SNAPSHOT_UNUSABLE')
    books = {}
    for venue in VENUES:
        row = snapshot['markets'][venue]
        if row['state'] != 'FRESH' or not row['bids'] or not row['asks']:
            raise ValueError('MARKET_SNAPSHOT_UNUSABLE')
        books[venue] = Book(venue, MARKETS[venue], tuple(Level.from_pair(x) for x in row['bids']),
                            tuple(Level.from_pair(x) for x in row['asks']), row['source_at_ms'],
                            row['received_at_ms'], f'{venue}:{row["source_at_ms"]}:{row["book_id"]}')
    return books


def fee_reference():
    return {venue: {side: Fee(HISTORICAL_TAKER_BP[venue], asset)
                    for side, asset in HISTORICAL_FEE_ASSET[venue].items()} for venue in VENUES}


def _visible_limit(levels, quantity):
    for level in levels:
        quantity -= level.quantity
        if quantity<=ZERO:
            return level.price
    return None


def production_terms(snapshot, fees, inventory, buy, sell, *, fixed_terms=None, diagnostic=None, max_leg=MAX_LEG,
                     fixed_quantity=None, entry_bp=None, pair_rule=None):
    """Admit only executable sizes whose conservative net edge clears their own BP."""
    with localcontext() as context:
        context.prec = CALC_PRECISION
        return _size_terms(snapshot,fees,inventory,buy,sell,fixed_terms=fixed_terms,profitable=True,diagnostic=diagnostic,
                           max_leg=max_leg, fixed_quantity=fixed_quantity, entry_bp=entry_bp, pair_rule=pair_rule)


def observed_terms(snapshot, fees, inventory, buy, sell, *, diagnostic=None, try_profitable=True, max_leg=MAX_LEG):
    """Show a sized quote and its threshold even when the market fails that threshold."""
    with localcontext() as context:
        context.prec = CALC_PRECISION
        return ((try_profitable and _size_terms(snapshot,fees,inventory,buy,sell,profitable=True,max_leg=max_leg))
                or _size_terms(snapshot,fees,inventory,buy,sell,profitable=False,diagnostic=diagnostic,max_leg=max_leg))


def _size_terms(snapshot, fees, inventory, buy, sell, *, fixed_terms=None, profitable, diagnostic=None,
                max_leg=MAX_LEG, fixed_quantity=None, entry_bp=None, pair_rule=None):
    def reject(code, **details):
        if diagnostic is not None:
            diagnostic.update(reason=code,**details)
        return None

    if (buy,sell) not in DIRECTIONS:
        raise ValueError('PRODUCTION_DIRECTION_INVALID')
    books = books_from_snapshot(snapshot)
    markets = snapshot['markets']
    if any(Decimal(row['quantity_step']) != QUANTITY_GRID or Decimal(row['price_tick']) != PRICE_GRID[venue]
           for venue,row in markets.items()):
        raise ValueError('PRODUCTION_PRODUCT_GRID_UNVERIFIED')
    if markets[buy]['buyable'] is not True or markets[sell]['sellable'] is not True:
        return reject('MARKET_SIDE_UNAVAILABLE')
    buy_fee, sell_fee = fees[buy]['buy'], fees[sell]['sell']
    buy_factor, sell_factor = buy_fee.factor('buy'), sell_fee.factor('sell')
    asks,bids = books[buy].asks,books[sell].bids
    sell_risk_price = books[sell].best_bid.price

    def assess(sold,bought,*,fixed=None,sizing=None):
        canonical = sold*sell_factor
        if canonical>inventory[sell].base:
            return reject('INVENTORY_INSUFFICIENT')
        if (not ZERO<canonical<=MAX_QUANTITY
                or not ZERO<bought<=MAX_QUANTITY or sold%QUANTITY_GRID or bought%QUANTITY_GRID
                or sizing is None and bought*buy_factor!=canonical):
            return reject('QUANTITY_CONSTRAINT')
        buy_price = _visible_limit(books[buy].asks,bought)
        sell_price = _visible_limit(books[sell].bids,sold)
        if buy_price is None or sell_price is None:
            return reject('DEPTH_INSUFFICIENT')
        if fixed is not None:
            if buy_price>fixed.buy_price or sell_price<fixed.sell_price:
                return reject('LIMIT_PRICE_CHANGED')
            buy_price,sell_price = fixed.buy_price,fixed.sell_price
        if buy_price<=ZERO or sell_price<=ZERO or buy_price%PRICE_GRID[buy] or sell_price%PRICE_GRID[sell]:
            return reject('PRICE_GRID_CONSTRAINT')
        buy_notional,sell_notional = bought*buy_price,sold*sell_price
        spend = buy_notional*(ONE+buy_fee.quote_bps/BP)
        earn = sell_notional*(ONE-sell_fee.quote_bps/BP)
        buy_debit = spend if buy_fee.asset=='quote' else buy_notional
        if buy_notional>max_leg or sold*sell_risk_price>max_leg:
            return reject('LEG_NOTIONAL_LIMIT')
        if sizing is not None:
            caps = pair_rule.get('legCaps',{})
            if ((caps.get(buy) is not None and buy_notional>caps[buy]) or
                    (caps.get(sell) is not None and sold*sell_risk_price>caps[sell])):
                return reject('LEG_NOTIONAL_LIMIT')
        if buy_debit>inventory[buy].quote:
            return reject('QUOTE_INSUFFICIENT',required_quote=buy_debit)
        threshold = entry_bp
        if callable(threshold):
            threshold = threshold(inventory,books,buy,sell,bought*buy_factor,sold*sell_factor)
        if threshold is None:
            threshold = DEFAULT_BP_POLICY.project(inventory['bitget'].owned_base,inventory['gate'].owned_base,
                                                  canonical,buy_venue=buy).threshold_bp
        terms = OrderTerms(bought,sold,buy_price,sell_price,buy_notional,sell_notional,spend,earn,
                           threshold,canonical,sizing)
        return terms if not profitable or terms.passes_profit else reject('DYNAMIC_BP_NOT_MET')

    if pair_rule is not None:
        from .paired_sizing import candidates
        two=candidates(pair_rule,books,{buy:buy_factor,sell:sell_factor},fixed=fixed_terms)
        if two is None:
            return reject('NO_MATCHED_LOT')
        amounts,sizing=two
        sizing.update(buyFactor=str(buy_factor),sellFactor=str(sell_factor))
        terms=assess(amounts[sell],amounts[buy],fixed=fixed_terms,sizing=sizing)
    elif fixed_terms is not None:
        if fixed_quantity is not None and (fixed_terms.buy_quantity != fixed_quantity or fixed_terms.sell_quantity != fixed_quantity):
            return reject('QUANTITY_CONSTRAINT')
        terms = assess(fixed_terms.sell_quantity,fixed_terms.buy_quantity,fixed=fixed_terms)
    elif fixed_quantity is not None:
        terms = assess(fixed_quantity,fixed_quantity)
    else:
        ratio = Fraction(sell_factor)/Fraction(buy_factor)
        step = QUANTITY_GRID*ratio.denominator
        buy_step = QUANTITY_GRID*ratio.numerator
        ask_depth = sum((level.quantity for level in asks),ZERO)
        bid_depth = sum((level.quantity for level in bids),ZERO)
        buy_cap = min(MAX_QUANTITY,max_leg/asks[0].price,ask_depth)
        sold = min(bid_depth,max_leg/sell_risk_price,
                   min(inventory[sell].base,MAX_QUANTITY,buy_cap*buy_factor)/sell_factor)
        low,high = 0,int(sold/step)
        terms = None
        # With exact matched lots, larger sizes cannot improve worst limits or lower the required BP.
        while low<high:
            count = (low+high+1)//2
            candidate = assess(count*step,count*buy_step)
            if candidate is None:
                high = count-1
            else:
                low,terms = count,candidate
        sell_minimum = max(MIN_LEG, Decimal(markets[sell]['minimum_notional']))
        if terms is not None and terms.sell_notional < sell_minimum:
            # The next bid level can push the whole FOK limit value below the venue minimum.
            # Within each higher bid level its last matched lot has the largest limit value.
            depth = ZERO
            fallback_lots = 0
            for bid in bids:
                depth += bid.quantity
                if depth >= terms.sell_quantity:
                    break
                lots = int(depth / step)
                if lots * step * bid.price >= sell_minimum:
                    fallback_lots = lots
            if fallback_lots:
                terms = assess(fallback_lots * step, fallback_lots * buy_step)
        if terms is None or min(terms.buy_notional,terms.sell_notional)<MIN_LEG:
            if diagnostic is not None and 'reason' not in diagnostic:
                if sold==inventory[sell].base/sell_factor:
                    return reject('INVENTORY_INSUFFICIENT')
                if sold==bid_depth or sold==ask_depth*buy_factor/sell_factor:
                    return reject('DEPTH_INSUFFICIENT')
    if terms is None:
        return None if diagnostic is not None and 'reason' in diagnostic else reject('NO_MATCHED_LOT')
    if any(qty<Decimal(markets[venue]['minimum_quantity'] or markets[venue]['quantity_step'])
            or notional<max(MIN_LEG,Decimal(markets[venue]['minimum_notional']))
            for venue,qty,notional in ((buy,terms.buy_quantity,terms.buy_notional),
                                       (sell,terms.sell_quantity,terms.sell_notional))):
        if diagnostic is not None and diagnostic.get('reason')=='QUOTE_INSUFFICIENT':
            return None
        return reject('MINIMUM_TRADE_NOT_MET')
    if diagnostic is not None:
        diagnostic.clear()
    return terms


def public_choices(snapshot):
    """Use configured historical fees for indication only. No account or execution claim."""
    books, fees = books_from_snapshot(snapshot), fee_reference()
    rows = []
    for buy, sell in DIRECTIONS:
        buy_fee,sell_fee = fees[buy]['buy'],fees[sell]['sell']
        choice = analyze_cross(buy_book=books[buy],sell_book=books[sell],buy_fee_bps=buy_fee.quote_bps,
                               sell_fee_bps=sell_fee.quote_bps,min_net_edge_bps=-BP,
                               buy_inventory_factor=buy_fee.factor('buy'),sell_inventory_factor=sell_fee.factor('sell'),
                               max_canonical_quantity=MAX_QUANTITY,max_buy_quote=MAX_LEG,max_sell_quote=MAX_LEG)
        rows.append(dict(buy_venue=buy,sell_venue=sell,top_net_bps=str(choice.top_net_bps),
                         estimateSource='PUBLIC_BOOK_AND_HISTORICAL_FEE_MODEL',executable=False))
    return rows
