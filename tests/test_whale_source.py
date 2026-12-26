"""Regression checks for the daily ETH Top 100 fallback. No network needed."""
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_eth_data as eth


def accounts():
    rows = []
    for i in range(1, 101):
        address = ('0x00000000219ab540356cbb839cbe05303d7705fa' if i == 1 else f'0x{i:040x}')
        icon = '<i title="Contract"></i>' if i in (1, 2, 4) else ''
        title = {3: 'Proxy: Bridge', 5: 'Proxy: &lt;br>Implementation: Safe: Mastercopy'}.get(i, '')
        name = {1: 'Beacon Deposit Contract', 2: 'Wrapped Ether', 4: 'DAO MultiSig'}.get(i, '')
        share = '75.0' if i == 1 else '0.1'
        rows.append(f'<tr><td>{i}</td><td><a href="/address/{address}" title="{title}">{icon}addr</a></td>'
                    f'<td>{name}</td><td>1 ETH</td><td>{share}%</td><td>10</td></tr>')
    return rows


def table(rows):
    return '<table><tbody>' + ''.join(rows) + '</tbody></table>'


class WhaleFallback(unittest.TestCase):
    def test_blockscout_first(self):
        with patch.object(eth, 'fetch_whale_concentration', return_value=12.5), patch.object(eth, 'http_get') as get:
            self.assertEqual(eth.whale_observation(), (12.5, 'Blockscout'))
            get.assert_not_called()

    def test_403_uses_complete_table_and_preserves_wallets(self):
        with patch.object(eth, 'http_get', side_effect=[None, table(accounts())]):
            self.assertEqual(eth.whale_observation(), (9.7, 'Etherscan'))

    def test_reject_partial_duplicate_corrupt_or_changed_table(self):
        rows = accounts()
        for page in [None, '<html>Just a moment</html>', table(rows[:-1]),
                     table(rows).replace('<td>90</td>', '<td>89</td>'),
                     table(rows).replace(f'0x{99:040x}', f'0x{98:040x}'),
                     table(rows).replace('0.1%', 'NaN%', 1),
                     table(rows).replace('title="Contract"', ''),
                     table(rows).replace('0.1%', '0.01%', 1)]:
            with self.subTest(page=str(page)[:40]), patch.object(eth, 'http_get', side_effect=[None, page]):
                self.assertEqual(eth.whale_observation(), (None, None))

    def test_broken_blockscout_supply_does_not_produce_a_percentage(self):
        for supply in (float('inf'), float('nan'), -1, 0):
            with patch.object(eth, 'fetch_blockscout_top_accounts', return_value=([('', False, 10)] * 100, supply)):
                self.assertIsNone(eth.fetch_whale_concentration())

    def test_duplicate_pages_are_not_counted_as_100_addresses(self):
        import json
        page = json.dumps({'total_supply': 1000, 'next_page_params': {'items_count': 50},
                           'items': [{'hash': f'0x{i:040x}', 'is_contract': False,
                                      'coin_balance': str(10**18)} for i in range(50)]})
        with patch.object(eth, 'http_get', return_value=page), patch.object(eth.time, 'sleep'):
            self.assertIsNone(eth.fetch_whale_concentration())

    def test_both_sources_fail_preserve_original_observation_date_and_attribution(self):
        import tempfile
        from contextlib import ExitStack
        from datetime import datetime, timezone, timedelta
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        prior = {'whale_top100_pct': 10.01, 'whale_top100_source': 'Etherscan',
                 'as_of': {'whale_top100_pct': yesterday}}
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(patch.object(eth, 'DATA_FILE', str(pathlib.Path(tmp) / 'eth.json')))
            stack.enter_context(patch.object(eth, 'load_previous', return_value=prior))
            stack.enter_context(patch.object(eth, 'whale_observation', return_value=(None, None)))
            for name in ('fetch_coingecko', 'fetch_coinmetrics_addresses', 'fetch_stablecoin',
                         'fetch_staking', 'fetch_staking_concentration', 'fetch_burn_rate'):
                stack.enter_context(patch.object(eth, name, return_value=None if name == 'fetch_burn_rate' else {}))
            result = eth.main()
        self.assertEqual(result['as_of']['whale_top100_pct'], yesterday)
        self.assertEqual(result['whale_top100_source'], 'Etherscan')
        self.assertEqual(result['whale_top100_pct'], 10.01)


class RoutescanFallback(unittest.TestCase):
    def setUp(self):
        self.rows = [{'chainId': '1', 'address': f'0x{i:040x}', 'balance': str(120000 * 10**18)}
                     for i in range(100)]
        self.rows[0].update(address=eth.BEACON_DEPOSIT, balance=str(90000000 * 10**18))
        self.rows[3]['address'] = sorted(eth.WALLET_ADDRESSES)[0]

    def test_live_balance_and_wallet_types_with_unordered_replies(self):
        import io
        import json

        def rpc(req, timeout):
            batch = json.loads(req.data)
            codes = {0: '0xab', 1: '0xcc', 2: eth.WALLET_SIMPLE, 3: '0xff', 4: '0xef0100' + '12' * 20}
            replies = [{'id': r['id'], 'result': codes.get(r['id'], '0x')} for r in reversed(batch)]
            return io.BytesIO(json.dumps(replies).encode())

        with patch.object(eth, 'http_get', side_effect=[None, json.dumps({'items': self.rows})]), \
                patch.object(eth.urllib.request, 'urlopen', side_effect=rpc) as get:
            self.assertEqual(eth.whale_observation(120000000), (9.8, 'Routescan'))
            self.assertEqual(get.call_count, 4)

    def test_wrong_chain_repeated_or_unsorted_data_rejected_before_rpc(self):
        import json
        for bad in [{'chainId': '10'}, {'address': eth.BEACON_DEPOSIT}, {'balance': 'bad'},
                    {'balance': str(130000 * 10**18)}]:
            rows = [dict(r) for r in self.rows]
            rows[9].update(bad)
            with patch.object(eth, 'http_get', return_value=json.dumps({'items': rows})), \
                    patch.object(eth, 'account_codes') as rpc:
                self.assertIsNone(eth.routescan_concentration(120000000))
                rpc.assert_not_called()

    def test_rpc_must_return_each_code_exactly_once(self):
        import io
        import json
        row = {'id': 0, 'result': '0x'}
        for reply in [[row], [row, row], [row, {'id': 1, 'error': {}}], [row, {'id': 1, 'result': '0x1'}]]:
            with patch.object(eth.urllib.request, 'urlopen', return_value=io.BytesIO(json.dumps(reply).encode())):
                self.assertIsNone(eth.account_codes(['a', 'b']))

    def test_rpc_outage_uses_html_fallback(self):
        import json
        with patch.object(eth, 'http_get', side_effect=[None, json.dumps({'items': self.rows}), table(accounts())]), \
                patch.object(eth.urllib.request, 'urlopen', side_effect=TimeoutError):
            self.assertEqual(eth.whale_observation(120000000), (9.7, 'Etherscan'))
