from decimal import Decimal
import unittest

from experiments.openai_arbitrage.production_policy import (
    Fee, Inventory, allocated_quote, declared_rules, fee_reference, observed_terms, production_terms, public_choices,
)
from experiments.openai_arbitrage.production_risk import ApprovedLimits, ProductionBlocked


def snapshot(gate_bid='780.0', *, fresh=True):
    markets = {}
    for venue, bid, ask in (('bitget', '749.00', '750.00'), ('gate', gate_bid, '781.0')):
        markets[venue] = dict(state='FRESH' if fresh else 'UNAVAILABLE', bids=[[bid, '1']], asks=[[ask,'1']],
                              source_at_ms=1794124800000, received_at_ms=1794124800050,
                              last_change_at_ms=1794124800000, book_id=123, buyable=True, sellable=True,
                              price_tick='0.01' if venue=='bitget' else '0.1',quantity_step='0.0001',
                              minimum_quantity='0.0001',minimum_notional='3')
    return dict(markets=markets, execution_fresh=fresh,
                execution_samples=[dict(execution_blockers=[] if fresh else ['GATE_WS_DISCONNECTED'])])


D = Decimal
NO_FEES = {venue:{side:Fee(D(0),'quote') for side in ('buy','sell')} for venue in ('bitget','gate')}


def holdings(bitget, gate):
    return {'bitget':Inventory(D(bitget),D(500)),'gate':Inventory(D(gate),D(500))}


