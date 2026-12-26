from __future__ import annotations

import base64
import datetime
import hashlib
import html
import secrets
import typing
import uuid

from authlib.integrations.base_client.errors import OAuthError  # pyrefly: ignore[untyped-import]
from authlib.integrations.httpx_client import (  # pyrefly: ignore[untyped-import]
  AsyncOAuth2Client,
  OAuth2Client,
)
import fastapi
from fastapi.responses import HTMLResponse
import httpx
import pydantic
from app.business.peer import PeerManager
from app.business.peer.routes import peer_capability
from app.middleware import require_peer_jwt


if typing.TYPE_CHECKING:
  from . import TwitterExtensionConfig


AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"  # noqa: S105
CURRENT_USER_URL = "https://api.x.com/2/users/me"
SCOPES = ("tweet.read", "users.read", "bookmark.read", "offline.access")
TRANSACTION_LIFETIME = datetime.timedelta(minutes=10)
TERMINAL_RETENTION = datetime.timedelta(minutes=10)
MAX_TRANSACTIONS = 8


def _now() -> datetime.datetime:
  return datetime.datetime.now(datetime.UTC)


class TwitterAccount(pydantic.BaseModel):
  token: dict[str, typing.Any]
  user_id: str
  handle: str
  scopes: tuple[str, ...] = ()
  app_fingerprint: str
  authorization_id: str
  connected_at: datetime.datetime
  reconnect_required: bool = False


class OAuthTransaction(pydantic.BaseModel):
  status: typing.Literal["pending", "exchanging", "succeeded", "failed", "expired"]
  provider_state: str | None = None
  pkce_verifier: str | None = None
  app_fingerprint: str
  redirect_uri: str
  created_at: datetime.datetime
  expires_at: datetime.datetime
  closed_at: datetime.datetime | None = None
  error: str | None = None

  @property
  def is_open(self) -> bool:
    return self.status in {"pending", "exchanging"}


class TwitterExtensionState(pydantic.BaseModel):
  account: TwitterAccount | None = None
  oauth_transactions: dict[str, OAuthTransaction] = pydantic.Field(default_factory=dict)

  def connected_account(self, config: TwitterExtensionConfig) -> TwitterAccount | None:
    if (
      self.account is None
      or self.account.reconnect_required
      or not config.client_id
      or not config.client_secret
      or self.account.app_fingerprint != _fingerprint(config)
    ):
      return None
    return self.account

  def disconnect(self, reason: str) -> None:
    self.account = None
    for key, transaction in self.oauth_transactions.items():
      if transaction.is_open:
        self.oauth_transactions[key] = _terminal(transaction, "expired", error=reason)


class OAuthTransactionView(pydantic.BaseModel):
  id: str
  status: str
  authorize_url: str | None = None
  expires_at: datetime.datetime
  error: str | None = None


class TwitterSetupStatus(pydantic.BaseModel):
  callback_url: str
  x_monkey_base_url: str | None = None
  connected: bool
  user_id: str | None = None
  handle: str | None = None
  scopes: tuple[str, ...] = ()
  reconnect_required: bool = False


class SaveOAuthAppRequest(pydantic.BaseModel):
  client_id: str = pydantic.Field(min_length=1, max_length=256)
  client_secret: str = pydantic.Field(min_length=1, max_length=1024)
  confirm_account_reset: bool = False


class OAuthTransactionRequest(pydantic.BaseModel):
  transaction_id: str


class TwitterSetupError(RuntimeError): ...


class TwitterSetupConflict(TwitterSetupError): ...


class TwitterProviderError(TwitterSetupError): ...


def _extension():
  from . import Extension

  return Extension


async def _state() -> TwitterExtensionState:
  return typing.cast(TwitterExtensionState, await _extension().get_state_async())


def _config() -> TwitterExtensionConfig:
  return _extension().get_config()


def _fingerprint(config: TwitterExtensionConfig) -> str:
  material = (
    f"inkcre-twitter-oauth-app\0{config.client_id}\0{config.client_secret}".encode()
  )
  return hashlib.sha256(material).hexdigest()


async def _redirect_uri() -> str:
  try:
    base = (await PeerManager.get_current_config_async()).http_public_base_url
  except (RuntimeError, ValueError) as error:
    raise TwitterSetupError("Core Peer public HTTP URL is unavailable") from error
  if base is None:
    raise TwitterSetupError("Core Peer public HTTP URL is not configured")
  return f"{base.rstrip('/')}/twitter/auth/callback"


def _pkce_pair() -> tuple[str, str]:
  verifier = secrets.token_urlsafe(48)
  digest = hashlib.sha256(verifier.encode()).digest()
  challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
  return verifier, challenge


