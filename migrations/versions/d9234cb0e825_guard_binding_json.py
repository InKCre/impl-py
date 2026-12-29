"""Validate the text before casting a representation binding to JSON."""

from alembic import op

revision = "d9234cb0e825"
down_revision = "f22c147a6702"
branch_labels = None
depends_on = None


def upgrade() -> None:
  # A custom SQL-function plan can fold a constant cast even in an untaken
  # CASE arm. Cast the guarded result, never the unvalidated argument.
  op.execute("""
    CREATE OR REPLACE FUNCTION inkcre_internal.feature_binding(content text)
    RETURNS TABLE(role text, fields jsonb)
    LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
      SELECT split_part(content,':',1), NULL::jsonb
      WHERE split_part(content,':',1) IN
        ('content','text','ocr','transcript','subtitle','alt')
         OR content='core.representation.original'
      UNION ALL
      SELECT 'fields',
             (CASE WHEN pg_input_is_valid(content,'jsonb') THEN content END)::jsonb
      WHERE left(ltrim(content),1)='{' AND pg_input_is_valid(content,'jsonb')
    $$
  """)


def downgrade() -> None:
  # Same signature and projection. Older readers can retain the safe cast.
  pass
