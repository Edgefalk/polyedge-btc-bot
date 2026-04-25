import json
import signal
import sys
import time
import threading
import uuid
from datetime import datetime, timezone

from config import (
    TARGET_WHALE, TARGET_WHALE_LABEL, PAPER_TRADING,
    MIN_CONFIDENCE, BANKROLL_USDC, DATA_URL, CLOB_URL,
)
from watcher import (
    start_watching, get_market_details, get_price_history,
    is_btc_market, monitor_open_positions,
)
from analyst import analyze
from executor import execute, get_current_price
from portfolio import (
    load, save, reset_daily_if_needed, can_trade,
    calculate_size, open_position, close_position, print_status,
)
from self_improver import (
    load_params, analyze_and_improve, should_improve, generate_daily_report,
)
import logger
import requests

# ─────────────────────────── ESTADO GLOBAL ──────────────────────────────────

portfolio       = load()
learned_params  = load_params()
execution_times: list[float] = []

_portfolio_lock      = threading.Lock()
_last_improve_check  = 0.0
_CONF_MAP            = {"low": 0, "medium": 1, "high": 2}


# ─────────────────────────── SIGNAL HANDLERS ────────────────────────────────

def handle_shutdown(sig, frame):
    logger.info("Encerrando bot...")
    with _portfolio_lock:
        print_status(portfolio)
    if execution_times:
        avg_ms = sum(execution_times) / len(execution_times)
        logger.info(f"Velocidade média de execução: {avg_ms:.0f}ms")
    sys.exit(0)


signal.signal(signal.SIGINT,  handle_shutdown)
signal.signal(signal.SIGTERM, handle_shutdown)


# ─────────────────────────── BANNER ─────────────────────────────────────────

def print_banner():
    mode        = "PAPER" if PAPER_TRADING else "LIVE"
    whale_short = TARGET_WHALE[:20] + "..."
    print(
        f"\n╔═══════════════════════════════════════════╗\n"
        f"║        POLYEDGE BTC BOT v1.1              ║\n"
        f"║   Copy Trading — Bitcoin Whale Tracker    ║\n"
        f"║                                           ║\n"
        f"║  Whale: {TARGET_WHALE_LABEL:<33}║\n"
        f"║  {whale_short:<43}║\n"
        f"║  Modo: {mode:<35}║\n"
        f"╚═══════════════════════════════════════════╝\n"
    )


# ─────────────────────────── STARTUP CHECKS ─────────────────────────────────

