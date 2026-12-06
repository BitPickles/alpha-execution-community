"""Fixed, unauthenticated HTTPS observations of the two OpenAI order books."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, localcontext
from http.client import HTTPException, HTTPSConnection
import json
import re
from socket import gaierror
from ssl import SSLError
from time import monotonic, monotonic_ns, time_ns

from .gate_book import BookUnavailable, GateView
from .gate_feed import GateFeed


_DEPTH = 50
_TIMEOUT_S = 3
_MAX_BYTES = 128 * 1024
MAX_BOOK_AGE_MS = 15_000
MAX_SNAPSHOT_SKEW_MS = 2_000
BITGET_CANDIDATE_MAX_AGE_MS = 500
EXECUTION_REST_INTERVAL_S = 0.25
_RATE_LIMIT_BACKOFF_S = 2
_FUTURE_LIMIT_MS = 1_000
_MAX_CLOCK_STEP_MS = 100
_PRODUCTS = {
    'bitget': ('api.bitget.com', 'PREOPAIUSDT', 'PREOPAI'),
    'gate': ('api.gateio.ws', 'OPENAI_USDT', 'OPENAI'),
}
_PATHS = {
    ('bitget', 'instrument'): '/api/v2/spot/public/symbols?symbol=PREOPAIUSDT',
    ('bitget', 'depth'): f'/api/v2/spot/market/orderbook?symbol=PREOPAIUSDT&type=step0&limit={_DEPTH}',
    ('gate', 'instrument'): '/api/v4/spot/currency_pairs/OPENAI_USDT',
    ('gate', 'depth'): f'/api/v4/spot/order_book?currency_pair=OPENAI_USDT&limit={_DEPTH}&with_id=true',
}
_FEE_MARK_PATHS = {'bitget':'/api/v2/spot/market/orderbook?symbol=BGBUSDT&type=step0&limit=1',
                   'gate':'/api/v4/spot/order_book?currency_pair=GT_USDT&limit=1&with_id=true'}
_PUBLIC_TRADES = {
    'bitget': '/api/v3/market/fills?category=SPOT&symbol=PREOPAIUSDT&limit=1',
    'gate': '/api/v4/spot/trades?currency_pair=OPENAI_USDT&limit=100',
}
_GATE_UNMERGED_DEPTH = _PATHS[('gate', 'depth')] + '&interval=0'
_NUMERIC = re.compile(r'(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,18})?')
_CODE = re.compile(r'[A-Za-z0-9_]{1,64}')


def _ms():
    return time_ns() // 1_000_000


def _unique(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError('DUPLICATE_JSON_FIELD')
    return result


def _invalid_number(_):
    raise ValueError('INVALID_JSON_NUMBER')


def _get(venue, stage):
    host = _PRODUCTS[venue][0]
    if stage=='fee_mark':
        path = _FEE_MARK_PATHS[venue]
    elif stage=='trades':
        path = _PUBLIC_TRADES[venue]
    else:
        path = _GATE_UNMERGED_DEPTH if (venue,stage)==('gate','unmerged_depth') else _PATHS[(venue,stage)]
    request = dict(method='GET', url=f'https://{host}{path}', stage=stage, venue=venue,
                   http_status=None, sent_at_ms=None, received_at_ms=None, rtt_ms=None, error=None)
    connection = HTTPSConnection(host, timeout=_TIMEOUT_S)
    try:
        connection.connect()
        request['sent_at_ms'] = _ms()
        sent_monotonic = monotonic_ns()
        connection.request('GET', path, headers={'Accept': 'application/json',
                                                'Cache-Control': 'no-cache, no-store'})
        response = connection.getresponse()
        request['http_status'] = response.status
        if response.status != 200:
            request['error'] = 'HTTP_STATUS'
            if response.status == 429:
                retry = response.getheader('Retry-After') or ''
                if re.fullmatch(r'[0-9]{1,9}', retry):
                    request['retry_after_s'] = int(retry)
            return request, None
        content_type = (response.getheader('Content-Type') or '').split(';', 1)[0].strip().lower()
        if content_type != 'application/json':
            request['error'] = 'UNEXPECTED_CONTENT_TYPE'
            return request, None
        data = response.read(_MAX_BYTES + 1)
        if not 1 <= len(data) <= _MAX_BYTES:
            request['error'] = 'RESPONSE_SIZE'
            return request, None
        try:
            return request, json.loads(data, parse_float=Decimal, object_pairs_hook=_unique,
                                       parse_constant=_invalid_number)
        except (ValueError, ArithmeticError, RecursionError):
            request['error'] = 'INVALID_JSON'
            return request, None
    except gaierror as error:
        request.update(error='DNS_FAILURE', os_code=error.errno)
    except TimeoutError:
        request['error'] = 'TIMEOUT'
    except SSLError as error:
        request.update(error='TLS_FAILURE', os_code=getattr(error, 'verify_code', error.errno))
    except OSError as error:
        request.update(error='NETWORK_FAILURE', os_code=error.errno)
    except HTTPException:
        request['error'] = 'INVALID_HTTP'
    finally:
        request['received_at_ms'] = _ms()
        if request['sent_at_ms'] is not None:
            request['rtt_ms'] = (monotonic_ns() - sent_monotonic) // 1_000_000
        connection.close()
    return request, None


def _decimal(value, *, zero_ok=False):
    if type(value) not in (str, int, Decimal):
        raise ValueError('INVALID_DECIMAL')
    if isinstance(value, Decimal) and (not value.is_finite() or value.adjusted() > 15
                                       or value.as_tuple().exponent < -18):
        raise ValueError('INVALID_DECIMAL')
    text = format(value, 'f') if isinstance(value, Decimal) else str(value)
    if not _NUMERIC.fullmatch(text):
        raise ValueError('INVALID_DECIMAL')
    result = Decimal(text)
    if not zero_ok and not result:
        raise ValueError('NON_POSITIVE_DECIMAL')
    return result


def _optional_decimal(value, *, zero_ok=False):
    return None if value is None or value == '' else format(_decimal(value, zero_ok=zero_ok), 'f')


def _integer(value, maximum, *, minimum=0):
    if type(value) is str and len(value) <= 16 and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('INVALID_INTEGER')
    return value


def _millis(value):
    return _integer(value, 9_000_000_000_000, minimum=1_000_000_000_000)


def _step(value):
    return format(Decimal(1).scaleb(-_integer(value, 18)), 'f')


def _before_after(value, seconds=False):
    if value is None or (type(value), value) in ((str, ''), (str, '0'), (int, 0)):
        return None
    return (_integer(value, 9_000_000_000, minimum=1_000_000_000) * 1000
            if seconds else _millis(value))


def _bitget_data(payload):
    if type(payload) is not dict:
        raise ValueError('INVALID_BITGET_PAYLOAD')
    code = payload.get('code')
    if code != '00000':
        token = code if type(code) is str and _CODE.fullmatch(code) else 'UNKNOWN'
        raise ValueError('BITGET_CODE_' + token)
    return payload.get('data')


def _status_directions(venue, status):
    states = {'online': (True, True), 'offline': (False, False), 'halt': (False, False),
              'gray': (None, None)} if venue == 'bitget' else {
              'tradable': (True, True), 'buyable': (True, False), 'sellable': (False, True),
              'untradable': (False, False)}
    if type(status) is not str or status not in states:
        raise ValueError('UNKNOWN_VENUE_STATUS')
    return states[status]


def _instrument(venue, payload, at):
    _, symbol, base = _PRODUCTS[venue]
    if venue == 'bitget':
        rows = _bitget_data(payload)
        if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
            raise ValueError('BITGET_SYMBOL_NOT_EXACT')
        row = rows[0]
        actual = row.get('symbol'), row.get('baseCoin'), row.get('quoteCoin')
        status, market_type = row.get('status'), 'spot_api'
        buy_at = sell_at = _before_after(row.get('openTime'))
        close_at = _before_after(row.get('offTime'))
        fields = dict(price_tick=_step(row.get('pricePrecision')), quantity_step=_step(row.get('quantityPrecision')),
                      minimum_quantity=None, minimum_notional=format(_decimal(row.get('minTradeUSDT')), 'f'),
                      public_maker_fee_rate=_optional_decimal(row.get('makerFeeRate'), zero_ok=True),
                      public_taker_fee_rate=_optional_decimal(row.get('takerFeeRate'), zero_ok=True))
    else:
        if type(payload) is not dict:
            raise ValueError('INVALID_GATE_PAYLOAD')
        row = payload
        actual = row.get('id'), row.get('base'), row.get('quote')
        status, market_type = row.get('trade_status'), row.get('type')
        if market_type not in (None, 'normal', 'premarket'):
            raise ValueError('UNKNOWN_GATE_MARKET_TYPE')
        buy_at = _before_after(row.get('buy_start'), seconds=True)
        sell_at = _before_after(row.get('sell_start'), seconds=True)
        close_at = _before_after(row.get('delisting_time'), seconds=True)
        fields = dict(price_tick=_step(row.get('precision')), quantity_step=_step(row.get('amount_precision')),
                      minimum_quantity=_optional_decimal(row.get('min_base_amount')),
                      minimum_notional=_optional_decimal(row.get('min_quote_amount')),
                      public_fee_raw=_optional_decimal(row.get('fee'), zero_ok=True))
    reported_symbol, reported_base, reported_quote = actual
    allowed_base = (base, 'preOPAI') if venue == 'bitget' else (base,)
    if reported_symbol != symbol or reported_base not in allowed_base or reported_quote != 'USDT':
        raise ValueError('PRODUCT_IDENTITY_MISMATCH')
    buyable, sellable = _status_directions(venue, status)
    closed = close_at is not None and close_at <= at
    return dict(fields, venue_status=status, market_type=market_type, reported_base=reported_base, buy_start_at_ms=buy_at,
                sell_start_at_ms=sell_at, delisting_at_ms=close_at,
                buyable=False if closed or buy_at is not None and buy_at > at else buyable,
                sellable=False if closed or sell_at is not None and sell_at > at else sellable)


def _levels(rows, descending, tick, step):
    if type(rows) is not list or not 1 <= len(rows) <= _DEPTH:
        raise ValueError('EMPTY_OR_INVALID_DEPTH')
    result = []
    last = None
    for row in rows:
        if type(row) is not list or len(row) != 2:
            raise ValueError('INVALID_LEVEL')
        price, quantity = (_decimal(value) for value in row)
        with localcontext() as context:
            context.prec = 36
            if tick is not None and (price % tick or quantity % step):
                raise ValueError('OFF_GRID_DEPTH')
        if last is not None and not (price < last if descending else price > last):
            raise ValueError('INVALID_DEPTH_ORDER')
        result.append([format(price, 'f'), format(quantity, 'f')])
        last = price
    return result


def _depth(venue, payload, tick, step):
    if venue == 'bitget':
        row = _bitget_data(payload)
        if type(row) is not dict:
            raise ValueError('INVALID_BITGET_BOOK')
        generated = _millis(payload.get('requestTime'))
        source = _millis(row.get('ts'))
        last_change = None
        book_id = None
    else:
        if type(payload) is not dict:
            raise ValueError('INVALID_GATE_BOOK')
        row = payload
        generated = _millis(row.get('current'))
        # Gate's current is the full response's generation time. Its update
        # and ID identify the last change, even when the book remains quiet.
        source = generated
        last_change = _millis(row.get('update'))
        book_id = _integer(row.get('id'), 9_007_199_254_740_991, minimum=1)
    if (source > generated + _FUTURE_LIMIT_MS
            or (last_change is not None and last_change > generated)):
        raise ValueError('INCONSISTENT_EXCHANGE_CLOCK')
    bids = _levels(row.get('bids'), True, tick, step)
    asks = _levels(row.get('asks'), False, tick, step)
    if Decimal(bids[0][0]) >= Decimal(asks[0][0]):
        raise ValueError('CROSSED_DEPTH')
    return dict(bids=bids, asks=asks, source_at_ms=source, response_generated_at_ms=generated,
                last_change_at_ms=last_change, book_id=book_id)


def capture_hedge_price_band(venue):
    """Conservative venue bounds from the pair's published ratios and trades."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        instrument = executor.submit(_get,venue,'instrument')
        trades = executor.submit(_get,venue,'trades')
        metadata_read,metadata = instrument.result()
        trade_read,payload = trades.result()
    requests = (metadata_read,trade_read)
    if any(row['error'] or not 0<=row['rtt_ms']<=MAX_SNAPSHOT_SKEW_MS for row in requests):
        raise ValueError('PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE')
    observed = min(row['sent_at_ms'] for row in requests)
    now = max(row['received_at_ms'] for row in requests)
    if not 0<=now-observed<=MAX_SNAPSHOT_SKEW_MS:
        raise ValueError('PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE')
    try:
        _instrument(venue,metadata,now)
        if venue=='bitget':
            _,symbol,_ = _PRODUCTS[venue]
            ratios, = _bitget_data(metadata)
            fills = _bitget_data(payload)
            generated = _millis(payload['requestTime'])
            if (not type(fills) is list or len(fills)!=1
                    or not observed-_FUTURE_LIMIT_MS<=generated<=now+_FUTURE_LIMIT_MS
                    or _millis(fills[0]['ts'])>generated+_FUTURE_LIMIT_MS
                    or fills[0].get('symbol',symbol)!=symbol):
                raise ValueError
            low = high = _decimal(fills[0]['price'])
            increase = _decimal(ratios['buyLimitPriceRatio'],zero_ok=True)
            decrease = _decimal(ratios['sellLimitPriceRatio'],zero_ok=True)
        else:
            # Gate applies a 2-minute fill-price average. Its exact weighting
            # is unpublished. The extrema give conservative bounds for either side.
            if type(payload) is not list or not 0<len(payload)<=100:
                raise ValueError
            cutoff = observed-120_000
            timestamps = [_millis(int(Decimal(row['create_time_ms']))) for row in payload]
            if any(row['currency_pair']!=_PRODUCTS[venue][1] for row in payload):
                raise ValueError
            if (max(timestamps)>now+_FUTURE_LIMIT_MS or len(payload)==100 and min(timestamps)>cutoff
                    or not any(stamp>=now-120_000 for stamp in timestamps)):
                raise ValueError
            window = [_decimal(row['price']) for row,stamp in zip(payload,timestamps,strict=True)
                      if stamp>=cutoff]
            low,high = min(window),max(window)
            increase = _decimal(metadata['up_rate'],zero_ok=True)
            decrease = _decimal(metadata['down_rate'],zero_ok=True)
        if not increase<1 or not decrease<1:
            raise ValueError
        with localcontext() as context:
            context.prec = 80
            return high*(1-decrease),low*(1+increase),observed
    except (KeyError,TypeError,ValueError,ArithmeticError):
        raise ValueError('PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE') from None


