"""MCP tools that act in Lightning Docs through its API, as the signed-in user.

Each tool is a thin wrapper around `call_api`, which handles the token exchange, the
organization routing and the error messages. `register` adds them to the server.
"""

from typing import Annotated

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from lightning_docs_api import call_api

Organization = Annotated[str, Field(description="Slug of the organization to act in, taken from `organizations` in `whoami`.")]
ActingAs = Annotated[
    str | None,
    Field(
        description="Leave out unless `whoami` shows this organization with `member: false` and more than one slug in `via`. "
        "Then it is the `via` slug the user chose to act as. Ask the user; never choose for them."
    ),
]
# The id goes into the URL path, so only the exact shape of a record id is accepted.
RecordId = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{24}$", description="A record's `id`, from `list_records` or `create_record`.")]
App = Annotated[str | None, Field(description="Name of the app. Leave out for the default, MasterLoan.")]
Loan = Annotated[
    dict,
    Field(
        description="Loan data following the `record.data` part of the schema from `get_report_schema` "
        "(the object under `properties.record.properties.data`), not the whole record. Read each big section you fill in with its `sections` argument first."
    ),
]

# The loan is already in the Lightning Docs schema, so the organization's own profile must not convert it.
_SKIP_PROFILE = {"skipProfileConversion": "true"}
READ_ONLY =ToolAnnotations(read_only_hint=True, open_world_hint=True)


async def list_records(
    organization: Organization,
    acting_as: ActingAs = None,
    status: Annotated[str | None, Field(description='"Available" or "In Use". Leave out for both.')] = None,
    skip: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> dict:
    """List an organization's Lightning Docs records, most recently modified first.

    Each record has metadata only (id, label, status, dates); use `get_record` for its data.
    """
    params = {"skip": skip, "limit": limit, **({"status": status} if status else {})}
    return await call_api("GET", "records", organization=organization, acting_as=acting_as, params=params)


async def get_record(organization: Organization, record_id: RecordId, acting_as: ActingAs = None) -> dict:
    """Get one Lightning Docs record: its metadata, its loan data, and `interviewUrl`, the link where the user can open it."""
    return await call_api("GET", f"records/{record_id}", organization=organization, acting_as=acting_as)


async def verify_loan_data(organization: Organization, loan: Loan, acting_as: ActingAs = None) -> dict:
    """Check loan data for missing or invalid required fields. Nothing is saved.

    Run this before `create_record` and show the user the warnings. `warningCount: 0` means the
    data passed. Each warning names the field (`key`) and what is wrong with it.
    """
    return await call_api("POST", "validate-record", organization=organization, acting_as=acting_as, params=_SKIP_PROFILE, json=loan)


async def create_record(organization: Organization, loan: Loan, acting_as: ActingAs = None) -> dict:
    """Create a new Lightning Docs record from loan data. This saves a real record in the organization.

    Only call it when the user has asked for a record to be created, and confirm the organization
    with them first if they could have meant more than one. Run `verify_loan_data` first and tell
    the user about any warnings. Only include what the user or their documents actually state:
    leave a field out rather than guessing.

    Give the user the returned `interviewUrl`: it is the link where they open the record to
    review and finish it. Keep the returned `id` for `run_app` and `get_documents`.
    """
    return await call_api("POST", "create-record", organization=organization, acting_as=acting_as, params=_SKIP_PROFILE, json=loan)


async def run_app(organization: Organization, record_id: RecordId, app: App = None, acting_as: ActingAs = None) -> dict:
    """Run an app on a record, which generates its documents. Only call it when the user has asked for documents to be generated.

    The run is started, not finished, when this returns. Call `get_documents` afterwards; if it
    has no documents yet, wait a little and call it again.
    """
    return await call_api("POST", f"records/{record_id}/run", organization=organization, acting_as=acting_as, params={"app": app} if app else None)


async def get_documents(organization: Organization, record_id: RecordId, app: App = None, acting_as: ActingAs = None) -> dict:
    """Get download links for the documents an app generated on a record.

    `publicUrls` has one link per document and `zip` is one link for all of them. An empty
    `publicUrls` means nothing has been generated yet (see `run_app`). The links stop working
    after a short time, so give them to the user exactly as returned and fetch new ones if they expire.
    """
    return await call_api("GET", f"records/{record_id}/documents", organization=organization, acting_as=acting_as, params={"app": app} if app else None)


def register(mcp: FastMCP) -> None:
    """Add the Lightning Docs API tools to `mcp`."""
    for function in (list_records, get_record, get_documents, verify_loan_data):
        mcp.tool(name=function.__name__, annotations=READ_ONLY)(function)
    # Creates a new record each time; never changes or removes an existing one.
    mcp.tool(name="create_record", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))(create_record)
    # shortcut: destructive hint left at its cautious default, set it false once it's confirmed a re-run keeps earlier documents
    mcp.tool(name="run_app", annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True))(run_app)