def startup_checks():
    """Valida conectividade, saldo e atividade recente do whale antes de iniciar."""
    _HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    ok_count = 0

    # 1. Data API
    try:
        r = requests.get(
            f"{DATA_URL}/activity",
            params={"user": TARGET_WHALE, "limit": 1},
            headers=_HEADERS,
            timeout=8,
        )
        r.raise_for_status()
        logger.info("✓ Data API conectada")
        ok_count += 1
    except Exception as e:
        logger.error(f"✗ Data API falhou: {e} — continuando mesmo assim")

    # 2. CLOB API
    try:
        r = requests.get(
            f"{CLOB_URL}/sampling-markets",
            headers=_HEADERS,
            timeout=8,
        )
        r.raise_for_status()
        logger.info("✓ CLOB API conectada")
        ok_count += 1
    except Exception as e:
        logger.error(f"✗ CLOB API falhou: {e} — continuando mesmo assim")

    # 3. Saldo (apenas LIVE mode)
    if not PAPER_TRADING:
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.constants import POLYGON
            import os

            clob = ClobClient(
                host=CLOB_URL,
                key=os.getenv("POLYGON_PRIVATE_KEY"),
                chain_id=POLYGON,
                signature_type=0,
                funder=os.getenv("POLYGON_WALLET_ADDRESS"),
            )
            clob.set_api_creds(clob.create_or_derive_api_creds())
            balance_raw = clob.get_balance()
            balance     = float(balance_raw) if balance_raw else 0.0
            min_ok      = BANKROLL_USDC * 0.5

            if balance < min_ok:
                logger.risk(
                    f"Saldo real ${balance:.2f} < 50% do bankroll configurado "
                    f"${BANKROLL_USDC:.2f} — verifique a carteira!"
                )
            else:
                logger.info(f"✓ Saldo da carteira: ${balance:.2f} USDC")
                ok_count += 1
        except Exception as e:
            logger.error(f"✗ Verificação de saldo falhou: {e}")
    else:
        logger.info("✓ Paper mode — verificação de saldo ignorada")
        ok_count += 1

    # 4. Atividade recente do whale (últimas 48h)
    try:
        r = requests.get(
            f"{DATA_URL}/activity",
            params={"user": TARGET_WHALE, "limit": 5},
            headers=_HEADERS,
            timeout=8,
        )
        r.raise_for_status()
        data  = r.json()
        items = data if isinstance(data, list) else data.get("data", data.get("activities", []))

        if items:
            last_raw = items[0]
            ts_str   = str(last_raw.get("timestamp") or last_raw.get("createdAt") or "")
            hours_ago = 9999.0
            if ts_str:
                try:
                    ts_dt     = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    hours_ago = (datetime.now(timezone.utc) - ts_dt).total_seconds() / 3600
                except Exception:
                    pass

            if hours_ago > 48:
                logger.risk(
                    f"Whale sem atividade há {hours_ago:.0f}h — pode estar inativo!"
                )
            else:
                logger.info(f"✓ Whale ativo (último trade: {hours_ago:.1f}h atrás)")
                ok_count += 1
        else:
            logger.risk("Whale sem trades registrados — verifique o endereço")
    except Exception as e:
        logger.error(f"✗ Verificação de atividade do whale falhou: {e}")

    # 5. Resumo
    print(f"\n  Startup: {ok_count}/4 verificações OK\n")


# ─────────────────────────── SELF-IMPROVE ────────────────────────────────────

def _check_self_improve():
    global _last_improve_check, learned_params

    now = time.time()
    if now - _last_improve_check < 3600:
        return
    _last_improve_check = now

    if should_improve(learned_params):
        logger.improve("Iniciando ciclo de auto-melhoria...")
        with _portfolio_lock:
            history = list(portfolio.get("trade_history", []))
        new_params = analyze_and_improve(history)
        learned_params.update(new_params)
        logger.improve(f"Ciclo #{new_params.get('improvement_count', '?')} concluído")


# ─────────────────────────── TRADE CALLBACK ──────────────────────────────────

