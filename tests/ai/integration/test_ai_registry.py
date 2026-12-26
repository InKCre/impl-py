"""Real PostgreSQL proof for shared AI facts and database-owned invariants."""

import datetime

import pytest
import sqlalchemy
import sqlalchemy.exc

from inkcre_core.business.ai import (
  requirements,
  AIManager,
  AIModelDisabledError,
  AIProviderDisabledError,
  InvalidAIProviderConfigError,
  UnknownAIDialectError,
)
from tests.database import TestSession
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  ChatCapability,
  EmbeddingCapability,
  EmbeddingProfileModel,
)


pytestmark = pytest.mark.database


async def test_ai_facts_round_trip_typed_capabilities_and_database_invariants(
  create_model, seed_record
):
  created = create_model(
    EmbeddingCapability(input_modalities=("text",), output_modalities=("vector",)),
    ChatCapability(
      input_modalities=("text",),
      output_modalities=("text",),
      features=("tool_calling",),
    ),
    native_model_id="integration-model",
    config={"api_key": "test-key", "base_url": "https://provider.example/v1"},
  )
  profile_id = seed_record(EmbeddingProfileModel(ai_model=created.id, dimensions=2)).id
  with TestSession() as db:
    model = db.get(AIModelModel, created.id)
    provider = db.get(AIProviderModel, created.provider)
    profile = db.get(EmbeddingProfileModel, profile_id)
    assert model is not None and model.id is not None
    assert provider is not None and profile is not None
    assert [capability.type for capability in model.capabilities] == [
      "chat",
      "embedding",
    ]
    assert profile.created_at.tzinfo is not None
    prior = profile.updated_at
    profile.name = "updated"
    db.add(profile)
    db.commit()
    db.refresh(profile)
    assert isinstance(profile.updated_at, datetime.datetime)
    assert profile.updated_at > prior

    loaded = await AIManager.get_model(model.id)
    assert loaded is not None
    assert loaded.native_model_id == "integration-model"
    target = await AIManager._load_target_async(model.id)
    assert (target.model.id, target.provider.id) == (model.id, created.provider)

    provider.enabled = False
    db.commit()
    with pytest.raises(AIProviderDisabledError):
      await AIManager._load_target_async(model.id)
    model.enabled = False
    db.commit()
    with pytest.raises(AIModelDisabledError):
      await AIManager._load_target_async(model.id)

    model.native_model_id = "forbidden-change"
    db.add(model)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
      db.commit()
    db.rollback()


@pytest.mark.parametrize(
  ("dialect", "config", "execution_error"),
  [
    ("custom.remote-ai.v1", {"custom_setting": True}, UnknownAIDialectError),
    ("core.openai-compatible.v1", {"api_key": ""}, InvalidAIProviderConfigError),
    ("core.alibaba-model-studio.v1", {"api_key": ""}, InvalidAIProviderConfigError),
    ("core.openai-responses.v1", {"api_key": ""}, InvalidAIProviderConfigError),
  ],
)
async def test_persisted_provider_must_have_valid_local_adapter_to_execute(
  dialect, config, execution_error, create_model
):
  model = create_model(
    ChatCapability(input_modalities=("text",), output_modalities=("text",)),
    dialect=dialect,
    config=config,
  )
  with TestSession() as db:
    provider = db.get(AIProviderModel, model.provider)
    assert provider is not None
    assert provider.dialect == dialect and provider.config == config
  model_id = model.id
  assert model_id is not None
  assert await AIManager.get_model(model_id) is not None
  assert not await AIManager.can_execute(model_id, requirements.chat())
  with pytest.raises(execution_error):
    await AIManager.chat(model_id, ())
