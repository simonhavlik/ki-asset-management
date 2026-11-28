"""Scheduled work goes to the background provider; people get the fast one."""
from unittest import mock

from app.utils import llm_provider


class _Response:
    def __init__(self, text, status=200):
        self.status_code = status
        self._text = text

    def json(self):
        return {"choices": [{"message": {"content": self._text}}]}


def _env(monkeypatch):
    monkeypatch.setenv("LLM_BACKGROUND_BASE_URL", "https://node1.example.com/v1")
    monkeypatch.setenv("LLM_BACKGROUND_API_KEY", "k")
    monkeypatch.setenv("LLM_BACKGROUND_MODEL", "bonsai-2.5-27b")


def test_background_block_uses_background_provider(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setattr(llm_provider, "active_provider", lambda: ("fast", "https://fast.example.com/v1", "m"))
    with mock.patch.object(llm_provider.requests, "post", return_value=_Response("CSU")) as post:
        with llm_provider.background_work():
            assert llm_provider.complete([{"role": "user", "content": "x"}], max_tokens=10, temperature=0) == "CSU"
    url = post.call_args.args[0]
    body = post.call_args.kwargs["json"]
    assert url == "https://node1.example.com/v1/chat/completions"
    assert body["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "xhigh"}
    assert body["max_tokens"] > 10 and body["temperature"] >= 0.6


def test_outside_background_block_uses_fast_provider(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setattr(llm_provider, "active_provider", lambda: ("fast", "https://fast.example.com/v1", "m"))
    with mock.patch.object(llm_provider.requests, "post", return_value=_Response("ok")) as post:
        assert llm_provider.complete([{"role": "user", "content": "x"}]) == "ok"
    assert post.call_args.args[0] == "https://fast.example.com/v1/chat/completions"


def test_background_failure_falls_back_to_fast(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setattr(llm_provider, "active_provider", lambda: ("fast", "https://fast.example.com/v1", "m"))
    replies = [_Response("", 502), _Response("fallback")]
    with mock.patch.object(llm_provider.requests, "post", side_effect=replies) as post:
        with llm_provider.background_work():
            assert llm_provider.complete([{"role": "user", "content": "x"}]) == "fallback"
    assert post.call_count == 2


def test_fast_env_override_wins_over_database(monkeypatch):
    from app import create_app
    app = create_app()
    monkeypatch.setenv("LLM_FAST_BASE_URL", "https://api.literouter.com/v1")
    monkeypatch.setenv("LLM_FAST_API_KEY", "k")
    monkeypatch.setenv("LLM_FAST_MODEL", "deepseek-v4.1-flash:free")
    with app.app_context():
        assert llm_provider.active_provider() == ("k", "https://api.literouter.com/v1", "deepseek-v4.1-flash:free")
        with mock.patch.object(llm_provider.requests, "post", return_value=_Response("CSU")) as post:
            llm_provider.complete([{"role": "user", "content": "x"}], max_tokens=10)
        assert post.call_args.kwargs["json"]["chat_template_kwargs"]["thinking"] is False
