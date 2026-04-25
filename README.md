# PolyEdge BTC Bot

Bot de **copy trading automatizado** para Polymarket que monitora uma whale especializada em mercados de Bitcoin, valida cada trade com IA (Gemini ou GPT-4o) e executa as operações com gestão de risco completa.

Inclui um **dashboard web** em tempo real para visualizar logs, portfólio e controlar o bot pelo browser.

---

## Funcionalidades

- **Whale Tracking** — detecta novos trades da carteira alvo via polling (4s) + WebSocket em paralelo
- **Validação por IA** — cada trade é analisado pelo LLM antes de executar (slippage, liquidez, relevância BTC, tendência de preço)
- **Paper Trading** — modo simulação completo sem risco de capital real
- **Gestão de risco** — stop loss (−70%), take profit (+80%), limite diário de perda, máximo de posições abertas
- **Auto-melhoria** — a cada 24h o LLM analisa o histórico de trades e ajusta os parâmetros automaticamente
- **Dashboard web** — interface em tempo real com logs ao vivo, métricas, posições e histórico
- **Dual LLM** — troca entre Gemini (gratuito) e GPT-4o (pago) com uma linha no `.env`

---

## Estrutura do Projeto

```
polyedge-btc-bot/
├── dashboard.py        # Servidor web + bot integrado (ponto de entrada principal)
├── main.py             # Ponto de entrada alternativo (modo terminal puro)
├── config.py           # Carrega e valida todas as variáveis de ambiente
├── llm.py              # Abstração do provider LLM (Gemini / OpenAI)
├── analyst.py          # Análise de trades via IA
├── watcher.py          # Polling + WebSocket para detectar trades da whale
├── executor.py         # Execução de ordens (paper e live)
├── portfolio.py        # Gestão do portfólio e controle de risco
├── self_improver.py    # Auto-melhoria de parâmetros via IA
├── logger.py           # Sistema de logs coloridos + arquivo diário
├── .env.example        # Template de configuração
├── requirements.txt    # Dependências Python
└── logs/               # Logs diários e relatórios (gerado em runtime)
```

---

## Instalação

### Pré-requisitos

