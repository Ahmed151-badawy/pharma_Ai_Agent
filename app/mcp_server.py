"""Doesy's tools for other AI assistants, over the Model Context Protocol (MCP).

Two ways in:
- HTTP: the API serves it at /mcp (app/main.py). Callers send the same bearer token as for the rest of the API, and every
  call is rate-limited and written to the audit log.
- stdio: `python -m app.mcp_server`, for an assistant on the same computer. It reads .env like the API does.

Everything here only reads. Stock changes stay with the two-step confirmation of the REST API: an assistant can say what
should be dispensed, a pharmacist does it.
"""
import logging
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import urlsplit

import anyio
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import ProgrammingError

from app import __version__, audit, inventory
from app.agent import MAX_ROWS, check_inventory_sql, run_guarded_select
from app.auth import ROLE_RANK, user_from_token
from app.config import get_settings
from app.db import SessionLocal
from app.models import Medicine
from app.rag import get_kb
from app.ratelimit import limiter
from app.sql_guard import UnsafeQueryError

logger = logging.getLogger(__name__)
PATH = "/mcp"
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
INSTRUCTIONS = (
    "Read-only access to a pharmacy's stock and drug documents. Look things up instead of answering from memory, name the "
    "batch ids and document sources you used, and leave clinical decisions to a pharmacist or physician. "
    "Stock cannot be changed here."
)


class DoesyTokenVerifier(TokenVerifier):
    """The API's own access tokens. The role comes from the database, so a blocked user is out at once."""

    async def verify_token(self, token: str) -> AccessToken | None:
        def look_up() -> AccessToken | None:
            with SessionLocal() as session:
                user = user_from_token(session, token)
                if user is None:
                    return None
                scopes = [role for role, rank in ROLE_RANK.items() if rank <= ROLE_RANK.get(user.role, 0)]
                return AccessToken(token=token, client_id=user.username, subject=user.username, scopes=scopes)

        return await anyio.to_thread.run_sync(look_up)


def _called(tool: str, detail: dict) -> None:
    """Rate limit and audit entry for a call over HTTP. Over stdio there is no user: the caller runs on this computer."""
    caller = get_access_token()
    if caller is None:
        return
    settings = get_settings()
    if settings.rate_limit_enabled and limiter.check(f"mcp:{caller.client_id}", settings.mcp_rate_limit_per_minute) > 0:
        raise ToolError("Too many requests. Please wait a minute.")
    with SessionLocal() as session:
        audit.record(session, "mcp_tool", username=caller.client_id, detail={"tool": tool} | detail)


def _guarded(name: str, detail: dict, work: Callable[[], Any]) -> Any:
    """Runs a tool. Expected refusals are explained to the caller; anything else is logged and stays private."""
    _called(name, detail)
    try:
        return work()
    except (UnsafeQueryError, inventory.InventoryError) as exc:
        raise ToolError(str(exc)) from exc
    except ProgrammingError as exc:  # a wrong column, say: the caller can correct its query with that
        raise ToolError(f"The query failed: {str(exc.orig).splitlines()[0]}") from exc
    except Exception as exc:
        logger.exception("MCP tool %s failed", name)
        raise ToolError("The tool failed. Check the server logs.") from exc


# ------------------------------------------------------------------ tools
Days = Annotated[int, Field(ge=1, le=365, description="How many days to look ahead")]


def search_guidelines(query: Annotated[str, Field(min_length=2, max_length=500)]) -> list[dict[str, Any]]:
    """Search the drug documents (storage, contraindications, interactions, uploaded labels and SOPs) by meaning and by
    keyword. Returns passages with their source and page."""
    return _guarded("search_guidelines", {"query": query[:200]}, lambda: [
        {"source": h.source, "page": h.page, "text": h.text, "score": round(h.score, 4)} for h in get_kb().search(query)])