class ProductionRuleProjectionTests(unittest.TestCase):
    def test_original_limits_and_no_public_execution(self):
        rules = declared_rules()
        self.assertEqual((rules['minLegUsdt'],rules['maxLegUsdt']),('5','200'))
        self.assertEqual(rules['maxCanonicalQuantity'],'0.3')
        self.assertFalse(rules['bpWaiver'])
        self.assertEqual(rules['profitThreshold'],'DYNAMIC_INVENTORY_BP')
        self.assertNotIn('baseProfitBp',rules)
        self.assertNotIn('gateBudgetStatus',rules)
        self.assertEqual(rules['dynamicInventoryBp'],{'min_bp':'30','max_bp':'1000','reserve_ratio':'0.05','curve_power':'2'})
        high, low = public_choices(snapshot())
        self.assertGreater(D(high['top_net_bps']),0)
        self.assertLess(D(low['top_net_bps']),0)
        for row in (high, low):
            self.assertFalse(row['executable'])
            self.assertNotIn('inventoryThresholdBp',row)

    def test_65_bp_improving_passes_while_worsening_requires_about_461_bp(self):
        inventory = holdings('0.7','0.3')
        book = snapshot('799.0')
        book['markets']['bitget'].update(bids=[['805.20','0.1']],asks=[['806.00','0.1']])
        book['markets']['gate']['asks'] = [['800.0','0.1']]
        improving = production_terms(book,NO_FEES,inventory,'gate','bitget')
        self.assertEqual((improving.canonical_quantity,improving.inventory_threshold_bp,improving.net_edge_bp),
                         (D('0.1'),D(30),D(65)))
        book['markets']['bitget'].update(bids=[['799.00','0.1']],asks=[['800.00','0.1']])
        book['markets']['gate'].update(bids=[['805.2','0.1']],asks=[['806.0','0.1']])
        self.assertIsNone(production_terms(book,NO_FEES,inventory,'bitget','gate'))
        rejected = observed_terms(book,NO_FEES,inventory,'bitget','gate')
        self.assertEqual((rejected.canonical_quantity,rejected.net_edge_bp),(D('0.1'),D(65)))
        self.assertAlmostEqual(rejected.inventory_threshold_bp,D('461.111111'),places=6)
        self.assertFalse(rejected.passes_profit)

    def test_production_terms_apply_native_grids_base_fee_and_full_limit_notional(self):
        fees = fee_reference()
        inventory = {'bitget':Inventory(D('0.01'),D(500)), 'gate':Inventory(D('0.1'),D(500),owned_base=D('0.3'))}
        terms = production_terms(snapshot(),fees,inventory,'bitget','gate')
        self.assertEqual((terms.sell_quantity,terms.buy_quantity),(D('0.0998'),D('0.1000')))
        self.assertEqual((terms.sell_notional,terms.buy_notional),(D('77.844'),D('75.000')))
        self.assertIsNone(production_terms(snapshot(gate_bid='753.0'),fees,inventory,'bitget','gate'))
        below_min = dict(inventory, gate=Inventory(Decimal('0.001'),Decimal(500)))
        self.assertIsNone(production_terms(snapshot(),fees,below_min,'bitget','gate'))
        wrong_grid = snapshot()
        wrong_grid['markets']['gate']['quantity_step'] = '0.001'
        with self.assertRaisesRegex(ValueError,'PRODUCT_GRID_UNVERIFIED'):
            production_terms(wrong_grid,fees,inventory,'bitget','gate')

    def test_balanced_and_worsening_inventory_reprices_the_actual_lot(self):
        book = snapshot()
        balanced = production_terms(book,NO_FEES,holdings('0.2','0.2'),'bitget','gate')
        self.assertGreater(balanced.sell_quantity,D('0.1'))
        self.assertLess(balanced.sell_quantity,D('0.2'))
        self.assertGreater(balanced.inventory_threshold_bp,D(100))
        inventory = holdings('0.28','0.12')
        worse = production_terms(book,NO_FEES,inventory,'bitget','gate')
        self.assertLess(worse.sell_quantity,balanced.sell_quantity)
        self.assertIsNone(production_terms(book,NO_FEES,inventory,'bitget','gate',fixed_terms=balanced))

    def test_improvement_and_crossing_compare_the_final_imbalance(self):
        inventory = holdings('0.06','0.14')
        results = []
        for available in ('0.02','0.06','0.08','0.0801'):
            book = snapshot()
            book['markets']['gate']['bids'][0][1] = available
            terms = production_terms(book,NO_FEES,inventory,'bitget','gate')
            self.assertEqual(terms.sell_quantity,D(available))
            results.append(terms.inventory_threshold_bp)
        self.assertEqual(results[:3],[D(30)]*3)
        self.assertGreater(results[3],D(200))

    def test_dynamic_thresholds_are_strict_and_use_unrounded_costs(self):
        inventory = holdings('0.95','0.05')
        self.assertIsNone(production_terms(snapshot('825.0'),NO_FEES,inventory,'bitget','gate'))
        above = production_terms(snapshot('825.1'),NO_FEES,inventory,'bitget','gate')
        self.assertEqual(above.inventory_threshold_bp,D(1000))
        book = snapshot('802.4')
        book['markets']['bitget']['asks'] = [['800.00','0.1']]
        inventory = holdings('0.1','0.5')
        self.assertIsNone(production_terms(book,NO_FEES,inventory,'bitget','gate'))
        fee = {**NO_FEES,'bitget':{**NO_FEES['bitget'],'buy':Fee(D('0.00001'),'quote')}}
        observed = observed_terms(book,fee,inventory,'bitget','gate')
        self.assertEqual(observed.net_edge_bp.quantize(D('0.01')),D(30))
        self.assertFalse(observed.passes_profit)

    def test_low_edge_uses_available_inventory_without_legacy_gate_tiers(self):
        book = snapshot('754.5')
        book['markets']['gate']['bids'][0][1] = '0.2'
        terms = production_terms(book,NO_FEES,holdings('0.04','0.4'),'bitget','gate')
        self.assertEqual((terms.sell_quantity,terms.inventory_threshold_bp,terms.net_edge_bp),
                         (D('0.2'),D(30),D(60)))

    def test_strategy_quote_excludes_cash_outside_the_original_pool(self):
        self.assertEqual(allocated_quote(D(900),D(825),D(300)),(D(300),D(225)))
        self.assertEqual(allocated_quote(D(900),D(920),D(300)),(D(300),D(300)))

    def test_observed_size_and_threshold_respect_the_configured_leg_even_below_the_profit_gate(self):
        book = snapshot('824.0')
        book['markets']['bitget']['asks'] = [['800.00', '0.1']]
        held = holdings('.7','.3')
        actual = production_terms(book, NO_FEES, held, 'bitget', 'gate', max_leg=D(10))
        self.assertEqual(actual.canonical_quantity, D('.0121'))
        for profitable in (True,False):
            quote = observed_terms(book, NO_FEES, held, 'bitget', 'gate', max_leg=D(10), try_profitable=profitable)
            self.assertEqual(quote, actual)
            self.assertIsNone(observed_terms(book, NO_FEES, held, 'bitget', 'gate', max_leg=D(5), try_profitable=profitable))

    def test_sell_upper_limit_uses_best_bid_even_when_fok_limit_is_lower(self):
        book = snapshot()
        book['markets']['gate']['bids'] = [['900.0','0.1'],['780.0','1']]
        terms = production_terms(book,NO_FEES,holdings('0.05','0.5'),'bitget','gate')
        self.assertEqual(terms.sell_price,D('780.0'))
        self.assertEqual(terms.sell_quantity,D('0.2222'))
        self.assertLessEqual(terms.sell_quantity*D(900),D(200))

    def test_largest_eligible_bid_level_above_the_venue_minimum_in_both_directions(self):
        for buy,sell in (('bitget','gate'),('gate','bitget')):
            with self.subTest(buy=buy):
                book = snapshot()
                books = book['markets']
                books[buy].update(bids=[['749.0','1']],asks=[['750.0','0.0252']])
                books[sell].update(bids=[['801.0','0.0250'],['797.0','0.0001'],['760.0','0.0001']],
                                   asks=[['805.0','1']])
                held = holdings('.1','.6') if buy=='bitget' else holdings('.6','.1')
                largest = production_terms(book,NO_FEES,held,buy,sell)
                self.assertEqual(largest.sell_quantity,D('.0252'))
                books[sell]['minimum_notional'] = '20'
                chosen = production_terms(book,NO_FEES,held,buy,sell)
                self.assertEqual((chosen.sell_quantity,chosen.sell_price,chosen.sell_notional),
                                 (D('.0251'),D(797),D('20.0047')))
                self.assertEqual(observed_terms(book,NO_FEES,held,buy,sell),chosen)
                self.assertIsNone(production_terms(book,NO_FEES,held,buy,sell,fixed_terms=largest))
                books[sell]['minimum_notional'] = '21'
                self.assertIsNone(production_terms(book,NO_FEES,held,buy,sell))


