"""Create a graph anchor when a Source is inserted.

Revision ID: f47ccfed5bc1
Revises: bb5dcb562587
"""

from alembic import op


revision = "f47ccfed5bc1"
down_revision = "bb5dcb562587"
branch_labels = None
depends_on = None


def upgrade() -> None:
  op.execute(
    """
    CREATE FUNCTION inkcre_internal.create_source_anchor()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY INVOKER
    SET search_path = pg_catalog
    AS $$
    DECLARE
      anchor_id integer;
    BEGIN
      INSERT INTO inkcre.blocks (resolver, content)
      VALUES (
        'core.source.v1',
        json_build_object('id', NEW.id, 'type', NEW.type, 'nickname', NEW.nickname)::text
      )
      RETURNING id INTO anchor_id;
      UPDATE inkcre.sources SET block = anchor_id WHERE id = NEW.id;
      RETURN NULL;
    END;
    $$;

    CREATE TRIGGER create_source_anchor
    AFTER INSERT ON inkcre.sources
    FOR EACH ROW WHEN (NEW.block IS NULL)
    EXECUTE FUNCTION inkcre_internal.create_source_anchor();
    """
  )
  op.execute(
    """
    WITH anchors AS (
      INSERT INTO inkcre.blocks (resolver, content)
      SELECT
        'core.source.v1',
        json_build_object('id', id, 'type', type, 'nickname', nickname)::text
      FROM inkcre.sources
      WHERE block IS NULL
      RETURNING id, (content::json ->> 'id')::integer AS source_id
    )
    UPDATE inkcre.sources AS source
    SET block = anchors.id
    FROM anchors
    WHERE source.id = anchors.source_id;
    """
  )


def downgrade() -> None:
  op.execute("DROP TRIGGER create_source_anchor ON inkcre.sources")
  op.execute("DROP FUNCTION inkcre_internal.create_source_anchor()")