def on_new_trade(trade: dict):
    global portfolio, learned_params

    _check_self_improve()

    detected_at = datetime.now(timezone.utc)

    logger.watch(
        f"{TARGET_WHALE_LABEL} → "
        f"{trade.get('side', 'BUY')} {trade.get('outcome', '?')} "
        f"${trade.get('size', 0):.0f} @ {trade.get('price', 0) * 100:.1f}%"
    )

    market = get_market_details(trade.get("market", ""))
    if not market:
        logger.skip("Mercado não encontrado ou fechado")
        return

    if not is_btc_market(market):
        logger.skip(f"Não é mercado BTC: {(market.get('question') or '')[:55]}")
        return

    q       = market.get("question", "")
    q_short = (q[:55] + "...") if len(q) > 55 else q

    # Filtros rápidos pré-IA
    try:
        ends       = datetime.fromisoformat(market.get("endsAt", "").replace("Z", "+00:00"))
        hours_left = (ends - datetime.now(timezone.utc)).total_seconds() / 3600
    except Exception:
        hours_left = 9999

    if market.get("liquidity", 0) < learned_params.get("min_liquidity", 3000):
        logger.skip(f"Liquidez baixa ${market.get('liquidity', 0):.0f} | {q_short}")
        return

    if hours_left < learned_params.get("min_hours_until_end", 12):
        logger.skip(f"Encerra em {hours_left:.1f}h | {q_short}")
        return

    if trade.get("size", 0) < learned_params.get("min_whale_trade_size", 15):
        logger.skip(f"Trade pequeno ${trade.get('size', 0):.0f} | {q_short}")
        return

    price_history = get_price_history(trade.get("market", ""))

    logger.ai(f"Analisando: {q_short}")
    analysis = analyze(trade, market, price_history, learned_params)

    if not analysis.get("should_copy"):
        logger.skip(f"IA: {analysis.get('skip_reason', 'sem motivo')} | {q_short}")
        return

    min_conf  = _CONF_MAP.get(MIN_CONFIDENCE, 1)
    curr_conf = _CONF_MAP.get(analysis.get("confidence", "low"), 0)
    if curr_conf < min_conf:
        logger.skip(f"Confiança {analysis.get('confidence')} < mínimo ({MIN_CONFIDENCE}) | {q_short}")
        return

    if not analysis.get("entry_still_valid"):
        logger.skip(f"Slippage alto — entrada inválida | {q_short}")
        return

    btc_rel = analysis.get("btc_relevance", 0)
    if btc_rel < learned_params.get("btc_relevance_threshold", 0.7):
        logger.skip(f"Relevância BTC baixa ({btc_rel:.2f}) | {q_short}")
        return

    with _portfolio_lock:
        size = calculate_size(portfolio, analysis.get("suggested_size_pct", 0.03), trade.get("size", 0))
        ok, reason = can_trade(portfolio, size)

    if not ok:
        logger.risk(f"{reason} | {q_short}")
        return

    outcome     = trade.get("outcome", "YES")
    whale_price = trade.get("price", 0)

    result = execute(market, outcome, size, whale_price)
    if not result:
        logger.error(f"Falha na execução | {q_short}")
        return

    ms_elapsed = (datetime.now(timezone.utc) - detected_at).total_seconds() * 1000
    execution_times.append(ms_elapsed)

    position_id = str(uuid.uuid4())[:8]
    token_id    = market.get("tokenYes") if outcome == "YES" else market.get("tokenNo")

    with _portfolio_lock:
        portfolio = open_position(
            portfolio,
            id=position_id,
            market_question=market.get("question", ""),
            market_id=market.get("conditionId", ""),
            outcome=outcome,
            entry_price=result.get("price", whale_price),
            size_usdc=size,
            token_id=token_id or "",
            paper=PAPER_TRADING,
        )
        save(portfolio)

    mode_tag = "PAPER" if PAPER_TRADING else "LIVE"
    log_line  = (
        f"[{mode_tag}] BUY {outcome} ${size:.2f} "
        f"@ {result.get('price', whale_price) * 100:.1f}% | "
        f"{ms_elapsed:.0f}ms | {q_short}"
    )
    if PAPER_TRADING:
        logger.paper(log_line)
    else:
        logger.trade(log_line)

    logger.trade(f"IA: {analysis.get('reasoning', '')[:120]}")


# ─────────────────────────── POSITION MONITOR THREAD ────────────────────────

def _position_monitor_loop():
    """Thread daemon — verifica posições a cada 60s e gera relatório diário."""
    global portfolio

    last_report_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    while True:
        try:
            time.sleep(60)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            # Rollover de dia
            with _portfolio_lock:
                portfolio = reset_daily_if_needed(portfolio)

            # Relatório diário ao virar da meia-noite
            if today != last_report_date:
                with _portfolio_lock:
                    p_snap = dict(portfolio)
                report = generate_daily_report(p_snap)
                print(report)
                last_report_date = today

            # Monitorar posições abertas
            with _portfolio_lock:
                updated    = monitor_open_positions(portfolio)
                portfolio  = updated

        except Exception as e:
            logger.error(f"_position_monitor_loop: {e}")


# ─────────────────────────── KEYBOARD INPUT THREAD ──────────────────────────

_HELP_TEXT = """
  Comandos disponíveis:
    s / status  — status do portfolio
    p           — posições abertas com preço atual e PnL estimado
    h           — últimos 10 trades do histórico
    r           — relatório do dia atual
    i           — forçar ciclo de self-improvement agora
    q / quit    — encerrar o bot
    help        — esta mensagem
"""


