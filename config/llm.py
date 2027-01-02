"""The one place that decides which model the agent uses and who serves it.

With OPENAI_API_KEY set, calls go straight to OpenAI. Otherwise they go through
OpenRouter with OPENROUTER_API_KEY.
"""
from langchain_openai import ChatOpenAI

from config.settings import settings

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def llm_provider() -> str:
    return "OpenAI" if settings.openai_api_key else "OpenRouter"


def make_llm(**overrides) -> ChatOpenAI:
    """Build the chat client. Keyword arguments override the defaults."""
    options = {"request_timeout": 60}
    if settings.openai_api_key:
        options.update(
            model=settings.default_model.split("/")[-1],
            openai_api_key=settings.openai_api_key,
            openai_api_base="https://api.openai.com/v1",
        )
    else:
        options.update(
            model=settings.default_model,
            openai_api_key=settings.openrouter_api_key,
            openai_api_base=OPENROUTER_BASE_URL,
            default_headers={"HTTP-Referer": "https://azoni.ai", "X-Title": "Azoni Moltbook Agent"},
        )
    if "gpt-6" in settings.default_model:
        # Short social posts need no reasoning, and GPT-6 only takes a temperature without it.
        options["reasoning_effort"] = "none"
    options.update(overrides)
    if "gpt-6" not in settings.default_model:
        options.pop("reasoning_effort", None)
    return ChatOpenAI(**options)