def capture_fee_mark(venue, amount):
    """Value an already observed token fee, using replacement cost on debits."""
    if venue not in _PRODUCTS or not isinstance(amount,Decimal) or not amount.is_finite() or not amount:
        raise ValueError('FEE_MARK_AMOUNT_UNVERIFIED')
    receipt,payload = _get(venue,'fee_mark')
    if receipt['error'] or payload is None or not 0<=receipt['rtt_ms']<=MAX_SNAPSHOT_SKEW_MS:
        raise ValueError('FEE_MARK_UNAVAILABLE')
    try:
        book = _depth(venue,payload,None,None)
    except ValueError as error:
        raise ValueError('FEE_MARK_DEPTH_UNVERIFIED') from error
    now = receipt['received_at_ms']
    if not all(0<=now-book[key]<=MAX_SNAPSHOT_SKEW_MS for key in ('source_at_ms','response_generated_at_ms')):
        raise ValueError('FEE_MARK_EXPIRED')
    price,size = map(Decimal,book['asks' if amount>0 else 'bids'][0])
    if abs(amount)>size:
        raise ValueError('FEE_MARK_DEPTH_UNAVAILABLE')
    return dict(price=str(price),observedAtMs=book['response_generated_at_ms'])


def _market(venue, results, received_at, *, gate_view=None, gate_error=None):
    _, symbol, base = _PRODUCTS[venue]
    market = dict(venue=venue, symbol=symbol, base=base, quote='USDT',
                  market_type=None, venue_status=None, reported_base=None, buyable=None, sellable=None,
                  price_tick=None, quantity_step=None, minimum_quantity=None, minimum_notional=None,
                  public_maker_fee_rate=None, public_taker_fee_rate=None, public_fee_percent=None, public_fee_raw=None,
                  source_at_ms=None, response_generated_at_ms=None, last_change_at_ms=None,
                  sent_at_ms=None, received_at_ms=None, rtt_ms=None, age_ms=None,
                  bids=[], asks=[], book_id=None, state='UNAVAILABLE', errors=[])
    for stage in ('instrument', 'depth'):
        if (venue, stage) == ('gate', 'depth') and ('gate', 'depth') not in results:
            if gate_view is None:
                market['errors'].append(dict(stage='depth', code=gate_error))
            else:
                market.update(
                    bids=[[format(p, 'f'), format(q, 'f')] for p, q in gate_view.bids],
                    asks=[[format(p, 'f'), format(q, 'f')] for p, q in gate_view.asks],
                    source_at_ms=gate_view.event_at_ms, received_at_ms=gate_view.receive_at_ms,
                    last_change_at_ms=gate_view.changed_at_ms, book_id=gate_view.sequence,
                    observed_at_ms=gate_view.observed_at_ms, gate_epoch=gate_view.epoch,
                )
            continue
        request, payload = results[(venue, stage)]
        if request['error']:
            market['errors'].append(dict(stage=stage, code=request['error'], http_status=request['http_status']))
            continue
        try:
            if stage == 'instrument':
                market.update(_instrument(venue, payload, received_at))
            else:
                tick, step = (Decimal(market[key]) if market[key] else None for key in ('price_tick', 'quantity_step'))
                market.update(_depth(venue, payload, tick, step),
                              **{key: request[key] for key in ('sent_at_ms', 'received_at_ms', 'rtt_ms')})
        except (ValueError, ArithmeticError) as error:
            market['errors'].append(dict(stage=stage, code=error.args[0] if type(error) is ValueError else 'INVALID_LEVEL_PRECISION',
                                         http_status=request['http_status']))
    if market['errors']:
        market['state'] = 'INVALID' if any(row.get('http_status') == 200 for row in market['errors']) else 'UNAVAILABLE'
    elif venue == 'gate' and gate_view is not None:
        market.update(state='FRESH', age_ms=received_at-gate_view.event_at_ms)
    else:
        age = received_at - market['source_at_ms']
        observed_age = market['received_at_ms'] - market['source_at_ms']
        response_age = market['received_at_ms'] - market['response_generated_at_ms']
        market['age_ms'] = age
        if min(age, observed_age, response_age) < -_FUTURE_LIMIT_MS:
            market['state'] = 'INVALID'
            market['errors'].append(dict(stage='depth', code='CLOCK_SKEW_FUTURE',
                                         aheadMs=-min(age, observed_age, response_age)))
        else:
            market['state'] = 'STALE' if max(age, response_age) > MAX_BOOK_AGE_MS else 'FRESH'
    if market['state'] not in ('FRESH', 'STALE'):
        market.update(bids=[], asks=[], book_id=None, source_at_ms=None, response_generated_at_ms=None,
                      last_change_at_ms=None, age_ms=None, buyable=None, sellable=None)
    return market


