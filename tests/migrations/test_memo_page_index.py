"""A partial index must not reject legacy Blocks or change the data it indexes."""

from alembic import command
import psycopg
import pytest

from app.database_contract.connection import psycopg_database_url


@pytest.mark.database
def test_memo_index_upgrade_edits_and_downgrade(historical_database):
  config, url = historical_database
  previous = "b59a17259db2"
  command.upgrade(config, previous)
  canonical = (
    '{"body":"note","created_at":"2024-02-29T01:02:03Z","updated_at":null,'
    '"archived":false,"visibility":"private","pinned":false}'
  )
  rows = [
    canonical,
    canonical.replace("2024-", "2023-"),
    canonical.replace("Z", ".12+00:00"),
    canonical.replace("Z", "+08:00"),
    "not JSON",
  ]
  with psycopg.connect(psycopg_database_url(url), autocommit=True) as db:
    for content in rows:
      db.execute(
        "INSERT INTO inkcre.blocks (resolver, content) VALUES (%s, %s)",
        ("extensions.memos.memo.v1", content),
      )

    command.upgrade(config, "93e5dab244ce")
    assert db.execute("SELECT 'inkcre.blocks_memo_v1_key_idx'::regclass").fetchone()
    keys = "SELECT inkcre_internal.memo_v1_key(content) FROM inkcre.blocks ORDER BY id"
    assert db.execute(keys).fetchall() == [
      ("0/2024-02-29T01:02:03.000000",),
      (None,),
      ("0/2024-02-29T01:02:03.120000",),
      (None,),
      (None,),
    ]
    rows[0] = canonical.replace("false", "true").replace("03Z", "03.000001Z")
    db.execute(
      "UPDATE inkcre.blocks SET content = %s WHERE content = %s", (rows[0], canonical)
    )
    assert db.execute(keys).fetchone() == ("1/2024-02-29T01:02:03.000001",)

    command.downgrade(config, previous)
    contents = db.execute("SELECT content FROM inkcre.blocks ORDER BY id").fetchall()
    assert [row[0] for row in contents] == rows
