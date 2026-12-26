from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from extensions.twitter import Extension, setup_flow as setup
from extensions.twitter.api import OfficialAPI
from tests.extensions.runtime_support import _TestActiveModel


@pytest.fixture
def app_config(monkeypatch):
  config = {"client_id": "app", "client_secret": "original"}
  monkeypatch.setattr(
    setup.PeerManager,
    "get_current_config_async",
    AsyncMock(return_value=SimpleNamespace(http_public_base_url="https://peer.invalid")),
  )
  monkeypatch.setattr(
    setup,
    "_exchange_code",
    AsyncMock(return_value=({"scope": "bookmark.read"}, "123", "reader")),
  )
  Extension.bind(_TestActiveModel("inkcre/twitter", config, {}))
  try:
    yield config
  finally:
    Extension.unbind()


async def authorize() -> None:
  transaction = await setup.begin_oauth()
  state = await Extension.get_state_async()
  provider_state = state.oauth_transactions[transaction.id].provider_state
  response = await setup.oauth_callback(code="test", state=provider_state)
  assert response.status_code == 200


def test_manual_edit_preserves_authorization_but_blocks_mismatched_use(
  app_config, async_runner
):
  async def scenario():
    await authorize()
    client = await OfficialAPI.from_extension()
    await setup.begin_oauth()
    before = await Extension.get_state_async()

    await Extension.update_config_async({**app_config, "client_secret": "changed"})
    status = await setup.get_setup_status()
    assert not status.connected and status.handle is None and not status.scopes
    with pytest.raises(setup.TwitterSetupConflict, match="not connected"):
      await OfficialAPI.from_extension()
    with pytest.raises(setup.TwitterSetupConflict, match="before provider access"):
      await client.get_bookmarks()
    assert await Extension.get_state_async() == before

    await Extension.update_config_async(app_config)
    assert (await setup.get_setup_status()).handle == "reader"
    assert await Extension.get_state_async() == before

  async_runner.run(scenario())


@pytest.mark.parametrize("poll", [False, True])
def test_expiry_during_exchange_is_independent_of_polling(
  app_config, async_runner, monkeypatch, poll
):
  async def scenario():
    pending = await setup.begin_oauth()
    before = await Extension.get_state_async()

    async def exchange(*_args):
      monkeypatch.setattr(setup, "_now", lambda: pending.expires_at)
      if poll:
        exchanging = await Extension.get_state_async()
        assert (await setup.get_oauth_transaction(pending.id)).status == "expired"
        assert await Extension.get_state_async() == exchanging
      return {}, "456", "late"

    monkeypatch.setattr(setup, "_exchange_code", exchange)
    provider_state = before.oauth_transactions[pending.id].provider_state
    mutations = AsyncMock(wraps=Extension.mutate_state_async)
    monkeypatch.setattr(Extension, "mutate_state_async", mutations)
    response = await setup.oauth_callback(code="test", state=provider_state)
    assert response.status_code == 400
    assert mutations.await_count == 2  # Claim once, finish once.
    after = await Extension.get_state_async()
    assert after.account is None
    assert after.oauth_transactions[pending.id].pkce_verifier is None
    assert (await setup.get_oauth_transaction(pending.id)).status == "expired"

  async_runner.run(scenario())


def test_unpolled_expired_setup_does_not_require_reset(
  app_config, async_runner, monkeypatch
):
  pending = async_runner.run(setup.begin_oauth())
  monkeypatch.setattr(setup, "_now", lambda: pending.expires_at)
  replacement = setup.SaveOAuthAppRequest(client_id="new", client_secret="changed")
  assert not async_runner.run(setup.save_oauth_app(replacement)).connected


@pytest.mark.parametrize("error, status", [("access_denied", 400), (None, 502)])
def test_failed_callback_closes_the_transaction_without_replacing_the_account(
  app_config, async_runner, monkeypatch, error, status
):
  async def scenario():
    await authorize()
    pending = await setup.begin_oauth()
    before = await Extension.get_state_async()
    exchange = AsyncMock(side_effect=setup.TwitterProviderError("provider unavailable"))
    monkeypatch.setattr(setup, "_exchange_code", exchange)
    provider_state = before.oauth_transactions[pending.id].provider_state
    response = await setup.oauth_callback(code="test", state=provider_state, error=error)
    assert response.status_code == status
    assert exchange.await_count == (0 if error else 1)
    after = await Extension.get_state_async()
    assert after.account == before.account
    failed = after.oauth_transactions[pending.id]
    assert failed.status == "failed" and failed.pkce_verifier is None

  async_runner.run(scenario())


def test_wizard_requires_confirmation_and_cancels_live_setup(app_config, async_runner):
  async def scenario():
    await authorize()
    pending = await setup.begin_oauth()
    before = await Extension.get_state_async()
    assert (await setup.save_oauth_app(setup.SaveOAuthAppRequest(**app_config))).connected
    replacement = setup.SaveOAuthAppRequest(client_id="new", client_secret="changed")
    with pytest.raises(setup.TwitterSetupConflict, match="requires confirmation"):
      await setup.save_oauth_app(replacement)
    assert Extension.get_config().client_id == "app"
    assert await Extension.get_state_async() == before

    replacement.confirm_account_reset = True
    assert not (await setup.save_oauth_app(replacement)).connected
    assert Extension.get_config().client_id == "new"
    state = await Extension.get_state_async()
    assert state.account is None
    expired = state.oauth_transactions[pending.id]
    assert expired.status == "expired"
    assert expired.pkce_verifier is None and expired.provider_state is None
    await authorize()
    assert not (await setup.disconnect_account()).connected
    assert (await Extension.get_state_async()).account is None

  async_runner.run(scenario())


def test_manual_edit_during_exchange_cannot_install_stale_account(
  app_config, async_runner, monkeypatch
):
  async def exchange(*_args):
    await Extension.update_config_async({**app_config, "client_secret": "changed"})
    return {}, "456", "other"

  async def scenario():
    await authorize()
    monkeypatch.setattr(setup, "_exchange_code", exchange)
    pending = await setup.begin_oauth()
    before = await Extension.get_state_async()
    provider_state = before.oauth_transactions[pending.id].provider_state
    response = await setup.oauth_callback(code="test", state=provider_state)
    assert response.status_code == 400
    after = await Extension.get_state_async()
    assert after.account == before.account
    assert after.oauth_transactions[pending.id].status == "failed"

  async_runner.run(scenario())
