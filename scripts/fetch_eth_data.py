#!/usr/bin/env python3
"""
ETH 链上观察 - 数据抓取脚本
抓取以太坊链上数据，写入 eth-data.json
每日运行一次

数据源（全免费）：
- CoinGecko API: ETH 价格、供应量
- Coin Metrics community API: 持币地址数（余额 > 0）、日活跃地址
- Blockscout API / Routescan + Ethereum RPC / Etherscan 公开榜单: 前 100 地址持仓占比
- 以太坊公共节点 (publicnode): 最近 24 小时基础费销毁量
- DefiLlama: 以太坊链上稳定币市值
- validatorqueue.com: 质押总量与质押占比（页面内嵌逐日数据，不需要 API key；beaconcha.in 现在要 key）
- DefiLlama: 前 5 大流动质押服务商集中度（Lido / Binance / ether.fi 等占总质押的比例）
- 交易所 ETH 存量与 7 日净流量不在这里抓：页面直接读 data/cex-reserves.json，
  和首页「交易所 BTC / ETH 存量」用同一份数据

原则：抓不到就写 null，页面显示「暂无数据」，并把该项移出评分。
以前抓取失败会回退到写死的「估计值」（地址数 17.8 亿、质押集中度 58%、长期持有 62%、
整张持仓分层表、5 家交易所储备……），每天原样发布，看起来像实时数据，还参与了评分。
长期持有占比、持仓分层这两项目前没有可用的免费来源，固定为 null（不编造估计值）。
"""

import http.client
import json, math, urllib.request, urllib.error, urllib.parse, time, os, re
from html.parser import HTMLParser
from datetime import datetime, timezone, timedelta, date

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_FILE = os.path.join(REPO_DIR, "eth-data.json")
ETH_RPC = "https://ethereum-rpc.publicnode.com"
# 抓取失败时，上次的值在这么多天内仍可沿用（页面会显示数据日期）
CARRY_FORWARD_DAYS = 3


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def http_get(url, headers=None, timeout=20):
    h = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'application/json'
    }
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode('utf-8', errors='replace')
    except Exception as e:
        log(f"  fetch error {url[:80]}: {e}")
        return None