def _bounded_provider_error(error: BaseException | str) -> str:
  value = str(error).replace("\r", " ").replace("\n", " ").strip()
  return (value or "Twitter authorization failed")[:240]


def _transaction_view(
  transaction_id: str,
  transaction: OAuthTransaction,
  *,
  authorize_url: str | None = None,
) -> OAuthTransactionView:
  return OAuthTransactionView(
    id=transaction_id,
    status=transaction.status,
    authorize_url=authorize_url,
    expires_at=transaction.expires_at,
    error=transaction.error,
  )


def _terminal(
  transaction: OAuthTransaction,
  status: typing.Literal["succeeded", "failed", "expired"],
  *,
  error: str | None = None,
) -> OAuthTransaction:
  return transaction.model_copy(
    update={
      "status": status,
      "provider_state": None,
      "pkce_verifier": None,
      "closed_at": _now(),
      "error": error,
    }
  )


async def get_setup_status() -> TwitterSetupStatus:
  state = await _state()
  return await _setup_status(_config(), state)


async def _setup_status(
  config: TwitterExtensionConfig, state: TwitterExtensionState
) -> TwitterSetupStatus:
  from .archive_session import x_monkey_base_url

  account = state.connected_account(config)
  return TwitterSetupStatus(
    callback_url=await _redirect_uri(),
    x_monkey_base_url=await x_monkey_base_url(),
    connected=account is not None,
    user_id=account.user_id if account else None,
    handle=account.handle if account else None,
    scopes=account.scopes if account else (),
    reconnect_required=bool(state.account and state.account.reconnect_required),
  )


async def save_oauth_app(body: SaveOAuthAppRequest) -> TwitterSetupStatus:
  def update(
    config: TwitterExtensionConfig, state: TwitterExtensionState
  ) -> tuple[TwitterExtensionConfig, TwitterExtensionState]:
    next_config = config.model_copy(
      update={
        "backend": "official",
        "client_id": body.client_id.strip(),
        "client_secret": body.client_secret,
      }
    )
    if _fingerprint(next_config) != _fingerprint(config):
      if not body.confirm_account_reset and (
        state.account is not None
        or any(t.is_open for t in state.oauth_transactions.values())
      ):
        raise TwitterSetupConflict(
          "Replacing the OAuth App requires confirmation because it disconnects the account"
        )
      state.disconnect("OAuth App changed")
    return next_config, state

  config, state = await _extension().mutate_config_and_state_async(update)
  return await _setup_status(config, state)


async def begin_oauth() -> OAuthTransactionView:
  config = _config()
  if config.backend != "official" or not config.client_id or not config.client_secret:
    raise TwitterSetupConflict("Configure the Twitter OAuth App first")
  transaction_id = str(uuid.uuid4())
  provider_state = secrets.token_urlsafe(32)
  verifier, challenge = _pkce_pair()
  redirect_uri = await _redirect_uri()
  now = _now()
  transaction = OAuthTransaction(
    status="pending",
    provider_state=provider_state,
    pkce_verifier=verifier,
    app_fingerprint=_fingerprint(config),
    redirect_uri=redirect_uri,
    created_at=now,
    expires_at=now + TRANSACTION_LIFETIME,
  )

  def update(state: TwitterExtensionState) -> TwitterExtensionState:
    current_time = _now()
    transactions = {
      key: _terminal(value, "expired", error="Superseded by a newer setup")
      if value.is_open
      else value
      for key, value in state.oauth_transactions.items()
      if value.closed_at is None or value.closed_at + TERMINAL_RETENTION > current_time
    }
    transactions[transaction_id] = transaction
    ordered = sorted(
      transactions.items(), key=lambda item: item[1].created_at, reverse=True
    )[:MAX_TRANSACTIONS]
    state.oauth_transactions = dict(ordered)
    return state

  await _extension().mutate_state_async(update)
  client = OAuth2Client(
    client_id=config.client_id,
    client_secret=config.client_secret,
    scope=" ".join(SCOPES),
    redirect_uri=redirect_uri,
    token_endpoint_auth_method="client_secret_basic",
    timeout=10,
  )
  try:
    authorize_url, _ = client.create_authorization_url(
      AUTHORIZE_URL,
      state=provider_state,
      code_verifier=verifier,
      code_challenge=challenge,
      code_challenge_method="S256",
    )
  finally:
    typing.cast(httpx.Client, client).close()
  return _transaction_view(transaction_id, transaction, authorize_url=authorize_url)


