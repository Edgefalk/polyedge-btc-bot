import json
from datetime import datetime, timezone

import logger
import llm

SYSTEM_PROMPT = """Você é um analista especializado em copy trading de Bitcoin
no Polymarket. Sua função é validar em segundos se vale copiar o trade
de um whale de BTC comprovadamente lucrativo.

CONTEXTO DO WHALE ALVO:
- Carteira especializada em mercados de Bitcoin
- Histórico comprovado de trades lucrativos
- Quando ele age em BTC, o sinal é forte

PRINCÍPIOS RÁPIDOS:
1. Slippage > 4pp desde o trade do whale → SKIP (entrada inválida)
2. Liquidez < $3.000 → SKIP (risco de execução)
3. Encerra em < 12h → SKIP (muito arriscado)
4. Tamanho do whale < $15 → SKIP (pode ser teste)
5. Mercado não relacionado a BTC → SKIP (fora do foco)
6. Se o whale está comprando contra a tendência de preço → ser cauteloso

Para mercados BTC com whale comprando:
- Se o preço BTC subiu recentemente e whale compra YES → bullish confluência
- Se o preço BTC caiu e whale compra YES → contrarian (mais arriscado)

Retorne APENAS JSON. Seja rápido e decisivo."""

_FALLBACK = {
    "should_copy": False,
    "confidence": "low",
    "reasoning": "Erro na análise IA — pulando por segurança.",
    "suggested_size_pct": 0.03,
    "risk_level": "alto",
    "entry_still_valid": False,
    "skip_reason": "erro_ia",
    "btc_relevance": 0.0,
}


def analyze(trade: dict, market: dict, price_history: list, learned_params: dict) -> dict:
    try:
        ends_at_raw = market.get("endsAt", "")
        if ends_at_raw:
            ends_at         = datetime.fromisoformat(ends_at_raw.replace("Z", "+00:00"))
            hours_until_end = (ends_at - datetime.now(timezone.utc)).total_seconds() / 3600
        else:
            hours_until_end = 9999
    except Exception:
        hours_until_end = 9999

    outcome       = trade.get("outcome", "YES")
    current_price = market.get("yesPrice", 0) if outcome == "YES" else market.get("noPrice", 0)
    whale_price   = trade.get("price", 0)
    slippage_pp   = abs(current_price - whale_price) * 100

    prices_str = ""
    if price_history:
        prices_str = " → ".join(f"{p['p'] * 100:.1f}%" for p in price_history[-8:])

    prompt = f"""Trade do whale BTC detectado. Analise rapidamente:

WHALE: BTC Specialist
Trade: {trade.get('side', 'BUY')} {outcome} ${trade.get('size', 0):.0f}
Preço do whale: {whale_price * 100:.1f}%
Preço atual: {current_price * 100:.1f}%
Slippage: {slippage_pp:.2f}pp

MERCADO: "{market.get('question', '?')}"
Liquidez: ${market.get('liquidity', 0):,.0f}
Volume 24h: ${market.get('volume24h', 0):,.0f}
Encerra em: {hours_until_end:.1f}h
Histórico de preço: {prices_str or 'N/A'}

Parâmetros aprendidos: {json.dumps(learned_params)}

JSON:
{{
  "should_copy": true,
  "confidence": "high",
  "reasoning": "...",
  "suggested_size_pct": 0.04,
  "risk_level": "baixo",
  "entry_still_valid": true,
  "skip_reason": null,
  "btc_relevance": 0.95
}}"""

    try:
        text  = llm.chat(SYSTEM_PROMPT, prompt, max_tokens=300, timeout=8)
        text  = text.replace("```json", "").replace("```", "").strip()
        start = text.find("{")
        end   = text.rfind("}") + 1
        if start != -1 and end > start:
            text = text[start:end]

        result = json.loads(text)

        result.setdefault("should_copy",        False)
        result.setdefault("confidence",         "low")
        result.setdefault("reasoning",          "")
        result.setdefault("suggested_size_pct", 0.03)
        result.setdefault("risk_level",         "alto")
        result.setdefault("entry_still_valid",  False)
        result.setdefault("skip_reason",        None)
        result.setdefault("btc_relevance",      0.0)

        logger.ai(
            f"[{llm.MODEL}] Decisão: {'COPY' if result['should_copy'] else 'SKIP'} | "
            f"confiança={result['confidence']} | {result.get('reasoning', '')[:80]}"
        )
        return result

    except Exception as e:
        logger.error(f"analyst.analyze: {e}")
        return {**_FALLBACK, "skip_reason": f"erro_ia: {str(e)[:60]}"}
