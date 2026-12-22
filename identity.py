"""Who is calling, which catalogs they may read, and which organizations they may act in.

The Auth0 `sub` comes from the verified access token. Staff status, catalog access and
organizations come from a live DynamoDB read (cached for a short TTL), so permission changes take
effect without the user logging in again.

Everything here fails closed: the only ways to get `is_staff=True` are an explicit
"staff"/"superadmin" globalRole in UsersTable or membership in the "Demo" catalog's
organization, and any lookup failure raises rather than returning a permissive default.
"""

import functools
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import cachetools.func
from boto3.dynamodb.types import TypeDeserializer
from boto3.session import Session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_context

logger = logging.getLogger(__name__)

AUTH_ENABLED = os.getenv("MCP_AUTH_ENABLED", "true").lower() not in ("0", "false", "no")
DEV_SUB = os.getenv("MCP_DEV_SUB") or None
PERMS_TTL_SECONDS = 60

STAFF_ROLES = frozenset({"staff", "superadmin"})
STAFF_CATALOG = "Demo"  # members of this catalog's organization are treated as staff (exact case)
BATCH_GET_MAX_KEYS = 100
BATCH_GET_MAX_RETRIES = 5

_deserializer = TypeDeserializer()  # stateless, safe to share across threads


class PermissionsUnavailableError(ToolError):
    """Permissions could not be determined. Never cached; the caller is denied."""


@dataclass(frozen=True, slots=True)
class Organization:
    """A Lightning Docs organization the user can act in through the API."""

    name: str
    slug: str  # what the Lightning Docs API calls the organization
    catalog: str  # Knackly catalog, as stored on loan documents
    member: bool  # the user's account belongs to this organization directly
    via: tuple[str, ...] = ()  # slugs of the user's own organizations that have a delegation to this one


@dataclass(frozen=True, slots=True)
class UserPermissions:
    """Represents the permissions of a user, including their Auth0 `sub`, staff status, and accessible catalogs."""

    sub: str
    is_staff: bool = False
    # Report scope: catalogs of the organizations the user belongs to directly. Delegations never add to it.
    catalogs: tuple[str, ...] = ()  # tuple, not list -- it's cached and shared across threads
    organizations: tuple[Organization, ...] = ()  # empty for staff, who are not limited to a list

    @property
    def has_any_access(self) -> bool:
        return self.is_staff or bool(self.catalogs)


# --- Reading the caller ---------------------------------------------------------------------


def get_current_sub() -> str:
    """Return the caller's Auth0 `sub`, or raise ToolError if the caller is not authenticated.
    This may seem unnecessary when FastMCP already ships a `get_access_token` function, but
    it provides a convenient way to get the `sub` claim directly, handling both authenticated and dev bypass scenarios.
    """
    token = get_access_token()
    if token is None:
        # Dev bypass: only with auth explicitly disabled AND on stdio, so an open HTTP server can't ship.
        if not AUTH_ENABLED and DEV_SUB and get_context().transport == "stdio":
            return DEV_SUB
        raise ToolError("This tool requires authentication. Reconnect and sign in with your account.")

    sub = token.subject or token.claims.get("sub")
    if not sub:
        raise ToolError("Your access token has no subject claim. Reconnect to re-authenticate.")
    return sub


# --- DynamoDB -------------------------------------------------------------------------------

@functools.cache
def _dynamo():
    """
    Return a cached DynamoDB client, creating it on first use.
    The client is thread-safe once built. Each call builds from its own Session (boto3's shared
    default session isn't thread-safe), so if two threads race on the first call the worst case is
    an extra client that gets discarded. In practice the server's startup check builds it first.
    """
    return Session().client(
        "dynamodb",
        config=Config(
            retries={"max_attempts": 2, "mode": "standard"},
            connect_timeout=2,
            read_timeout=3,
            max_pool_connections=25,
        ),
    )