async def get_oauth_transaction(transaction_id: str) -> OAuthTransactionView:
  transaction = (await _state()).oauth_transactions.get(transaction_id)
  if transaction is None:
    raise TwitterSetupError("OAuth transaction not found")
  if transaction.is_open and transaction.expires_at <= _now():

    def expire(state: TwitterExtensionState) -> TwitterExtensionState:
      current = state.oauth_transactions.get(transaction_id)
      if current is not None and current.is_open:
        state.oauth_transactions[transaction_id] = _terminal(
          current, "expired", error="OAuth transaction expired"
        )
      return state

    state = await _extension().mutate_state_async(expire)
    transaction = state.oauth_transactions[transaction_id]
  return _transaction_view(transaction_id, transaction)


async def _exchange_code(
  config: TwitterExtensionConfig,
  transaction: OAuthTransaction,
  code: str,
) -> tuple[dict[str, typing.Any], str, str]:
  client = AsyncOAuth2Client(
    client_id=config.client_id,
    client_secret=config.client_secret,
    redirect_uri=transaction.redirect_uri,
    token_endpoint_auth_method="client_secret_basic",
    timeout=10,
  )
  try:
    try:
      token = await client.fetch_token(
        TOKEN_URL,
        code=code,
        code_verifier=transaction.pkce_verifier,
      )
    except OAuthError:
      raise TwitterProviderError("Twitter rejected the token exchange") from None
    except httpx.TimeoutException:
      raise TwitterProviderError("Twitter token exchange timed out") from None
    except httpx.HTTPStatusError as failure:
      raise TwitterProviderError(
        f"Twitter token exchange failed (HTTP {failure.response.status_code})"
      ) from None
    except httpx.HTTPError:
      raise TwitterProviderError("Twitter token exchange request failed") from None

    try:
      response = await typing.cast(httpx.AsyncClient, client).get(CURRENT_USER_URL)
      response.raise_for_status()
    except httpx.TimeoutException:
      raise TwitterProviderError("Twitter current-user lookup timed out") from None
    except httpx.HTTPStatusError as failure:
      status_code = failure.response.status_code
      if status_code == 402:
        message = (
          "Twitter current-user lookup requires X API credits or project access (HTTP 402)"
        )
      else:
        message = f"Twitter current-user lookup failed (HTTP {status_code})"
      raise TwitterProviderError(message) from None
    except httpx.HTTPError:
      raise TwitterProviderError("Twitter current-user lookup request failed") from None

    try:
      payload = response.json()
      if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise TwitterProviderError(
          "Twitter current-user lookup returned an invalid response"
        )
      user = payload["data"]
      user_id = user.get("id")
      handle = user.get("username")
      if not isinstance(user_id, str) or not isinstance(handle, str):
        raise TwitterProviderError(
          "Twitter current-user lookup returned an incomplete response"
        )
      return dict(token), user_id, handle
    except (TypeError, ValueError):
      raise TwitterProviderError(
        "Twitter current-user lookup returned an invalid response"
      ) from None
  finally:
    await typing.cast(httpx.AsyncClient, client).aclose()


async def _claim_callback(provider_state: str) -> tuple[str, OAuthTransaction]:
  claimed: list[tuple[str, OAuthTransaction]] = []

  def claim(state: TwitterExtensionState) -> TwitterExtensionState:
    for key, transaction in state.oauth_transactions.items():
      if transaction.provider_state != provider_state:
        continue
      if transaction.status != "pending" or transaction.expires_at <= _now():
        raise TwitterSetupConflict("OAuth transaction is no longer active")
      transaction.status = "exchanging"
      claimed.append((key, transaction))
      return state
    raise TwitterSetupConflict("OAuth transaction is unknown")

  await _extension().mutate_state_async(claim)
  return claimed[0]


async def _finish_callback(
  transaction_id: str,
  transaction: OAuthTransaction,
  *,
  account: TwitterAccount | None = None,
  error: str | None = None,
) -> None:
  def finish(state: TwitterExtensionState) -> TwitterExtensionState:
    current = state.oauth_transactions.get(transaction_id)
    if (
      current is None
      or current.status != "exchanging"
      or current.provider_state != transaction.provider_state
      or current.app_fingerprint != transaction.app_fingerprint
    ):
      raise TwitterSetupConflict("OAuth transaction was superseded")
    if account is None:
      state.oauth_transactions[transaction_id] = _terminal(
        current, "failed", error=error or "Twitter authorization failed"
      )
    else:
      if _fingerprint(_config()) != transaction.app_fingerprint:
        raise TwitterSetupConflict("OAuth App changed during authorization")
      state.account = account
      state.oauth_transactions[transaction_id] = _terminal(current, "succeeded")
    return state

  await _extension().mutate_state_async(finish)


def _callback_html(status_code: int, title: str, message: str) -> HTMLResponse:
  safe_title = html.escape(title)
  safe_message = html.escape(message)
  return HTMLResponse(
    "<!doctype html><html><head><meta charset='utf-8'>"
    f"<title>{safe_title}</title></head><body><main><h1>{safe_title}</h1>"
    f"<p>{safe_message}</p><p>You can close this window.</p></main></body></html>",
    status_code=status_code,
  )


