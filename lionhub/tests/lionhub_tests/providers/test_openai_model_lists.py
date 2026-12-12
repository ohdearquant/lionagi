"""The OpenAI model lists are read from openai/models.yaml through the shared model-data reader."""

from __future__ import annotations

from importlib import resources

import lionhub.providers._chat_schemas as schemas
from lionhub.providers._model_data import provider_models


def test_the_lists_are_the_ones_the_openai_section_names():
    data = provider_models("lionhub.providers.openai", "openai")
    audio = data.section("audio_models", required=True)

    assert schemas.CHAT_MODELS == data.strings("chat_models", required=True)
    assert schemas.EMBEDDING_MODELS == data.strings("embedding_models", required=True)
    assert schemas.IMAGE_MODELS == data.strings("image_models", required=True)
    assert schemas.MODERATION_MODELS == data.strings("moderation_models", required=True)
    assert schemas.AUDIO_MODELS == {
        kind: list(audio.strings(kind, required=True)) for kind in audio.keys()
    }


def test_reasoning_models_are_the_listed_chat_models_with_a_reasoning_prefix():
    assert "gpt-5" in schemas.REASONING_MODELS
    assert "o3-mini" in schemas.REASONING_MODELS
    assert "gpt-4o" not in schemas.REASONING_MODELS
    assert set(schemas.REASONING_MODELS) <= set(schemas.CHAT_MODELS)
    assert schemas.classify_openai_chat_model("openai/gpt-5-mini") == "reasoning"
    assert schemas.classify_openai_chat_model("gpt-4.1") == "non_reasoning"
    assert schemas.classify_openai_chat_model("gpt-unlisted") == "unlisted"


def test_there_is_one_openai_model_file():
    providers = resources.files("lionhub.providers")

    assert not providers.joinpath("openai_models.yaml").is_file()
    assert providers.joinpath("openai", "models.yaml").is_file()