@dataclass(frozen=True)
class _Tables:
    """Container for the names of the DynamoDB tables and indexes."""

    users: str
    users_auth0_index: str
    user_orgs: str
    user_orgs_account_index: str
    orgs: str
    org_delegations: str
    org_delegations_source_index: str


_TABLE_ENV_VARS = {
    "users": "DYNAMO_USERS_TABLE",
    "users_auth0_index": "DYNAMO_USERS_AUTH0_INDEX",
    "user_orgs": "DYNAMO_USER_ORGS_TABLE",
    "user_orgs_account_index": "DYNAMO_USER_ORGS_ACCOUNT_INDEX",
    "orgs": "DYNAMO_ORGS_TABLE",
    "org_delegations": "DYNAMO_ORG_DELEGATIONS_TABLE",
    "org_delegations_source_index": "DYNAMO_ORG_DELEGATIONS_SOURCE_INDEX",
}


def _tables() -> _Tables:
    """
    Return a _Tables instance containing the names of the DynamoDB tables and indexes.
    Raises PermissionsUnavailableError if any required table or index is not configured.
    """
    names = {field: os.getenv(env_var) or "" for field, env_var in _TABLE_ENV_VARS.items()}
    missing = [_TABLE_ENV_VARS[field] for field, value in names.items() if not value]
    if missing:
        logger.error("DynamoDB table configuration missing: %s", missing)
        raise PermissionsUnavailableError("The permissions service is not configured. Contact an administrator.")
    return _Tables(**names)


def _batch_get_orgs(client, table: str, raw_ids: list[dict]) -> dict[object, dict]:
    """OrganizationsTable: id (PK) in raw_ids -> {id: {id, name, slug, catalogName}}. Unknown ids are left out."""
    orgs: dict[object, dict] = {}
    for start in range(0, len(raw_ids), BATCH_GET_MAX_KEYS):
        pending = {
            table: {
                "Keys": [{"id": raw_id} for raw_id in raw_ids[start : start + BATCH_GET_MAX_KEYS]],
                "ProjectionExpression": "#i, #n, #s, #c",
                "ExpressionAttributeNames": {"#i": "id", "#n": "name", "#s": "slug", "#c": "catalogName"},
            }
        }
        for attempt in range(BATCH_GET_MAX_RETRIES + 1):
            response = client.batch_get_item(RequestItems=pending)
            for item in response.get("Responses", {}).get(table, []):
                org = {key: _deserializer.deserialize(value) for key, value in item.items()}
                orgs[org["id"]] = org
            pending = response.get("UnprocessedKeys") or {}
            if not pending:
                break
            time.sleep(0.05 * 2**attempt)
        else:
            logger.error("BatchGetItem left unprocessed keys after %d retries", BATCH_GET_MAX_RETRIES)
            raise PermissionsUnavailableError("The permissions service is busy. Try again shortly.")
    return orgs


def _text(org: dict, key: str) -> str:
    """The org's attribute as a string, or "" if it is missing or not a string."""
    value = org.get(key)
    return value if isinstance(value, str) else ""


