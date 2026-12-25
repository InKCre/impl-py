import pytest

from app.database_contract.connection import database_connection
from app.database_contract.readiness import _privilege_component


@pytest.mark.database
def test_publication_history_requires_core_only_grants():
  with database_connection() as connection, connection.cursor() as cursor:
    cursor.execute("SELECT owner_role FROM inkcre_internal.contract_state WHERE singleton")
    owner = cursor.fetchone()
    assert owner is not None
    assert _privilege_component(connection, owner[0])["status"] == "ok"

    cursor.execute(
      "REVOKE INSERT ON inkcre_internal.publication_snapshots FROM inkcre_core"
    )
    assert _privilege_component(connection, owner[0])["problems"] == [
      "internal_table_acl:publication_snapshots:inkcre_core"
    ]
    cursor.execute("GRANT INSERT ON inkcre_internal.publication_snapshots TO inkcre_core")
    cursor.execute("GRANT SELECT ON inkcre_internal.publication_snapshots TO authenticated")
    assert _privilege_component(connection, owner[0])["problems"] == [
      "internal_table_acl:publication_snapshots:authenticated"
    ]
    connection.rollback()