def _show_positions_with_pnl():
    with _portfolio_lock:
        positions = list(portfolio.get("open_positions", []))

    if not positions:
        print("  Nenhuma posição aberta.\n")
        return

    print(f"\n{'─' * 60}")
    for pos in positions:
        token_id    = pos.get("token_id", "")
        entry       = pos.get("entry_price", 0)
        current     = get_current_price(token_id) if token_id else None
        size        = pos.get("size_usdc", 0)
        q           = pos.get("market_question", "")[:45]

        if current is not None and entry > 0:
            pnl_est = (current - entry) * size / entry
            pnl_str = f"{pnl_est:+.2f} USDC ({(current/entry - 1)*100:+.1f}%)"
            price_str = f"{current*100:.1f}%"
        else:
            pnl_str   = "N/D"
            price_str = "N/D"

        print(
            f"  [{pos['id']}] {pos['outcome']} ${size:.2f} "
            f"entrada={entry*100:.1f}% atual={price_str} PnL≈{pnl_str}\n"
            f"  {q}"
        )
    print(f"{'─' * 60}\n")


def _show_history():
    with _portfolio_lock:
        history = list(portfolio.get("trade_history", []))

    recent = history[-10:]
    if not recent:
        print("  Nenhum trade no histórico.\n")
        return

    print(f"\n{'─' * 60}")
    for t in recent:
        q      = str(t.get("market_question", "?"))[:45]
        pnl    = t.get("pnl", 0)
        size   = t.get("size_usdc", 0)
        result = "WIN" if pnl >= 0 else "LOSS"
        print(f"  [{result}] ${size:.2f} | PnL={pnl:+.2f} | {q}")
    print(f"{'─' * 60}\n")


def _input_listener():
    """Thread daemon — lê comandos do teclado sem bloquear o loop principal."""
    global portfolio, learned_params

    print("  Digite 'help' para ver os comandos disponíveis.\n")

    while True:
        try:
            cmd = input().strip().lower()
        except (EOFError, OSError):
            time.sleep(1)
            continue

        try:
            if cmd in ("s", "status"):
                with _portfolio_lock:
                    print_status(portfolio)

            elif cmd == "p":
                _show_positions_with_pnl()

            elif cmd == "h":
                _show_history()

            elif cmd == "r":
                with _portfolio_lock:
                    p_snap = dict(portfolio)
                report = generate_daily_report(p_snap)
                print(report)

            elif cmd == "i":
                logger.improve("Forçando ciclo de self-improvement...")
                with _portfolio_lock:
                    history = list(portfolio.get("trade_history", []))
                new_params = analyze_and_improve(history)
                learned_params.update(new_params)
                logger.improve(f"Ciclo #{new_params.get('improvement_count', '?')} concluído")

            elif cmd in ("q", "quit"):
                handle_shutdown(None, None)

            elif cmd == "help":
                print(_HELP_TEXT)

            elif cmd:
                print(f"  Comando desconhecido: '{cmd}'. Digite 'help'.")

        except Exception as e:
            logger.error(f"_input_listener: {e}")


# ─────────────────────────── MAIN ────────────────────────────────────────────

def main():
    global portfolio, learned_params

    from config import validate
    try:
        validate()
    except RuntimeError as e:
        print(f"[ERROR] {e}")
        sys.exit(1)

    print_banner()

    portfolio = reset_daily_if_needed(portfolio)

    logger.info(f"Monitorando whale: {TARGET_WHALE}")
    logger.info("Foco: mercados de Bitcoin/BTC")

    if PAPER_TRADING:
        logger.info("Modo PAPER — nenhum trade real será executado")
    else:
        logger.info("LIVE MODE — trades reais serão executados!")

    startup_checks()
    print_status(portfolio)

    # Thread de monitoramento de posições (a cada 60s)
    threading.Thread(
        target=_position_monitor_loop,
        daemon=True,
        name="position-monitor",
    ).start()

    # Thread de comandos interativos
    threading.Thread(
        target=_input_listener,
        daemon=True,
        name="input-listener",
    ).start()

    logger.info("Iniciando watcher — aguardando trades do whale...")
    start_watching(on_new_trade)


if __name__ == "__main__":
    main()