def _lookup_permissions_uncached(sub: str) -> UserPermissions:
    """
    Look up the permissions for a user based on their Auth0 `sub` through the DynamoDB tables.
    Returns a UserPermissions instance. If the user is not found or is ambiguous, returns a default UserPermissions instance.
    """
    tables = _tables()
    client = _dynamo()

    # 1. UsersTable GSI on auth0UserId (the exact, case-preserved sub) -> globalRole, isArchived.
    # A GSI doesn't enforce uniqueness, so fetch up to two rows and deny if the sub is ambiguous.
    rows = client.query(
        TableName=tables.users,
        IndexName=tables.users_auth0_index,
        KeyConditionExpression="#s = :s",
        ProjectionExpression="#r, #x",
        ExpressionAttributeNames={"#s": "auth0UserId", "#r": "globalRole", "#x": "isArchived"},
        ExpressionAttributeValues={":s": {"S": sub}},
        Limit=2,
    ).get("Items", [])
    if not rows:
        return UserPermissions(sub)
    if len(rows) > 1:
        logger.warning("Multiple UsersTable rows share auth0UserId %r; denying", sub)
        return UserPermissions(sub)
    item = rows[0]
    if "isArchived" in item and _deserializer.deserialize(item["isArchived"]) is True:
        return UserPermissions(sub)
    role = _deserializer.deserialize(item["globalRole"]) if "globalRole" in item else None
    if role in STAFF_ROLES:
        return UserPermissions(sub, is_staff=True)  # catalogs irrelevant -- full access

    # 2. UserOrganizationsTable GSI on accountId (the exact, case-preserved sub) -> organizationId.
    # A user can be in many orgs.
    org_keys: dict[object, dict] = {}
    for page in client.get_paginator("query").paginate(
        TableName=tables.user_orgs,
        IndexName=tables.user_orgs_account_index,
        KeyConditionExpression="#a = :a",
        ProjectionExpression="#o",
        ExpressionAttributeNames={"#a": "accountId", "#o": "organizationId"},
        ExpressionAttributeValues={":a": {"S": sub}},
    ):
        for row in page.get("Items", []):
            if "organizationId" in row:
                org_keys[_deserializer.deserialize(row["organizationId"])] = row["organizationId"]

    # 3. OrganizationsTable: id (PK) in org ids -> name, slug, catalogName
    member_orgs = _batch_get_orgs(client, tables.orgs, list(org_keys.values()))
    catalogs = {catalog for org in member_orgs.values() if (catalog := _text(org, "catalogName"))}
    if STAFF_CATALOG in catalogs:
        return UserPermissions(sub, is_staff=True)  # catalogs irrelevant -- full access

    # 4. OrganizationDelegationsTable GSI on sourceOrganizationId -> targetOrganizationId.
    # One layer only: a target's own delegations are never followed.
    via: dict[object, set[str]] = {}  # target org id -> slugs of the user's orgs that delegate to it
    target_keys: dict[object, dict] = {}
    for org_id, org in member_orgs.items():
        source_slug = _text(org, "slug")
        if not source_slug:
            continue  # the API names the source organization by slug
        for page in client.get_paginator("query").paginate(
            TableName=tables.org_delegations,
            IndexName=tables.org_delegations_source_index,
            KeyConditionExpression="#s = :s",
            ProjectionExpression="#t",
            ExpressionAttributeNames={"#s": "sourceOrganizationId", "#t": "targetOrganizationId"},
            ExpressionAttributeValues={":s": org_keys[org_id]},
        ):
            for row in page.get("Items", []):
                if "targetOrganizationId" in row:
                    target_id = _deserializer.deserialize(row["targetOrganizationId"])
                    if target_id != org_id:
                        via.setdefault(target_id, set()).add(source_slug)
                        target_keys[target_id] = row["targetOrganizationId"]

    # 5. OrganizationsTable again, for delegated orgs the user isn't already a member of.
    new_targets = [raw_id for target_id, raw_id in target_keys.items() if target_id not in member_orgs]
    all_orgs = member_orgs | _batch_get_orgs(client, tables.orgs, new_targets)
    organizations = [
        Organization(
            name=_text(org, "name") or slug,
            slug=slug,
            catalog=_text(org, "catalogName"),
            member=org_id in member_orgs,
            via=tuple(sorted(via.get(org_id, ()))),
        )
        for org_id, org in all_orgs.items()
        if (slug := _text(org, "slug"))  # without a slug the API can't address it
    ]
    return UserPermissions(
        sub,
        catalogs=tuple(sorted(catalogs)),
        organizations=tuple(sorted(organizations, key=lambda org: org.slug)),
    )


