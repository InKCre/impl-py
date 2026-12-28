from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from extensions.twitter import Extension, setup_flow as setup
from extensions.twitter.api import OfficialAPI
from tests.extensions.runtime_support import _TestActiveModel


@pytest.fixture
def twitter_provider(monkeypatch):
  def reply(request):
    if request.url == setup.TOKEN_URL:
      return httpx.Response(200, json={"access_token": "test", "scope": "bookmark.read"})
    assert request.url == setup.CURRENT_USER_URL
    return httpx.Response(200, json={"data": {"id": "123", "username": "reader"}})

  provider = Mock(side_effect=reply)
  client = partial(
    setup.AsyncOAuth2Client, transport=httpx.MockTransport(provider), trust_env=False
  )
  monkeypatch.setattr(setup, "AsyncOAuth2Client", client)
  return provider


@pytest.fixture
def app_config(monkeypatch, twitter_provider):
  config = {"client_id": "app", "client_secret": "original"}
  monkeypatch.setattr(
    setup.PeerManager,
    "get_current_config_async",
    AsyncMock(return_value=SimpleNamespace(http_public_base_url="https://peer.invalid")),
  )
  Extension.bind(_TestActiveModel("inkcre/twitter", config, {}))
  try:
    yield config
  finally:
    Extension.unbind()


async def callback(transaction: setup.OAuthTransactionView, *, error: str | None = None):
  assert transaction.authorize_url
  (state,) = parse_qs(urlsplit(transaction.authorize_url).query)["state"]
  response = await setup.oauth_callback(code="test", state=state, error=error)
  return response.status_code


async def test_manual_edit_preserves_authorization_but_blocks_mismatched_use(
  app_config, monkeypatch
):
  assert await callback(await setup.begin_oauth()) == 200
  client = await OfficialAPI.from_extension()
  pending = await setup.begin_oauth()
  before = await Extension.get_state_async()

  async def exchange(*_args):
    exchanging = await Extension.get_state_async()
    await Extension.update_config_async({**app_config, "client_secret": "changed"})
    assert await Extension.get_state_async() == exchanging
    return {}, "456", "other"

  monkeypatch.setattr(setup, "_exchange_code", exchange)
  assert await callback(pending) == 400
  after = await Extension.get_state_async()
  assert after.account == before.account
  assert after.oauth_transactions[pending.id].status == "failed"
  status = await setup.get_setup_status()
  assert not status.connected and status.handle is None and not status.scopes
  with pytest.raises(setup.TwitterSetupConflict, match="not connected"):
    await OfficialAPI.from_extension()
  with pytest.raises(setup.TwitterSetupConflict, match="before provider access"):
    await client.get_bookmarks()
  await Extension.update_config_async(app_config)
  assert (await setup.get_setup_status()).handle == "reader"
  assert await Extension.get_state_async() == after


@pytest.mark.parametrize("poll", [False, True])
async def test_expiry_during_exchange_is_independent_of_polling(
  app_config, monkeypatch, poll
):
  pending = await setup.begin_oauth()

  async def exchange(*_args):
    monkeypatch.setattr(setup, "_now", lambda: pending.expires_at)
    if poll:
      exchanging = await Extension.get_state_async()
      assert (await setup.get_oauth_transaction(pending.id)).status == "expired"
      assert await Extension.get_state_async() == exchanging
    return {}, "456", "late"

  monkeypatch.setattr(setup, "_exchange_code", exchange)
  assert await callback(pending) == 400
  after = await Extension.get_state_async()
  assert after.account is None
  assert after.oauth_transactions[pending.id].pkce_verifier is None
  assert (await setup.get_oauth_transaction(pending.id)).status == "expired"


async def test_unpolled_expired_setup_does_not_require_reset(app_config, monkeypatch):
  pending = await setup.begin_oauth()
  replacement = setup.SaveOAuthAppRequest(client_id="new", client_secret="changed")
  with pytest.raises(setup.TwitterSetupConflict):
    await setup.save_oauth_app(replacement)
  monkeypatch.setattr(setup, "_now", lambda: pending.expires_at)
  assert not (await setup.save_oauth_app(replacement)).connected


@pytest.mark.parametrize("error, status", [("access_denied", 400), (None, 502)])
async def test_failed_callback_closes_the_transaction_without_replacing_the_account(
  app_config, twitter_provider, error, status
):
  assert await callback(await setup.begin_oauth()) == 200
  pending = await setup.begin_oauth()
  before = await Extension.get_state_async()
  twitter_provider.reset_mock()
  twitter_provider.side_effect = [httpx.Response(200, text="invalid provider response")]
  assert await callback(pending, error=error) == status
  assert twitter_provider.call_count == (0 if error else 1)
  after = await Extension.get_state_async()
  assert after.account == before.account
  failed = after.oauth_transactions[pending.id]
  assert failed.status == "failed"
  assert failed.pkce_verifier is failed.provider_state is None


async def test_wizard_requires_confirmation_and_cancels_live_setup(app_config):
  assert await callback(await setup.begin_oauth()) == 200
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
  assert await callback(await setup.begin_oauth()) == 200
  assert not (await setup.disconnect_account()).connected
  assert (await Extension.get_state_async()).account is None
