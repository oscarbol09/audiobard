
"""Tests for the Ollama LLM client."""

from __future__ import annotations

import builtins
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from audiobard.llm.ollama_client import OllamaClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeOllamaAsyncClient:
    """Minimal stand-in for ollama.AsyncClient."""

    instances: list[FakeOllamaAsyncClient] = []

    def __init__(self, *, host: str, timeout: float) -> None:
        self.host = host
        self.timeout = timeout
        self.chat_calls: list[dict] = []
        self.response_content = '{"result": "success"}'
        self.__class__.instances.append(self)

    async def chat(self, **kwargs):
        self.chat_calls.append(kwargs)
        return SimpleNamespace(
            message=SimpleNamespace(content=self.response_content)
        )


@pytest.fixture
def fake_ollama(monkeypatch):
    """Install a fake ollama module and reset its client instances."""

    FakeOllamaAsyncClient.instances.clear()

    module = ModuleType("ollama")
    module.AsyncClient = FakeOllamaAsyncClient

    monkeypatch.setitem(sys.modules, "ollama", module)

    return FakeOllamaAsyncClient


class ExampleResult(BaseModel):
    result: str


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_default_configuration():
    client = OllamaClient()

    assert client.model == "qwen2.5:7b"
    assert client.base_url == "http://localhost:11434"
    assert client.temperature == 0.2
    assert client.timeout == 120.0
    assert client.max_retries == 3


def test_custom_configuration():
    client = OllamaClient(
        model="llama3.1:8b",
        base_url="http://127.0.0.1:11434",
        temperature=0.5,
        timeout=600.0,
        max_retries=5,
    )

    assert client.model == "llama3.1:8b"
    assert client.base_url == "http://127.0.0.1:11434"
    assert client.temperature == 0.5
    assert client.timeout == 600.0
    assert client.max_retries == 5


def test_timeout_is_passed_to_base_client():
    client = OllamaClient(timeout=600.0)

    assert client.timeout == 600.0


# ---------------------------------------------------------------------------
# Raw Ollama API calls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_raw_call_passes_configuration_and_schema(fake_ollama):
    client = OllamaClient(
        model="qwen2.5:7b",
        base_url="http://localhost:11434",
        temperature=0.4,
        timeout=600.0,
    )

    schema = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "required": ["result"],
    }

    result = await client._raw_call("Test prompt", schema)

    assert result == '{"result": "success"}'

    assert len(fake_ollama.instances) == 1
    sdk_client = fake_ollama.instances[0]

    assert sdk_client.host == "http://localhost:11434"
    assert sdk_client.timeout == 600.0

    assert sdk_client.chat_calls == [
        {
            "model": "qwen2.5:7b",
            "messages": [
                {"role": "user", "content": "Test prompt"}
            ],
            "format": schema,
            "options": {"temperature": 0.4},
        }
    ]


@pytest.mark.asyncio
async def test_raw_call_uses_default_timeout(fake_ollama):
    client = OllamaClient()

    await client._raw_call("Test prompt", {})

    assert len(fake_ollama.instances) == 1
    assert fake_ollama.instances[0].timeout == 120.0


@pytest.mark.asyncio
async def test_raw_call_returns_response_content(fake_ollama):
    client = OllamaClient()

    fake_ollama.instances.clear()

    result = await client._raw_call("Test prompt", {})

    assert isinstance(result, str)
    assert result == '{"result": "success"}'


@pytest.mark.asyncio
async def test_raw_call_rejects_non_string_content(fake_ollama):
    client = OllamaClient()

    original_chat = FakeOllamaAsyncClient.chat

    async def chat_with_invalid_content(self, **kwargs):
        return SimpleNamespace(message=SimpleNamespace(content=None))

    FakeOllamaAsyncClient.chat = chat_with_invalid_content

    try:
        with pytest.raises(RuntimeError, match="empty response message"):
            await client._raw_call("Test prompt", {})
    finally:
        FakeOllamaAsyncClient.chat = original_chat


