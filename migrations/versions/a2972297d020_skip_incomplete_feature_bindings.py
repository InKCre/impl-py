"""Index only complete relationships without losing the original graph."""

from alembic import op

revision = "a2972297d020"
down_revision = "d9234cb0e825"
branch_labels = None
depends_on = None


def _replace_sync(predicate: str) -> None:
  # CREATE OR REPLACE preserves the function owner and the existing REVOKE.
  op.execute(f"""
    CREATE OR REPLACE FUNCTION inkcre_internal.sync_feature_binding() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    BEGIN
      IF TG_OP = 'UPDATE' THEN
        DELETE FROM inkcre_internal.feature_bindings WHERE relation=OLD.id;
      END IF;
      INSERT INTO inkcre_internal.feature_bindings(relation,owner,part,role,fields)
      SELECT NEW.id,NEW.from_,NEW.to_,b.role,b.fields
      FROM inkcre_internal.feature_binding(NEW.content) b {predicate};
      RETURN NULL;
    END $$
  """)


def upgrade() -> None:
  _replace_sync("WHERE NEW.from_ IS NOT NULL AND NEW.to_ IS NOT NULL")


def downgrade() -> None:
  _replace_sync("")
