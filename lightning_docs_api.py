"""Calls to the Lightning Docs API on behalf of the signed-in user.

The caller's Auth0 access token (issued for this server) is exchanged for one issued for the
API (Auth0 on-behalf-of token exchange), so the API sees the real user and enforces their
access itself. The organization checks here only choose the right header and give clear
errors early; they are not the security boundary.
"""

import asyncio
import functools
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from auth0_api_python import ApiClient, ApiClientOptions
from auth0_api_python.errors import BaseAuthError
from cachetools import LRUCache
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token

from identity import UserPermissions, get_current_sub, get_user_permissions

logger = logging.getLogger(__name__)

API_BASE_URL = os.getenv("LIGHTNING_DOCS_API_URL", "https://app.lightningdocs.ai/api/v1").rstrip("/")
API_AUDIENCE = os.getenv("LIGHTNING_DOCS_API_AUDIENCE", "https://api.lightningdocs.ai")
TOKEN_EXPIRY_MARGIN_SECONDS = 60  # stop using an exchanged token this long before it expires
# shortcut: one timeout for every endpoint, split per endpoint if document generation needs longer
API_TIMEOUT_SECONDS = 60


# --- Which organization a call acts in ------------------------------------------------------


def resolve_route(perms: UserPermissions, organization: str, acting_as: str | None = None) -> tuple[str, str | None]:
    """
    Work out how to act in `organization` (a slug): returns (X-Organization slug, targetOrganization slug or None).
    A direct member acts as the organization itself. Otherwise the call goes through one of the
    user's own organizations that has a delegation to it; the API records which one, so when
    there are several the user must choose with `acting_as` -- it is never picked for them.
    """
    if perms.is_staff:
        # Staff aren't limited to a list, so there is nothing to check here: the API decides.
        if acting_as and acting_as != organization:
            return acting_as, organization
        return organization, None

    org = next((org for org in perms.organizations if org.slug == organization), None)
    if org is None:
        raise ToolError(f"You don't have access to an organization with the slug {organization!r}. `whoami` lists the organizations you can use.")
    if org.member:
        if acting_as and acting_as != organization:
            raise ToolError(f"The user belongs to {organization!r} directly, so calls are made as {organization!r} itself. Omit `acting_as`.")
        return organization, None
    if acting_as is None:
        if len(org.via) == 1:
            return org.via[0], organization
        raise ToolError(
            f"{organization!r} can be reached through more than one of the user's organizations: {', '.join(org.via)}. "
            "The choice is recorded on what gets created or changed, so ask the user which one to act as and pass it as `acting_as`. Do not choose for them."
        )
    if acting_as not in org.via:
        raise ToolError(f"{acting_as!r} has no delegation to {organization!r}. Valid `acting_as` values: {', '.join(org.via)}.")
    return acting_as, organization


# --- Token exchange -------------------------------------------------------------------------

# sub -> (API access token, expires_at). Only touched from the event loop, so no lock.
_token_cache: LRUCache = LRUCache(maxsize=2048)


@functools.cache
def _auth0() -> ApiClient:
    """The Auth0 client that performs the exchange: the "Custom API client" linked to this server's audience."""
    try:
        return ApiClient(
            ApiClientOptions(
                domain=urlsplit(os.environ["AUTH0_CONFIG_URL"]).hostname,
                audience=os.environ["AUTH0_AUDIENCE"],
                client_id=os.environ["AUTH0_OBO_CLIENT_ID"],
                client_secret=os.environ["AUTH0_OBO_CLIENT_SECRET"],
            )
        )
    except KeyError as exc:
        logger.error("Lightning Docs API access is not configured: missing %s", exc)
        raise ToolError("Lightning Docs API access is not configured. Contact an administrator.") from None


async def _api_token(sub: str) -> str:
    """Return an access token for the Lightning Docs API that acts as the caller, exchanging theirs if needed."""
    cached = _token_cache.get(sub)
    if cached and cached[1] - TOKEN_EXPIRY_MARGIN_SECONDS > time.time():
        return cached[0]

    token = get_access_token()
    if token is None:  # dev bypass has a sub but no token to exchange
        raise ToolError("Lightning Docs API tools need a signed-in user. Reconnect and sign in with your account.")
    try:
        result = await _auth0().get_token_on_behalf_of(access_token=token.token, audience=API_AUDIENCE)
    except BaseAuthError:
        logger.exception("On-behalf-of token exchange failed")
        raise ToolError("Could not get Lightning Docs API access for your account. Reconnect and sign in again; if it keeps failing, contact an administrator.") from None
    _token_cache[sub] = (result["access_token"], result["expires_at"])
    return result["access_token"]


# --- Calling the API ------------------------------------------------------------------------


@functools.cache
def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=API_TIMEOUT_SECONDS)


async def call_api(method: str, path: str, *, organization: str, acting_as: str | None = None, params: dict | None = None, **request_kwargs) -> Any:
    """
    Call the Lightning Docs API as the current user, acting in `organization` (a slug), and return the parsed JSON.
    `request_kwargs` go to httpx (`json=`, `files=`, ...). Any failure raises ToolError with the API's own message.
    """
    sub = get_current_sub()
    perms = await asyncio.to_thread(get_user_permissions, sub)  # DynamoDB read, cached
    source, target = resolve_route(perms, organization, acting_as)
    token = await _api_token(sub)

    try:
        response = await _http().request(
            method,
            f"{API_BASE_URL}/{path.lstrip('/')}",
            params={**(params or {}), **({"targetOrganization": target} if target else {})},
            headers={"Authorization": f"Bearer {token}", "X-Organization": source},
            **request_kwargs,
        )
    except httpx.HTTPError as exc:
        logger.warning("Lightning Docs API request failed: %r", exc)
        raise ToolError("The Lightning Docs API could not be reached. Try again shortly.") from None

    if response.status_code == 401:
        _token_cache.pop(sub, None)  # don't keep reusing a token the API rejects
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.is_success:
        detail = body.get("message") if isinstance(body, dict) else None
        raise ToolError(f"Lightning Docs API error ({response.status_code}): {detail or response.reason_phrase}")
    return body
