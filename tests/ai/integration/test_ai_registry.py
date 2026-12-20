"""Real PostgreSQL proof for shared AI facts and database-owned invariants."""

import datetime
import time

import pytest
import sqlalchemy
import sqlalchemy.exc

from inkcre_core.business.ai import (
  AIExecutionRequirement,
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


def _cleanup(provider_id: int | None) -> None:
  if provider_id is None:
    return
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "DELETE FROM inkcre.embedding_profiles WHERE ai_model IN "
        "(SELECT id FROM inkcre.ai_models WHERE provider = :provider)"
      ),
      {"provider": provider_id},
    )
    db.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.ai_models WHERE provider = :provider"),
      {"provider": provider_id},
    )
    db.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.ai_providers WHERE id = :provider"),
      {"provider": provider_id},
    )
    db.commit()


def test_ai_facts_round_trip_typed_capabilities_and_database_invariants(
  async_runner, sql_reads
):
  provider_id: int | None = None
  try:
    with TestSession() as db:
      provider = AIProviderModel(
        name="integration provider",
        dialect="core.openai-compatible.v1",
        config={"api_key": "test-key", "base_url": "https://provider.example/v1"},
      )
      db.add(provider)
      db.flush()
      provider_id = provider.id
      assert provider_id is not None
      model = AIModelModel(
        provider=provider_id,
        native_model_id="integration-model",
        capabilities=(
          EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
          ChatCapability(
            input_modalities=["text"],
            output_modalities=["text"],
            features=["tool_calling"],
          ),
        ),
      )
      db.add(model)
      db.flush()
      assert model.id is not None
      profile = EmbeddingProfileModel(ai_model=model.id, dimensions=2)
      db.add(profile)
      db.commit()
      db.refresh(model)
      db.refresh(profile)

      assert [capability.type for capability in model.capabilities] == [
        "chat",
        "embedding",
      ]
      assert profile.created_at.tzinfo is not None
      prior = profile.updated_at
      time.sleep(0.002)
      profile.name = "updated"
      db.add(profile)
      db.commit()
      db.refresh(profile)
      assert isinstance(profile.updated_at, datetime.datetime)
      assert profile.updated_at > prior

      loaded = async_runner.run(AIManager.get_model(model.id))
      assert loaded is not None
      assert loaded.native_model_id == "integration-model"
      sql_reads.clear()
      target = async_runner.run(AIManager._load_target_async(model.id))
      assert (target.model.id, target.provider.id) == (model.id, provider_id)
      assert len(sql_reads) == 1

      provider.enabled = False
      db.commit()
      with pytest.raises(AIProviderDisabledError):
        async_runner.run(AIManager._load_target_async(model.id))
      model.enabled = False
      db.commit()
      with pytest.raises(AIModelDisabledError):
        async_runner.run(AIManager._load_target_async(model.id))

      model.native_model_id = "forbidden-change"
      db.add(model)
      with pytest.raises(sqlalchemy.exc.IntegrityError):
        db.commit()
      db.rollback()
  finally:
    _cleanup(provider_id)


@pytest.mark.parametrize(
  ("dialect", "config", "execution_error"),
  [
    ("custom.remote-ai.v1", {"custom_setting": True}, UnknownAIDialectError),
    ("core.openai-compatible.v1", {"api_key": ""}, InvalidAIProviderConfigError),
    ("core.alibaba-model-studio.v1", {"api_key": ""}, InvalidAIProviderConfigError),
    ("core.openai-responses.v1", {"api_key": ""}, InvalidAIProviderConfigError),
  ],
)
def test_persisted_provider_must_have_valid_local_adapter_to_execute(
  async_runner, dialect, config, execution_error
):
  provider_id = None
  try:
    with TestSession() as db:
      provider = AIProviderModel(
        name="peer-specific provider", dialect=dialect, config=config
      )
      db.add(provider)
      db.flush()
      provider_id = provider.id
      assert provider_id is not None
      model = AIModelModel(
        provider=provider_id,
        native_model_id="peer-specific-model",
        capabilities=(
          ChatCapability(input_modalities=["text"], output_modalities=["text"]),
        ),
      )
      db.add(model)
      db.flush()
      model_id = model.id
      assert model_id is not None
      db.commit()
      db.refresh(provider)
      assert provider.dialect == dialect
      assert provider.config == config

    assert async_runner.run(AIManager.get_model(model_id)) is not None
    requirement = AIExecutionRequirement("chat", frozenset({"text"}), frozenset({"text"}))
    assert not async_runner.run(AIManager.can_execute(model_id, requirement))
    with pytest.raises(execution_error):
      async_runner.run(AIManager.chat(model_id, ()))
  finally:
    _cleanup(provider_id)
