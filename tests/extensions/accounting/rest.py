from uuid import uuid4


class Rest:
  def __init__(self, client, book, accounts):
    self.client, self.root, self.book = client, f"/books/{book}", book
    self.accounts = accounts

  async def __call__(self, method, path, body=None, *, status=200, **params):
    response = await self.client.request(
      method, self.root + path, json=body, params=params or None
    )
    assert response.status_code == status, response.text
    return response.json()

  def entry(self, day, debit, credit, value, **fields):
    lines = [
      {"account_id": self.accounts[name], "side": side, "value": value}
      for name, side in ((debit, "debit"), (credit, "credit"))
    ]
    return {"date": day, "lines": lines, **fields}

  async def post(self, *entry, party=None):
    body = self.entry(*entry)
    if party:
      body["lines"][0]["dimensions"] = {"party": party}
    draft = await self("POST", "/transactions", body)
    return await self("POST", f"/transactions/{draft['id']}/post", {})

  async def reverse(self, tx, *, status=200):
    body = {"date": "2026-12-31", "reason": "更正"}
    return await self("POST", f"/transactions/{tx}/reverse", body, status=status)

  async def define(self, kind, rows):
    body = {"key": uuid4().hex, "name": "自定义", "kind": kind, "rows": rows}
    return (await self("POST", "/report-definitions", body))["id"]
