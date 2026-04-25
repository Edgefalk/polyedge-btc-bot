import json
import time
import threading
import requests
from datetime import datetime, timezone

import logger
from config import TARGET_WHALE, DATA_URL, GAMMA_URL, CLOB_URL, WS_URL, PAPER_TRADING

POLL_INTERVAL        = 4    # segundos entre polls
ERROR_BACKOFF        = 30   # espera após 3 erros consecutivos
WS_RECONNECT_DELAY   = 30   # segundos entre tentativas de reconexão WS
WS_SILENCE_THRESHOLD = 15   # segundos sem evento WS → considera inativo

TAKE_PROFIT_MULT = 1.8   # fecha ao +80% de lucro
STOP_LOSS_MULT   = 0.3   # fecha ao -70% de loss (preço caiu para 30% da entrada)

# Estado global do watcher
_last_seen_id:      str | None = None
_consecutive_errors: int       = 0
_ws_active:          bool      = False
_ws_last_event_at:   float     = 0.0

# Dedup de trades já processados (WS + polling não entram em conflito)
_recent_ids:      set[str]  = set()
_recent_ids_list: list[str] = []
_dedup_lock          = threading.Lock()
_ws_reconnect_count: int    = 0

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Accept": "application/json",
}


# ─────────────────────────── DEDUP ──────────────────────────────────────────

def _already_seen(trade_id: str) -> bool:
    """Registra o ID e retorna True se já foi processado antes."""
    if not trade_id:
        return False
    with _dedup_lock:
        if trade_id in _recent_ids:
            return True
        _recent_ids.add(trade_id)
        _recent_ids_list.append(trade_id)
        if len(_recent_ids_list) > 200:
            old = _recent_ids_list.pop(0)
            _recent_ids.discard(old)
        return False


# ─────────────────────────── POLLING ────────────────────────────────────────

def get_whale_activity() -> list[dict]:
    url    = f"{DATA_URL}/activity"
    params = {"user": TARGET_WHALE, "limit": 5}
    resp   = requests.get(url, params=params, headers=_HEADERS, timeout=8)
    resp.raise_for_status()
    raw = resp.json()

    if isinstance(raw, dict):
        items = raw.get("data", raw.get("activities", []))
    elif isinstance(raw, list):
        items = raw
    else:
        return []

    normalized = []
    for item in items:
        try:
            normalized.append({
                "id":        str(item.get("id") or item.get("transactionHash") or ""),
                "market":    str(item.get("conditionId") or item.get("market") or ""),
                "outcome":   str(item.get("outcome") or item.get("side_outcome") or "YES").upper(),
                "price":     float(item.get("price") or item.get("avgPrice") or 0),
                "size":      float(item.get("usdcSize") or item.get("size") or item.get("amount") or 0),
                "side":      str(item.get("type") or item.get("side") or "BUY").upper(),
                "timestamp": str(item.get("timestamp") or item.get("createdAt") or ""),
            })
        except Exception:
            continue
    return normalized


def detect_new_trades() -> list[dict]:
    global _last_seen_id

    trades = get_whale_activity()
    if not trades:
        return []

    if _last_seen_id is None:
        _last_seen_id = trades[0]["id"]
        return []

    new_trades = []
    for t in trades:
        if t["id"] == _last_seen_id:
            break
        new_trades.append(t)

    if new_trades:
        _last_seen_id = trades[0]["id"]

    return list(reversed(new_trades))


# ─────────────────────────── MARKET DATA ────────────────────────────────────