class ProductionRiskTests(unittest.TestCase):
    def test_optional_total_does_not_limit_inventory_value_or_remove_other_guards(self):
        raw = dict(quoteByVenue={'bitget':'45','gate':'30'}, totalCapitalUsdt='', maxExposureUsdt='25',
                   maxRoundLossUsdt='1', maxDailyLossUsdt='3')
        limits = ApprovedLimits.parse(raw)
        facts = dict(buy_venue='gate', buy_notional=D(18), sell_notional=D(19), quote_needed=D(19),
                     allocated_capital=D(8000), current_exposure=D(0), resulting_exposure=D(20),
                     projected_loss=D(0), realized_daily_loss=D(0))
        limits.check(**facts)
        limits.check_resume(allocated_capital=D(8000), exposure=D(0), realized_daily_loss=D(0))
        for key, value, reason in [('quote_needed',31,'CAPITAL_LIMIT'), ('allocated_capital',0,'CAPITAL_LIMIT'),
                                   ('resulting_exposure',26,'EXPOSURE_LIMIT'), ('projected_loss',2,'LOSS_LIMIT'),
                                   ('realized_daily_loss',3,'LOSS_LIMIT'), ('sell_notional',201,'LEG_NOTIONAL')]:
            with self.subTest(key=key), self.assertRaisesRegex(ProductionBlocked,reason):
                limits.check(**dict(facts, **{key:D(value)}))
        for invalid in ('0', '-1', 'NaN', 'Infinity', None):
            with self.subTest(invalid=invalid), self.assertRaises(ProductionBlocked):
                ApprovedLimits.parse(dict(raw, totalCapitalUsdt=invalid))
        with self.assertRaisesRegex(ProductionBlocked,'AUTHORIZATION_REQUIRED'):
            ApprovedLimits.parse({k:v for k,v in raw.items() if k!='totalCapitalUsdt'})
        with self.assertRaisesRegex(ProductionBlocked,'CAPITAL_LIMIT'):
            ApprovedLimits.parse(dict(raw,totalCapitalUsdt='100')).check(**facts)

    def test_limits_have_no_historical_defaults_and_enforce_independent_caps(self):
        with self.assertRaisesRegex(ProductionBlocked,'AUTHORIZATION_REQUIRED'):
            ApprovedLimits.parse({})
        approved = ApprovedLimits.parse(dict(quoteByVenue={'bitget':'300','gate':'300'},
                     totalCapitalUsdt='700',maxExposureUsdt='200',maxDailyLossUsdt='10',maxRoundLossUsdt='3'))
        facts = dict(buy_venue='gate',buy_notional=Decimal(149),sell_notional=Decimal(150),
                     quote_needed=Decimal(151),allocated_capital=Decimal(600),current_exposure=Decimal(0),
                     resulting_exposure=Decimal(152),projected_loss=Decimal(2),realized_daily_loss=Decimal(5))
        approved.check(**facts)
        for changes, reason in (
            ({'sell_notional':Decimal(201)},'LEG_NOTIONAL'), ({'buy_notional':Decimal(4)},'LEG_NOTIONAL'),
            ({'resulting_exposure':Decimal(201)},'EXPOSURE_LIMIT'), ({'current_exposure':Decimal(1)},'EXPOSURE_LIMIT'),
            ({'allocated_capital':Decimal(701)},'CAPITAL_LIMIT'), ({'quote_needed':Decimal(301)},'CAPITAL_LIMIT'),
            ({'realized_daily_loss':Decimal(9)},'LOSS_LIMIT'), ({'projected_loss':Decimal(4)},'LOSS_LIMIT'),
            ({'realized_daily_loss':None},'RISK_FACTS'),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ProductionBlocked,reason):
                approved.check(**dict(facts,**changes))