- Python 3.11+
- Chave Gemini gratuita em [aistudio.google.com/apikey](https://aistudio.google.com/apikey) **ou** chave OpenAI (paga)

### Passos

```bash
# 1. Clone o repositório
git clone https://github.com/SEU_USUARIO/polyedge-btc-bot.git
cd polyedge-btc-bot

# 2. Instale as dependências
pip install -r requirements.txt

# 3. Configure o ambiente
cp .env.example .env
# Edite o .env conforme a seção abaixo
```

---

## Configuração (`.env`)

Copie `.env.example` para `.env` e preencha:

```env
# ── LLM Provider ─────────────────────────────────────────────
# Troque entre "gemini" (gratuito) e "openai" (pago) aqui:
LLM_PROVIDER=gemini

# Gemini — gere gratuitamente em: https://aistudio.google.com/apikey
GEMINI_API_KEY=AIza...sua-chave-aqui

# OpenAI — usado quando LLM_PROVIDER=openai
# OPENAI_API_KEY=sk-...sua-chave-aqui

# ── Carteira Polygon (apenas para LIVE mode) ──────────────────
POLYGON_PRIVATE_KEY=0x...
POLYGON_WALLET_ADDRESS=0x...
POLYGON_RPC_URL=https://polygon-rpc.com

# ── Whale monitorada ──────────────────────────────────────────
TARGET_WHALE=0x6e1d5040d0ac73709b0621f620d2a60b80d2d0f
TARGET_WHALE_LABEL=BTC Whale

# ── Gestão de risco ───────────────────────────────────────────
BANKROLL_USDC=200          # Capital total em USDC
COPY_RATIO=0.05            # Copia 5% do tamanho do trade da whale
MAX_TRADE_USDC=30          # Tamanho máximo por trade
MIN_TRADE_USDC=3           # Tamanho mínimo por trade
MAX_DAILY_LOSS_PCT=0.10    # Para o bot se perder 10% do bankroll no dia
MAX_OPEN_POSITIONS=5       # Máximo de posições simultâneas
MIN_LIQUIDITY=3000         # Ignora mercados com liquidez < $3.000
SLIPPAGE_TOLERANCE=0.03    # Tolerância de slippage de 3%
MIN_CONFIDENCE=medium      # Confiança mínima da IA: low | medium | high

# ── Modo de operação ──────────────────────────────────────────
PAPER_TRADING=true         # true = simulação | false = trades reais

# ── Auto-melhoria ─────────────────────────────────────────────
SELF_IMPROVE_INTERVAL_HOURS=24
```

### Trocar de provider LLM

Basta alterar **uma linha** no `.env`:

| Valor | Provider | Modelo | Custo |
|---|---|---|---|
| `LLM_PROVIDER=gemini` | Google Gemini | gemini-2.0-flash | Gratuito (1.500 req/dia) |
| `LLM_PROVIDER=openai` | OpenAI | gpt-4o | Pago por token |

---

## Como Rodar

### Dashboard Web (recomendado)

```bash
python dashboard.py
```

O browser abre automaticamente em **http://localhost:8000**.

### Terminal puro (alternativo)

```bash
python main.py
```

Comandos disponíveis no terminal:

| Tecla | Ação |
|---|---|
| `s` | Status do portfólio |
| `p` | Posições abertas com PnL estimado |
| `h` | Últimos 10 trades do histórico |
| `r` | Relatório do dia atual |
| `i` | Forçar ciclo de auto-melhoria agora |
| `q` | Encerrar o bot |

---

## Dashboard Web

### Header

| Elemento | Descrição |
|---|---|
| Badge de modo | `PAPER` (azul) ou `LIVE` (vermelho) |
| Badge de status | `RODANDO` (verde pulsante) ou `PARADO` |
| Badge de LLM | Provider ativo: `GEMINI` (verde) ou `OPENAI` (roxo) com nome do modelo |
| Whale | Label e endereço da carteira monitorada |
| Uptime | Tempo desde que o bot foi iniciado |
| WS | Indicador de conexão WebSocket (log em tempo real) |

### Controles

| Botão | Função |
|---|---|
| `▶ Iniciar` | Inicia o bot — valida config antes de rodar |
| `■ Parar` | Envia sinal de parada gracioso |
| `⟳ Auto-Melhorar` | Força ciclo de auto-melhoria imediatamente |

### Métricas (atualizam a cada 5s)

**Bankroll** · **Disponível** · **PnL Hoje** · **PnL Total** · **Win Rate** · **Posições abertas**

### Live Feed

Logs em tempo real via WebSocket com delay < 50ms, coloridos por nível:

| Cor | Nível | Significa |
|---|---|---|
| Ciano | `WATCH` | Trade da whale detectado |
| Amarelo | `AI` | Análise de IA em andamento |
| Verde | `TRADE` | Trade executado (live) |
| Azul | `PAPER` | Trade simulado executado |
| Cinza | `SKIP` | Trade ignorado (motivo exibido) |
| Vermelho | `RISK` | Limite de risco atingido |
| Roxo | `IMPROV` | Ciclo de auto-melhoria |
| Laranja | `ERROR` | Erro no sistema |

---

## Scripts em Detalhe

### `llm.py` — Abstração do LLM

Ponto central para troca de provider. Usa a API compatível com OpenAI que o Google Gemini expõe — nenhum pacote extra necessário.

```python
import llm

texto = llm.chat(system="...", user="...", max_tokens=300, timeout=8)
info  = llm.provider_info()  # {"provider": "GEMINI", "model": "gemini-2.0-flash"}
```

### `watcher.py` — Detecção de Trades

Dois métodos em paralelo:

1. **Polling** (primário, sempre ativo): consulta a API a cada 4s
2. **WebSocket** (bônus): conexão em tempo real, sub-segundo quando disponível

Sistema de deduplicação garante que o mesmo trade nunca seja processado duas vezes. Monitor de posições roda a cada 60s e fecha automaticamente por:

- Resolução do mercado (WIN/LOSS)
- Take profit ≥ +80% do preço de entrada
- Stop loss ≤ −70% do preço de entrada

### `analyst.py` — Validação por IA

Envia contexto completo ao LLM e recebe JSON estruturado:

```json
{
  "should_copy": true,
  "confidence": "high",
  "reasoning": "...",
  "suggested_size_pct": 0.04,
  "risk_level": "baixo",
  "entry_still_valid": true,
  "skip_reason": null,
  "btc_relevance": 0.95
}
```

Filtros automáticos antes de consultar a IA:
- Slippage > 4pp → SKIP
- Liquidez < $3.000 → SKIP
- Mercado encerra em < 12h → SKIP
- Trade da whale < $15 → SKIP

### `executor.py` — Execução de Ordens

- **Paper**: simula sem gastar capital, retorna preço de mercado atual
- **Live**: ordem de mercado via `py-clob-client` na blockchain Polygon
- Retry: 3 tentativas com backoff 0s / 0.5s / 1.5s
- Aborta se slippage real exceder `SLIPPAGE_TOLERANCE`

### `portfolio.py` — Gestão de Portfólio

Persiste em `portfolio.json`. Bloqueios em `can_trade()`:

| Verificação | Bloqueia quando |
|---|---|
| Tamanho mínimo | `size < MIN_TRADE_USDC` |
| Saldo disponível | `size > available` |
| Perda diária | `daily_pnl ≤ -(bankroll × MAX_DAILY_LOSS_PCT)` |
| Posições abertas | `len(open_positions) ≥ MAX_OPEN_POSITIONS` |

Cálculo de tamanho: `min(bankroll × ai_pct, whale_size × COPY_RATIO)`, limitado por MIN/MAX.

### `self_improver.py` — Auto-Melhoria

Analisa os últimos 50 trades a cada `SELF_IMPROVE_INTERVAL_HOURS` horas e ajusta:

| Parâmetro | Range | Efeito |
|---|---|---|
| `max_slippage_pp` | 1–8pp | Aceita entradas mais ou menos atrasadas |
| `min_liquidity` | $1k–$20k | Filtra mercados por profundidade |
| `min_hours_until_end` | 6–48h | Controla horizonte temporal dos trades |
| `min_whale_trade_size` | $5–$100 | Filtra sinais pequenos da whale |
| `btc_relevance_threshold` | 0.3–0.95 | Exigência de correlação com BTC |
| `min_confidence_threshold` | 0.2–0.9 | Exigência de confiança da IA |

Gera relatório diário em `logs/report-YYYY-MM-DD.txt`.

### `config.py` — Configuração

Carrega `.env`, expõe constantes e valida com `validate()`:
- Checa a chave do provider LLM ativo
- Em live mode, exige credenciais Polygon
- Lança `RuntimeError` (não `sys.exit`) para o dashboard capturar sem cair

### `logger.py` — Logs

Terminal colorido + `logs/YYYY-MM-DD.log`. Funções: `info` · `watch` · `ai` · `trade` · `paper` · `skip` · `risk` · `improve` · `error`.

---

## Fluxo Completo de um Trade

```
Whale faz trade no Polymarket
        ↓
watcher.py detecta (polling 4s ou WebSocket <1s)
        ↓
Filtros rápidos: é BTC? liquidez? tamanho? tempo até expirar?
        ↓
analyst.py → LLM analisa e retorna should_copy + confidence
        ↓
Valida: confiança ≥ mínimo, slippage atual OK, btc_relevance OK
        ↓
portfolio.py → can_trade()? saldo, posições, perda diária
        ↓
executor.py executa ordem (paper ou live)
        ↓
portfolio.py registra posição + salva portfolio.json
        ↓
watcher.py monitora a cada 60s → fecha em TP / SL / resolução
```

---

## Arquivos Gerados em Runtime

| Arquivo | Descrição |
|---|---|
| `portfolio.json` | Estado do portfólio (posições, histórico, saldo) |
| `learned_params.json` | Parâmetros ajustados pela auto-melhoria |
| `logs/YYYY-MM-DD.log` | Log completo do dia com timestamps |
| `logs/report-YYYY-MM-DD.txt` | Relatório diário (trades, PnL, ajustes) |

---

## Dependências

| Pacote | Uso |
|---|---|
| `openai` | SDK para OpenAI e Gemini (via endpoint compatível) |
| `requests` | Chamadas HTTP às APIs do Polymarket |
| `colorama` | Logs coloridos no terminal |
| `python-dotenv` | Carregamento do `.env` |
| `py-clob-client` | Execução de ordens live na Polygon |
| `websocket-client` | WebSocket para detecção em tempo real |
| `fastapi` | Servidor web do dashboard |
| `uvicorn` | ASGI server |

---

## Segurança

- `.env` está no `.gitignore` — nunca suba suas chaves ao repositório
- Em paper mode, nenhuma transação real é executada
- Limites de risco (`MAX_TRADE_USDC`, `MAX_DAILY_LOSS_PCT`) protegem o capital em live mode
- O bot só opera em mercados de Bitcoin (filtro por keywords: `bitcoin`, `btc`, `satoshi`)

---

## Licença

MIT