def capture_public(*, gate_unmerged_depth=False):
    """Capture one simultaneous public observation. No cookies, credentials, redirects or retries."""
    started_at = _ms()
    with ThreadPoolExecutor(max_workers=len(_PATHS)) as executor:
        requests = {key: executor.submit(_get, key[0], 'unmerged_depth'
                                        if gate_unmerged_depth and key == ('gate', 'depth') else key[1])
                    for key in _PATHS}
        results = {key: future.result() for key, future in requests.items()}
    return _observation(started_at, results)


def _observation(started_at, results, *, gate_view=None, gate_error=None):
    received_at = _ms()
    markets = {venue: _market(venue, results, received_at, gate_view=gate_view, gate_error=gate_error)
               for venue in _PRODUCTS}
    # A synchronized Gate book is observed locally, with an independent liveness
    # proof. Keep the exchange's actual event time in source_at_ms.
    market_times = [row.get('observed_at_ms', row['source_at_ms']) for row in markets.values()
                    if row['source_at_ms'] is not None]
    skew = max(market_times) - min(market_times) if len(market_times) == len(markets) else None
    fresh = all(row['state'] == 'FRESH' for row in markets.values())
    duration = received_at - started_at
    if fresh and 0 <= duration <= MAX_SNAPSHOT_SKEW_MS and skew <= MAX_SNAPSHOT_SKEW_MS:
        status = 'OBSERVED'
    else:
        status = 'DEGRADED' if market_times else 'UNAVAILABLE'
    return dict(mode='PUBLIC_READ_ONLY', status=status, started_at_ms=started_at, received_at_ms=received_at,
                duration_ms=duration, snapshot_skew_ms=skew, markets=markets, production_enabled=False, orders_submitted=0,
                private_requests=0, requests=[request for request, _ in results.values()])


