"""ETH MVRV release-day, provenance and corruption regressions."""
import pathlib
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
import eth_mvrv as cm

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


def row(**change):
    return dict({'asset': 'eth', 'time': '2026-12-25T00:00:00.000000000Z',
                 'CapMVRVCur': '0.836374', 'PriceUSD': '1588.83',
                 'AssetEODCompletionTime': '1798254219'}, **change)


class CoinMetricsTests(unittest.TestCase):
    def test_publication_day_not_observation_day(self):
        parsed = cm.parse({'data': [row()]}, NOW)
        ratio, price, completed = parsed['2026-12-25']
        self.assertEqual((ratio, price), (0.836374, 1588.83))
        store = {cm.KEY: {'2026-12-25': ratio}, cm.DONE: {'2026-12-25': completed}}
        self.assertEqual(cm.available_history(store), {'2026-12-26': ratio, '2026-12-27': ratio})
        store[cm.DONE]['2026-12-25'] += 86400
        self.assertEqual(cm.available_history(store), {'2026-12-27': ratio})
        store[cm.DONE]['2026-12-25'] += 86400
        self.assertFalse(cm.available_history(store))

    def test_reject_wrong_asset_incomplete_future_and_duplicate(self):
        for r in (row(asset='btc'), row(time='2026-12-26T00:00:00Z'), row(PriceUSD=0),
                  row(CapMVRVCur='NaN'), row(CapMVRVCur=True), row(AssetEODCompletionTime=None),
                  row(AssetEODCompletionTime=NOW.timestamp()+5)):
            with self.assertRaises(ValueError):
                cm.parse({'data': [r]}, NOW)
        with self.assertRaises(ValueError):
            cm.parse({'data': [row(), row()]}, NOW)

    def test_deploy_only_on_confirmed_stale_production(self):
        def doc(clock, value):
            signal = {'key': 'mvrv', 'asOf': '2026-12-25', 'value': value, 'source': cm.SOURCE}
            return {'generatedAt': '2026-12-26T' + clock + ':00+00:00',
                    'assets': {'ETH': {'groups': [{'items': [signal]}]}}}
        target = doc('11:30', 0.83)
        self.assertTrue(cm.needs_deploy(target, doc('10:00', 0.72), NOW))
        self.assertFalse(cm.needs_deploy(target, doc('10:00', 0.83), NOW))
        self.assertFalse(cm.needs_deploy(target, doc('11:40', 0.84), NOW))
        self.assertFalse(cm.needs_deploy(doc('11:55', 0.83), doc('10:00', 0.72), NOW))

    def test_no_partial_bootstrap_and_no_loss_on_outage(self):
        store = {'series': {'eth_mvrv': {'2026-12-19': 0.72}}}
        self.assertTrue(cm.refresh(store, NOW, lambda _: {'data': [row()]}))
        self.assertNotIn(cm.KEY, store['series'])
        store['series'][cm.KEY] = {'2026-12-24': 0.82}
        self.assertFalse(cm.refresh(store, NOW, lambda _: {'data': [row()]}))
        self.assertTrue(cm.refresh(store, NOW, lambda _: {'data': [row(PriceUSD=-1)]}))
        self.assertEqual(store['series'][cm.KEY], {'2026-12-24': 0.82, '2026-12-25': 0.836374})
        self.assertEqual(store['series']['eth_mvrv'], {'2026-12-19': 0.72})
