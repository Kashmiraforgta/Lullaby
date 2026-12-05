"""Pre-flight check: print a clear error when the environment is misconfigured.

  python -m oncall.check_setup
"""
from __future__ import annotations

import os
import sys


def main() -> int:
    ok = True

    def warn(msg: str) -> None:
        nonlocal ok
        ok = False
        print(f"  ✗  {msg}", flush=True)

    def good(msg: str) -> None:
        print(f"  ✓  {msg}", flush=True)

    # Load .env the same way the rest of the system does
    from oncall.config import _load_dotenv, get_settings
    _load_dotenv()
    settings = get_settings()

    print("\n── LLM ──────────────────────────────────────────────")
    model = settings.llm_model
    fallback = settings.llm_fallback_model

    if model.startswith("gemini/"):
        key = os.environ.get("GEMINI_API_KEY", "")
        if key and not key.startswith("your_") and not key.startswith("PASTE"):
            good(f"primary model: {model}  (GEMINI_API_KEY set)")
        else:
            warn(f"primary model: {model}  — GEMINI_API_KEY is not set. "
                 "Get a free key at https://aistudio.google.com → Get API key, then add it to .env")
    elif model.startswith("groq/"):
        key = os.environ.get("GROQ_API_KEY", "")
        if key and not key.startswith("your_") and not key.startswith("PASTE"):
            good(f"primary model: {model}  (GROQ_API_KEY set)")
        else:
            warn(f"primary model: {model}  — GROQ_API_KEY is not set. "
                 "Get a free key at https://console.groq.com → API Keys, then add it to .env")
    elif model.startswith("ollama/"):
        good(f"primary model: {model}  (Ollama – no key needed)")
        import urllib.request, urllib.error  # noqa: E401
        try:
            urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2).read()
            good("Ollama is reachable at localhost:11434")
        except (urllib.error.URLError, OSError):
            warn("Ollama is not reachable at localhost:11434. "
                 "Start it with:  ollama serve   (and  ollama pull qwen2.5:7b  if needed)")
    else:
        good(f"primary model: {model}  (custom LiteLLM provider)")

    if fallback:
        if fallback.startswith("ollama/"):
            good(f"fallback model: {fallback}")
        else:
            good(f"fallback model: {fallback}")
    else:
        print("  –  no fallback model configured (LLM_FALLBACK_MODEL is empty)")

    print("\n── LiteLLM ──────────────────────────────────────────")
    try:
        import litellm  # noqa: F401
        good("litellm is installed")
    except ImportError:
        warn("litellm is not installed.  Run:  pip install -r requirements.txt")

    print("\n── FastAPI / uvicorn ─────────────────────────────────")
    for pkg in ("fastapi", "uvicorn"):
        try:
            __import__(pkg)
            good(f"{pkg} is installed")
        except ImportError:
            warn(f"{pkg} is not installed.  Run:  pip install -r requirements.txt")

    print("\n── Data directory ───────────────────────────────────")
    good(f"data dir: {settings.data_dir}")

    print("\n── Optional integrations ────────────────────────────")
    if settings.slack_webhook_url:
        good(f"Slack webhook configured: {settings.slack_webhook_url[:40]}...")
    else:
        print("  –  SLACK_WEBHOOK_URL not set (stdout notifications only)")

    github_token = os.environ.get("GITHUB_TOKEN", "")
    github_repo = os.environ.get("GITHUB_REPO", "")
    if github_token and github_repo:
        good(f"GitHub configured: repo={github_repo}")
    else:
        print("  –  GITHUB_TOKEN / GITHUB_REPO not set (PR-based fixes disabled)")

    print()
    if ok:
        print("All required configuration is present. Ready to run.\n")
        return 0
    else:
        print("Fix the issues above, then run this check again.\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
