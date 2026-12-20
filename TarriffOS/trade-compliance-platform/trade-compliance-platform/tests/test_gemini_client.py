import asyncio
from types import SimpleNamespace

from pydantic import BaseModel

from app.config import Settings
from app.engine.gri_graph import GeminiClient


class _Answer(BaseModel):
    value: str


def test_gemini_client_uses_stateless_interactions_with_json_schema(monkeypatch):
    request = {}

    class FakeInteractions:
        async def create(self, **kwargs):
            request.update(kwargs)
            return SimpleNamespace(output_text='{"value":"ok"}')

    client = GeminiClient(Settings(gemini_api_key="test-key", _env_file=None))
    fake_client = SimpleNamespace(aio=SimpleNamespace(interactions=FakeInteractions()))
    monkeypatch.setattr(client, "_get", lambda: fake_client)

    result = asyncio.run(client.generate(
        model="gemini-3.5-flash-lite",
        system="Return structured output.",
        prompt="Answer with ok.",
        schema=_Answer,
    ))

    assert result == _Answer(value="ok")
    assert request["model"] == "gemini-3.5-flash-lite"
    assert request["system_instruction"] == "Return structured output."
    assert request["response_format"]["mime_type"] == "application/json"
    assert request["response_format"]["schema"] == _Answer.model_json_schema()
    assert request["generation_config"] == {"temperature": 0.0}
    assert request["store"] is False