async def oauth_callback(
  code: str | None = None,
  state: str | None = None,
  error: str | None = None,
  error_description: str | None = None,
) -> HTMLResponse:
  del error_description
  transaction_id: str | None = None
  transaction: OAuthTransaction | None = None
  if not state:
    return _callback_html(400, "Twitter setup failed", "Missing OAuth state.")
  try:
    transaction_id, transaction = await _claim_callback(state)
    if error:
      message = (
        "Twitter authorization was declined"
        if error == "access_denied"
        else "Twitter returned an authorization error"
      )
      await _finish_callback(transaction_id, transaction, error=message)
      return _callback_html(400, "Twitter setup declined", message)
    if not code:
      raise TwitterSetupConflict("Missing authorization code")
    config = _config()
    if _fingerprint(config) != transaction.app_fingerprint:
      raise TwitterSetupConflict("OAuth App changed during authorization")
    token, user_id, handle = await _exchange_code(config, transaction, code)
    raw_scope = token.get("scope", "")
    scopes = tuple(raw_scope.split()) if isinstance(raw_scope, str) else SCOPES
    account = TwitterAccount(
      token=token,
      user_id=user_id,
      handle=handle,
      scopes=scopes,
      app_fingerprint=transaction.app_fingerprint,
      authorization_id=str(uuid.uuid4()),
      connected_at=_now(),
    )
    await _finish_callback(transaction_id, transaction, account=account)
  except (httpx.HTTPError, TwitterSetupError) as failure:
    message = _bounded_provider_error(failure)
    try:
      if transaction_id is not None and transaction is not None:
        await _finish_callback(transaction_id, transaction, error=message)
    except TwitterSetupError:
      pass
    if isinstance(failure, TwitterSetupConflict):
      return _callback_html(400, "Twitter setup failed", message)
    return _callback_html(502, "Twitter is unavailable", message)
  return _callback_html(200, "Twitter connected", "Authorization completed successfully.")


async def disconnect_account() -> TwitterSetupStatus:
  def disconnect(state: TwitterExtensionState) -> TwitterExtensionState:
    state.disconnect("Account disconnected")
    return state

  state = await _extension().mutate_state_async(disconnect)
  return await _setup_status(_config(), state)


def _http_error(error: TwitterSetupError) -> typing.NoReturn:
  if str(error) == "OAuth transaction not found":
    status = fastapi.status.HTTP_404_NOT_FOUND
  elif isinstance(error, TwitterProviderError):
    status = fastapi.status.HTTP_502_BAD_GATEWAY
  else:
    status = fastapi.status.HTTP_409_CONFLICT
  raise fastapi.HTTPException(status_code=status, detail=str(error)) from error


def register_setup_routes(router: fastapi.APIRouter) -> None:
  protected = fastapi.APIRouter(dependencies=[fastapi.Depends(require_peer_jwt)])

  @protected.get("/setup")
  @peer_capability("inkcre.twitter.setup.status.v1")
  async def setup_status() -> TwitterSetupStatus:
    try:
      return await get_setup_status()
    except TwitterSetupError as failure:
      _http_error(failure)

  @protected.put("/setup/oauth-app")
  @peer_capability("inkcre.twitter.oauth-app.configure.v1")
  async def configure_oauth_app(body: SaveOAuthAppRequest) -> TwitterSetupStatus:
    try:
      return await save_oauth_app(body)
    except TwitterSetupError as failure:
      _http_error(failure)

  @protected.post("/setup/oauth-transactions")
  @peer_capability("inkcre.twitter.oauth.begin.v1")
  async def create_oauth_transaction() -> OAuthTransactionView:
    try:
      return await begin_oauth()
    except TwitterSetupError as failure:
      _http_error(failure)

  @protected.post("/setup/oauth-transaction")
  @peer_capability("inkcre.twitter.oauth.transaction.read.v1")
  async def read_oauth_transaction(body: OAuthTransactionRequest) -> OAuthTransactionView:
    try:
      return await get_oauth_transaction(body.transaction_id)
    except TwitterSetupError as failure:
      _http_error(failure)

  @protected.delete("/setup/account")
  @peer_capability("inkcre.twitter.oauth.disconnect.v1")
  async def delete_account() -> TwitterSetupStatus:
    try:
      return await disconnect_account()
    except TwitterSetupError as failure:
      _http_error(failure)

  router.include_router(protected)
  router.add_api_route(
    "/auth/callback",
    oauth_callback,
    methods=["GET"],
    response_class=HTMLResponse,
  )
  from .archive_session import router as archive_session_router

  router.include_router(archive_session_router, prefix="/x-monkey")
