"""Crypto wallets, watch-only: a public address in, balances and rupee prices out.

Kosh only ever sees the address. Nothing here signs, sends or holds keys. Balances come from free public
endpoints (publicnode RPCs for Ethereum-style networks, mempool.space for Bitcoin, Solana's public RPC);
prices from CoinGecko's free API, in rupees. Only coins and tokens in the lists below are counted, so the
spam tokens people get airdropped never inflate a total.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

from .db import db

log = logging.getLogger("kosh.crypto")
UA = "Kosh/1.0 (portfolio tracker)"


class WalletError(Exception):
    """A message that is safe to show the person."""


# ---------------- what we look for ----------------
@dataclass(frozen=True)
class Token:
    symbol: str
    name: str
    coin: str  # CoinGecko id
    decimals: int
    contract: str | None = None  # None = the network's own coin


@dataclass(frozen=True)
class Network:
    key: str
    name: str
    rpc: str
    native: Token
    tokens: tuple[Token, ...] = field(default_factory=tuple)


ETH = Token("ETH", "Ether", "ethereum", 18)
USDC, USDT, DAI = "usd-coin", "tether", "dai"

EVM: tuple[Network, ...] = (
    Network("ethereum", "Ethereum", "https://ethereum-rpc.publicnode.com", ETH, (
        Token("USDT", "Tether", USDT, 6, "0xdAC17F958D2ee523a2206206994597C13D831ec7"),
        Token("USDC", "USD Coin", USDC, 6, "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"),
        Token("DAI", "Dai", DAI, 18, "0x6B175474E89094C44Da98b954EedeAC495271d0F"),
        Token("WETH", "Wrapped Ether", "weth", 18, "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"),
        Token("cbBTC", "Coinbase Wrapped BTC", "coinbase-wrapped-btc", 8, "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"),
        Token("stETH", "Lido Staked Ether", "staked-ether", 18, "0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84"),
        Token("LINK", "Chainlink", "chainlink", 18, "0x514910771AF9Ca656af840dff83E8264EcF986CA"),
        Token("UNI", "Uniswap", "uniswap", 18, "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984"),
        Token("SHIB", "Shiba Inu", "shiba-inu", 18, "0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE"),
        Token("PEPE", "Pepe", "pepe", 18, "0x6982508145454Ce325dDbE47a25d4ec3d2311933"),
        Token("POL", "Polygon", "polygon-ecosystem-token", 18, "0x455e53CBB86018Ac2B8092FdCd39d8444aFFC3F6"),
    )),
    Network("polygon", "Polygon", "https://polygon-bor-rpc.publicnode.com", Token("POL", "Polygon", "polygon-ecosystem-token", 18), (
        Token("USDC", "USD Coin", USDC, 6, "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"),
        Token("USDC.e", "Bridged USD Coin", USDC, 6, "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"),
        Token("USDT", "Tether", USDT, 6, "0xc2132D05D31c914a87C6611C10748AEb04B58e8F"),
        Token("DAI", "Dai", DAI, 18, "0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063"),
        Token("WETH", "Wrapped Ether", "weth", 18, "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x1BFD67037B42Cf73acF2047067bd4F2C47D9BfD6"),
    )),
    Network("bsc", "BNB Chain", "https://bsc-rpc.publicnode.com", Token("BNB", "BNB", "binancecoin", 18), (
        Token("USDT", "Tether", USDT, 18, "0x55d398326f99059fF775485246999027B3197955"),
        Token("USDC", "USD Coin", USDC, 18, "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d"),
        Token("ETH", "Ether", "ethereum", 18, "0x2170Ed0880ac9A755fd29B2688956BD959F933F8"),
        Token("BTCB", "Bitcoin (BNB Chain)", "bitcoin", 18, "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c"),
        # WBTC's own LayerZero token (same address on several chains); this is what MetaMask lists as "Wrapped Bitcoin" on BNB Chain
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x0555E30da8f98308EdB960aa94C0Db47230d2B9c"),
        Token("CAKE", "PancakeSwap", "pancakeswap-token", 18, "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82"),
    )),
    Network("arbitrum", "Arbitrum", "https://arbitrum-one-rpc.publicnode.com", ETH, (
        Token("USDC", "USD Coin", USDC, 6, "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"),
        Token("USDT", "Tether", USDT, 6, "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"),
        Token("ARB", "Arbitrum", "arbitrum", 18, "0x912CE59144191C1204E64559FE8253a0e49E6548"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f"),
        Token("cbBTC", "Coinbase Wrapped BTC", "coinbase-wrapped-btc", 8, "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"),
    )),
    Network("base", "Base", "https://base-rpc.publicnode.com", ETH, (
        Token("USDC", "USD Coin", USDC, 6, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"),
        Token("USDT", "Tether", USDT, 6, "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"),
        Token("cbBTC", "Coinbase Wrapped BTC", "coinbase-wrapped-btc", 8, "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x0555E30da8f98308EdB960aa94C0Db47230d2B9c"),
        Token("WETH", "Wrapped Ether", "weth", 18, "0x4200000000000000000000000000000000000006"),
    )),
    Network("optimism", "Optimism", "https://optimism-rpc.publicnode.com", ETH, (
        Token("USDC", "USD Coin", USDC, 6, "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85"),
        Token("USDT", "Tether", USDT, 6, "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58"),
        Token("OP", "Optimism", "optimism", 18, "0x4200000000000000000000000000000000000042"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x68f180fcCe6836688e9084f035309E29Bf0A2095"),
        Token("WETH", "Wrapped Ether", "weth", 18, "0x4200000000000000000000000000000000000006"),
    )),
    # MetaMask's own network
    Network("linea", "Linea", "https://linea-rpc.publicnode.com", ETH, (
        Token("USDC", "USD Coin", USDC, 6, "0x176211869cA2b568f2A7D4EE941E073a821EE1ff"),
        Token("USDT", "Tether", USDT, 6, "0xA219439258ca9da29E9Cc4cE5596924745e12B93"),
        Token("WBTC", "Wrapped Bitcoin", "wrapped-bitcoin", 8, "0x3aAB2285ddcDdaD8edf438C1bAB47e1a9D05a9b4"),
        Token("WETH", "Wrapped Ether", "weth", 18, "0xe5D7C2a44FfDDf6b295A15c148167daaAf5Cf34f"),
    )),
    Network("avalanche", "Avalanche", "https://avalanche-c-chain-rpc.publicnode.com", Token("AVAX", "Avalanche", "avalanche-2", 18), (
        Token("USDC", "USD Coin", USDC, 6, "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E"),
        Token("USDT", "Tether", USDT, 6, "0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7"),
        Token("WBTC.e", "Wrapped Bitcoin (Avalanche)", "wrapped-bitcoin", 8, "0x50b7545627a5162F82A992c33b87aDc75187B218"),
        Token("BTC.b", "Bitcoin (Avalanche)", "bitcoin", 8, "0x152b9d0FdC40C096757F570A51E494bd4b943E50"),
    )),
)

BTC = Token("BTC", "Bitcoin", "bitcoin", 8)
SOL = Token("SOL", "Solana", "solana", 9)
SOL_RPC = "https://api.mainnet-beta.solana.com"
SPL_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SPL: dict[str, Token] = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": Token("USDC", "USD Coin", USDC, 6),
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": Token("USDT", "Tether", USDT, 6),
    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN": Token("JUP", "Jupiter", "jupiter-exchange-solana", 6),
    "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263": Token("BONK", "Bonk", "bonk", 5),
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn": Token("JitoSOL", "Jito Staked SOL", "jito-staked-sol", 9),
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So": Token("mSOL", "Marinade Staked SOL", "msol", 9),
}

FAMILY_NAME = {"evm": "Ethereum & EVM networks", "btc": "Bitcoin", "sol": "Solana"}


# ---------------- addresses ----------------
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(s: str) -> bytes | None:
    n = 0
    for ch in s:
        i = _B58.find(ch)
        if i < 0:
            return None
        n = n * 58 + i
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def _btc_base58_ok(s: str) -> bool:
    raw = _b58decode(s)
    return bool(raw) and len(raw) == 25 and hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4] == raw[-4:] and raw[0] in (0, 5)


def classify(address: str) -> tuple[str, str]:
    """('evm' | 'btc' | 'sol', normalised address). Raises WalletError for anything else."""
    a = (address or "").strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", a):
        return "evm", a.lower()
    if re.fullmatch(r"(bc1|BC1)[02-9ac-hj-np-zAC-HJ-NP-Z]{11,71}", a):
        return "btc", a.lower()
    if re.fullmatch(r"[13][1-9A-HJ-NP-Za-km-z]{25,34}", a) and _btc_base58_ok(a):
        return "btc", a
    if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", a) and len(_b58decode(a) or b"") == 32:
        return "sol", a
    if a.endswith(".eth"):
        raise WalletError("Paste the wallet's 0x… address rather than its .eth name. MetaMask shows it under your account name.")
    if re.search(r"\b(\w+\s+){11,23}\w+\b", a):
        raise WalletError("That looks like a recovery phrase. Never share it with anyone, Kosh included. Kosh only needs the public address.")
    raise WalletError("That isn't a wallet address Kosh can read. Use an Ethereum-style 0x… address, a Bitcoin address or a Solana address.")


def short(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}" if len(address) > 12 else address


def key_for(family: str, address: str) -> str:
    return hashlib.sha1(f"wallet|{family}|{address}".encode()).hexdigest()[:16]


# ---------------- balances ----------------
def _amount(raw: int, decimals: int) -> float:
    return raw / (10**decimals)


async def _evm_network(client: httpx.AsyncClient, net: Network, address: str) -> list[tuple[Token, float]]:
    """One JSON-RPC batch per network: the coin balance plus balanceOf() for each listed token."""
    padded = address[2:].rjust(64, "0")
    calls = [{"jsonrpc": "2.0", "id": 0, "method": "eth_getBalance", "params": [address, "latest"]}]
    for i, t in enumerate(net.tokens, start=1):
        calls.append({"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": t.contract, "data": "0x70a08231" + padded}, "latest"]})
    r = await client.post(net.rpc, json=calls)
    r.raise_for_status()
    replies = {x.get("id"): x for x in r.json()}
    if 0 not in replies or "result" not in replies[0]:
        raise WalletError(f"{net.name} didn't answer")
    out = []
    for i, t in enumerate((net.native, *net.tokens)):
        res = (replies.get(i) or {}).get("result")
        if not res or res == "0x":
            continue
        qty = _amount(int(res, 16), t.decimals)
        if qty > 0:
            out.append((t, qty))
    return out


async def _btc(client: httpx.AsyncClient, address: str) -> list[tuple[Token, float]]:
    r = await client.get(f"https://mempool.space/api/address/{address}")
    if r.status_code == 400:
        raise WalletError("Bitcoin doesn't recognise that address.")
    r.raise_for_status()
    d = r.json()
    sats = sum((d.get(k) or {}).get("funded_txo_sum", 0) - (d.get(k) or {}).get("spent_txo_sum", 0) for k in ("chain_stats", "mempool_stats"))
    return [(BTC, _amount(sats, 8))] if sats > 0 else []


async def _sol(client: httpx.AsyncClient, address: str) -> list[tuple[Token, float]]:
    calls = [
        {"jsonrpc": "2.0", "id": 0, "method": "getBalance", "params": [address]},
        {"jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner", "params": [address, {"programId": SPL_PROGRAM}, {"encoding": "jsonParsed"}]},
    ]
    r = await client.post(SOL_RPC, json=calls)
    r.raise_for_status()
    replies = {x.get("id"): x for x in r.json()}
    bal = ((replies.get(0) or {}).get("result") or {}).get("value")
    if bal is None:
        raise WalletError("Solana didn't answer")
    out = [(SOL, _amount(bal, 9))] if bal else []
    per_mint: dict[str, float] = {}
    for acc in ((replies.get(1) or {}).get("result") or {}).get("value") or []:
        info = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        mint = info.get("mint")
        amt = (info.get("tokenAmount") or {}).get("uiAmount") or 0
        if mint in SPL and amt:
            per_mint[mint] = per_mint.get(mint, 0) + amt
    out += [(SPL[m], q) for m, q in per_mint.items()]
    return out


def _item(t: Token, qty: float, network: str, network_name: str, wallet: dict) -> dict:
    return {
        "id": f"cr:{t.coin}:{network}:{wallet['id']}",
        "kind": "crypto",
        "coin": t.coin,
        "symbol": t.symbol,
        "name": t.name,
        "network": network,
        "network_name": network_name,
        "qty": round(qty, 10),
        "account": wallet["label"],
        "account_id": wallet["id"],
    }


async def read_wallet(wallet: dict, timeout: float = 15) -> list[dict]:
    """Live holdings for one wallet account. Raises WalletError if no network could be reached at all."""
    fam, address = wallet["family"], wallet["address"]
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": UA}) as client:
        if fam == "evm":
            res = await asyncio.gather(*(_evm_network(client, n, address) for n in EVM), return_exceptions=True)
            items, failed = [], 0
            for net, r in zip(EVM, res):
                if isinstance(r, BaseException):
                    failed += 1
                    log.warning("evm %s read failed: %s", net.key, type(r).__name__)
                    continue
                items += [_item(t, q, net.key, net.name, wallet) for t, q in r]
            if failed == len(EVM):
                raise WalletError("Kosh couldn't reach the Ethereum networks just now. Try again in a minute.")
            return items
        try:
            got = await (_btc(client, address) if fam == "btc" else _sol(client, address))
        except WalletError:
            raise
        except Exception as e:
            log.warning("%s read failed: %s", fam, type(e).__name__)
            raise WalletError(f"Kosh couldn't reach the {FAMILY_NAME[fam]} network just now. Try again in a minute.") from e
        net = "bitcoin" if fam == "btc" else "solana"
        return [_item(t, q, net, FAMILY_NAME[fam], wallet) for t, q in got]


BALANCE_TTL = 10 * 60


async def live_holdings(wallets: list[dict]) -> dict[str, list[dict]]:
    """Holdings for each wallet account, read at most every 10 minutes; the last good read if a network is down."""
    now = time.time()
    out: dict[str, list[dict]] = {}

    async def one(w: dict) -> None:
        cached = await db.crypto_balances.find_one({"_id": w["key"]})
        if cached and now - cached.get("at", 0) < BALANCE_TTL:
            items = cached["items"]
        else:
            try:
                items = await read_wallet(w, timeout=8)
                await db.crypto_balances.replace_one({"_id": w["key"]}, {"_id": w["key"], "at": now, "items": items}, upsert=True)
            except Exception:
                items = cached["items"] if cached else (w.get("holdings") or {}).get("crypto") or []
        # labels can change after the read was cached
        out[w["id"]] = [{**x, "account": w["label"], "account_id": w["id"], "id": f"cr:{x['coin']}:{x['network']}:{w['id']}"} for x in items]

    await asyncio.gather(*(one(w) for w in wallets))
    return out


# ---------------- prices ----------------
PRICE_TTL = 10 * 60
COINGECKO = "https://api.coingecko.com/api/v3/simple/price"


async def quotes(coins: list[str]) -> dict[str, dict]:
    """{coin: {"price": ₹, "change_pct": 24h %, "at": epoch}} from CoinGecko, cached 10 minutes, stale on failure."""
    coins = sorted(set(coins))
    if not coins:
        return {}
    doc = await db.meta.find_one({"_id": "crypto_px"}) or {"px": {}}
    px: dict = doc.get("px") or {}
    now = time.time()
    missing = [c for c in coins if c not in px or now - px[c].get("at", 0) > PRICE_TTL]
    if missing:
        try:
            async with httpx.AsyncClient(timeout=8, headers={"User-Agent": UA, "Accept": "application/json"}) as client:
                r = await client.get(COINGECKO, params={"ids": ",".join(missing), "vs_currencies": "inr", "include_24hr_change": "true"})
                r.raise_for_status()
                for c, v in r.json().items():
                    if v.get("inr") is not None:
                        px[c] = {"price": float(v["inr"]), "change_pct": v.get("inr_24h_change"), "at": now}
            await db.meta.update_one({"_id": "crypto_px"}, {"$set": {"px": px, "at": now}}, upsert=True)
        except Exception as e:
            log.warning("coingecko failed: %s", type(e).__name__)
    return {c: px[c] for c in coins if c in px}
