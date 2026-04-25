"""
Abstração do provider de LLM.

Para trocar entre provedores, edite o .env:
  LLM_PROVIDER=gemini   → Gemini 2.0 Flash (gratuito, padrão para testes)
  LLM_PROVIDER=openai   → GPT-4o (pago, máxima precisão)

O Gemini expõe uma API compatível com OpenAI, então o mesmo SDK funciona para ambos.
"""
import os
from openai import OpenAI

_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower().strip()

if _PROVIDER == "openai":
    _client = OpenAI(api_key=os.getenv("OPENAI_API_KEY", ""))
    MODEL   = "gpt-4o"
else:
    # Gemini via endpoint OpenAI-compatible (sem pacote extra)
    _client = OpenAI(
        api_key=os.getenv("GEMINI_API_KEY", ""),
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    MODEL = "gemini-2.0-flash"


def chat(system: str, user: str, max_tokens: int = 500, timeout: int = 15) -> str:
    """Envia uma mensagem ao LLM ativo e retorna o texto da resposta."""
    response = _client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
        max_tokens=max_tokens,
        temperature=0.1,
        timeout=timeout,
    )
    return response.choices[0].message.content.strip()


def provider_info() -> dict:
    """Retorna nome e modelo do provider ativo."""
    return {"provider": _PROVIDER.upper(), "model": MODEL}