def _execution_timing(result, previous_gate):
    reasons = []
    if result['status'] != 'OBSERVED':
        reasons.append('PAIR_UNSYNCHRONIZED')
    for row in result['markets'].values():
        if row['venue'] == 'gate' and 'gate_view' in result:
            if result['gate_view'] is None:
                reasons.append(result['gate_error'] or 'GATE_WS_BOOK_UNVERIFIED')
            elif row['state'] != 'FRESH':
                reasons.append('GATE_WS_BOOK_UNVERIFIED')
            continue
        sent, received, rtt, generated = (row[key] for key in
                                         ('sent_at_ms', 'received_at_ms', 'rtt_ms', 'response_generated_at_ms'))
        if None in (sent, received, rtt, generated, row['age_ms']):
            reasons.append(row['venue'].upper() + '_TIMING_UNVERIFIED')
            continue
        if abs((received - sent) - rtt) > _MAX_CLOCK_STEP_MS or received < sent:
            reasons.append(row['venue'].upper() + '_LOCAL_CLOCK_INCONSISTENT')
        if not sent - _FUTURE_LIMIT_MS <= generated <= received + _FUTURE_LIMIT_MS:
            reasons.append(row['venue'].upper() + '_RESPONSE_OUTSIDE_REQUEST_WINDOW')
        if max(row['age_ms'], result['received_at_ms'] - generated, rtt) > MAX_SNAPSHOT_SKEW_MS:
            reasons.append(row['venue'].upper() + '_SNAPSHOT_TOO_OLD')
    gate = result['markets']['gate']
    if previous_gate and gate['book_id'] is not None:
        if (gate.get('gate_epoch') != previous_gate.get('gate_epoch')
                or gate['book_id'] < previous_gate['book_id']
                or gate['source_at_ms'] < previous_gate['source_at_ms']
                or gate['last_change_at_ms'] < previous_gate['last_change_at_ms']
                or (gate['book_id'] == previous_gate['book_id']
                    and (gate['bids'], gate['asks']) != (previous_gate['bids'], previous_gate['asks']))):
            reasons.append('GATE_BOOK_REGRESSION')
    return reasons