def inventory_alerts(days_ahead: Days = 60) -> dict[str, Any]:
    """Expired batches, batches that expire soon, and medicines below their minimum stock."""
    def work() -> dict[str, Any]:
        with SessionLocal() as session:
            return inventory.get_alerts(session, days=days_ahead)

    return _guarded("inventory_alerts", {"days_ahead": days_ahead}, work)


def list_batches() -> list[dict[str, Any]]:
    """All batches in stock with quantity, supplier and expiry date, the one that expires first on top."""
    def work() -> list[dict[str, Any]]:
        with SessionLocal() as session:
            return inventory.list_batches(session)

    return _guarded("list_batches", {}, work)


def recommend_batches(medicine: Annotated[str, Field(min_length=2, max_length=100, description="Generic or brand name")],
                      quantity: Annotated[int, Field(ge=1, le=100_000)]) -> dict[str, Any]:
    """Which batches to dispense for a quantity of a medicine: first expired, first out, never an expired one.
    This only recommends. It does not change stock."""
    def work() -> dict[str, Any]:
        wanted = medicine.strip().lower()
        with SessionLocal() as session:
            found = session.scalar(select(Medicine).where(
                or_(func.lower(Medicine.generic_name) == wanted, func.lower(Medicine.brand_name) == wanted)))
            if found is None:
                raise inventory.InventoryError(f"No medicine called '{medicine}'.", 404)
            return {"medicine": found.generic_name} | inventory.get_fefo_recommendation(session, found.medicine_id, quantity)

    return _guarded("recommend_batches", {"medicine": medicine, "quantity": quantity}, work)


def query_inventory(sql: Annotated[str, Field(min_length=6, max_length=4000)]) -> dict[str, Any]:
    """Run ONE read-only SELECT on the inventory tables (see the resource pharmacy://schema). Anything else is refused."""
    def work() -> dict[str, Any]:
        query, columns, rows = run_guarded_select(sql)
        return {"query": query, "columns": columns, "rows": [[_json(v) for v in row] for row in rows],
                "row_limit_reached": len(rows) == MAX_ROWS}

    return _guarded("query_inventory", {"sql": sql[:500]}, work)


def _json(value: Any) -> Any:
    return value if value is None or isinstance(value, (bool, int, float, str)) else str(value)


def schema() -> str:
    """The tables and columns that query_inventory may read."""
    return check_inventory_sql.description


TOOLS = (search_guidelines, inventory_alerts, list_batches, recommend_batches, query_inventory)


# ------------------------------------------------------------------ the server
def build_mcp_server(authenticated: bool = True) -> MCPServer:
    options: dict[str, Any] = {}
    if authenticated:
        public = get_settings().public_url.rstrip("/")
        options = {"token_verifier": DoesyTokenVerifier(), "auth": AuthSettings(
            issuer_url=AnyHttpUrl(public), resource_server_url=AnyHttpUrl(public + PATH), required_scopes=["viewer"],
            validate_token_resource=False)}  # our tokens are for the whole API and name no resource
    server = MCPServer("doesy", title="Doesy, the pharmacy assistant", version=__version__, instructions=INSTRUCTIONS, **options)
    for tool in TOOLS:
        server.add_tool(tool, annotations=READ_ONLY)
    server.resource("pharmacy://schema", name="Inventory schema", mime_type="text/plain")(schema)
    return server


def http_app(server: MCPServer):
    """Stateless: any replica can answer any request. Only the host names we know are served (DNS rebinding)."""
    settings = get_settings()
    public = urlsplit(settings.public_url).netloc
    hosts = {public, "localhost", "127.0.0.1", *(h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip())}
    security = TransportSecuritySettings(
        allowed_hosts=sorted(hosts | {f"{h}:*" for h in hosts if ":" not in h}),
        allowed_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()])
    return server.streamable_http_app(streamable_http_path=PATH, json_response=True, stateless_http=True,
                                      transport_security=security)


if __name__ == "__main__":
    get_kb().ensure_seed()
    build_mcp_server(authenticated=False).run(transport="stdio")
