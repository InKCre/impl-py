import pytest
from app.database_contract.connection import database_connection
from app.database_contract.readiness import _queue_privilege_check


@pytest.mark.database
def test_only_core_can_reserve_and_settle_ai_usage():
  with database_connection() as connection, connection.cursor() as cursor:
    cursor.execute("GRANT SELECT ON inkcre_internal.ai_cost_reservations TO authenticated")
    cursor.execute("GRANT DELETE ON inkcre_internal.ai_cost_reservations TO inkcre_core")
    with connection.pipeline():
      evaluate = _queue_privilege_check(connection)
    assert set(evaluate()["problems"]) == {
      "internal_table_acl:ai_cost_reservations:inkcre_core",
      "internal_table_acl:ai_cost_reservations:authenticated",
    }
    connection.rollback()
