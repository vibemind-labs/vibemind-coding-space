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


def no_outside_services() -> bool:
    """True when the run must not contact any service except OpenFang.

    The defaults of the engine point at ports that other programs use on a
    developer machine (a browser check on :3100, a desktop automation backend
    on :8007, a vector store on :6333, the engine API on :8000). In
    OpenFang-only mode those calls are switched off, not redirected.
    """
    return openfang_only()
