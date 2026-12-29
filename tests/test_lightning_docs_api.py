import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from fastmcp.exceptions import ToolError

import lightning_docs_api as api
from identity import Organization, UserPermissions

SUB = "auth0|user"
USER = UserPermissions(
    SUB,
    catalogs=("Alpha",),
    organizations=(
        Organization("Alpha Inc", "alpha", "Alpha", member=True),
        Organization("Beta Inc", "beta", "Beta", member=True, via=("alpha",)),
        Organization("Gamma Inc", "gamma", "Gamma", member=False, via=("alpha",)),
        Organization("Delta Inc", "delta", "Delta", member=False, via=("alpha", "beta")),
    ),
)
STAFF = UserPermissions("auth0|staff", is_staff=True)


# --- resolve_route ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("perms", "organization", "acting_as", "expected"),
    [
        (USER, "alpha", None, ("alpha", None)),  # direct member
        (USER, "beta", None, ("beta", None)),  # member and delegated: direct wins
        (USER, "gamma", None, ("alpha", "gamma")),  # one source org: nothing to choose
        (USER, "gamma", "alpha", ("alpha", "gamma")),
        (USER, "delta", "beta", ("beta", "delta")),  # several source orgs: the user's choice
        (STAFF, "anything", None, ("anything", None)),  # staff: the API decides
        (STAFF, "anything", "alpha", ("alpha", "anything")),
    ],
)
def test_route(perms, organization, acting_as, expected):
    assert api.resolve_route(perms, organization, acting_as) == expected


@pytest.mark.parametrize(
    ("organization", "acting_as", "message"),
    [
        ("nope", None, "don't have access"),
        ("delta", None, "ask the user"),  # several source orgs and none chosen: never picked for them
        ("delta", "gamma", "no delegation"),
        ("gamma", "beta", "no delegation"),
        ("alpha", "beta", "directly"),  # would silently record the wrong source org
    ],
)
def test_route_refused(organization, acting_as, message):
    with pytest.raises(ToolError, match=message):
        api.resolve_route(USER, organization, acting_as)


# --- call_api ---------------------------------------------------------------------------------


@pytest.fixture
def harness(monkeypatch):
    """call_api as USER with a fake Auth0 exchange and a fake API. Returns what each of them saw."""
    seen = SimpleNamespace(exchanges=[], requests=[], response=httpx.Response(200, json={"ok": True}), expires_in=3600)

    class FakeAuth0:
        async def get_token_on_behalf_of(self, access_token, audience):
            seen.exchanges.append((access_token, audience))
            return {"access_token": f"api-token-{len(seen.exchanges)}", "expires_at": time.time() + seen.expires_in}

    def handler(request):
        seen.requests.append(request)
        return seen.response

    api._token_cache.clear()
    monkeypatch.setattr(api, "_auth0", lambda: FakeAuth0())
    monkeypatch.setattr(api, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(api, "get_access_token", lambda: SimpleNamespace(token="users-token"))
    monkeypatch.setattr(api, "get_current_sub", lambda: SUB)
    monkeypatch.setattr(api, "get_user_permissions", lambda _sub: USER)
    return seen


def test_direct_call_sends_user_token_and_source_org(harness):
    assert asyncio.run(api.call_api("GET", "/records", organization="alpha", params={"limit": 5})) == {"ok": True}
    (request,) = harness.requests
    assert harness.exchanges == [("users-token", api.API_AUDIENCE)]
    assert request.headers["Authorization"] == "Bearer api-token-1"
    assert request.headers["X-Organization"] == "alpha"
    assert str(request.url) == f"{api.API_BASE_URL}/records?limit=5"


def test_delegated_call_adds_target_organization(harness):
    asyncio.run(api.call_api("GET", "records", organization="delta", acting_as="beta"))
    (request,) = harness.requests
    assert request.headers["X-Organization"] == "beta"
    assert request.url.params["targetOrganization"] == "delta"


def test_refused_route_makes_no_exchange_or_request(harness):
    with pytest.raises(ToolError):
        asyncio.run(api.call_api("GET", "records", organization="delta"))
    assert not harness.exchanges and not harness.requests


def test_exchanged_token_is_reused_until_near_expiry(harness):
    asyncio.run(api.call_api("GET", "records", organization="alpha"))
    asyncio.run(api.call_api("GET", "records", organization="alpha"))
    assert len(harness.exchanges) == 1

    harness.expires_in = api.TOKEN_EXPIRY_MARGIN_SECONDS - 1  # the next token is already inside the margin
    api._token_cache.clear()
    asyncio.run(api.call_api("GET", "records", organization="alpha"))
    asyncio.run(api.call_api("GET", "records", organization="alpha"))
    assert len(harness.exchanges) == 3


def test_api_error_message_is_passed_on(harness):
    harness.response = httpx.Response(404, json={"error": "NOT_FOUND", "message": "Target organization not found: gamma"})
    with pytest.raises(ToolError, match=r"\(404\): Target organization not found: gamma"):
        asyncio.run(api.call_api("GET", "records", organization="gamma"))


def test_rejected_token_is_not_reused(harness):
    harness.response = httpx.Response(401, text="nope")
    with pytest.raises(ToolError, match="401"):
        asyncio.run(api.call_api("GET", "records", organization="alpha"))
    assert SUB not in api._token_cache


# --- tools ------------------------------------------------------------------------------------


@pytest.fixture
def tools(monkeypatch):
    """Call the registered tools through an in-memory MCP client. Returns (call, calls made to call_api)."""
    import lightning_docs_tools
    from fastmcp import Client, FastMCP

    calls = []

    async def fake_call_api(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"ok": True}

    monkeypatch.setattr(lightning_docs_tools, "call_api", fake_call_api)
    server = FastMCP("test")
    lightning_docs_tools.register(server)

    async def call(name, arguments):
        async with Client(server) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    return (lambda name, arguments: asyncio.run(call(name, arguments))), calls


def test_tool_passes_organization_and_params(tools):
    call, calls = tools
    result = call("get_documents", {"organization": "gamma", "record_id": "6a5164012648c4bd221647aa", "app": "MasterLoan", "acting_as": "alpha"})
    assert not result.is_error
    assert calls == [("GET", "records/6a5164012648c4bd221647aa/documents", {"organization": "gamma", "acting_as": "alpha", "params": {"app": "MasterLoan"}})]


@pytest.mark.parametrize("tool, path", [("verify_loan_data", "validate-record"), ("create_record", "create-record")])
def test_loan_tools_skip_the_organization_profile(tools, tool, path):
    call, calls = tools
    assert not call(tool, {"organization": "alpha", "loan": {"a": 1}}).is_error
    assert calls == [("POST", path, {"organization": "alpha", "acting_as": None, "params": {"skipProfileConversion": "true"}, "json": {"a": 1}})]


@pytest.mark.parametrize("record_id", ["../webhooks", "6a5164012648c4bd221647aa/run", "", "abc"])
def test_record_id_that_could_change_the_url_is_rejected(tools, record_id):
    call, calls = tools
    assert call("get_record", {"organization": "alpha", "record_id": record_id}).is_error
    assert not calls


def test_only_create_and_run_are_marked_as_writing():
    import lightning_docs_tools
    from fastmcp import Client, FastMCP

    server = FastMCP("test")
    lightning_docs_tools.register(server)

    async def listed():
        async with Client(server) as client:
            return {tool.name: tool.annotations.read_only_hint for tool in await client.list_tools()}

    assert asyncio.run(listed()) == {
        "list_records": True, "get_record": True, "get_documents": True, "verify_loan_data": True,
        "create_record": False, "run_app": False,
    }
