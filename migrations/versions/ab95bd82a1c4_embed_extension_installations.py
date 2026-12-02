"""Keep all Extension installation choices in the shared Extension record."""

from alembic import op


revision = "ab95bd82a1c4"
down_revision = "6fa473d9fc44"
branch_labels = None
depends_on = None

_NAME = (
  r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?/"
  r"[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$"
)
_VERSION = (
  r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)"
  r"(-(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
  r"([.](0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)


def _set_revision(value: str) -> None:
  op.execute(
    "UPDATE inkcre_internal.contract_state "
    f"SET contract_revision = '{value}', updated_at = CURRENT_TIMESTAMP WHERE singleton"
  )
  op.execute("NOTIFY pgrst, 'reload schema'")


def upgrade() -> None:
  op.execute("""
    ALTER TABLE inkcre.extensions
      ADD COLUMN installations jsonb NOT NULL DEFAULT '{}'::jsonb,
      ADD CONSTRAINT extensions_installations_object
        CHECK (jsonb_typeof(installations) = 'object')
    """)
  op.execute("""
    UPDATE inkcre.extensions AS e
    SET installations = choices.installations
    FROM (
      SELECT p.name, jsonb_object_agg(p.peer_id::text, to_jsonb(p) - 'name' - 'peer_id')
        AS installations
      FROM inkcre.extension_peer_participations AS p
      GROUP BY p.name
    ) AS choices
    WHERE e.name = choices.name
    """)
  op.execute(f"""
    CREATE FUNCTION inkcre.patch_extension_installation(
      p_name text, p_peer_id uuid, p_patch jsonb, p_expected jsonb DEFAULT NULL
    )
    RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog
    AS $$
    DECLARE
      current_installation jsonb;
      updated_installation jsonb;
    BEGIN
      -- Only creation needs to protect the Peer reference against concurrent deletion.
      IF p_expected IS NULL AND p_patch IS NOT NULL THEN
        PERFORM 1 FROM inkcre.peers WHERE id = p_peer_id FOR KEY SHARE;
        IF NOT FOUND THEN
          RAISE EXCEPTION 'unknown installation Peer %', p_peer_id USING ERRCODE = '23503';
        END IF;
      END IF;

      SELECT installations -> p_peer_id::text INTO current_installation
      FROM inkcre.extensions WHERE name = p_name FOR UPDATE;
      IF NOT FOUND OR NOT (
        (p_expected IS NULL AND current_installation IS NULL)
        OR COALESCE(current_installation @> p_expected, false)
      ) THEN
        RETURN NULL;
      END IF;

      IF p_patch IS NULL THEN
        IF current_installation IS NOT NULL THEN
          UPDATE inkcre.extensions SET installations = installations - p_peer_id::text
          WHERE name = p_name;
        END IF;
        RETURN current_installation;
      END IF;

      IF jsonb_typeof(p_patch) <> 'object'
        OR p_patch - ARRAY[
          'distribution', 'version', 'enabled', 'config_schema', 'source_repository'
        ] <> '{{}}'::jsonb THEN
        RAISE EXCEPTION 'invalid Extension installation patch' USING ERRCODE = '23514';
      END IF;
      updated_installation :=
        '{{"distribution": null, "config_schema": null, "source_repository": null}}'::jsonb
        || COALESCE(current_installation, '{{}}'::jsonb) || p_patch;
      IF jsonb_typeof(updated_installation -> 'version') IS DISTINCT FROM 'string'
        OR updated_installation ->> 'version' !~ '{_VERSION}'
        OR jsonb_typeof(updated_installation -> 'enabled') IS DISTINCT FROM 'boolean'
        OR jsonb_typeof(updated_installation -> 'distribution') NOT IN ('null', 'string')
        OR updated_installation ->> 'distribution' = ''
        OR (updated_installation ->> 'distribution' IS NULL AND (
          current_installation IS NULL
          OR current_installation ->> 'distribution' IS NOT NULL
        ))
        OR jsonb_typeof(updated_installation -> 'config_schema') NOT IN ('null', 'object')
        OR jsonb_typeof(updated_installation -> 'source_repository')
          NOT IN ('null', 'string')
        OR (updated_installation ->> 'distribution' IS NULL
          AND updated_installation ->> 'config_schema' IS NOT NULL) THEN
        RAISE EXCEPTION 'invalid Extension installation' USING ERRCODE = '23514';
      END IF;

      UPDATE inkcre.extensions SET installations = jsonb_set(
        installations, ARRAY[p_peer_id::text], updated_installation
      ) WHERE name = p_name;
      RETURN updated_installation;
    END
    $$
    """)
  op.execute("""
    REVOKE ALL ON FUNCTION inkcre.patch_extension_installation(text, uuid, jsonb, jsonb)
    FROM PUBLIC
    """)
  op.execute("""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        GRANT EXECUTE ON FUNCTION
          inkcre.patch_extension_installation(text, uuid, jsonb, jsonb) TO authenticated;
      END IF;
    END
    $$
    """)
  op.execute("""
    CREATE FUNCTION inkcre_internal.remove_deleted_peer_installations()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog
    AS $$
    BEGIN
      UPDATE inkcre.extensions SET installations = installations - OLD.id::text
      WHERE installations ? OLD.id::text;
      RETURN OLD;
    END
    $$;
    REVOKE ALL ON FUNCTION inkcre_internal.remove_deleted_peer_installations() FROM PUBLIC;
    CREATE TRIGGER remove_deleted_peer_installations AFTER DELETE ON inkcre.peers
      FOR EACH ROW EXECUTE FUNCTION inkcre_internal.remove_deleted_peer_installations()
    """)
  op.execute("""
    CREATE FUNCTION inkcre_internal.check_extension_installations()
    RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog
    AS $$
    BEGIN
      IF TG_OP = 'INSERT' THEN
        IF NEW.installations <> '{}'::jsonb THEN
          RAISE EXCEPTION 'use patch_extension_installation to save installation choices'
            USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
      END IF;
      IF OLD.installations <> '{}'::jsonb THEN
        RAISE EXCEPTION 'remove installation choices before deleting an Extension'
          USING ERRCODE = '23514';
      END IF;
      RETURN OLD;
    END
    $$;
    REVOKE ALL ON FUNCTION inkcre_internal.check_extension_installations() FROM PUBLIC;
    CREATE TRIGGER check_extension_installations
      BEFORE INSERT OR DELETE ON inkcre.extensions
      FOR EACH ROW EXECUTE FUNCTION inkcre_internal.check_extension_installations()
    """)
  op.execute("DROP TABLE inkcre.extension_peer_participations")
  _set_revision("extension-installations-v1")


