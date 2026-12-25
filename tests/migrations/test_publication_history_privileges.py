import pytest

from app.database_contract.connection import database_connection
from app.database_contract.readiness import _queue_privilege_check


@pytest.mark.database
def test_publication_history_requires_core_only_grants():
  with database_connection() as connection, connection.cursor() as cursor:

    def privileges():
      with connection.pipeline():
        evaluate = _queue_privilege_check(connection)
      return evaluate()

    assert privileges()["status"] == "ok"

    cursor.execute(
      "REVOKE INSERT ON inkcre_internal.publication_snapshots FROM inkcre_core"
    )
    assert privileges()["problems"] == [
      "internal_table_acl:publication_snapshots:inkcre_core"
    ]
    cursor.execute("GRANT INSERT ON inkcre_internal.publication_snapshots TO inkcre_core")
    cursor.execute("GRANT SELECT ON inkcre_internal.publication_snapshots TO authenticated")
    assert privileges()["problems"] == [
      "internal_table_acl:publication_snapshots:authenticated"
    ]
    connection.rollback()
