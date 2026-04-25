import json
import os
from datetime import datetime, timezone

import logger
import llm
from config import SELF_IMPROVE_INTERVAL_HOURS

PARAMS_FILE = os.path.join(os.path.dirname(__file__), "learned_params.json")
REPORT_DIR  = os.path.join(os.path.dirname(__file__), "logs")

DEFAULT_PARAMS: dict = {
    "min_confidence_threshold": 0.5,
    "max_slippage_pp":          4.0,
    "min_liquidity":            3000.0,
    "min_hours_until_end":      12.0,
    "min_whale_trade_size":     15.0,
    "btc_relevance_threshold":  0.7,
    "last_improved_at":         None,
    "improvement_count":        0,
    "notes":                    [],
}

_LIMITS = {
    "max_slippage_pp":          (1.0,    8.0),
    "min_liquidity":            (1000.0, 20000.0),
    "min_hours_until_end":      (6.0,    48.0),
    "min_whale_trade_size":     (5.0,    100.0),
    "btc_relevance_threshold":  (0.3,    0.95),
    "min_confidence_threshold": (0.2,    0.9),
}


def load_params() -> dict:
    if os.path.exists(PARAMS_FILE):
        try:
            with open(PARAMS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k, v in DEFAULT_PARAMS.items():
                data.setdefault(k, v)
            return data
        except Exception as e:
            logger.error(f"load_params: {e}")
    return dict(DEFAULT_PARAMS)


def save_params(params: dict):
    try:
        with open(PARAMS_FILE, "w", encoding="utf-8") as f:
            json.dump(params, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"save_params: {e}")


def _clamp(key: str, value: float) -> float:
    if key in _LIMITS:
        lo, hi = _LIMITS[key]
        return max(lo, min(hi, float(value)))
    return value


def _build_summary(trade_history: list) -> str:
    if not trade_history:
        return "Sem histórico de trades ainda."

    recent = trade_history[-50:]
    wins   = [t for t in recent if t.get("pnl", 0) >= 0]
    losses = [t for t in recent if t.get("pnl", 0) < 0]
    total  = len(recent)
    wr     = len(wins) / total * 100 if total else 0

    lines = [
        f"Total trades analisados: {total}",
        f"Wins: {len(wins)} | Losses: {len(losses)} | Win rate: {wr:.1f}%",
        "",
        "Trades perdedores (amostra):",
    ]
    for t in losses[:10]:
        q     = (t.get("market_question") or "")[:60]
        entry = t.get("entry_price", 0)
        ex    = t.get("exit_price", 0)
        pnl   = t.get("pnl", 0)
        size  = t.get("size_usdc", 0)
        lines.append(f"  LOSS ${size:.0f} | entry={entry*100:.1f}% exit={ex*100:.1f}% pnl={pnl:+.2f} | {q}")

    lines.append("")
    lines.append("Trades vencedores (amostra):")
    for t in wins[:10]:
        q     = (t.get("market_question") or "")[:60]
        entry = t.get("entry_price", 0)
        ex    = t.get("exit_price", 0)
        pnl   = t.get("pnl", 0)
        size  = t.get("size_usdc", 0)
        lines.append(f"  WIN  ${size:.0f} | entry={entry*100:.1f}% exit={ex*100:.1f}% pnl={pnl:+.2f} | {q}")

    return "\n".join(lines)


def analyze_and_improve(trade_history: list) -> dict:
    params  = load_params()
    summary = _build_summary(trade_history)

    prompt = f"""Analise estes trades de copy trading de Bitcoin no Polymarket.
Identifique padrões e sugira ajustes nos parâmetros para melhorar o win rate.

HISTÓRICO:
{summary}

PARÂMETROS ATUAIS:
{json.dumps({k: v for k, v in params.items() if k not in ('notes', 'last_improved_at', 'improvement_count')}, indent=2)}

Retorne APENAS JSON com os novos parâmetros sugeridos e uma lista de notas:
{{
  "max_slippage_pp": 4.0,
  "min_liquidity": 3000.0,
  "min_hours_until_end": 12.0,
  "min_whale_trade_size": 15.0,
  "btc_relevance_threshold": 0.7,
  "min_confidence_threshold": 0.5,
  "notes": ["motivo da mudança 1", "motivo da mudança 2"]
}}"""

    try:
        text = llm.chat(
            "Você é um quantitative analyst especializado em Polymarket. Retorne apenas JSON válido.",
            prompt,
            max_tokens=500,
            timeout=20,
        )
        text  = text.replace("```json", "").replace("```", "").strip()
        start = text.find("{")
        end   = text.rfind("}") + 1
        if start != -1 and end > start:
            text = text[start:end]
        suggestions = json.loads(text)

    except Exception as e:
        logger.error(f"self_improver.analyze_and_improve: {e}")
        return params

    changed = []
    for key in _LIMITS:
        if key in suggestions:
            old_val = params.get(key)
            new_val = _clamp(key, suggestions[key])
            if old_val != new_val:
                changed.append(f"{key}: {old_val} → {new_val}")
            params[key] = new_val

    notes = suggestions.get("notes", [])
    if isinstance(notes, list):
        params["notes"] = notes[:10]

    params["last_improved_at"]  = datetime.now(timezone.utc).isoformat()
    params["improvement_count"] = params.get("improvement_count", 0) + 1

    save_params(params)

    if changed:
        logger.improve("Parâmetros ajustados:\n  " + "\n  ".join(changed))
    else:
        logger.improve("Auto-melhoria concluída — sem mudanças necessárias.")

    for note in notes[:3]:
        logger.improve(f"Nota: {note}")

    return params


def should_improve(params: dict) -> bool:
    last = params.get("last_improved_at")
    if last is None:
        return True
    try:
        last_dt       = datetime.fromisoformat(last)
        elapsed_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600
        return elapsed_hours >= SELF_IMPROVE_INTERVAL_HOURS
    except Exception:
        return True


# ─────────────────────────── DAILY REPORT ───────────────────────────────────

def generate_daily_report(portfolio: dict) -> str:
    """Gera relatório diário formatado, salva em logs/report-YYYY-MM-DD.txt e retorna a string."""
    params     = load_params()
    today_str  = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_fmt  = datetime.now(timezone.utc).strftime("%d/%m/%Y")

    history    = portfolio.get("trade_history", [])
    today_hist = [t for t in history if str(t.get("opened_at", ""))[:10] == today_str]

    wins_t   = [t for t in today_hist if t.get("pnl", 0) >= 0]
    losses_t = [t for t in today_hist if t.get("pnl", 0) < 0]
    wr       = len(wins_t) / len(today_hist) * 100 if today_hist else 0

    pnl_day   = portfolio.get("daily_pnl", 0)
    pnl_total = portfolio.get("total_pnl", 0)

    best  = max(today_hist, key=lambda t: t.get("pnl", 0), default=None)
    worst = min(today_hist, key=lambda t: t.get("pnl", 0), default=None)

    def _short_q(t: dict, max_len: int = 18) -> str:
        q = str(t.get("market_question") or "?")
        return q[:max_len] + ("…" if len(q) > max_len else "")

    best_str  = f"{_short_q(best)}: {best.get('pnl', 0):+.2f}"   if best  else "N/A"
    worst_str = f"{_short_q(worst)}: {worst.get('pnl', 0):+.2f}" if worst else "N/A"

    W   = 36
    top = f"╔{'═' * W}╗"
    sep = f"╠{'═' * W}╣"
    bot = f"╚{'═' * W}╝"

    def row(label: str, value: str) -> str:
        content = f" {label}: {value}"
        return f"║{content:<{W}}║"

    def centered(text: str) -> str:
        return f"║{text:^{W}}║"

    lines = [
        top,
        centered(f"RELATÓRIO DIÁRIO — {today_fmt}"),
        sep,
        row("Copiados hoje",   str(len(today_hist))),
        row("Win / Loss",      f"{len(wins_t)}W / {len(losses_t)}L"),
        row("Win Rate",        f"{wr:.0f}%"),
        row("PnL hoje",        f"{pnl_day:+.2f} USDC"),
        row("PnL total",       f"{pnl_total:+.2f} USDC"),
        sep,
        row("Melhor trade",    best_str),
        row("Pior trade",      worst_str),
    ]

    last_imp = params.get("last_improved_at", "")
    notes    = params.get("notes", [])
    if str(last_imp)[:10] == today_str and notes:
        lines.append(sep)
        lines.append(centered("Ajustes automáticos de hoje:"))
        for note in notes[:3]:
            note_short = note[: W - 2]
            lines.append(f"║ {note_short:<{W - 2}}║")

    lines.append(bot)
    report = "\n".join(lines)

    os.makedirs(REPORT_DIR, exist_ok=True)
    report_file = os.path.join(REPORT_DIR, f"report-{today_str}.txt")
    try:
        with open(report_file, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        logger.improve(f"Relatório diário salvo: {report_file}")
    except Exception as e:
        logger.error(f"generate_daily_report write: {e}")

    return report