def _execution_responses():
    keys = (('bitget', 'instrument'), ('bitget', 'depth'), ('gate', 'instrument'))
    with ThreadPoolExecutor(max_workers=len(keys)) as executor:
        requests = {key: executor.submit(_get, *key) for key in keys}
        return {key: future.result() for key, future in requests.items()}


def _capture_execution_pair(gate_feed, fetch):
    started_at = _ms()
    results = fetch()
    gate_view, gate_error = None, None
    try:
        gate_view = gate_feed.view()
    except BookUnavailable as error:
        gate_error = str(error)
    return dict(_observation(started_at, results, gate_view=gate_view, gate_error=gate_error),
                gate_feed=gate_feed, gate_view=gate_view, gate_error=gate_error)


def capture_execution_books(gate_feed, *, before_first_order=False):
    """Read the synchronized Gate book alongside the original Bitget snapshot."""
    if not isinstance(gate_feed, GateFeed):
        raise BookUnavailable('GATE_EXECUTION_FEED_REQUIRED')
    return _execution_samples(lambda: _capture_execution_pair(gate_feed, _execution_responses),
                              4 if before_first_order else 2)


def _execution_samples(capture, max_attempts):
    started = monotonic()
    attempts = []
    for _ in range(max_attempts):
        if attempts and monotonic() - started >= MAX_SNAPSHOT_SKEW_MS / 1000:
            break
        result = capture()
        reasons = _execution_timing(result, None)
        fresh = not reasons
        timing_fields = ('source_at_ms', 'response_generated_at_ms', 'last_change_at_ms',
                         'sent_at_ms', 'received_at_ms', 'rtt_ms', 'age_ms', 'book_id')
        timing = {venue: {key: row[key] for key in timing_fields} for venue, row in result['markets'].items()}
        timing['gate']['observed_at_ms'] = result['markets']['gate'].get('observed_at_ms')
        attempts.append(dict(snapshot_skew_ms=result['snapshot_skew_ms'], duration_ms=result['duration_ms'],
                             timing=timing, execution_fresh=fresh, execution_blockers=reasons))
        if fresh or result['markets']['bitget']['state'] not in ('FRESH', 'STALE'):
            break
    return {**result, 'execution_fresh': fresh, 'execution_samples': attempts}


