"""Index media alongside text. Preserve historical USD charges at face value."""

from alembic import op

revision = "e843bc076d12"
down_revision = "c51f8d9a7a02"
branch_labels = None
depends_on = None


def upgrade() -> None:
  ledger = "inkcre_internal.ai_cost_reservations"
  for term in ("reserved", "settled"):
    op.execute(f"ALTER TABLE {ledger} RENAME {term}_nusd TO {term}_nano")
  op.execute(f"""
    ALTER TABLE {ledger}
      ADD currency text NOT NULL DEFAULT 'USD' CHECK (currency IN ('USD','CNY')),
      ADD visual_tokens bigint CHECK (visual_tokens >= 0),
      ADD reserved_nusd bigint GENERATED ALWAYS AS
        (CASE WHEN currency = 'USD' THEN reserved_nano END) STORED,
      ADD settled_nusd bigint GENERATED ALWAYS AS
        (CASE WHEN currency = 'USD' THEN settled_nano END) STORED
  """)
  op.execute("""
    ALTER TABLE inkcre.embedding_profiles ADD media boolean NOT NULL DEFAULT false,
      ADD CONSTRAINT ck_embedding_profiles_modes CHECK (NOT (segmented AND media))
  """)
  op.execute("""
    CREATE TABLE inkcre_internal.media_features (
      target uuid NOT NULL REFERENCES inkcre_internal.semantic_index_targets
        ON DELETE CASCADE,
      kind text NOT NULL,
      at_ms bigint NOT NULL CHECK (at_ms >= 0),
      digest bytea NOT NULL,
      dhash bit(64),
      shape vector(164),
      sound vector(64),
      embedding vector,
      state text NOT NULL,
      PRIMARY KEY (target, kind, at_ms)
    )
  """)
  op.execute("CREATE INDEX media_digest ON inkcre_internal.media_features (digest)")
  # Graph writers include PostgREST. Deleting a target invalidates its lease and
  # removes all old samples atomically. Discovery sees the current resolver.
  op.execute("""
    CREATE FUNCTION inkcre_internal.invalidate_media() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    DECLARE ids integer[] := '{}';
    BEGIN
      IF TG_TABLE_NAME = 'embedding_profiles' THEN
        IF OLD.media AND NOT NEW.media THEN
          DELETE FROM inkcre_internal.semantic_index_targets WHERE profile = OLD.id;
        END IF;
        RETURN NEW;
      END IF;
      IF NOT EXISTS (SELECT FROM inkcre.embedding_profiles WHERE media) THEN
        RETURN NULL;
      END IF;
      IF TG_TABLE_NAME = 'ai_providers' OR TG_TABLE_NAME = 'ai_models' THEN
        DELETE FROM inkcre_internal.semantic_index_targets t
        USING inkcre.embedding_profiles p, inkcre.ai_models m
        WHERE t.profile=p.id AND p.media AND p.ai_model=m.id
          AND (CASE WHEN TG_TABLE_NAME='ai_providers' THEN m.provider ELSE m.id END)=NEW.id;
        RETURN NULL;
      ELSIF TG_TABLE_NAME = 'blocks' THEN
        ids := ARRAY[NEW.id];
      ELSE
        IF TG_OP <> 'INSERT' AND OLD.content = 'content' THEN
          ids := array_append(ids, OLD.from_);
        END IF;
        IF TG_OP <> 'DELETE' AND NEW.content = 'content' THEN
          ids := array_append(ids, NEW.from_);
        END IF;
      END IF;
      IF cardinality(ids) > 0 THEN
        DELETE FROM inkcre_internal.semantic_index_targets t
        USING inkcre.embedding_profiles p
        WHERE p.id=t.profile AND p.media AND t.block=ANY(ids);
      END IF;
      RETURN NULL;
    END $$
  """)
  op.execute("REVOKE ALL ON FUNCTION inkcre_internal.invalidate_media() FROM PUBLIC")
  for table, event in (
    ("embedding_profiles", "BEFORE UPDATE OF media"),
    ("blocks", "AFTER UPDATE OF content, storage, resolver"),
    ("relations", "AFTER INSERT OR UPDATE OR DELETE"),
    ("ai_providers", "AFTER UPDATE OF dialect"),
    ("ai_models", "AFTER UPDATE OF provider, native_model_id"),
  ):
    op.execute(f"""
      CREATE TRIGGER media_change {event} ON inkcre.{table}
      FOR EACH ROW EXECUTE FUNCTION inkcre_internal.invalidate_media()
    """)


def downgrade() -> None:
  ledger = "inkcre_internal.ai_cost_reservations"
  op.execute(f"""
    DO $$ BEGIN
      IF EXISTS (SELECT FROM {ledger} WHERE currency <> 'USD') THEN
        RAISE EXCEPTION 'Cannot represent non-USD billing history in previous schema';
      END IF;
    END $$
  """)
  for table in ("embedding_profiles", "blocks", "relations", "ai_providers", "ai_models"):
    op.execute(f"DROP TRIGGER media_change ON inkcre.{table}")
  op.execute("DROP FUNCTION inkcre_internal.invalidate_media()")
  op.execute("DROP TABLE inkcre_internal.media_features")
  op.execute("""
    DELETE FROM inkcre_internal.semantic_index_targets t USING inkcre.embedding_profiles p
    WHERE t.profile=p.id AND p.media
  """)
  op.execute("ALTER TABLE inkcre.embedding_profiles DROP COLUMN media")
  op.execute(
    f"ALTER TABLE {ledger} DROP reserved_nusd, DROP settled_nusd, "
    "DROP currency, DROP visual_tokens"
  )
  for term in ("reserved", "settled"):
    op.execute(f"ALTER TABLE {ledger} RENAME {term}_nano TO {term}_nusd")
