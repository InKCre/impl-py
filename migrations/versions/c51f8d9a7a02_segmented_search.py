"""Track search invalidations in the source transaction, including PostgREST."""

from alembic import op

revision = "c51f8d9a7a02"
down_revision = "1ba642a7980c"
branch_labels = None
depends_on = None


def upgrade() -> None:
  # Historical charges outlive the provider record, including after deletion.
  op.execute("""
    ALTER TABLE inkcre_internal.ai_cost_reservations
      ADD COLUMN provider bigint,
      ADD COLUMN released_at timestamptz,
      ADD CONSTRAINT ai_cost_one_outcome
        CHECK (released_at IS NULL OR settled_nusd IS NULL)
  """)
  op.execute(
    "ALTER TABLE inkcre.embedding_profiles ADD segmented boolean NOT NULL DEFAULT false"
  )
  op.execute("""
    CREATE TABLE inkcre_internal.semantic_index_targets (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      profile bigint NOT NULL REFERENCES inkcre.embedding_profiles
        ON UPDATE CASCADE ON DELETE CASCADE,
      block integer REFERENCES inkcre.blocks ON UPDATE CASCADE ON DELETE CASCADE,
      relation integer REFERENCES inkcre.relations ON UPDATE CASCADE ON DELETE CASCADE,
      CHECK (num_nonnulls(block, relation) = 1),
      UNIQUE (block, profile), UNIQUE (relation, profile),
      attempt uuid,
      due_at timestamptz DEFAULT statement_timestamp(),
      changed_at timestamptz NOT NULL DEFAULT statement_timestamp(),
      indexed_at timestamptz,
      reason text,
      incremental boolean NOT NULL DEFAULT true
    )
  """)
  op.execute("""
    CREATE INDEX semantic_due ON inkcre_internal.semantic_index_targets
    (profile, incremental, due_at, id) WHERE due_at IS NOT NULL
  """)
  op.execute("""
    CREATE INDEX semantic_lease ON inkcre_internal.semantic_index_targets (attempt)
    WHERE attempt IS NOT NULL
  """)
  op.execute("""
    CREATE INDEX semantic_paused ON inkcre_internal.semantic_index_targets (profile, due_at)
    WHERE reason IN ('budget', 'rate_limited')
  """)
  op.execute("""
    CREATE TABLE inkcre_internal.semantic_segments (
      target uuid NOT NULL REFERENCES inkcre_internal.semantic_index_targets
        ON DELETE CASCADE,
      fingerprint bytea NOT NULL,
      start_offset integer NOT NULL,
      end_offset integer NOT NULL,
      CHECK (start_offset >= 0 AND end_offset > start_offset),
      embedding vector NOT NULL,
      PRIMARY KEY (target, fingerprint)
    )
  """)
  # Projection changes and direct graph writes have the same invalidation path.
  # A late completion can never match a cleared lease, even if a clock repeats.
  op.execute("""
    CREATE FUNCTION inkcre_internal.dirty_semantic_target() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    DECLARE source_id integer;
    BEGIN
      IF NOT EXISTS (SELECT FROM inkcre.embedding_profiles WHERE segmented) THEN
        RETURN NULL;
      END IF;
      IF TG_TABLE_NAME = 'relations' THEN
        INSERT INTO inkcre_internal.semantic_index_targets (profile, relation)
          SELECT id, NEW.id FROM inkcre.embedding_profiles WHERE segmented
        ON CONFLICT (relation, profile) DO UPDATE SET attempt = NULL, reason = NULL,
          due_at = statement_timestamp(), changed_at = statement_timestamp(),
          incremental = true;
        RETURN NULL;
      END IF;
      IF TG_TABLE_NAME = 'blocks' THEN
        source_id := NEW.id;
      ELSIF TG_OP = 'DELETE' THEN
        source_id := OLD.block;
        IF NOT EXISTS (SELECT FROM inkcre.blocks WHERE id = source_id) THEN
          RETURN NULL;
        END IF;
      ELSE
        source_id := NEW.block;
      END IF;
      INSERT INTO inkcre_internal.semantic_index_targets (profile, block)
        SELECT id, source_id FROM inkcre.embedding_profiles WHERE segmented
      ON CONFLICT (block, profile) DO UPDATE SET attempt = NULL, reason = NULL,
        due_at = statement_timestamp(), changed_at = statement_timestamp(),
          incremental = true;
      UPDATE inkcre_internal.semantic_index_targets SET attempt = NULL, reason = NULL,
        due_at = statement_timestamp(), changed_at = statement_timestamp(),
          incremental = true
      WHERE relation IN (SELECT id FROM inkcre.relations
                         WHERE from_ = source_id OR to_ = source_id);
      RETURN NULL;
    END $$
  """)
  op.execute("""
    CREATE FUNCTION inkcre_internal.seed_semantic_profile() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    BEGIN
      IF TG_OP = 'UPDATE' AND OLD.segmented = NEW.segmented
         AND OLD.ai_model = NEW.ai_model AND OLD.dimensions = NEW.dimensions THEN
        RETURN NULL;
      END IF;
      IF NEW.segmented THEN
        -- Wait for in-flight writers whose triggers cannot see this profile.
        -- Writers starting during the seed see the profile after commit.
        LOCK TABLE inkcre.blocks, inkcre.relations IN SHARE MODE;
      END IF;
      DELETE FROM inkcre_internal.semantic_index_targets WHERE profile = NEW.id;
      IF NEW.segmented THEN
        INSERT INTO inkcre_internal.semantic_index_targets (profile, block, incremental)
          SELECT NEW.id, id, false FROM inkcre.blocks;
        INSERT INTO inkcre_internal.semantic_index_targets (profile, relation, incremental)
          SELECT NEW.id, id, false FROM inkcre.relations;
      END IF;
      RETURN NULL;
    END $$
  """)
  # Changes to vector-space identity invalidate the entire space. Rotating a
  # credential or temporarily disabling execution does not change that identity.
  op.execute("""
    CREATE FUNCTION inkcre_internal.reset_semantic_model() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    BEGIN
      IF OLD.dialect IS DISTINCT FROM NEW.dialect THEN
        WITH changed AS (
          UPDATE inkcre_internal.semantic_index_targets t
          SET attempt = NULL, reason = NULL, due_at = statement_timestamp()
          FROM inkcre.embedding_profiles p JOIN inkcre.ai_models m ON m.id = p.ai_model
          WHERE m.provider = NEW.id AND t.profile = p.id RETURNING t.id
        )
        DELETE FROM inkcre_internal.semantic_segments
        WHERE target IN (SELECT id FROM changed);
      END IF;
      RETURN NULL;
    END $$
  """)
  for name in ("dirty_semantic_target", "seed_semantic_profile", "reset_semantic_model"):
    op.execute(f"REVOKE ALL ON FUNCTION inkcre_internal.{name}() FROM PUBLIC")
  for table, event, function in (
    (
      "embedding_profiles",
      "INSERT OR UPDATE OF ai_model, dimensions, segmented",
      "seed_semantic_profile",
    ),
    ("ai_providers", "UPDATE OF dialect", "reset_semantic_model"),
    ("blocks", "INSERT OR UPDATE", "dirty_semantic_target"),
    ("relations", "INSERT OR UPDATE", "dirty_semantic_target"),
    (
      "block_lexical_records",
      "INSERT OR DELETE OR UPDATE OF label, text, projected_block_updated_at",
      "dirty_semantic_target",
    ),
  ):
    op.execute(f"""
      CREATE TRIGGER semantic_change AFTER {event} ON inkcre.{table}
        FOR EACH ROW EXECUTE FUNCTION inkcre_internal.{function}()
    """)

  op.execute("NOTIFY pgrst, 'reload schema'")


def downgrade() -> None:
  op.execute("""
    ALTER TABLE inkcre_internal.ai_cost_reservations
      DROP COLUMN provider, DROP COLUMN released_at
  """)
  for table in (
    "blocks",
    "relations",
    "block_lexical_records",
    "embedding_profiles",
    "ai_providers",
  ):
    op.execute(f"DROP TRIGGER semantic_change ON inkcre.{table}")
  for name in ("dirty_semantic_target", "seed_semantic_profile", "reset_semantic_model"):
    op.execute(f"DROP FUNCTION inkcre_internal.{name}()")
  op.execute("DROP TABLE inkcre_internal.semantic_segments")
  op.execute("DROP TABLE inkcre_internal.semantic_index_targets")
  op.execute("ALTER TABLE inkcre.embedding_profiles DROP COLUMN segmented")
  op.execute("NOTIFY pgrst, 'reload schema'")