@pytest.mark.asyncio
async def test_raw_call_propagates_sdk_errors(fake_ollama):
    client = OllamaClient()

    async def failing_chat(self, **kwargs):
        raise ConnectionError("Ollama server unavailable")

    monkeypatch_method = FakeOllamaAsyncClient.chat
    FakeOllamaAsyncClient.chat = failing_chat

    try:
        with pytest.raises(ConnectionError, match="Ollama server unavailable"):
            await client._raw_call("Test prompt", {})
    finally:
        FakeOllamaAsyncClient.chat = monkeypatch_method


@pytest.mark.asyncio
async def test_missing_ollama_dependency(monkeypatch):
    client = OllamaClient()

    original_import = builtins.__import__

    def import_without_ollama(name, *args, **kwargs):
        if name == "ollama":
            raise ImportError("No module named 'ollama'")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_ollama)

    with pytest.raises(
        ImportError,
        match=r"ollama package is required: pip install audiobard\[llm-ollama\]",
    ):
        await client._raw_call("Test prompt", {})


# ---------------------------------------------------------------------------
# Inherited retry and response validation behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_with_retry_returns_valid_response(monkeypatch):
    client = OllamaClient(max_retries=2)

    raw_call = AsyncMock(return_value='{"result": "success"}')
    monkeypatch.setattr(client, "_raw_call", raw_call)

    result = await client._call_with_retry(
        prompt="Test prompt",
        schema=ExampleResult.model_json_schema(),
        model_cls=ExampleResult,
    )

    assert result == ExampleResult(result="success")
    raw_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_call_with_retry_retries_invalid_json(monkeypatch):
    client = OllamaClient(max_retries=2)

    raw_call = AsyncMock(
        side_effect=[
            "This is not JSON",
            '{"result": "success"}',
        ]
    )
    monkeypatch.setattr(client, "_raw_call", raw_call)

    sleep = AsyncMock()
    monkeypatch.setattr("audiobard.llm.base.asyncio.sleep", sleep)
    monkeypatch.setattr("audiobard.llm.base._backoff", lambda _: 0.0)

    result = await client._call_with_retry(
        prompt="Test prompt",
        schema=ExampleResult.model_json_schema(),
        model_cls=ExampleResult,
    )

    assert result == ExampleResult(result="success")
    assert raw_call.await_count == 2
    sleep.assert_awaited_once_with(0.0)


@pytest.mark.asyncio
async def test_call_with_retry_retries_schema_validation_error(monkeypatch):
    client = OllamaClient(max_retries=2)

    raw_call = AsyncMock(
        side_effect=[
            '{"result": 123}',
            '{"result": "success"}',
        ]
    )
    monkeypatch.setattr(client, "_raw_call", raw_call)

    monkeypatch.setattr(
        "audiobard.llm.base.asyncio.sleep",
        AsyncMock(),
    )
    monkeypatch.setattr("audiobard.llm.base._backoff", lambda _: 0.0)

    result = await client._call_with_retry(
        prompt="Test prompt",
        schema=ExampleResult.model_json_schema(),
        model_cls=ExampleResult,
    )

    assert result == ExampleResult(result="success")
    assert raw_call.await_count == 2


@pytest.mark.asyncio
async def test_call_with_retry_raises_after_exhaustion(monkeypatch):
    client = OllamaClient(max_retries=2)

    raw_call = AsyncMock(side_effect=ConnectionError("Connection refused"))
    monkeypatch.setattr(client, "_raw_call", raw_call)

    monkeypatch.setattr(
        "audiobard.llm.base.asyncio.sleep",
        AsyncMock(),
    )
    monkeypatch.setattr("audiobard.llm.base._backoff", lambda _: 0.0)

    with pytest.raises(RuntimeError, match="failed after 2 attempts"):
        await client._call_with_retry(
            prompt="Test prompt",
            schema=ExampleResult.model_json_schema(),
            model_cls=ExampleResult,
        )

    assert raw_call.await_count == 2