def _parse_market(m: dict, condition_id: str, allow_closed: bool = False) -> dict | None:
    try:
        outcome_prices = m.get("outcomePrices")
        if isinstance(outcome_prices, str):
            outcome_prices = json.loads(outcome_prices)
        yes_price = float(outcome_prices[0]) if outcome_prices else 0.5
        no_price  = float(outcome_prices[1]) if outcome_prices and len(outcome_prices) > 1 else 1 - yes_price
    except Exception:
        yes_price, no_price = 0.5, 0.5

    try:
        clob_ids = m.get("clobTokenIds") or m.get("clob_token_ids") or "[]"
        if isinstance(clob_ids, str):
            clob_ids = json.loads(clob_ids)
        token_yes = clob_ids[0] if clob_ids else ""
        token_no  = clob_ids[1] if len(clob_ids) > 1 else ""
    except Exception:
        token_yes, token_no = "", ""

    active = m.get("active", True)
    closed = m.get("closed", False)

    if not allow_closed and (not active or closed):
        return None

    winner = (
        m.get("winner") or m.get("resolution") or
        m.get("resolvedOutcome") or m.get("winnerOutcome") or ""
    )

    return {
        "id":          str(m.get("id") or ""),
        "conditionId": str(m.get("conditionId") or condition_id),
        "question":    str(m.get("question") or ""),
        "slug":        str(m.get("slug") or ""),
        "yesPrice":    yes_price,
        "noPrice":     no_price,
        "volume24h":   float(m.get("volume24hr") or m.get("volume24h") or 0),
        "liquidity":   float(m.get("liquidity") or 0),
        "endsAt":      str(m.get("endDate") or m.get("endsAt") or ""),
        "tokenYes":    token_yes,
        "tokenNo":     token_no,
        "active":      active,
        "closed":      closed,
        "tags":        m.get("tags") or [],
        "winner":      str(winner).upper(),
    }


def _fetch_market(condition_id: str, allow_closed: bool = False) -> dict | None:
    if not condition_id:
        return None
    try:
        url    = f"{GAMMA_URL}/markets"
        params = {"conditionId": condition_id}
        resp   = requests.get(url, params=params, headers=_HEADERS, timeout=8)
        resp.raise_for_status()
        data   = resp.json()

        if isinstance(data, list):
            markets = data
        elif isinstance(data, dict):
            markets = data.get("data", data.get("markets", [data]))
        else:
            return None

        if not markets:
            return None

        return _parse_market(markets[0], condition_id, allow_closed=allow_closed)
    except Exception as e:
        logger.error(f"_fetch_market({condition_id[:12]}): {e}")
        return None


def get_market_details(condition_id: str) -> dict | None:
    return _fetch_market(condition_id, allow_closed=False)


