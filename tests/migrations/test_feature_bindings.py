"""Preserve the source graph. Project only complete, recognized relationships."""

from alembic import command
import psycopg
import pytest

from app.database_contract.connection import psycopg_database_url


@pytest.mark.database
def test_backfill_and_edit_mixed_relation_content(historical_database):
  config, url = historical_database
  command.upgrade(config, "c51f8d9a7a02")
  with psycopg.connect(psycopg_database_url(url), autocommit=True) as db:
    a, b = db.execute(
      "INSERT INTO inkcre.blocks (resolver,content) VALUES "
      "('core.text.v1','a'),('core.text.v1','b') RETURNING id"
    ).fetchall()
    insert = "INSERT INTO inkcre.relations (from_,to_,content) VALUES (%s,%s,%s)"
    for value in ("owns", "{bad", "subtitle:en", '{"section":1}'):
      db.execute(insert, (a[0], b[0], value))

    db.execute(insert, (None, b[0], "ocr"))
    db.execute(insert, (a[0], None, "transcript"))
    # The released file indexing revision did not require the trigger fix.
    command.upgrade(config, "31284f85c9aa")
    bindings = "SELECT role,fields FROM inkcre_internal.feature_bindings ORDER BY relation"
    assert db.execute(bindings).fetchall() == [
      ("subtitle", None),
      ("fields", {"section": 1}),
    ]

    command.upgrade(config, "head")
    db.execute("SET plan_cache_mode = force_custom_plan")
    db.execute(insert, (a[0], b[0], "owns"))
    db.execute(insert, (a[0], b[0], "content"))
    db.execute("UPDATE inkcre.relations SET content='{' WHERE content='subtitle:en'")
    assert db.execute(bindings).fetchall() == [
      ("fields", {"section": 1}),
      ("content", None),
    ]
    db.execute("UPDATE inkcre.relations SET to_ = NULL WHERE content='content'")
    db.execute(insert, (None, b[0], "text"))
    assert db.execute(bindings).fetchall() == [("fields", {"section": 1})]
    db.execute("UPDATE inkcre.relations SET from_ = %s WHERE content='ocr'", (a[0],))
    assert db.execute(bindings).fetchall() == [("fields", {"section": 1}), ("ocr", None)]
    assert db.execute("SELECT count(*) FROM inkcre.relations").fetchone() == (9,)
