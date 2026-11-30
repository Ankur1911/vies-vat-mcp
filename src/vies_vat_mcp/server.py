"""MCP server exposing the EU VIES VAT validation service as a small set of task-shaped tools."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import tools
from .client import ViesClient, ViesError

MAX_CHARS = 20000
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True, idempotent_hint=True)

client = ViesClient()
mcp = MCPServer(
    "vies-vat",
    instructions=(
        "EU VAT number validation through VIES, the European Commission's service that queries each member state's VAT "
        "register. Use validate_vat to check one or many customer or supplier VAT numbers (invoicing, onboarding, "
        "marketplace checks). Use verify_vat_with_proof when you need a consultation number for your records or want to "
        "compare a company name and address with the register. Use check_vat_format for an offline format check and "
        "vies_status when lookups return 'unavailable'. Covers EU member states and Northern Ireland (XI); Great Britain "
        "numbers are not in VIES. Read-only, no credentials. It reports what the register says and gives no tax advice."
    ),
)


def render(data: Any) -> str:
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    limit = int(os.environ.get("VIES_MAX_CHARS", MAX_CHARS))
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated: response was {len(text)} characters; send fewer VAT numbers]"


async def run(coro: Any) -> str:
    try:
        return render(await coro)
    except ViesError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="validate_vat",
    description=(
        "Check 1 to 25 EU or Northern Ireland VAT numbers against VIES in one call. Accepts any spacing or punctuation "
        "('DE 169.838.187', 'ie6388047v'); Greece is EL (GR is accepted and converted), Northern Ireland is XI. Numbers with an "
        "unknown prefix or the wrong shape come back as 'malformed' without a network call. Each result has a status: "
        "'valid' (registered; includes the registered name and address when the member state publishes them, e.g. Ireland, "
        "Italy and France do; Germany and Spain return valid without a name), 'invalid' (no active registration), "
        "'unavailable' (that member state's service is down or busy: VIES cannot answer, retry later; this is not a "
        "negative result) or 'error'. Duplicates are checked once. Use verify_vat_with_proof instead if you need a "
        "consultation number for your records."
    ),
    annotations=READ_ONLY,
    structured_output=False,
)
async def validate_vat(
    vat_numbers: Annotated[list[str], Field(description="VAT numbers with country prefix, e.g. ['IE6388047V', 'FR 00 000000000'].", min_length=1, max_length=25)],
    default_country: Annotated[str | None, Field(description="Two-letter code used for numbers that have no country prefix (EL for Greece, XI for Northern Ireland).")] = None,
) -> str:
    return await run(tools.validate_vat(client, vat_numbers, default_country))


@mcp.tool(
    name="verify_vat_with_proof",
    description=(
        "Check one EU or Northern Ireland VAT number and, optionally, (a) get an official consultation number by also "
        "giving your own EU VAT number as requester, and (b) compare a company name, street, postal code, city or legal "
        "form with what the register holds (VIES returns match / no_match per field plus the closest register values). "
        "The consultation number is the reference some tax authorities accept as proof that you checked a customer's "
        "number on a given date; keep it with the invoice. Without a requester number, VIES issues none. Matching works "
        "only for member states that expose their register details. Use validate_vat for plain bulk checks."
    ),
    annotations=READ_ONLY,
    structured_output=False,
)
async def verify_vat_with_proof(
    vat_number: Annotated[str, Field(description="The number to check, with country prefix, e.g. 'IE6388047V'.")],
    requester_vat_number: Annotated[str | None, Field(description="Your own active EU VAT number (with prefix). Required to receive a consultation number.")] = None,
    trader_name: Annotated[str | None, Field(description="Company name to compare with the register.")] = None,
    trader_street: Annotated[str | None, Field(description="Street and number to compare.")] = None,
    trader_postal_code: Annotated[str | None, Field(description="Postal code to compare.")] = None,
    trader_city: Annotated[str | None, Field(description="City to compare.")] = None,
    trader_company_type: Annotated[str | None, Field(description="Legal form to compare, e.g. 'GmbH' or 'Limited'.")] = None,
    default_country: Annotated[str | None, Field(description="Two-letter code for numbers without a prefix.")] = None,
) -> str:
    return await run(tools.verify_with_proof(
        client, vat_number, requester_vat_number, trader_name, trader_street, trader_postal_code, trader_city,
        trader_company_type, default_country,
    ))


@mcp.tool(
    name="check_vat_format",
    description=(
        "Offline format check of VAT numbers against each member state's published pattern: no lookup, no request to VIES, no "
        "checksum. Returns the country, the normalised number and what is wrong when the shape is off. Call it with no "
        "arguments to list the expected format for every supported country. A well-formed number may still be unregistered: "
        "use validate_vat to ask VIES."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False, idempotent_hint=True),
    structured_output=False,
)
async def check_vat_format(
    vat_numbers: Annotated[list[str] | None, Field(description="Numbers to check; omit to list every country's format.", max_length=200)] = None,
    default_country: Annotated[str | None, Field(description="Two-letter code for numbers without a prefix.")] = None,
) -> str:
    try:
        return render(tools.check_format(vat_numbers, default_country))
    except ViesError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="vies_status",
    description=(
        "Whether VIES and each member state's VAT service is currently online. Call it when validate_vat returns 'unavailable' "
        "to see which countries are down. Pass a country code for a single answer (EL for Greece, XI for Northern Ireland)."
    ),
    annotations=READ_ONLY,
    structured_output=False,
)
async def vies_status(
    country: Annotated[str | None, Field(description="Two-letter code, e.g. 'DE'.")] = None,
) -> str:
    return await run(tools.vies_status(client, country))


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("LOG_LEVEL", "WARNING").upper())
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run("stdio")
    else:
        mcp.run(transport, host=os.environ.get("MCP_HOST", "127.0.0.1"), port=int(os.environ.get("MCP_PORT", "8000")))


if __name__ == "__main__":
    main()
