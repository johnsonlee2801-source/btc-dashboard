"""Snapshot contract: what build_observatory produces is what assets/observatory.js reads. No network."""
import json
import math
import pathlib
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import binance_futures  # noqa: E402
import build_observatory as B  # noqa: E402
import signals as S  # noqa: E402
import eth_mvrv as cm

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


def synthetic_closes(n=1600, end=date(2026, 11, 1)):
    start = end - timedelta(days=n - 1)
    return [((start + timedelta(days=i)).isoformat(), 50000 + 20000 * math.sin(i / 120)) for i in range(n)]


def synthetic_store(closes):
    series = {}
    for day, close in closes[-1460:]:
        series.setdefault('sth_cost', {})[day] = close * 0.95
        series.setdefault('lth_cost', {})[day] = 30000.0
        series.setdefault('realized_price', {})[day] = 40000.0
        series.setdefault('mvrv', {})[day] = close / 40000.0
        series.setdefault('supply_profit', {})[day] = 70.0
        series.setdefault('sth_profit', {})[day] = 50.0
        series.setdefault('sopr', {})[day] = 1.01
        series.setdefault('mvrv_z', {})[day] = 1.0
        series.setdefault('puell', {})[day] = 1.0
        series.setdefault('hashrate', {})[day] = 5e8
        series.setdefault('cc_lth_net30', {})[day] = -1000.0
        series.setdefault('cc_net30_1k_10k', {})[day] = 500.0
        series.setdefault('cc_net30_lt1', {})[day] = -20.0
        series.setdefault('cc_mvrv_z', {})[day] = 1.0
        series.setdefault('cc_mvrv_z_m1_price', {})[day] = close * 0.7
        series.setdefault('cc_nupl', {})[day] = 1 - 40000.0 / close
        series.setdefault('cc_miner_rev_cost', {})[day] = 1.2
    return {'series': series, 'fetched': {}}


class BuildContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        closes = synthetic_closes()
        store = synthetic_store(closes)
        fear = {d: 40.0 for d, _ in closes}
        cls.btc = B.build_asset('BTC', closes, store, fear, NOW)
        cls.eth = B.build_asset('ETH', closes, {'series': {'eth_mvrv': store['series']['mvrv']}}, fear, NOW)

    def test_eth_mvrv_uses_only_coin_metrics_and_expires_after_next_close_plus_24h(self):
        self.assertEqual(B.publication_lag('ETH', 'mvrv'), 1)
        self.assertEqual(B.publication_lag('ETH', 'realized_price'), 1)
        self.assertEqual(B.publication_lag('BTC', 'mvrv'), 1)
        closes = synthetic_closes()
        for age in (1, 2, 3):
            day = (NOW.date() - timedelta(days=age)).isoformat()
            stamp = datetime.fromisoformat(day + 'T00:00:00+00:00').timestamp() + 27 * 3600
            series = {cm.KEY: {day: 0.8}, cm.PRICE: {day: 1600}, cm.DONE: {day: stamp},
                      'eth_mvrv': {day: 1.12, '2026-11-02': 0.5}}
            asset = B.build_asset('ETH', closes, {'series': series}, {}, NOW)
            item = next(i for i in asset['groups'][0]['items'] if i['key'] == 'mvrv')
            self.assertEqual((item['source'], item['value'], item['asOf']), ('Coin Metrics', 0.8, day))
            self.assertEqual(item['delayHours'], 3)
            self.assertEqual(item['comparison']['secondary'], 1.12)
            self.assertIs(item['triggered'], True if age <= 2 else None)
            self.assertEqual(asset['score']['known'], 6 if age <= 2 else 5)
            if age <= 2:
                self.assertEqual(item['gap']['triggerPrice'], 2000)
                self.assertEqual(asset['metrics']['realized_price']['value'], 2000)
            else:
                self.assertNotIn('realized_price', asset['metrics'])
                self.assertFalse(any(r['label'] == '实现价格' for r in asset['ladder']))

    def test_no_fallback_to_delayed_series_for_scoring(self):
        item = next(i for i in self.eth['groups'][0]['items'] if i['key'] == 'mvrv')
        self.assertIsNone(item['triggered'])
        self.assertIsNone(item['value'])

    def test_btc_payload_has_every_section_the_page_reads(self):
        for key in ('groups', 'metrics', 'score', 'verdict', 'scoreHistory', 'combo', 'scoreBacktest', 'band',
                    'cohorts', 'ladder', 'history'):
            self.assertIn(key, self.btc)
        self.assertEqual(len(self.btc['combo']['conditions']), 2)
        self.assertEqual(len(self.btc['scoreHistory'][0]), 3, '[date, score, close]')
        self.assertIn(self.btc['band']['zone'], (0, 1, 2, 3))

    def test_items_carry_dates_sources_and_backtests(self):
        items = [i for g in self.btc['groups'] for i in g['items']]
        self.assertEqual(len(items), 21)
        for i in items:
            with self.subTest(key=i['key']):
                for field in ('key', 'label', 'op', 'threshold', 'unit', 'linked', 'maxAgeDays', 'source', 'value', 'asOf', 'triggered'):
                    self.assertIn(field, i)
                if i['value'] is not None and i['key'] in ('mayer', 'price_ma200w', 'mvrv'):
                    self.assertIsNotNone(i['backtest'])

    def test_price_linked_gap_has_a_trigger_price_below_price(self):
        mayer = next(i for g in self.btc['groups'] for i in g['items'] if i['key'] == 'mayer')
        if not mayer['triggered']:
            self.assertLess(mayer['gap']['triggerPrice'], self.btc['metrics']['price']['value'])

    def test_combo_trigger_is_the_lower_of_the_two_lines(self):
        sth, dd = (c['triggerPrice'] for c in self.btc['combo']['conditions'])
        self.assertAlmostEqual(dd, self.btc['combo']['conditions'][1]['high90'] * 0.8)
        self.assertTrue(sth > 0 and dd > 0)

    def test_ladder_is_sorted_from_high_to_low(self):
        values = [r['value'] for r in self.btc['ladder']]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_eth_never_gets_a_btc_score(self):
        self.assertNotIn('verdict', self.eth)
        self.assertEqual(set(self.eth['score']), {'lit', 'total', 'known'})
        self.assertEqual(self.eth['score']['total'], 6)

    def test_snapshot_is_json_serialisable_without_nan(self):
        json.dumps(self.btc, allow_nan=False)
        json.dumps(self.eth, allow_nan=False)


class SourceEdgeTests(unittest.TestCase):
    def test_etf_row_for_the_current_us_session_is_dropped(self):
        html = ('<table><tr><th>Date</th><th>IBIT</th><th>Total</th></tr>'
                '<tr><td>30 Oct 2026</td><td>1</td><td>(643.2)</td></tr>'
                '<tr><td>02 Nov 2026</td><td>0</td><td>0.0</td></tr></table>')
        rows = B.parse_etf(html, datetime(2026, 11, 2, 15, tzinfo=timezone.utc))
        self.assertEqual(rows, [{'date': '2026-10-30', 'value': -643.2}])
        rows = B.parse_etf(html, datetime(2026, 11, 2, 23, 30, tzinfo=timezone.utc))
        self.assertEqual(rows[-1]['date'], '2026-11-02')

    def test_binance_451_is_reported_not_invented(self):
        blocked = [{'status': 451, 'error': 'HTTP 451'}] * 5
        errors = []
        with patch.object(binance_futures, 'fetch_many', return_value=blocked), \
             patch.object(B, 'safe_get', return_value=None):
            out = B.fetch_derivatives('BTC', errors, NOW)
        self.assertEqual(out, {})
        self.assertTrue(any('premiumIndex' in e['url'] and '451' in e['error'] for e in errors))

    def test_positioning_ratio_uses_the_hourly_reading(self):
        day0 = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp() * 1000)
        daily = [{'timestamp': day0 - 30 * 86400000, 'longShortRatio': '1.2', 'longAccount': '0.55'},
                 {'timestamp': day0, 'longShortRatio': '1.5', 'longAccount': '0.6'}]
        hourly = [{'timestamp': day0 + 11 * 3600000, 'longShortRatio': '2.0', 'longAccount': '0.667'}]
        results = [{'status': 200, 'body': {'lastFundingRate': '0.0001', 'time': day0}},
                   {'status': 200, 'body': daily}, {'status': 200, 'body': daily},
                   {'status': 200, 'body': hourly}, {'status': 200, 'body': hourly}]
        with patch.object(binance_futures, 'fetch_many', return_value=results), \
             patch.object(B, 'safe_get', return_value=None):
            out = B.fetch_derivatives('BTC', [], NOW)
        self.assertEqual(out['top_position']['value'], 2.0)
        self.assertEqual(out['long_short']['ago30'], 1.2)
        self.assertAlmostEqual(out['funding']['value'], 0.01)