def recent_bitget_receipt(snapshot, now):
    row = snapshot['markets']['bitget']
    return all(0 <= now - row[key] <= BITGET_CANDIDATE_MAX_AGE_MS
               for key in ('source_at_ms', 'response_generated_at_ms', 'received_at_ms'))


class ExecutionMarketReader:
    """One managed worker's public input. Only initial decisions may reuse a REST receipt."""

    def __init__(self, gate_feed, stop):
        if not isinstance(gate_feed, GateFeed):
            raise BookUnavailable('GATE_EXECUTION_FEED_REQUIRED')
        self.feed = gate_feed
        self.stop = stop
        self._responses = None
        self._received = 0.0
        self._next_fetch = 0.0
        self._rate_limit_until = 0.0

    def _fetch(self):
        now = monotonic()
        if now < self._rate_limit_until:
            raise BookUnavailable('PUBLIC_MARKET_RATE_LIMITED')
        if self.stop.wait(max(0.0, self._next_fetch - now)):
            raise BookUnavailable('PUBLIC_MARKET_READER_STOPPED')
        results = _execution_responses()
        self._received = monotonic()
        self._next_fetch = self._received + EXECUTION_REST_INTERVAL_S
        limits = [request.get('retry_after_s', 0) for request, payload in results.values()
                  if request['http_status'] == 429 or (request['venue'] == 'bitget'
                      and isinstance(payload, dict) and payload.get('code') == '429')]
        if limits:
            self._responses = None
            self._rate_limit_until = self._received + max(_RATE_LIMIT_BACKOFF_S, *limits)
            raise BookUnavailable('PUBLIC_MARKET_RATE_LIMITED')
        self._responses = results
        return results

    def read_fresh(self):
        """Use a new public request for reconciliation, recovery and final-wire checks."""
        self._responses = None
        result = _execution_samples(lambda: _capture_execution_pair(self.feed, self._fetch), 2)
        if not result['execution_fresh']:
            self._responses = None
        return result

    def sample(self):
        """Pair the current Gate view with a recent, independently timed Bitget receipt."""
        if self.stop.is_set():
            raise BookUnavailable('PUBLIC_MARKET_READER_STOPPED')
        cached = self._responses
        if cached is not None and 0 <= monotonic() - self._received <= BITGET_CANDIDATE_MAX_AGE_MS / 1000:
            result = _execution_samples(lambda: _capture_execution_pair(self.feed, lambda: cached), 1)
            if result['execution_fresh'] and recent_bitget_receipt(result, _ms()):
                result['bitget_cached'] = True
                return result
        return self.read_fresh()


