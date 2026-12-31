"""Project source representation bindings on write, independently of embeddings."""

from alembic import op

revision = "f22c147a6702"
down_revision = "e843bc076d12"
branch_labels = None
depends_on = None


def upgrade() -> None:
  # Store only the binding. Text and vectors already have versioned projections.
  # PostgreSQL owns this projection so bulk imports and direct writers agree.
  op.execute("""
    CREATE TABLE inkcre_internal.feature_bindings (
      relation integer PRIMARY KEY REFERENCES inkcre.relations(id) ON DELETE CASCADE,
      owner integer NOT NULL,
      part integer NOT NULL,
      role text NOT NULL,
      fields jsonb
    )
  """)
  op.execute("CREATE INDEX feature_owner ON inkcre_internal.feature_bindings(owner,role)")
  op.execute("CREATE INDEX feature_part ON inkcre_internal.feature_bindings(part)")
  op.execute("""
    CREATE FUNCTION inkcre_internal.feature_binding(content text)
    RETURNS TABLE(role text, fields jsonb)
    LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
      SELECT split_part(content,':',1), NULL::jsonb
      WHERE split_part(content,':',1) IN
        ('content','text','ocr','transcript','subtitle','alt')
         OR content='core.representation.original'
      UNION ALL
      SELECT 'fields', CASE WHEN pg_input_is_valid(content,'jsonb') THEN content::jsonb END
      WHERE left(ltrim(content),1)='{' AND pg_input_is_valid(content,'jsonb')
    $$
  """)
  op.execute("""
    CREATE FUNCTION inkcre_internal.sync_feature_binding() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    BEGIN
      IF TG_OP = 'UPDATE' THEN
        DELETE FROM inkcre_internal.feature_bindings WHERE relation=OLD.id;
      END IF;
      INSERT INTO inkcre_internal.feature_bindings(relation,owner,part,role,fields)
      SELECT NEW.id,NEW.from_,NEW.to_,b.role,b.fields
      FROM inkcre_internal.feature_binding(NEW.content) b;
      RETURN NULL;
    END $$
  """)
  op.execute("REVOKE ALL ON FUNCTION inkcre_internal.sync_feature_binding() FROM PUBLIC")
  op.execute("""
    CREATE TRIGGER project_feature_binding AFTER INSERT OR UPDATE OF from_,to_,content
    ON inkcre.relations FOR EACH ROW EXECUTE FUNCTION inkcre_internal.sync_feature_binding()
  """)
  op.execute("""
    INSERT INTO inkcre_internal.feature_bindings(relation,owner,part,role,fields)
    SELECT r.id,r.from_,r.to_,b.role,b.fields
    FROM inkcre.relations r CROSS JOIN LATERAL inkcre_internal.feature_binding(r.content) b
  """)


def downgrade() -> None:
  op.execute("DROP TRIGGER project_feature_binding ON inkcre.relations")
  op.execute("DROP FUNCTION inkcre_internal.sync_feature_binding()")
  op.execute("DROP FUNCTION inkcre_internal.feature_binding(text)")
  op.execute("DROP TABLE inkcre_internal.feature_bindings")