class AuditRegressionTests(unittest.TestCase):
    """Failure paths found by the cross-model audit of build_observatory.py."""

    def test_sth_mvrv_uses_the_latest_valid_cost_for_each_close(self):
        closes = synthetic_closes(300)
        store = {'series': {'sth_cost': {closes[-3][0]: 100.0}}}  # cost published two days before the last close
        table = B.build_table('BTC', closes, store, {})
        self.assertAlmostEqual(table['sth_mvrv'][closes[-1][0]], closes[-1][1] / 100.0)

    def test_stale_candles_withhold_current_sections(self):
        closes = synthetic_closes()
        store = synthetic_store(closes)
        late = NOW + timedelta(days=10)
        asset = B.build_asset('BTC', closes, store, {}, late)
        self.assertIsNone(asset['combo']['met'])
        self.assertNotIn('band', asset)

    def _btc(self):
        closes = synthetic_closes()
        return B.build_asset('BTC', closes, synthetic_store(closes), {}, NOW)

    def test_mvrv_z_and_nupl_report_the_price_where_they_flip(self):
        btc = self._btc()
        items = {i['key']: i for g in btc['groups'] for i in g['items']}
        close = btc['metrics']['price']['value']
        z, nupl = items['mvrv_z'], items['nupl']
        self.assertFalse(z['triggered'])
        self.assertAlmostEqual(z['gap']['triggerPrice'], close * 0.7)
        if not nupl['triggered']:
            self.assertAlmostEqual(nupl['gap']['triggerPrice'], 40000.0)

    def test_cohorts_are_entity_rows_from_checkonchain(self):
        btc = self._btc()
        rows = btc['cohorts']['rows']
        self.assertEqual(rows['1k_10k']['net30'], 500.0)
        self.assertEqual(rows['lth']['net30'], -1000.0)
        whale = next(i for g in btc['groups'] for i in g['items'] if i['key'] == 'whale_net30')
        self.assertTrue(whale['triggered'])

    def _band(self, path):
        days = [(date(2026, 11, 1) - timedelta(days=len(path) - 1 - i)).isoformat() for i in range(len(path))]
        closes = [(d, 100.0) for d in days]
        closes = [(d, p) for (d, _), p in zip(closes, path)]
        store = {'series': {'sth_cost': {d: 100.0 for d in days}}, 'fetched': {}}
        return B.build_asset('BTC', closes, store, {}, NOW).get('band')

    def test_band_holds_above_until_28_closes_below(self):
        flat = [50.0] * 1500  # keeps the 200-week MA far below the reference line
        held = self._band(flat + [120.0] * 40 + [90.0] * 5)
        self.assertEqual(held['zone'], 3, 'a short dip keeps the "held above" state')
        self.assertEqual(held['daysBelow'], 5)
        self.assertIsNotNone(held['holdSince'])
        left = self._band(flat + [120.0] * 40 + [90.0] * 28)
        self.assertEqual(left['zone'], 1)
        self.assertIsNone(left['holdSince'])
        young = self._band(flat + [90.0] * 40 + [120.0] * 10)
        self.assertEqual((young['zone'], young['daysAbove']), (2, 10))

    def test_band_line_uses_the_200_day_average(self):
        band = self._band([50.0] * 1500 + [300.0] * 300)
        self.assertGreater(band['line'], 100.0, 'the 200-day MA above STH cost sets the line')
        self.assertAlmostEqual(band['line'], band['ma200d'])

    def test_band_streak_resets_on_a_missing_candle(self):
        closes = [c for c in synthetic_closes() if c[0] != synthetic_closes()[-10][0]]
        store = synthetic_store(closes)
        asset = B.build_asset('BTC', closes, store, {}, NOW)
        if 'band' in asset:
            self.assertLessEqual(asset['band']['daysAbove'], 9)

    def test_partial_pagination_falls_back_to_the_other_host(self):
        day = 86_400_000
        start = int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        def page(n, first):
            return [[first + i * day, '1', '1', '1', '100', '1', first + (i + 1) * day - 1] for i in range(n)]
        calls = []

        def safe_get(url, errors, timeout=30):
            calls.append(url)
            if 'binance.vision' in url:
                return page(1000, start + 1000 * day) if 'endTime' not in url else None  # second page fails
            return page(1000, start + 1000 * day) if 'endTime' not in url else page(1000, start)
        with patch.object(B, 'safe_get', safe_get):
            closes = B.fetch_candles('BTC', [], NOW, pages=2)
        self.assertEqual(len(closes), 2000)
        self.assertTrue(any('api.binance.com' in u for u in calls))

    def test_malformed_sources_do_not_crash(self):
        with patch.object(B, 'safe_get', return_value=['not', 'a', 'dict']):
            self.assertEqual(B.fetch_fear_alt([]), {})
            self.assertEqual(B.fetch_fear_cmc([], NOW), {})
        self.assertEqual(B.dated_values([{'timestamp': 1e30, 'value': 5}, None], 'timestamp', 'value'), {})
        self.assertEqual(B.candle_closes([[1e30, 1, 1, 1, 5, 1, 1e30], ['x'], None], 2e30), {})

    def test_main_fails_when_assets_are_not_current(self):
        old = {'assets': {s: {'asOf': '2020-01-01', 'groups': [], 'metrics': {}} for s in ('BTC', 'ETH')}}
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / 'o.json'
            out.write_text(json.dumps(old))
            argv = ['x', '--output', str(out), '--store', str(pathlib.Path(tmp) / 's.json'), '--offline-onchain']
            with patch('sys.argv', argv), patch.object(B, 'fetch_candles', return_value=[]), \
                 patch.object(B, 'safe_get', return_value=None):
                self.assertEqual(B.main(), 1)
            published = json.loads(out.read_text())
        self.assertTrue(all(a.get('carried') for a in published['assets'].values()))

    def test_etf_newest_session_is_provisional(self):
        html = ('<table><tr><th>Date</th><th>IBIT</th><th>Total</th></tr>'
                '<tr><td>29 Oct 2026</td><td>1</td><td>1</td></tr>'
                '<tr><td>30 Oct 2026</td><td>-</td><td>(643.2)</td></tr>'
                '<tr><td>02 Nov 2026</td><td>5</td><td>5</td></tr></table>')
        rows = {r['date']: r for r in B.parse_etf(html, datetime(2026, 11, 3, 10, tzinfo=timezone.utc))}
        self.assertNotIn('provisional', rows['2026-10-29'])
        self.assertTrue(rows['2026-10-30']['provisional'], 'an unreported fund cell')
        self.assertTrue(rows['2026-11-02']['provisional'], 'within 36h of the close')


class PageContractTests(unittest.TestCase):
    def test_pages_load_the_v2_assets_and_share_the_shell(self):
        for page in ('index.html', 'eth.html'):
            html = (ROOT / page).read_text(encoding='utf-8')
            for needle in ('/assets/site.css', '/assets/observatory.css', '/assets/observatory-model.js', 'class="site-header"',
                           'id="verdict"', 'id="combo"', 'id="trend"', 'id="groups"', 'id="ladder"', 'id="sentiment"'):
                with self.subTest(page=page, needle=needle):
                    self.assertIn(needle, html)
            self.assertNotIn('positioning-radar.json', html, 'the home pages must not download the 2.7 MB radar file')

    def test_eth_page_has_its_own_icon_and_no_btc_band(self):
        html = (ROOT / 'eth.html').read_text(encoding='utf-8')
        self.assertIn('favicon-eth.svg', html)
        self.assertNotIn('id="band"', html)


if __name__ == '__main__':
    unittest.main()
