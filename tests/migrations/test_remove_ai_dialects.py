"""Check the AI catalog removal against populated, historical PostgreSQL tables."""

from alembic import command
import pytest
import sqlalchemy as sa


_PREVIOUS = "b815c8903e42"
_REMOVE_AI_DIALECTS = "7d3c1fb0a286"


@pytest.mark.database
def test_remove_ai_dialects_keeps_providers_and_model_relationships(historical_database):
  config, database_url = historical_database
  command.upgrade(config, _PREVIOUS)
  engine = sa.create_engine(database_url)
  try:
    with engine.begin() as connection:
      for statement in (
        """
        INSERT INTO inkcre.ai_dialects (id, description, config_schema)
        VALUES
          ('core.openai-responses.v1', 'OpenAI Responses', '{"type":"object"}'),
          ('custom.ai.v1', 'Custom dialect', '{"required":["custom_setting"]}')
        """,
        """
        INSERT INTO inkcre.ai_providers (id, name, dialect, config, enabled)
        VALUES
          (1, 'Responses', 'core.openai-responses.v1',
              '{"api_key":"test-key","reasoning_effort":"xhigh"}', true),
          (2, 'Custom', 'custom.ai.v1', '{"custom_setting":{"retained":true}}', false)
        """,
        """
        INSERT INTO inkcre.ai_models (id, provider, native_model_id, capabilities)
        VALUES
          (10, 1, 'local-chat',
            '[{"type":"chat","input_modalities":["text"],"output_modalities":["text"]}]'),
          (20, 2, 'local-embedding',
            '[{"type":"embedding","input_modalities":["text"],"output_modalities":["vector"]}]')
        """,
        """
        INSERT INTO inkcre.embedding_profiles (id, ai_model, dimensions) VALUES (30, 20, 2)
        """,
        """
        INSERT INTO inkcre.agents (id, name, system_prompt, model, max_model_calls_per_turn)
        VALUES (40, 'Fixture', 'Test prompt', 10, 1)
        """,
      ):
        connection.exec_driver_sql(statement)

    snapshots = (
      "SELECT * FROM inkcre.ai_providers ORDER BY id",
      "SELECT * FROM inkcre.ai_models ORDER BY id",
      "SELECT * FROM inkcre.embedding_profiles ORDER BY id",
      "SELECT * FROM inkcre.agents ORDER BY id",
    )
    with engine.connect() as connection:
      before = [connection.exec_driver_sql(query).all() for query in snapshots]

    command.upgrade(config, _REMOVE_AI_DIALECTS)
    with pytest.raises(RuntimeError, match="Restore a pre-upgrade backup"):
      command.downgrade(config, _PREVIOUS)

    inspector = sa.inspect(engine)
    assert not inspector.has_table("ai_dialects", schema="inkcre")
    assert inspector.get_foreign_keys("ai_providers", schema="inkcre") == []
    for table, column, target in (
      ("ai_models", "provider", "ai_providers"),
      ("embedding_profiles", "ai_model", "ai_models"),
      ("agents", "model", "ai_models"),
    ):
      assert any(
        fk["constrained_columns"] == [column] and fk["referred_table"] == target
        for fk in inspector.get_foreign_keys(table, schema="inkcre")
      )
    with engine.connect() as connection:
      assert [connection.exec_driver_sql(query).all() for query in snapshots] == before
  finally:
    engine.dispose()
