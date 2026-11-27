"""Read the active language-model provider from the application's database."""

import logging
from urllib.parse import urlsplit
from uuid import uuid4

from flask import g
import requests
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..extensions import db
from ..models import SystemSettings

logger = logging.getLogger(__name__)
SETTING_KEYS = ("llm_openai_api_key", "llm_openai_base_url", "llm_model")


def active_provider():
    """Resolve all three settings together, once per Flask app context."""
    if "active_llm_provider" not in g:
        try:
            with db.engine.connect() as conn:
                rows = conn.execute(
                    select(SystemSettings.key, SystemSettings.value).where(
                        SystemSettings.key.in_(SETTING_KEYS)
                    )
                )
                settings = {key: value for key, value in rows}
        except SQLAlchemyError:
            logger.warning("Could not read active LLM settings")
            settings = {}

        key, base, model = (str(settings.get(name) or "").strip() for name in SETTING_KEYS)
        parsed = urlsplit(base)
        if key and model and parsed.scheme == "https" and parsed.hostname and not (
            parsed.username or parsed.password or parsed.query or parsed.fragment
        ):
            g.active_llm_provider = (key, base.rstrip("/"), model)
        else:
            g.active_llm_provider = None
    return g.active_llm_provider


def complete(messages, max_tokens=500, temperature=0.5, timeout=60):
    """Send a chat completion using the current PostgreSQL provider."""
    provider = active_provider()
    if provider is None:
        return None
    key, base, model = provider
    headers = {"Authorization": f"Bearer {key}"}
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if urlsplit(base).hostname == "opencode.ai":
        if "llm_session_id" not in g:
            g.llm_session_id = str(uuid4())
        headers["x-opencode-session"] = g.llm_session_id
        headers["User-Agent"] = "curl/8.5.0"
        payload["reasoning_effort"] = "off"
    elif urlsplit(base).hostname == "api.deepseek.com":
        # DeepSeek thinks at "high" by default, which eats small max_tokens budgets.
        payload["reasoning_effort"] = "none"
    try:
        response = requests.post(
            f"{base}/chat/completions", headers=headers, json=payload,
            timeout=timeout, allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("Active LLM provider returned HTTP %s", response.status_code)
            return None
        return response.json()["choices"][0]["message"]["content"].strip()
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
        logger.warning("Active LLM provider did not return a usable completion")
        return None
