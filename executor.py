import os
import time
import threading

import requests

import logger
from config import CLOB_URL, PAPER_TRADING, SLIPPAGE_TOLERANCE

_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}

_MAX_RETRIES  = 3
_RETRY_DELAYS = (0.0, 0.5, 1.5)  # segundos antes de cada tentativa

# Strings que indicam erro não-recuperável (não tenta de novo)
_ABORT_KEYWORDS = ("slippage", "insufficient", "balance", "funds", "saldo")

# ── Singleton do ClobClient ───────────────────────────────────────────────────
_clob_instance = None
_clob_lock     = threading.Lock()

_AUTH_ERRORS = ("unauthorized", "401", "forbidden", "403", "invalid api key",
                "authentication", "auth", "credential")


def get_clob():
    """Retorna a instância singleton do ClobClient, inicializando uma vez.
    Se ocorrer erro de autenticação, reseta e reinicializa automaticamente.
    Thread-safe via _clob_lock.
    """
    global _clob_instance

    with _clob_lock:
        if _clob_instance is not None:
            return _clob_instance

        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.constants import POLYGON

            client = ClobClient(
                host=CLOB_URL,
                key=os.getenv("POLYGON_PRIVATE_KEY"),
                chain_id=POLYGON,
                signature_type=0,
                funder=os.getenv("POLYGON_WALLET_ADDRESS"),
            )
            client.set_api_creds(client.create_or_derive_api_creds())
            _clob_instance = client
            logger.info("ClobClient inicializado (singleton)")
            return _clob_instance

        except Exception as e:
            logger.error(f"get_clob: falha ao inicializar ClobClient: {e}")
            _clob_instance = None
            raise


def _reset_clob():
    """Reseta o singleton para forçar reinicialização na próxima chamada."""
    global _clob_instance
    with _clob_lock:
        _clob_instance = None
    logger.info("ClobClient resetado — será reinicializado na próxima ordem")


def get_current_price(token_id: str) -> float | None:
    if not token_id:
        return None
    try:
        resp = requests.get(
            f"{CLOB_URL}/midpoint",
            params={"token_id": token_id},
            headers=_HEADERS,
            timeout=3,
        )
        resp.raise_for_status()
        data = resp.json()
        mid  = data.get("mid") or data.get("price") or data.get("midpoint")
        return float(mid) if mid is not None else None
    except Exception as e:
        logger.error(f"get_current_price({token_id[:12]}): {e}")
        return None


def execute(market: dict, outcome: str, size_usdc: float, whale_price: float) -> dict | None:
    start_ts = time.time()
    token_id = market.get("tokenYes") if outcome == "YES" else market.get("tokenNo")

    for attempt in range(_MAX_RETRIES):
        delay = _RETRY_DELAYS[attempt]
        if delay > 0:
            logger.info(f"Retry {attempt + 1}/{_MAX_RETRIES} em {delay:.1f}s...")
            time.sleep(delay)

        try:
            current_price = get_current_price(token_id) if token_id else None
            if current_price is not None:
                slippage = abs(current_price - whale_price)
                if slippage > SLIPPAGE_TOLERANCE:
                    logger.skip(
                        f"[tentativa {attempt + 1}] Slippage {slippage * 100:.2f}pp "
                        f"> tolerância {SLIPPAGE_TOLERANCE * 100:.2f}pp — abortando"
                    )
                    return None  # slippage não melhora com retry
                entry_price = current_price
            else:
                entry_price = whale_price

            elapsed_ms = (time.time() - start_ts) * 1000

            # ── PAPER ────────────────────────────────────────────────────────
            if PAPER_TRADING:
                return {
                    "paper":      True,
                    "outcome":    outcome,
                    "size_usdc":  size_usdc,
                    "price":      entry_price,
                    "token_id":   token_id or "",
                    "elapsed_ms": elapsed_ms,
                    "tx_hash":    "paper-trade",
                    "status":     "matched",
                }

            # ── LIVE ─────────────────────────────────────────────────────────
            from py_clob_client.clob_types import MarketOrderArgs, OrderType

            clob   = get_clob()
            signed = clob.create_market_order(MarketOrderArgs(token_id=token_id, amount=size_usdc))
            resp   = clob.post_order(signed, OrderType.FOK)

            elapsed_ms = (time.time() - start_ts) * 1000
            result = {
                "paper":      False,
                "outcome":    outcome,
                "size_usdc":  size_usdc,
                "price":      entry_price,
                "token_id":   token_id or "",
                "elapsed_ms": elapsed_ms,
                "tx_hash":    getattr(resp, "transactionHash", "") or str(resp),
                "status":     getattr(resp, "status", "submitted"),
            }
            logger.trade(f"Ordem enviada em {elapsed_ms:.0f}ms | hash={result['tx_hash'][:18]}")
            return result

        except Exception as e:
            elapsed_ms = (time.time() - start_ts) * 1000
            err_lower  = str(e).lower()
            logger.error(f"executor.execute [tentativa {attempt + 1}/{_MAX_RETRIES}]: {e} ({elapsed_ms:.0f}ms)")

            if any(k in err_lower for k in _AUTH_ERRORS):
                logger.error("Erro de autenticação — resetando ClobClient")
                _reset_clob()

            if any(k in err_lower for k in _ABORT_KEYWORDS):
                logger.error("Erro não recuperável — abortando sem retry")
                return None

    logger.error(f"execute: todas as {_MAX_RETRIES} tentativas falharam")
    return None


def execute_sell(token_id: str, size_usdc: float, paper: bool = True) -> dict | None:
    """Vende posição aberta — usado pelo monitor de stop loss / take profit."""
    start_ts = time.time()

    if not token_id:
        logger.error("execute_sell: token_id vazio")
        return None

    try:
        current_price = get_current_price(token_id)
        exit_price    = current_price or 0.5
        elapsed_ms    = (time.time() - start_ts) * 1000

        if paper:
            return {
                "paper":      True,
                "size_usdc":  size_usdc,
                "price":      exit_price,
                "token_id":   token_id,
                "elapsed_ms": elapsed_ms,
                "tx_hash":    "paper-sell",
                "status":     "matched",
            }

        # LIVE sell
        from py_clob_client.clob_types import MarketOrderArgs, OrderType
        from py_clob_client.order_builder.constants import SELL

        try:
            clob = get_clob()
        except Exception:
            logger.error("execute_sell: ClobClient indisponível")
            return None

        signed = clob.create_market_order(
            MarketOrderArgs(token_id=token_id, amount=size_usdc, side=SELL)
        )
        resp   = clob.post_order(signed, OrderType.FOK)

        elapsed_ms = (time.time() - start_ts) * 1000
        result = {
            "paper":      False,
            "size_usdc":  size_usdc,
            "price":      exit_price,
            "token_id":   token_id,
            "elapsed_ms": elapsed_ms,
            "tx_hash":    getattr(resp, "transactionHash", "") or str(resp),
            "status":     getattr(resp, "status", "submitted"),
        }
        logger.trade(f"Sell executado em {elapsed_ms:.0f}ms | hash={result['tx_hash'][:18]}")
        return result

    except Exception as e:
        elapsed_ms = (time.time() - start_ts) * 1000
        err_lower  = str(e).lower()
        logger.error(f"execute_sell: {e} ({elapsed_ms:.0f}ms)")
        if any(k in err_lower for k in _AUTH_ERRORS):
            _reset_clob()
        return None
