import os
import sys
from dotenv import load_dotenv

load_dotenv()

# LLM
LLM_PROVIDER  = os.getenv("LLM_PROVIDER", "gemini").lower().strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# API URLs
GAMMA_URL = "https://gamma-api.polymarket.com"
DATA_URL  = "https://data-api.polymarket.com"
CLOB_URL  = "https://clob.polymarket.com"
WS_URL    = "wss://ws-subscriptions-clob.polymarket.com/ws/user"

# IA
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Carteira
POLYGON_PRIVATE_KEY    = os.getenv("POLYGON_PRIVATE_KEY", "")
POLYGON_WALLET_ADDRESS = os.getenv("POLYGON_WALLET_ADDRESS", "")
POLYGON_RPC_URL        = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")

# Whale alvo
TARGET_WHALE       = os.getenv("TARGET_WHALE", "0x6e1d5040d0ac73709b0621f620d2a60b80d2d0f")
TARGET_WHALE_LABEL = os.getenv("TARGET_WHALE_LABEL", "BTC Whale")

# Risk Management
BANKROLL_USDC       = float(os.getenv("BANKROLL_USDC", "200"))
COPY_RATIO          = float(os.getenv("COPY_RATIO", "0.05"))
MAX_TRADE_USDC      = float(os.getenv("MAX_TRADE_USDC", "30"))
MIN_TRADE_USDC      = float(os.getenv("MIN_TRADE_USDC", "3"))
MAX_DAILY_LOSS_PCT  = float(os.getenv("MAX_DAILY_LOSS_PCT", "0.10"))
MAX_OPEN_POSITIONS  = int(os.getenv("MAX_OPEN_POSITIONS", "5"))
MIN_LIQUIDITY       = float(os.getenv("MIN_LIQUIDITY", "3000"))
SLIPPAGE_TOLERANCE  = float(os.getenv("SLIPPAGE_TOLERANCE", "0.03"))
MIN_CONFIDENCE      = os.getenv("MIN_CONFIDENCE", "medium").lower()

# Modo
_paper_raw   = os.getenv("PAPER_TRADING", "true").lower()
PAPER_TRADING = _paper_raw not in ("false", "0", "no")

# Auto-melhoria
SELF_IMPROVE_INTERVAL_HOURS = int(os.getenv("SELF_IMPROVE_INTERVAL_HOURS", "24"))


def validate():
    """Valida configurações obrigatórias. Levanta RuntimeError em vez de sys.exit
    para que o dashboard possa capturar e exibir o erro sem encerrar o processo."""
    if LLM_PROVIDER == "openai":
        if not OPENAI_API_KEY or OPENAI_API_KEY.startswith("sk-..."):
            raise RuntimeError(
                "LLM_PROVIDER=openai mas OPENAI_API_KEY não configurada — "
                "preencha no .env ou troque para LLM_PROVIDER=gemini"
            )
    else:  # gemini
        if not GEMINI_API_KEY or GEMINI_API_KEY.startswith("AIza..."):
            raise RuntimeError(
                "LLM_PROVIDER=gemini mas GEMINI_API_KEY não configurada — "
                "obtenha gratuitamente em aistudio.google.com e preencha no .env"
            )

    if not PAPER_TRADING:
        if not POLYGON_PRIVATE_KEY or POLYGON_PRIVATE_KEY in ("0x...", ""):
            raise RuntimeError("LIVE MODE requer POLYGON_PRIVATE_KEY configurada no .env")
        if not POLYGON_WALLET_ADDRESS or POLYGON_WALLET_ADDRESS in ("0x...", ""):
            raise RuntimeError("LIVE MODE requer POLYGON_WALLET_ADDRESS configurada no .env")
