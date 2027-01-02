"""Language-model providers: a fast one for people, a slow free one for scheduled jobs.

Fast (default): used for anything a person waits on (blog tools, admin actions,
registration). LLM_FAST_API_KEY / LLM_FAST_BASE_URL / LLM_FAST_MODEL when all three are
set, otherwise the active provider in the database (admin settings).

Background: optional, configured only through environment variables, used for work no one
waits on (code running inside ``background_work()``, which every scheduled job enters):

    LLM_BACKGROUND_BASE_URL          e.g. https://node1.verxl.com/v1 (Bonsai on bulbasaur)
    LLM_BACKGROUND_API_KEY
    LLM_BACKGROUND_MODEL             e.g. bonsai-2.5-27b
    LLM_BACKGROUND_REASONING_EFFORT  default xhigh
    LLM_BACKGROUND_THINKING_TOKENS   extra token budget for reasoning, default 12000
    LLM_BACKGROUND_TIMEOUT           seconds, default 1800

If the background provider is missing or fails, the call falls back to the fast provider,
so a job never stops because the GPU host is offline.
"""

import contextlib
import contextvars
import logging
import os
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
_BACKGROUND = contextvars.ContextVar("llm_background_work", default=False)


@contextlib.contextmanager
def background_work():
    """Route language-model calls made inside this block to the background provider."""
    token = _BACKGROUND.set(True)
    try:
        yield
    finally:
        _BACKGROUND.reset(token)


def _valid_base(base):
    parsed = urlsplit(base)
    return parsed.scheme == "https" and parsed.hostname and not (
        parsed.username or parsed.password or parsed.query or parsed.fragment
    )


def background_provider():
    """(key, base, model, effort) from the environment, or None when not configured."""
    key, base, model = (os.environ.get(name, "").strip() for name in (
        "LLM_BACKGROUND_API_KEY", "LLM_BACKGROUND_BASE_URL", "LLM_BACKGROUND_MODEL"))
    if not (key and model and _valid_base(base)):
        return None
    effort = os.environ.get("LLM_BACKGROUND_REASONING_EFFORT", "xhigh").strip() or "xhigh"
    return key, base.rstrip("/"), model, effort


def _env_number(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _complete_background(provider, messages, max_tokens, temperature):
    """One slow, thinking call. Returns the answer text or None."""
    key, base, model, effort = provider
    thinking = effort not in ("none", "off")
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens + (_env_number("LLM_BACKGROUND_THINKING_TOKENS", 12000) if thinking else 0),
        # Greedy decoding makes thinking models loop; keep a little temperature.
        "temperature": max(temperature, 0.6) if thinking else temperature,
        "reasoning_effort": effort,
        # llama-server (Bonsai) switches thinking through the chat template.
        "chat_template_kwargs": {"enable_thinking": thinking, "reasoning_effort": effort},
    }
    timeout = _env_number("LLM_BACKGROUND_TIMEOUT", 1800)
    try:
        # node1 sends filler bytes while the request waits for the GPU, so the read
        # timeout only has to cover the gap between bytes; the total is bounded by the job.
        response = requests.post(
            f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}", "X-Title": "ki-asset-management"},
            json=payload, timeout=(15, timeout), allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("Background LLM provider returned HTTP %s", response.status_code)
            return None
        content = response.json()["choices"][0]["message"]["content"]
        return content.strip() if content else None
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
        logger.warning("Background LLM provider did not return a usable completion")
        return None


def _env_fast_provider():
    """LLM_FAST_* environment override for the fast provider, or None."""
    key, base, model = (os.environ.get(name, "").strip() for name in (
        "LLM_FAST_API_KEY", "LLM_FAST_BASE_URL", "LLM_FAST_MODEL"))
    if key and model and _valid_base(base):
        return key, base.rstrip("/"), model
    return None


def visual_provider():
    """(key, base, model) for multimodal screenshot recognition (verxl-visual).

    Uses LLM_VISUAL_* if explicitly set; otherwise reuses the Verxl fast/background
    credentials with model ``LLM_VISUAL_MODEL`` (default ``verxl-visual``).
    """
    key = os.environ.get("LLM_VISUAL_API_KEY", "").strip()
    base = os.environ.get("LLM_VISUAL_BASE_URL", "").strip()
    model = os.environ.get("LLM_VISUAL_MODEL", "").strip()
    if key and model and _valid_base(base):
        return key, base.rstrip("/"), model
    fallback = _env_fast_provider() or active_provider()
    if fallback is not None:
        fkey, fbase, fmodel = fallback
        use_key = key or fkey
        use_base = base.rstrip("/") if _valid_base(base) else fbase
        use_model = model or ("verxl-visual" if "verxl.com" in use_base else fmodel)
        if use_key and use_model and _valid_base(use_base):
            return use_key, use_base, use_model
    bg = background_provider()
    if bg is not None:
        bkey, bbase, bmodel, _ = bg
        use_model = model or ("verxl-visual" if "verxl.com" in bbase else bmodel)
        return bkey, bbase, use_model
    return None


def complete_visual(messages, max_tokens=2400, temperature=0.1, timeout=120):
    """Send a multimodal chat completion (images + text) via the visual route."""
    provider = visual_provider()
    if provider is None:
        return None
    key, base, model = provider
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Title": "ki-asset-management",
    }
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    try:
        response = requests.post(
            f"{base}/chat/completions", headers=headers, json=payload,
            timeout=(15, timeout), allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("Visual LLM provider (%s) returned HTTP %s", model, response.status_code)
            return None
        content = response.json()["choices"][0]["message"]["content"]
        return content.strip() if content else None
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
        logger.warning("Visual LLM provider did not return a usable completion")
        return None


def active_provider():
    """Resolve all three settings together, once per Flask app context.

    LLM_FAST_API_KEY / LLM_FAST_BASE_URL / LLM_FAST_MODEL, when all set, win over the
    admin settings; clear them to hand control back to the database.
    """
    if "active_llm_provider" not in g and _env_fast_provider() is not None:
        g.active_llm_provider = _env_fast_provider()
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
        if key and model and _valid_base(base):
            g.active_llm_provider = (key, base.rstrip("/"), model)
        else:
            g.active_llm_provider = None
    return g.active_llm_provider


def complete(messages, max_tokens=500, temperature=0.5, timeout=60):
    """Send a chat completion: background provider inside background_work(), else the fast one."""
    if _BACKGROUND.get():
        slow = background_provider()
        if slow is not None:
            text = _complete_background(slow, messages, max_tokens, temperature)
            if text:
                return text
            logger.warning("Background LLM failed; falling back to the fast provider")
    provider = active_provider()
    if provider is None:
        return None
    key, base, model = provider
    headers = {"Authorization": f"Bearer {key}", "X-Title": "ki-asset-management"}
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
    elif urlsplit(base).hostname == "api.literouter.com":
        # LiteRouter's free DeepSeek also thinks by default and ignores reasoning_effort;
        # only the chat-template switch turns it off.
        payload["chat_template_kwargs"] = {"thinking": False, "enable_thinking": False}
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
