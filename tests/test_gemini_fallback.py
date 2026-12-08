"""Unit tests for GeminiProvider fallback, cooldown, and transient retry behavior."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import errors, types

from src.agent.providers.base import TransientLLMError
from src.agent.providers.gemini import GeminiProvider
from src.config import Settings


def _make_api_error(code: int, message: str = "error") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message}}, None)


def _make_provider(
    models: list[str] | None = None,
    cooldown_seconds: float = 60.0,
) -> GeminiProvider:
    model_list = models or ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash"]
    return GeminiProvider(
        api_key="dummy-key",
        model=model_list[0],
        fallback_models=model_list[1:],
        cooldown_seconds=cooldown_seconds,
    )


def test_default_settings_include_stable_free_gemini_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify default fallback models include 2.5 family models alongside 3.1."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.delenv("LLM_FALLBACK_MODELS", raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.llm_model == "gemini-3.5-flash-lite"
    assert settings.llm_fallback_models == [
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]


async def test_gemini_fallback_on_503_and_cooldown_skips_failed_model() -> None:
    """Verify 503 triggers fallback and puts failing model in temporary cooldown."""
    provider = _make_provider()
    ok_response = SimpleNamespace(text="ok", parsed=None)
    calls: list[str] = []

    async def fake_generate(*, model: str, contents: object, config: object) -> object:
        calls.append(model)
        if model == "gemini-3.5-flash-lite":
            raise _make_api_error(503, "UNAVAILABLE")
        return ok_response

    provider._client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )

    res1 = await provider._generate_with_fallback(
        contents=[],
        config=types.GenerateContentConfig(),
    )
    assert res1 is ok_response
    assert calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # Next call should skip gemini-3.5-flash-lite because it is in cooldown.
    calls.clear()
    res2 = await provider._generate_with_fallback(
        contents=[],
        config=types.GenerateContentConfig(),
    )
    assert res2 is ok_response
    assert calls == ["gemini-3.1-flash-lite"]


async def test_gemini_fallback_on_timeout_and_502() -> None:
    """Verify TimeoutError and 502 trigger fallback to the next model."""
    provider = _make_provider()
    ok_response = SimpleNamespace(text="ok", parsed=None)
    calls: list[str] = []

    async def fake_generate(*, model: str, contents: object, config: object) -> object:
        calls.append(model)
        if model == "gemini-3.5-flash-lite":
            raise TimeoutError("timed out")
        if model == "gemini-3.1-flash-lite":
            raise _make_api_error(502, "BAD_GATEWAY")
        return ok_response

    provider._client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )

    res = await provider._generate_with_fallback(
        contents=[],
        config=types.GenerateContentConfig(),
    )
    assert res is ok_response
    assert calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash"]


async def test_gemini_bypasses_cooldown_when_all_models_cooled_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify provider retries all models in order if every model is in cooldown."""
    monkeypatch.setattr("src.agent.providers.gemini.asyncio.sleep", AsyncMock())
    provider = _make_provider(models=["m1", "m2"], cooldown_seconds=60.0)
    ok_response = SimpleNamespace(text="ok", parsed=None)
    attempt = 0

    async def fake_generate(*, model: str, contents: object, config: object) -> object:
        nonlocal attempt
        attempt += 1
        # Fail first 2 calls (round 1), succeed on 3rd call (round 2, m1).
        if attempt <= 2:
            raise _make_api_error(503, "UNAVAILABLE")
        return ok_response

    provider._client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )

    res = await provider._generate_with_fallback(
        contents=[],
        config=types.GenerateContentConfig(),
    )
    assert res is ok_response
    assert attempt == 3


async def test_gemini_raises_transient_error_after_all_rounds_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify TransientLLMError is raised after all rounds and models fail."""
    sleep_mock = AsyncMock()
    monkeypatch.setattr("src.agent.providers.gemini.asyncio.sleep", sleep_mock)
    provider = _make_provider(models=["m1", "m2"], cooldown_seconds=0.0)

    async def fake_generate(*, model: str, contents: object, config: object) -> object:
        raise _make_api_error(503, "UNAVAILABLE")

    provider._client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )

    with pytest.raises(TransientLLMError, match="All Gemini models failed"):
        await provider._generate_with_fallback(
            contents=[],
            config=types.GenerateContentConfig(),
        )

    assert sleep_mock.await_count == 3


async def test_gemini_does_not_retry_non_transient_400() -> None:
    """Verify non-transient client errors (e.g. 400) fail immediately."""
    provider = _make_provider(models=["m1", "m2"])
    calls: list[str] = []

    async def fake_generate(*, model: str, contents: object, config: object) -> object:
        calls.append(model)
        raise _make_api_error(400, "INVALID_ARGUMENT")

    provider._client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )

    with pytest.raises(errors.APIError):
        await provider._generate_with_fallback(
            contents=[],
            config=types.GenerateContentConfig(),
        )

    assert calls == ["m1"]