def get_price_history(condition_id: str) -> list[dict]:
    if not condition_id:
        return []
    try:
        url    = f"{CLOB_URL}/prices-history"
        params = {"market": condition_id, "interval": "1h", "fidelity": "60"}
        resp   = requests.get(url, params=params, headers=_HEADERS, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return data.get("history", [])
        if isinstance(data, list):
            return data
        return []
    except Exception:
        return []


# ─────────────────────────── FILTERS ────────────────────────────────────────

def is_btc_market(market: dict) -> bool:
    keywords = ("bitcoin", "btc", "satoshi")
    question = (market.get("question") or "").lower()
    slug     = (market.get("slug") or "").lower()
    tags_raw = market.get("tags") or []

    tags_str = ""
    for tag in tags_raw:
        if isinstance(tag, str):
            tags_str += tag.lower() + " "
        elif isinstance(tag, dict):
            tags_str += (tag.get("label") or tag.get("name") or "").lower() + " "

    combined = question + " " + slug + " " + tags_str
    return any(kw in combined for kw in keywords)


# ─────────────────────────── POSITION MONITOR ───────────────────────────────

def monitor_open_positions(portfolio: dict) -> dict:
    """
    Verifica cada posição aberta a cada 60s:
    - Mercado resolvido → fecha com WIN (1.0) ou LOSS (0.0)
    - Take profit (+80%) ou Stop loss (-70%) → fecha e executa venda
    Retorna portfolio atualizado.
    """
    positions = list(portfolio.get("open_positions", []))
    if not positions:
        return portfolio

    from executor import get_current_price, execute_sell
    from portfolio import close_position, save

    for pos in positions:
        pos_id    = pos["id"]
        token_id  = pos.get("token_id", "")
        outcome   = pos.get("outcome", "YES")
        entry     = pos.get("entry_price", 0)
        size      = pos.get("size_usdc", 0)
        market_id = pos.get("market_id", "")
        is_paper  = pos.get("paper", True)

        # Verifica se a posição ainda está aberta (pode ter sido fechada nesta iteração)
        still_open = any(p["id"] == pos_id for p in portfolio.get("open_positions", []))
        if not still_open:
            continue

        try:
            # ── 1. Verificar se o mercado foi resolvido ──────────────────────
            market_raw = _fetch_market(market_id, allow_closed=True)

            if market_raw and (market_raw.get("closed") or not market_raw.get("active")):
                winner = market_raw.get("winner", "").upper()

                if winner in ("YES", "NO"):
                    if outcome.upper() == winner:
                        exit_price = 1.0
                        reason     = "WIN mercado resolvido"
                    else:
                        exit_price = 0.0
                        reason     = "LOSS mercado resolvido"
                else:
                    exit_price = get_current_price(token_id) or 0.5
                    reason     = "mercado encerrado (sem winner)"

                shares = (size / entry) if entry > 0 else 0
                pnl    = round((exit_price - entry) * shares, 4)
                portfolio = close_position(portfolio, pos_id, exit_price)
                save(portfolio)
                logger.trade(
                    f"Auto-fechamento [{reason}] [{pos_id}] "
                    f"@ {exit_price * 100:.0f}% | PnL={pnl:+.2f} USDC"
                )
                continue

            # ── 2. Verificar Take Profit / Stop Loss ─────────────────────────
            current = get_current_price(token_id)
            if current is None or entry <= 0:
                continue

            ratio        = current / entry
            should_close = False
            close_reason = ""

            if ratio >= TAKE_PROFIT_MULT:
                should_close = True
                close_reason = f"take profit +{(ratio - 1) * 100:.0f}%"
            elif ratio <= STOP_LOSS_MULT:
                should_close = True
                close_reason = f"stop loss -{(1 - ratio) * 100:.0f}%"

            if should_close:
                if not is_paper and token_id:
                    sell_result = execute_sell(token_id, size, paper=False)
                    if sell_result:
                        current = sell_result.get("price", current)

                shares = (size / entry) if entry > 0 else 0
                pnl    = round((current - entry) * shares, 4)
                portfolio = close_position(portfolio, pos_id, current)
                save(portfolio)
                logger.trade(
                    f"Auto-fechamento [{close_reason}] [{pos_id}] "
                    f"@ {current * 100:.1f}% | PnL={pnl:+.2f} USDC"
                )

        except Exception as e:
            logger.error(f"monitor_open_positions [{pos_id}]: {e}")

    return portfolio


# ─────────────────────────── WEBSOCKET ──────────────────────────────────────

def _parse_ws_trade(data: dict) -> dict | None:
    """Tenta extrair um trade do whale a partir de um evento WS."""
    try:
        maker = (data.get("maker") or data.get("makerAddress") or "").lower()
        taker = (data.get("taker") or data.get("takerAddress") or "").lower()
        addr  = TARGET_WHALE.lower()

        if addr not in (maker, taker):
            return None

        return {
            "id":        str(data.get("id") or data.get("tradeId") or ""),
            "market":    str(
                data.get("market") or data.get("conditionId") or
                data.get("asset_id") or ""
            ),
            "outcome":   str(data.get("outcome") or "YES").upper(),
            "price":     float(data.get("price") or data.get("matchedPrice") or 0),
            "size":      float(
                data.get("size") or data.get("usdcSize") or
                data.get("amount") or 0
            ),
            "side":      "BUY" if taker == addr else "SELL",
            "timestamp": str(data.get("timestamp") or data.get("createdAt") or ""),
        }
    except Exception:
        return None


def _ws_worker(callback):
    """Thread de WebSocket — bônus de velocidade se conectar.
    Polling em start_watching() é sempre o primário e não depende deste thread.
    Logs reduzidos: só loga 1ª tentativa, conexão e desconexão — sem spam a cada 30s.
    """
    global _ws_active, _ws_last_event_at, _ws_reconnect_count

    try:
        import websocket as _ws_lib
    except ImportError:
        logger.error("websocket-client não instalado — polling continuará como único método")
        return

    while True:
        _ws_reconnect_count += 1
        # Loga apenas na 1ª tentativa para não poluir o terminal
        if _ws_reconnect_count == 1:
            logger.info(f"WebSocket iniciando em background: {WS_URL}")

        try:
            def on_open(ws):
                global _ws_active
                _ws_active = True
                logger.watch("WebSocket conectado — bônus de velocidade ativo")
                ws.send(json.dumps({
                    "type":    "subscribe",
                    "channel": "user",
                    "auth":    {"apiKey": "", "secret": "", "passphrase": ""},
                }))

            def on_message(ws, message):
                global _ws_last_event_at
                _ws_last_event_at = time.time()
                try:
                    data   = json.loads(message)
                    events = data if isinstance(data, list) else [data]
                    for event in events:
                        if not isinstance(event, dict):
                            continue
                        trade = _parse_ws_trade(event)
                        if trade and not _already_seen(trade.get("id", "")):
                            logger.watch("WebSocket: trade do whale detectado!")
                            try:
                                callback(trade)
                            except Exception as cb_err:
                                logger.error(f"WS callback: {cb_err}")
                except Exception as e:
                    logger.error(f"WS on_message parse: {e}")

            def on_error(ws, error):
                global _ws_active
                _ws_active = False
                # Só loga o erro na 1ª vez para evitar spam
                if _ws_reconnect_count <= 1:
                    logger.error(f"WebSocket erro: {error}")

            def on_close(ws, status, msg):
                global _ws_active
                was_active = _ws_active
                _ws_active = False
                if was_active:
                    logger.watch("WebSocket desconectado — polling continua como primário")

            app = _ws_lib.WebSocketApp(
                WS_URL,
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
            app.run_forever(ping_interval=30, ping_timeout=10)

        except Exception as e:
            _ws_active = False
            if _ws_reconnect_count <= 1:
                logger.error(f"WebSocket falhou: {e}")

        # Reconecta silenciosamente em background
        time.sleep(WS_RECONNECT_DELAY)


# ─────────────────────────── MAIN LOOP ──────────────────────────────────────

def start_watching(on_new_trade_callback):
    global _consecutive_errors

    # WebSocket em background — bônus se funcionar, sem bloquear nada
    threading.Thread(
        target=_ws_worker,
        args=(on_new_trade_callback,),
        daemon=True,
        name="ws-worker",
    ).start()

    logger.info(f"Watcher iniciado — polling primário a cada {POLL_INTERVAL}s")

    while True:
        # Polling é SEMPRE executado, independentemente do estado do WebSocket.
        # O dedup (_already_seen) evita processar duplicatas caso o WS também entregue.
        try:
            new_trades = detect_new_trades()
            _consecutive_errors = 0

            for trade in new_trades:
                if _already_seen(trade.get("id", "")):
                    continue
                try:
                    on_new_trade_callback(trade)
                except Exception as cb_err:
                    logger.error(f"Erro no callback: {cb_err}")

        except Exception as e:
            _consecutive_errors += 1
            logger.error(f"Erro no watcher ({_consecutive_errors}x): {e}")

            if _consecutive_errors >= 3:
                logger.error(
                    f"3 erros consecutivos — aguardando {ERROR_BACKOFF}s antes de retomar"
                )
                time.sleep(ERROR_BACKOFF)
                _consecutive_errors = 0
                continue

        time.sleep(POLL_INTERVAL)