# ttl_cache is lock-protected (unlike the bare TTLCache class) and caches return values only,
# so a transient DynamoDB failure is never pinned in the cache.
@cachetools.func.ttl_cache(maxsize=2048, ttl=PERMS_TTL_SECONDS)
def get_user_permissions(sub: str) -> UserPermissions:
    """
    Retrieve the permissions for a user based on their Auth0 `sub`.
    This function uses a TTL cache to store the results of the lookup.
    Raises PermissionsUnavailableError if the permissions service is unavailable.
    """
    try:
        return _lookup_permissions_uncached(sub)
    except (BotoCoreError, ClientError):
        logger.exception("DynamoDB permissions lookup failed")
        raise PermissionsUnavailableError("The permissions service is unavailable. Try again shortly.") from None


def require_catalog_scope() -> UserPermissions:
    """The single enforcement entry point: authenticated caller with access to at least one catalog."""
    perms = get_user_permissions(get_current_sub())
    if not perms.has_any_access:
        raise ToolError("Your account is not authorized for any catalogs. Contact an administrator if this is wrong.")
    return perms


def warm_up_permissions_backend() -> None:
    """
    Ensure the DynamoDB permissions backend is reachable and properly configured.
    This function is intended to be called at application startup to fail early if there are misconfigurations.
    Raises RuntimeError if the backend is unreachable or misconfigured.
    """
    tables = _tables()
    client = _dynamo()
    required_indexes = {
        tables.users: tables.users_auth0_index,
        tables.user_orgs: tables.user_orgs_account_index,
        tables.orgs: None,
        tables.org_delegations: tables.org_delegations_source_index,
    }
    try:
        for name, index_name in required_indexes.items():
            description = client.describe_table(TableName=name)["Table"]
            if index_name is None:
                continue
            statuses = {index["IndexName"]: index.get("IndexStatus") for index in description.get("GlobalSecondaryIndexes", [])}
            if statuses.get(index_name) != "ACTIVE":
                raise RuntimeError(f"Index {index_name!r} on table {name!r} is missing or not ACTIVE (status: {statuses.get(index_name)})")
    except (BotoCoreError, ClientError) as exc:
        raise RuntimeError(f"DynamoDB permissions backend is unreachable or misconfigured: {exc}") from exc


def describe_current_identity() -> dict:
    """Diagnostic snapshot of the caller. Never raises; failures are reported in the result."""
    info: dict = {
        "authenticated": False,
        "auth_mode": "auth0" if AUTH_ENABLED else "dev-bypass",
        "sub": None,
        "token_expires_at_iso": None,
        "token_expires_in_seconds": None,
        "is_staff": False,
        "all_catalogs": False,
        "catalogs": None,
        "organizations": None,
        "access": "No report access.",
        "permissions_error": None,
    }
    token = get_access_token()
    if token is not None:  # never include token.token itself
        info["authenticated"] = True
        if token.expires_at is not None:
            info["token_expires_at_iso"] = datetime.fromtimestamp(token.expires_at, UTC).isoformat()
            info["token_expires_in_seconds"] = int(token.expires_at - time.time())

    try:
        info["sub"] = get_current_sub()
        perms = get_user_permissions(info["sub"])
    except ToolError as exc:
        info["permissions_error"] = str(exc)
        info["access"] = f"No report access: {exc}"
        return info

    # Staff get `catalogs: None` and `organizations: None`, never `[]`: agents read an empty list as "no access".
    # `access` states the scope in plain language so it can't be misread.
    if perms.is_staff:
        info.update(
            is_staff=True,
            all_catalogs=True,
            access="Staff: reports cover every catalog; results are not filtered by catalog.",
        )
        return info

    info["organizations"] = [{**asdict(org), "via": list(org.via)} for org in perms.organizations]
    if perms.catalogs:
        info.update(catalogs=list(perms.catalogs), access=f"Reports only include these catalogs: {', '.join(perms.catalogs)}.")
    else:
        info.update(catalogs=[], access="No report access: this account is not authorized for any catalogs.")
    return info
