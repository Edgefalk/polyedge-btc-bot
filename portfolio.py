import json
import os
from datetime import datetime, timezone

import logger
from config import (
    BANKROLL_USDC, COPY_RATIO, MAX_TRADE_USDC,
    MIN_TRADE_USDC, MAX_DAILY_LOSS_PCT, MAX_OPEN_POSITIONS,
)

PORTFOLIO_FILE = os.path.join(os.path.dirname(__file__), "portfolio.json")

_DEFAULT = {
    "bankroll":        BANKROLL_USDC,
    "available":       BANKROLL_USDC,
    "daily_pnl":       0.0,
    "daily_date":      datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "total_pnl":       0.0,
    "total_trades":    0,
    "wins":            0,
    "losses":          0,
    "open_positions":  [],
    "trade_history":   [],
}


def load() -> dict:
    if os.path.exists(PORTFOLIO_FILE):
        try:
            with open(PORTFOLIO_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            # injeta chaves ausentes vindas de versões antigas
            for k, v in _DEFAULT.items():
                data.setdefault(k, v)
            return data
        except Exception as e:
            logger.error(f"portfolio.load: {e} — usando defaults")
    return dict(_DEFAULT)


def save(p: dict):
    try:
        with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
            json.dump(p, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"portfolio.save: {e}")


def reset_daily_if_needed(p: dict) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if p.get("daily_date") != today:
        logger.info(f"Novo dia detectado — resetando daily_pnl (era {p.get('daily_pnl', 0):.2f})")
        p["daily_pnl"]  = 0.0
        p["daily_date"] = today
        save(p)
    return p


def can_trade(p: dict, size: float) -> tuple[bool, str]:
    if size < MIN_TRADE_USDC:
        return False, f"Tamanho ${size:.2f} abaixo do mínimo ${MIN_TRADE_USDC}"

    if size > p["available"]:
        return False, f"Saldo insuficiente — disponível ${p['available']:.2f}"

    max_daily_loss = p["bankroll"] * MAX_DAILY_LOSS_PCT
    if p["daily_pnl"] <= -max_daily_loss:
        return False, (
            f"Limite diário de perda atingido "
            f"(pnl={p['daily_pnl']:.2f}, máx={-max_daily_loss:.2f})"
        )

    open_count = len(p.get("open_positions", []))
    if open_count >= MAX_OPEN_POSITIONS:
        return False, f"Máximo de posições abertas ({MAX_OPEN_POSITIONS}) atingido"

    return True, "ok"


def calculate_size(p: dict, suggested_pct: float, whale_size: float) -> float:
    by_pct   = p["bankroll"] * suggested_pct
    by_ratio = whale_size * COPY_RATIO
    size     = min(by_pct, by_ratio)
    size     = max(MIN_TRADE_USDC, min(MAX_TRADE_USDC, size))
    size     = min(size, p["available"])
    return round(size, 2)


def open_position(
    p: dict,
    id: str,
    market_question: str,
    market_id: str,
    outcome: str,
    entry_price: float,
    size_usdc: float,
    token_id: str,
    paper: bool,
) -> dict:
    position = {
        "id":             id,
        "market_question": market_question,
        "market_id":      market_id,
        "outcome":        outcome,
        "entry_price":    entry_price,
        "size_usdc":      size_usdc,
        "token_id":       token_id,
        "opened_at":      datetime.now(timezone.utc).isoformat(),
        "paper":          paper,
    }
    p["open_positions"].append(position)
    p["available"]    = round(p["available"] - size_usdc, 2)
    p["total_trades"] += 1
    return p


def close_position(p: dict, position_id: str, exit_price: float) -> dict:
    pos = next((x for x in p["open_positions"] if x["id"] == position_id), None)
    if not pos:
        logger.error(f"close_position: posição {position_id} não encontrada")
        return p

    size       = pos["size_usdc"]
    entry      = pos["entry_price"]
    shares     = (size / entry) if entry > 0 else 0
    pnl        = round((exit_price - entry) * shares, 4)
    exit_value = round(size + pnl, 4)

    p["available"]  = round(p["available"] + exit_value, 2)
    p["daily_pnl"]  = round(p["daily_pnl"] + pnl, 4)
    p["total_pnl"]  = round(p["total_pnl"] + pnl, 4)

    if pnl >= 0:
        p["wins"] += 1
    else:
        p["losses"] += 1

    history_entry = {**pos, "exit_price": exit_price, "pnl": pnl,
                     "closed_at": datetime.now(timezone.utc).isoformat()}
    p["trade_history"].append(history_entry)
    p["open_positions"] = [x for x in p["open_positions"] if x["id"] != position_id]

    logger.trade(f"Posição fechada {position_id} | PnL={pnl:+.2f} USDC")
    return p


def print_status(p: dict):
    total   = p["wins"] + p["losses"]
    wr      = (p["wins"] / total * 100) if total else 0
    open_ct = len(p.get("open_positions", []))

    print(
        f"\n{'─' * 48}\n"
        f"  Bankroll   : ${p['bankroll']:.2f} USDC\n"
        f"  Disponível : ${p['available']:.2f} USDC\n"
        f"  PnL hoje   : {p['daily_pnl']:+.2f} USDC\n"
        f"  PnL total  : {p['total_pnl']:+.2f} USDC\n"
        f"  Trades     : {p['total_trades']} total | "
        f"{p['wins']}W / {p['losses']}L ({wr:.0f}%)\n"
        f"  Posições   : {open_ct} abertas\n"
        f"{'─' * 48}\n"
    )

    for pos in p.get("open_positions", []):
        q = pos["market_question"][:50]
        print(
            f"  [{pos['id']}] {pos['outcome']} ${pos['size_usdc']:.2f} "
            f"@ {pos['entry_price'] * 100:.1f}% | {q}"
        )
    if p.get("open_positions"):
        print()
