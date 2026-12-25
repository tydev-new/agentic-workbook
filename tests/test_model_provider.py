"""Provider selection. No network calls and no live model."""

from __future__ import annotations

import sys
import types

import pytest

from agent import main


class FakeBedrock:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class FakeOpenAI:
    def __init__(self, client_args=None, model_id=None, params=None):
        self.client_args = client_args
        self.model_id = model_id
        self.params = params


@pytest.fixture
def fake_modules(monkeypatch):
    bedrock = types.ModuleType("strands.models")
    bedrock.BedrockModel = FakeBedrock
    openai = types.ModuleType("strands.models.openai")
    openai.OpenAIModel = FakeOpenAI
    monkeypatch.setitem(sys.modules, "strands.models", bedrock)
    monkeypatch.setitem(sys.modules, "strands.models.openai", openai)
    monkeypatch.delenv("MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("MODEL_ID", raising=False)


def test_bedrock_is_the_default(fake_modules):
    model = main.build_model(max_tokens=2048)
    assert isinstance(model, FakeBedrock)
    assert model.kwargs == {"model_id": main.DEFAULT_MODEL_ID, "max_tokens": 2048}
    assert "temperature" not in model.kwargs


def test_openrouter_uses_the_openai_compatible_client(fake_modules, monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("MODEL_ID", "deepseek/deepseek-v4.1-flash-1214")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    model = main.build_model(max_tokens=2048)
    assert isinstance(model, FakeOpenAI)
    assert model.model_id == "deepseek/deepseek-v4.1-flash-1214"
    assert model.client_args["base_url"] == "https://openrouter.ai/api/v1"
    assert model.client_args["api_key"] == "test-key-not-real"
    assert model.params == {"max_tokens": 2048}


def test_openrouter_needs_a_model_id_and_a_key(fake_modules, monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openrouter")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        main.build_model()
    monkeypatch.setenv("MODEL_ID", "some/model")
    with pytest.raises(RuntimeError):
        main.build_model()