def downgrade() -> None:
  op.execute(f"""
    CREATE TABLE inkcre.extension_peer_participations (
      name text NOT NULL REFERENCES inkcre.extensions(name) ON DELETE CASCADE,
      peer_id uuid NOT NULL REFERENCES inkcre.peers(id) ON DELETE CASCADE,
      distribution text,
      version text NOT NULL,
      enabled boolean DEFAULT false NOT NULL,
      config_schema jsonb,
      source_repository text,
      PRIMARY KEY (name, peer_id),
      CONSTRAINT extension_peer_participations_name_canonical
        CHECK (name ~ '{_NAME}'),
      CONSTRAINT extension_peer_participations_version_canonical
        CHECK (version ~ '{_VERSION}'),
      CONSTRAINT extension_peer_participations_config_schema_object
        CHECK (config_schema IS NULL OR jsonb_typeof(config_schema) = 'object'),
      CONSTRAINT extension_peer_participations_unresolved_schema_null
        CHECK (distribution IS NOT NULL OR config_schema IS NULL)
    )
    """)
  op.execute("""
    INSERT INTO inkcre.extension_peer_participations
      (name, peer_id, distribution, version, enabled, config_schema, source_repository)
    SELECT e.name, i.peer_id::uuid, i.choice ->> 'distribution', i.choice ->> 'version',
      (i.choice ->> 'enabled')::boolean, NULLIF(i.choice -> 'config_schema', 'null'::jsonb),
      i.choice ->> 'source_repository'
    FROM inkcre.extensions AS e
    CROSS JOIN LATERAL jsonb_each(e.installations) AS i(peer_id, choice)
    """)
  op.execute("""
    DROP TRIGGER check_extension_installations ON inkcre.extensions;
    DROP FUNCTION inkcre_internal.check_extension_installations();
    DROP TRIGGER remove_deleted_peer_installations ON inkcre.peers;
    DROP FUNCTION inkcre_internal.remove_deleted_peer_installations();
    DROP FUNCTION inkcre.patch_extension_installation(text, uuid, jsonb, jsonb);
    ALTER TABLE inkcre.extensions DROP COLUMN installations
    """)
  _set_revision("extension-distribution-open-v1")
