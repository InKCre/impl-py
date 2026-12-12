"""Seek canonical Memos v1 rows without rewriting their authoritative content."""

from alembic import op


revision = "93e5dab244ce"
down_revision = "b59a17259db2"


def upgrade() -> None:
  # Only recognize the fixed UTC wire format. NULL keeps every other row visible
  # to the original decoder. Changing this function requires rebuilding the index.
  op.execute(r"""
    CREATE FUNCTION inkcre_internal.memo_v1_key(content text) RETURNS text
    LANGUAGE plpgsql IMMUTABLE STRICT COST 1000
    SET search_path = pg_catalog AS $$
    DECLARE
      doc jsonb;
      stamp text;
    BEGIN
      doc := content::jsonb;
      IF (jsonb_typeof(doc->'body') = 'string'
          AND jsonb_typeof(doc->'archived') = 'boolean'
          AND jsonb_typeof(doc->'pinned') = 'boolean'
          AND doc->>'visibility' IN ('private', 'protected', 'public')
          AND doc ?& ARRAY['created_at', 'updated_at']
          AND doc - '{body,created_at,updated_at,archived,visibility,pinned}'::text[] = '{}'
         ) IS NOT TRUE THEN
        RETURN NULL;
      END IF;
      FOREACH stamp IN ARRAY ARRAY[doc->>'created_at', doc->>'updated_at'] LOOP
        CONTINUE WHEN stamp IS NULL;
        IF stamp COLLATE "C" !~ '^\d{4}-\d\d-\d\dT([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d{1,6})?(Z|\+00:00)$' THEN
          RETURN NULL;
        END IF;
        PERFORM make_date(left(stamp, 4)::int, substr(stamp, 6, 2)::int, substr(stamp, 9, 2)::int);
      END LOOP;
      stamp := coalesce(doc->>'created_at', '0001-01-01T00:00:00Z');
      RETURN (doc->>'archived')::boolean::int::text || '/' || left(stamp, 19) || '.'
        || rpad(coalesce(substring(stamp FROM '\.(\d+)'), ''), 6, '0');
    EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
      RETURN NULL;
    END;
    $$
  """)
  op.execute("REVOKE ALL ON FUNCTION inkcre_internal.memo_v1_key(text) FROM PUBLIC")
  op.execute("""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        GRANT EXECUTE ON FUNCTION inkcre_internal.memo_v1_key(text) TO authenticated;
      END IF;
    END
    $$
  """)
  # Transactional build, like the other Block indexes. Writers wait during the build.
  op.execute("""
    CREATE INDEX blocks_memo_v1_key_idx ON inkcre.blocks
      (inkcre_internal.memo_v1_key(content COLLATE "C"), id)
    WHERE resolver = 'extensions.memos.memo.v1'
  """)


def downgrade() -> None:
  op.drop_index("blocks_memo_v1_key_idx", table_name="blocks", schema="inkcre")
  op.execute("DROP FUNCTION inkcre_internal.memo_v1_key(text)")