def safe_json(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def rpc(method, params, timeout=20):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(ETH_RPC, data=body, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()).get("result")
    except Exception as e:
        log(f"  rpc error {method}: {e}")
        return None


# ============================================================
# 1. ETH 基础数据 - CoinGecko
# ============================================================
def fetch_coingecko():
    log("抓取 CoinGecko ETH 基础数据...")
    url = "https://api.coingecko.com/api/v3/coins/ethereum?localization=false&tickers=false&market_data=true&community_data=false&developer_data=false"
    d = safe_json(http_get(url))
    if not d:
        return {}

    md = d.get('market_data', {})
    result = {
        'price_usd': md.get('current_price', {}).get('usd'),
        'price_change_24h': md.get('price_change_percentage_24h'),
        'market_cap': md.get('market_cap', {}).get('usd'),
        'circulating_supply': md.get('circulating_supply'),
    }
    log(f"  ✅ 价格: ${result['price_usd']}, 供应: {result['circulating_supply']}")
    return result


# ============================================================
# 2. 地址数据 - Coin Metrics community
# ============================================================
def fetch_coinmetrics_addresses():
    """持币地址数（余额 > 0 的地址，AdrBalCnt）与近 7 日平均日活跃地址（AdrActCnt）。"""
    log("抓取地址数据 (Coin Metrics)...")
    url = ("https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
           "?assets=eth&metrics=AdrBalCnt,AdrActCnt&frequency=1d&page_size=7&paging_from=end")
    d = safe_json(http_get(url, timeout=30))
    rows = (d or {}).get("data") or []
    if not rows:
        return {}
    out = {"as_of": rows[-1]["time"][:10]}
    try:
        out["holder_count"] = int(float(rows[-1]["AdrBalCnt"]))
    except (KeyError, TypeError, ValueError):
        pass
    active = []
    for r in rows:
        try:
            active.append(float(r["AdrActCnt"]))
        except (KeyError, TypeError, ValueError):
            pass
    if active:
        out["active_addr_7d"] = round(sum(active) / len(active))
    log(f"  ✅ 持币地址 {out.get('holder_count')} / 7日均活跃 {out.get('active_addr_7d')} (数据日期: {out['as_of']})")
    return out


# ============================================================
# 3. Top 100 地址持仓占比 - Blockscout API
# ============================================================
# 质押存款合约（占供应 75%+）、WETH、跨链桥、Tornado、DAO 等合约不是「某个持有者的仓位」，
# 要剔除；多签钱包（GnosisSafe / Safe / Wallet）算真实持有者。剔除后约 12%~13%。
BLOCKSCOUT_ADDRESSES = "https://eth.blockscout.com/api/v2/addresses"
WALLET_CONTRACT = re.compile(r"GnosisSafe|SafeProxy|\bSafe\b|Wallet|MultiSig", re.I)


def fetch_blockscout_top_accounts(pages=2):
    """Blockscout 富豪榜前 N×50 个地址：[(名称, 是否合约, 余额ETH)]，附带总供应量。"""
    accounts, params, supply = [], {}, None
    seen = set()
    for _ in range(pages):
        url = BLOCKSCOUT_ADDRESSES + ("?" + urllib.parse.urlencode(params) if params else "")
        d = safe_json(http_get(url, headers={"Accept": "application/json"}, timeout=25))
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            break
        if supply is None:
            try:
                supply = float(d["total_supply"])
            except (KeyError, TypeError, ValueError):
                supply = None
        for x in d["items"]:
            try:
                addr = str(x["hash"]).lower()
                bal = int(x["coin_balance"]) / 1e18
                is_contract = x["is_contract"]
            except (KeyError, TypeError, ValueError, OverflowError):
                return [], None
            if (not re.fullmatch(r'0x[0-9a-f]{40}', addr) or addr in seen or bal <= 0
                    or not isinstance(is_contract, bool) or (accounts and bal > accounts[-1][2])):
                return [], None
            seen.add(addr)
            accounts.append((str(x.get("name") or ""), is_contract, bal))
        params = d.get("next_page_params") or {}
        if not isinstance(params, dict) or not params or len(accounts) >= 100:
            break
        time.sleep(0.3)
    return accounts, supply


def fetch_whale_concentration():
    """前 100 地址中，剔除非持有者合约后的持仓占总供应比例。"""
    log("抓取鲸鱼地址集中度 (Blockscout)...")
    accounts, supply = fetch_blockscout_top_accounts()
    if len(accounts) < 100 or not supply or not math.isfinite(supply) or supply <= 0:
        log(f"  ⚠️ 只取到 {len(accounts)} 个地址（需要 100）或总供应量无效")
        return None
    holders = [bal for name, is_contract, bal in accounts[:100] if not is_contract or WALLET_CONTRACT.search(name)]
    pct = round(sum(holders) / supply * 100, 2)
    if not 0 < pct < 100:
        return None
    log(f"  ✅ 前100地址占比（剔除 {100 - len(holders)} 个非持有者合约）: {pct}%")
    return pct


ETHERSCAN_ACCOUNTS = 'https://etherscan.io/accounts?ps=100'
BEACON_DEPOSIT = '0x00000000219ab540356cbb839cbe05303d7705fa'


class _AccountTable(HTMLParser):
    """Read the rank, address, type hints and supply share from Etherscan's accounts table."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.in_body = self.in_cell = False
        self.cells, self.address, self.title, self.contract = [], '', '', False

    def handle_starttag(self, tag, attrs):
        if tag == 'tbody':
            self.in_body = True
        elif self.in_body and tag == 'tr':
            self.cells, self.address, self.title, self.contract = [], '', '', False
        elif self.in_body and tag == 'td':
            self.in_cell = True
            self.cells.append('')
        elif self.in_cell and len(self.cells) == 2:
            attr = dict(attrs)
            title = attr.get('title') or ''
            if tag == 'a' and (attr.get('href') or '').startswith('/address/'):
                self.address = attr['href'].split('/')[-1].lower()
                self.title = title
                # Proxies with a brand icon often lack the separate contract icon.
                self.contract |= title.startswith('Proxy:')
            self.contract |= title == 'Contract'

    def handle_data(self, data):
        if self.in_cell:
            self.cells[-1] += data

    def handle_endtag(self, tag):
        if tag == 'td':
            self.in_cell = False
        elif tag == 'tr' and self.in_body:
            self.rows.append((self.cells, self.address, self.title, self.contract))
        elif tag == 'tbody':
            self.in_body = False


def etherscan_concentration(page):
    """Etherscan already publishes each address's percentage of supply."""
    if not page:
        return None
    parser = _AccountTable()
    parser.feed(page)
    parser.close()
    if len(parser.rows) != 100:
        return None
    seen, shares, previous = set(), [], 100
    for rank, (cells, address, title, contract) in enumerate(parser.rows, 1):
        if (len(cells) < 5 or cells[0].strip() != str(rank) or address in seen
                or not re.fullmatch(r'0x[0-9a-f]{40}', address)):
            return None
        # If contract markup disappears, never count the deposit contract as a whale.
        if rank == 1 and (address != BEACON_DEPOSIT or not contract):
            return None
        seen.add(address)
        raw = cells[4].strip()
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?%', raw):
            return None
        share = float(raw[:-1])
        if not 0 < share <= previous:
            return None
        previous = share
        if not contract or WALLET_CONTRACT.search(cells[2] + ' ' + title):
            shares.append(share)
    pct = round(math.fsum(shares), 2)
    return pct if 0 < pct < 100 else None


ROUTESCAN_TOP = 'https://api.routescan.io/v2/network/mainnet/evm/1/addresses?sort=balance,desc&limit=100'
# Routescan lacks wallet tags. Retain known contract wallets only if ranked
# by today's live balances. Labels checked against Etherscan and proxy code.
WALLET_ADDRESSES = {
    '0x3bfc20f0b9afcace800d73d2191166ff16540258',  # Polkadot MultiSig
    '0x376c3e5547c68bc26240d8dcc6729fff665a4448',  # Iconomi MultiSig
    '0xafcd96e580138cfa2332c632e66308eacd45c5da',  # Gemini cold wallet
    '0x220866b1a2219f40e72f5c628b65d54268ca3a9d',  # Safe 1.1.1
}
# Minimal proxy to the verified WalletSimple multisig implementation.
WALLET_SIMPLE = '0x363d3d373d3d3d363d73e5dcdc13b628c2df813db1080367e929c1507ca05af43d82803e903d91602b57fd5bf3'


def account_codes(addresses):
    """Check the entire ranking on Ethereum. RPC batch replies can be unordered."""
    codes = {}
    for start in range(0, len(addresses), 25):
        batch = [{'jsonrpc': '2.0', 'id': i, 'method': 'eth_getCode', 'params': [addr, 'latest']}
                 for i, addr in enumerate(addresses[start:start + 25], start)]
        req = urllib.request.Request(ETH_RPC, data=json.dumps(batch).encode(),
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                replies = json.load(response)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            log(f'  ETH 地址类型查询失败: {exc}')
            return None
        if not isinstance(replies, list) or len(replies) != len(batch):
            return None
        for reply in replies:
            if not isinstance(reply, dict) or 'error' in reply:
                return None
            idx, code = reply.get('id'), reply.get('result')
            if (type(idx) is not int or not start <= idx < start + len(batch) or idx in codes
                    or not isinstance(code, str) or not re.fullmatch('0x(?:[a-fA-F0-9]{2})*', code)):
                return None
            codes[idx] = code.lower()
    return [codes[i] for i in range(len(addresses))]


def routescan_concentration(supply):
    """Use live ETH balances in wei, RPC contract types and this run's CoinGecko supply."""
    if not isinstance(supply, (int, float)) or not 100_000_000 < supply < 200_000_000:
        return None
    data = safe_json(http_get(ROUTESCAN_TOP, timeout=25))
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != 100:
        return None
    balances = {}
    previous = None
    for row in rows:
        if not isinstance(row, dict) or row.get('chainId') != '1':
            return None
        addr, raw = str(row.get('address')).lower(), str(row.get('balance'))
        if (not re.fullmatch('0x[0-9a-f]{40}', addr) or addr in balances
                or not re.fullmatch('[1-9][0-9]{0,29}', raw)):
            return None
        balance = int(raw)
        if previous is not None and balance > previous:
            return None
        balances[addr] = previous = balance
    if next(iter(balances)) != BEACON_DEPOSIT:
        return None
    codes = account_codes(list(balances))
    if not codes or codes[0] == '0x':
        return None
    holders = [bal for (addr, bal), code in zip(balances.items(), codes)
               if code in ('0x', WALLET_SIMPLE) or addr in WALLET_ADDRESSES
               or re.fullmatch('0xef0100[0-9a-f]{40}', code)]  # EIP-7702 delegated account
    pct = round(sum(holders) / 10**18 / supply * 100, 2)
    if 0 < pct < 100:
        log(f'  ✅ Routescan 前100地址占比: {pct}% (RPC 核验 {len(codes)} 个地址，计入 {len(holders)} 个)')
        return pct
    return None


def whale_observation(supply=None):
    value = fetch_whale_concentration()
    if value is not None:
        return value, 'Blockscout'
    value = routescan_concentration(supply)
    if value is not None:
        return value, 'Routescan'
    log('  尝试 Etherscan 前 100 地址公开榜单')
    page = http_get(ETHERSCAN_ACCOUNTS, headers={'Accept': 'text/html'}, timeout=25)
    value = etherscan_concentration(page)
    if value is None:
        log('  ⚠️ Etherscan 无完整可验证榜单，未获得新值')
        return None, None
    log(f'  ✅ Etherscan 前100地址占比（剔除非持有者合约）: {value}%')
    return value, 'Etherscan'


# ============================================================
# 4. ETH 销毁速率 - 公共节点 eth_feeHistory
# ============================================================
def fetch_burn_rate(blocks=7200, chunk=1024):
    """最近约 24 小时（7200 个区块）的基础费销毁量。

    每个区块销毁 = baseFeePerGas × gasUsed，gasUsed = gasUsedRatio × gasLimit。
    gasLimit 取最新区块的值（一天内基本不变）。不含 blob 费用的销毁，那部分量级很小。
    """
    log("计算 ETH 销毁速率 (公共节点 eth_feeHistory)...")
    latest = rpc("eth_getBlockByNumber", ["latest", False])
    if not latest:
        return None
    gas_limit = int(latest["gasLimit"], 16)
    newest = int(latest["number"], 16)
    burned_wei, counted = 0, 0
    while counted < blocks:
        n = min(chunk, blocks - counted)
        h = rpc("eth_feeHistory", [hex(n), hex(newest - counted), []])
        if not h or not h.get("gasUsedRatio"):
            log("  ⚠️ eth_feeHistory 中途失败，本项置空")
            return None
        # baseFeePerGas 比 gasUsedRatio 多一项（下一个区块的预估），按区块一一对应
        for base_fee, ratio in zip(h["baseFeePerGas"], h["gasUsedRatio"]):
            burned_wei += int(base_fee, 16) * ratio * gas_limit
        counted += len(h["gasUsedRatio"])
        time.sleep(0.3)
    daily = burned_wei / 1e18 * (7200 / counted)
    log(f"  ✅ 最近 {counted} 个区块销毁约 {daily:,.1f} ETH/天")
    return round(daily, 1)


# ============================================================
# 5. 质押总量 - validatorqueue.com
# ============================================================
STAKING_RECORD = re.compile(
    r'\{"date": "(\d{4}-\d{2}-\d{2})"[^{}]*?"staked_amount": ([\d.]+), "staked_percent": ([\d.]+)')


def parse_staking_records(html):
    """validatorqueue.com 页面内嵌的逐日记录 -> [(date, staked_eth, staked_pct)]，按日期排序。"""
    return sorted((d, float(a), float(p)) for d, a, p in STAKING_RECORD.findall(html or ""))


def fetch_staking():
    log("抓取质押总量 (validatorqueue.com)...")
    records = parse_staking_records(http_get("https://www.validatorqueue.com/", headers={"Accept": "text/html"}, timeout=30))
    if not records:
        log("  ⚠️ 页面里没有找到质押记录，本项置空")
        return None
    as_of, staked, pct = records[-1]
    if not (0 < pct < 100):
        log(f"  ⚠️ 质押占比 {pct} 不合理，本项置空")
        return None
    log(f"  ✅ 质押 {staked:,.0f} ETH，占供应 {pct}% (数据日期: {as_of})")
    return {"total_staked": round(staked), "staked_pct": pct, "as_of": as_of}


def fetch_staking_concentration(total_staked, eth_price):
    """前 5 大流动质押服务商占总质押的比例（DefiLlama Liquid Staking 分类）。

    只用 Liquid Staking 分类：Restaking（EigenLayer 等）会把已质押的 ETH 重复计算，
    DVT/基础设施（SSV）不直接持有 ETH。DefiLlama 给的是美元 TVL，按现价折回 ETH 枚数。
    这是「流动质押服务商」集中度，是全体验证者集中度的下界，不含 CEX 直接质押和独立验证者。
    """
    if not total_staked or not eth_price or eth_price <= 0:
        return None
    data = safe_json(http_get("https://api.llama.fi/protocols", timeout=60))
    if not data:
        return None
    providers = []
    for p in data:
        if p.get("category") != "Liquid Staking" or "Ethereum" not in (p.get("chains") or []):
            continue
        usd = (p.get("chainTvls") or {}).get("Ethereum")
        if isinstance(usd, (int, float)) and usd > 0:
            providers.append((p.get("name", "?"), usd / eth_price))
    if len(providers) < 5:
        return None
    providers.sort(key=lambda x: -x[1])
    top5 = providers[:5]
    pct = round(sum(e for _, e in top5) / total_staked * 100, 1)
    if not (0 < pct <= 100):
        return None
    leader_name, leader_eth = top5[0]
    log(f"  ✅ 前5质押服务商集中度: {pct}%（{leader_name} {leader_eth/total_staked*100:.1f}%）")
    return {
        "top5_pct": pct,
        "leaders": [{"name": n, "pct": round(e / total_staked * 100, 1)} for n, e in top5],
    }


def daily_issuance(total_staked):
    """共识层每日新增发行（理想参与率）：年发行 ≈ 166.3 × √质押ETH。43.7M 质押时约 3,000 ETH/天。"""
    return 166.3 * math.sqrt(total_staked) / 365


# ============================================================
# 6. 稳定币市值与 30 日变化 - DefiLlama
# ============================================================
def stablecoin_change(points, days=30):
    """[(date, 十亿美元)] -> (最新值, 相对 days 天前的变化 %, 最新日期)。"""
    points = sorted(points)
    if not points:
        return None, None, None
    last_day, last = points[-1]
    base = [v for d, v in points if d <= last_day - timedelta(days=days)]
    change = round((last / base[-1] - 1) * 100, 2) if base and base[-1] > 0 else None
    return round(last, 2), change, last_day.isoformat()


def fetch_stablecoin():
    log("抓取 ETH 链上稳定币市值与 30 日变化 (DefiLlama)...")
    rows = safe_json(http_get("https://stablecoins.llama.fi/stablecoincharts/Ethereum", timeout=40)) or []
    points = []
    for r in rows:
        try:
            points.append((datetime.fromtimestamp(int(r["date"]), timezone.utc).date(),
                           float(r["totalCirculatingUSD"]["peggedUSD"]) / 1e9))
        except (KeyError, TypeError, ValueError):
            pass
    total_b, change, as_of = stablecoin_change(points)
    if total_b is None:
        return {}
    log(f"  ✅ ETH链稳定币: ${total_b:.1f}B，30日 {change:+.2f}% (数据日期: {as_of})" if change is not None else f"  ✅ ETH链稳定币: ${total_b:.1f}B")
    return {"stablecoin_mcap_b": total_b, "stablecoin_change_30d": change, "as_of": as_of}


# ============================================================
# 沿用旧值
# ============================================================
def load_previous():
    try:
        with open(DATA_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def carry_forward(previous, field, today):
    """抓取失败时沿用上次的值，前提是它有日期且不超过 CARRY_FORWARD_DAYS 天。返回 (值, 日期)。"""
    value, as_of = previous.get(field), (previous.get("as_of") or {}).get(field)
    if value is None or not as_of:
        return None, None
    try:
        age = (today - date.fromisoformat(as_of)).days
    except ValueError:
        return None, None
    if age > CARRY_FORWARD_DAYS:
        return None, None
    log(f"  ↺ {field} 沿用 {as_of} 的值")
    return value, as_of


# ============================================================
# MAIN
# ============================================================
def main():
    log("=" * 60)
    log("ETH 链上数据抓取开始")

    previous = load_previous()
    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()
    timestamp_cn = (now_utc + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M GMT+8')

    result = {
        'timestamp': now_utc.isoformat(),
        'timestamp_cn': timestamp_cn,
    }
    as_of = {}

    cg = fetch_coingecko()
    result['price_usd'] = cg.get('price_usd')
    result['price_change_24h'] = cg.get('price_change_24h')
    result['market_cap'] = cg.get('market_cap')
    result['circulating_supply'] = cg.get('circulating_supply')

    addr = fetch_coinmetrics_addresses()
    result['holder_count'] = addr.get('holder_count')
    result['active_addr_7d'] = addr.get('active_addr_7d')
    for f in ('holder_count', 'active_addr_7d'):
        if result[f] is not None:
            as_of[f] = addr['as_of']

    result['whale_top100_pct'], result['whale_top100_source'] = whale_observation(result['circulating_supply'])
    if result['whale_top100_pct'] is not None:
        as_of['whale_top100_pct'] = today.isoformat()

    result['burn_rate_daily'] = fetch_burn_rate()
    if result['burn_rate_daily'] is not None:
        as_of['burn_rate_daily'] = today.isoformat()

    sc = fetch_stablecoin()
    result['stablecoin_mcap_b'] = sc.get('stablecoin_mcap_b')
    result['stablecoin_change_30d'] = sc.get('stablecoin_change_30d')
    for f in ('stablecoin_mcap_b', 'stablecoin_change_30d'):
        if result[f] is not None:
            as_of[f] = sc['as_of']

    staking = fetch_staking() or {}
    result['staked_pct'] = staking.get('staked_pct')
    result['total_staked'] = staking.get('total_staked')
    for f in ('staked_pct', 'total_staked'):
        if result[f] is not None:
            as_of[f] = staking['as_of']

    conc = fetch_staking_concentration(result.get('total_staked'), result.get('price_usd'))
    result['stake_conc_top5'] = conc['top5_pct'] if conc else None
    result['stake_conc_leaders'] = conc['leaders'] if conc else None
    if conc:
        as_of['stake_conc_top5'] = today.isoformat()

    for f in ('holder_count', 'active_addr_7d', 'whale_top100_pct', 'burn_rate_daily', 'staked_pct', 'total_staked',
              'stablecoin_mcap_b', 'stablecoin_change_30d'):
        if result[f] is None:
            result[f], as_of[f] = carry_forward(previous, f, today)
            if as_of[f] is None:
                del as_of[f]
            elif f == 'whale_top100_pct':
                result['whale_top100_source'] = previous.get('whale_top100_source') or 'Blockscout'
    if result.get('stake_conc_top5') is None:
        result['stake_conc_top5'], as_of['stake_conc_top5'] = carry_forward(previous, 'stake_conc_top5', today)
        if as_of.get('stake_conc_top5') is None:
            as_of.pop('stake_conc_top5', None)
        else:
            result['stake_conc_leaders'] = previous.get('stake_conc_leaders')

    # 销毁/增发比：Dencun 之后主网一天只烧十几到几百 ETH，绝对量的老门槛（≥5000/天满分）已失去意义
    result['issuance_daily'] = round(daily_issuance(result['total_staked'])) if result.get('total_staked') else None
    result['burn_issuance_pct'] = (round(result['burn_rate_daily'] / result['issuance_daily'] * 100, 2)
                                   if result['burn_rate_daily'] is not None and result['issuance_daily'] else None)

    # 长期持有占比、持仓分层：目前没有免费且可靠的来源，置空不编造
    result['lth_pct'] = None
    result['distribution'] = None
    result['as_of'] = as_of

    with open(DATA_FILE, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    log(f"✅ 写入 {DATA_FILE}")
    log("=" * 60)
    return result


if __name__ == '__main__':
    main()
