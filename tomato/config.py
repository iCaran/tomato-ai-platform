"""Official OpenAI-compatible routes and standard USD per million text tokens."""

from datetime import UTC, datetime
from decimal import Decimal

REQUEST_SECONDS = 40

# https://ai.google.dev/gemini-api/docs/openai
# https://console.groq.com/docs/openai
ENDPOINTS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
}

# https://ai.google.dev/gemini-api/docs/embeddings#task-types-embeddings-2
# https://ai.google.dev/gemini-api/docs/pricing#gemini-embedding-2
# One string per vector. The OpenAI endpoint omits usage for embeddings.
EMBED_URL = ENDPOINTS["gemini"].removesuffix("chat/completions") + "embeddings"
EMBED_MODEL = "gemini-embedding-2"
EMBED_DIM = 768
EMBED_PREFIX = "task: sentence similarity | query: "
EMBED_USD_PER_MILLION = Decimal("0.20")

# https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite
# https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash
# https://console.groq.com/docs/model/openai/gpt-oss-20b
# https://console.groq.com/docs/model/openai/gpt-oss-120b
LITE = "gemini-3.5-flash-lite"
FLASH = "gemini-3.8-flash"
SMALL = "openai/gpt-oss-20b"
LARGE = "openai/gpt-oss-120b"
MODELS = {
    LITE: ("gemini", "0.30", "2.50"),
    FLASH: ("gemini", "0.75", "3.75"),
    SMALL: ("groq", "0.17", "0.36"),
    LARGE: ("groq", "0.33", "0.71"),
}
# Product preference, not a benchmark. Speed ties use the cheaper model.
QUALITY_ORDER = (FLASH, LARGE, LITE, SMALL)


def prices(model, now=None):
    if model == FLASH and (now or datetime.now(UTC)).year >= 2027:
        return Decimal("1.50"), Decimal("7.50")
    return tuple(map(Decimal, MODELS[model][1:]))


# Only the first parallel call needs the signature. For imported unsigned history see
# https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking/thought-signatures
IMPORTED_SIGNATURE = "skip_thought_signature_validator"
# Groq may send usage in x_groq on the finish delta and reasoning on messages.
# https://console.groq.com/docs/api-reference and https://console.groq.com/docs/reasoning
PRIVATE_FIELDS = {
    "groq": {"x_groq", "reasoning", "reasoning_format", "include_reasoning", "executed_tools"},
    "gemini": {"google", "extra_content", "extra_body", "thought_signature"},
}

EVAL_MAX_TOKENS = 1_024
EVAL_DAILY_INR = "50"
EVAL_MAX_RPM = 120
EVAL_TOKEN_BUDGET = 100_000
EVAL_MAX_INR = 25
