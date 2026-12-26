"""ETH MVRV from Coin Metrics Community. Never splice in another provider's ratio."""
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import onchain_store as chain

SOURCE = 'Coin Metrics'
URL = ('https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets=eth'
       '&metrics=CapMVRVCur,PriceUSD,AssetEODCompletionTime&frequency=1d&paging_from=end')
LICENSE = 'https://creativecommons.org/licenses/by-nc/4.0/'
# D closes on D+1 00:00 UTC. Allow the next close 24h to arrive, never use D on D+3.
MAX_AGE = 2
KEY = 'cm_eth_mvrv'
PRICE = 'cm_eth_price_usd'
DONE = 'cm_eth_eod_completion'


def parse(raw, now):
    """Require complete, coherent ETH rows. A day stamp is the start of a UTC candle."""
    rows = raw.get('data') if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ValueError('missing community data')
    out = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('asset') != 'eth':
            raise ValueError('unexpected asset')
        # The first network days have no USD price or MVRV.
        if row.get('CapMVRVCur') is None and row.get('PriceUSD') is None:
            continue
        stamp = datetime.fromisoformat(row['time'].replace('Z', '+00:00')).astimezone(timezone.utc)
        day = stamp.date().isoformat()
        ratio, price, done = (chain.number(row.get(k)) for k in ('CapMVRVCur', 'PriceUSD', 'AssetEODCompletionTime'))
        if (stamp.time() != datetime.min.time() or day in out or not ratio or ratio <= 0
                or not price or price <= 0 or not math.isfinite(price / ratio)
                or not done or not stamp.timestamp() + 86400 <= done <= now.timestamp()):
            raise ValueError('unconfirmed or duplicate ETH observation: ' + day)
        out[day] = (ratio, price, int(done))
    if not out:
        raise ValueError('no completed ETH observations')
    return out


def fetch_rows(now, size, fetch=chain.get_json):
    return parse(fetch(URL + '&page_size=' + str(size)), now)


def refresh(store, now, fetch=chain.get_json):
    series = store.setdefault('series', {})
    existing = series.get(KEY, {})
    # Backfill once. Re-read recent observations for provider corrections.
    size = 5000 if not existing or max(existing) < (now.date() - timedelta(days=28)).isoformat() else 32
    try:
        rows = fetch_rows(now, size, fetch)
        if not existing and (min(rows) > '2017-08-17' or len(rows) < 3000):
            raise ValueError('incomplete historical bootstrap')
        if existing and max(rows) < max(existing):
            raise ValueError('provider regressed')
    except chain.FETCH_ERRORS + (KeyError, TypeError, AttributeError, OverflowError) as exc:
        return [{'url': URL, 'error': type(exc).__name__}]
    for i, key in enumerate((KEY, PRICE, DONE)):
        series.setdefault(key, {}).update({day: row[i] for day, row in rows.items()})
    store.setdefault('fetched', {})[KEY] = now.isoformat()
    store['ethMvrvAttribution'] = {'source': SOURCE, 'url': URL, 'license': LICENSE,
                                   'changes': 'Parsed daily observations, computed cost basis and signal history.'}
    print(f'Coin Metrics ETH MVRV {max(rows)}: {rows[max(rows)][0]:.6f} ({len(rows)} rows)')
    return []


def available_history(series):
    """Map UTC decision days to values available by their close, excluding late backfills."""
    available = {}
    completed = series.get(DONE, {})
    for day, value in sorted(series.get(KEY, {}).items()):
        if not completed.get(day):
            continue
        first = datetime.fromtimestamp(completed[day], timezone.utc).date()
        observed = date.fromisoformat(day)
        for lag in range(1, MAX_AGE + 1):
            decision = observed + timedelta(days=lag)
            if decision >= first:
                available[decision.isoformat()] = value
    return available


def needs_deploy(expected, live, now):
    """Recover a missed workflow_run, allowing an in-flight deployment time to finish."""
    def item(doc):
        return next((i for g in doc['assets']['ETH']['groups']
                     for i in g['items'] if i['key'] == 'mvrv'), {})

    wanted, served = item(expected), item(live)
    built = datetime.fromisoformat(expected['generatedAt'])
    if (not wanted.get('asOf') or wanted.get('source') != SOURCE or
            now - built < timedelta(minutes=15) or datetime.fromisoformat(live['generatedAt']) >= built):
        return False
    return any(wanted.get(k) != served.get(k) for k in ('source', 'asOf', 'value', 'completedAt'))


def probe():
    """Hourly read-only probe. Only request a rebuild on new or corrected observations."""
    now = datetime.now(timezone.utc)
    old = json.loads((Path(__file__).resolve().parents[1] / 'data/onchain-history.json').read_text())['series']
    prior = old.get(KEY, {})
    cutoff = (now.date() - timedelta(days=MAX_AGE)).isoformat()
    try:
        rows = fetch_rows(now, 5)
    except chain.FETCH_ERRORS + (KeyError, TypeError, AttributeError, OverflowError) as exc:
        if not prior or max(prior) < cutoff:
            raise
        print(f'::warning::Coin Metrics {type(exc).__name__}; retry next hour')
        return
    latest = max(rows)
    if latest < cutoff and (not prior or max(prior) < cutoff):
        raise RuntimeError('ETH MVRV overdue by at least 24h after the next UTC close')
    changed = (not prior or latest > max(prior) or
               (latest == max(prior) and any(tuple(old.get(k, {}).get(d) for k in (KEY, PRICE, DONE)) != row
                                             for d, row in rows.items())))
    print(f'ETH MVRV {latest}: {rows[latest][0]:.6f}, rebuild={changed}')
    action = 'refresh' if changed else None
    if not changed:
        expected = json.loads((Path(__file__).resolve().parents[1] / 'data/observatory.json').read_text())
        live = chain.get_json('https://btc.flowhunt.net/data/observatory.json')
        if needs_deploy(expected, live, now):
            action = 'publish'
            print('Live ETH MVRV is behind the repository; requesting deployment')
    if action:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(action + '=true', file=output)


if __name__ == '__main__':
    probe()