def verified_gate_view(snapshot, *, latest=False, evidence=None):
    """Verify the original view or a newer view on the same synchronized stream."""
    view, feed = snapshot.get('gate_view'), snapshot.get('gate_feed')
    if type(view) is not GateView or not isinstance(feed, GateFeed):
        raise BookUnavailable('GATE_EXECUTION_FEED_REQUIRED')
    if evidence is not None:
        evidence['original_sequence'] = view.sequence
    if latest:
        current = feed.view()
        if evidence is not None:
            evidence.update(latest_sequence=current.sequence, sequence_changed=current.sequence > view.sequence,
                            transport_ms=current.receive_at_ms-current.event_at_ms,
                            book_read_age_ms=_ms()-current.observed_at_ms)
        if current.epoch != view.epoch:
            raise BookUnavailable('GATE_BOOK_CONNECTION_CHANGED')
        if (current.sequence < view.sequence or current.event_at_ms < view.event_at_ms
                or current.changed_at_ms < view.changed_at_ms):
            raise BookUnavailable('GATE_BOOK_REGRESSION')
        if current.sequence == view.sequence and (current.bids, current.asks) != (view.bids, view.asks):
            raise BookUnavailable('GATE_BOOK_DEPTH_CHANGED')
        view = current
    feed.verify(view)
    return view


if __name__ == '__main__':
    print(json.dumps(capture_public(), ensure_ascii=False, indent=2))
