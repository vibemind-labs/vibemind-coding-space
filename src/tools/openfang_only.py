"""Single switch for the model backend policy.

With ``LLM_BACKEND=openfang`` the engine reaches a model only through the local
OpenFang daemon. Every backend that needs a provider key (Anthropic, OpenAI,
OpenRouter) or its own CLI login is off, even when such a key is present in the
environment. There is no fallback: if OpenFang cannot answer, the call fails.
"""

import os


def openfang_only() -> bool:
    """True when key-based model backends are forbidden."""
    return os.environ.get("LLM_BACKEND", "").strip().lower() == "openfang"
