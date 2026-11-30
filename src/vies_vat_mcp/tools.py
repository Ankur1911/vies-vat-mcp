"""Task-shaped tools on top of the VIES REST API. Each returns plain data ready to serialise."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from .client import TRANSIENT_ERRORS, ViesClient, ViesError

BULK_MAX = 25
CONCURRENCY = 3  # VIES limits concurrent requests per member state; stay polite.

# Per-country VAT number formats (without the country prefix), as published for VIES.
# (regex, human description, country name)
FORMATS: dict[str, tuple[str, str, str]] = {
    "AT": (r"U\d{8}", "U + 8 digits", "Austria"),
    "BE": (r"[01]\d{9}", "10 digits, starting 0 or 1", "Belgium"),
    "BG": (r"\d{9,10}", "9 or 10 digits", "Bulgaria"),
    "CY": (r"\d{8}[A-Z]", "8 digits + 1 letter", "Cyprus"),
    "CZ": (r"\d{8,10}", "8 to 10 digits", "Czechia"),
    "DE": (r"\d{9}", "9 digits", "Germany"),
    "DK": (r"\d{8}", "8 digits", "Denmark"),
    "EE": (r"\d{9}", "9 digits", "Estonia"),
    "EL": (r"\d{9}", "9 digits (Greece uses the prefix EL, not GR)", "Greece"),
    "ES": (r"[A-Z0-9]\d{7}[A-Z0-9]", "letter or digit + 7 digits + letter or digit", "Spain"),
    "FI": (r"\d{8}", "8 digits", "Finland"),
    "FR": (r"[A-Z0-9]{2}\d{9}", "2 characters + 9 digits", "France"),
    "HR": (r"\d{11}", "11 digits", "Croatia"),
    "HU": (r"\d{8}", "8 digits", "Hungary"),
    "IE": (r"\d{7}[A-Z]{1,2}|\d[A-Z+*]\d{5}[A-Z]", "7 digits + 1 or 2 letters (or the older 1 digit, letter or +/*, 5 digits, letter)", "Ireland"),
    "IT": (r"\d{11}", "11 digits", "Italy"),
    "LT": (r"\d{9}|\d{12}", "9 or 12 digits", "Lithuania"),
    "LU": (r"\d{8}", "8 digits", "Luxembourg"),
    "LV": (r"\d{11}", "11 digits", "Latvia"),
    "MT": (r"\d{8}", "8 digits", "Malta"),
    "NL": (r"\d{9}B\d{2}", "9 digits + B + 2 digits", "Netherlands"),
    "PL": (r"\d{10}", "10 digits", "Poland"),
    "PT": (r"\d{9}", "9 digits", "Portugal"),
    "RO": (r"\d{2,10}", "2 to 10 digits", "Romania"),
    "SE": (r"\d{12}", "12 digits (usually ending 01)", "Sweden"),
    "SI": (r"\d{8}", "8 digits", "Slovenia"),
    "SK": (r"\d{10}", "10 digits", "Slovakia"),
    "XI": (r"\d{9}|\d{12}|GD\d{3}|HA\d{3}", "Northern Ireland: 9 or 12 digits, or GD/HA + 3 digits", "Northern Ireland"),
}
COUNTRY_ALIASES = {"GR": "EL"}
HIDDEN = {"", "---"}
MATCH_LABELS = {1: "match", 2: "no_match", 3: "not_checked"}


def normalise(raw: str) -> str:
    return re.sub(r"[\s.\-/_,]+", "", str(raw)).upper()


def parse_vat(raw: str, default_country: str | None = None) -> tuple[str | None, str | None, str | None]:
    """Split a free-form VAT number into (country, number, problem). `problem` is set when it cannot be used."""
    text = normalise(raw)
    if not text:
        return None, None, "empty value"
    prefix = COUNTRY_ALIASES.get(text[:2], text[:2])
    country: str | None = None
    number = text
    if len(text) > 2 and prefix in FORMATS:
        country, number = prefix, text[2:]
    elif default_country:
        cc = COUNTRY_ALIASES.get(default_country.strip().upper(), default_country.strip().upper())
        if cc not in FORMATS:
            return None, text, f"unknown default country '{default_country}'"
        country = cc
    else:
        return None, text, "no recognised country prefix (use e.g. DE123456789, EL for Greece, XI for Northern Ireland) and no default_country given"
    pattern, expected, _name = FORMATS[country]
    if not re.fullmatch(pattern, number):
        return country, number, f"does not match the {country} format ({expected})"
    return country, number, None


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if v is not None and v != "" and v != []}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    s = " ".join(str(value).split())
    return None if s in HIDDEN else s


def _is_valid(payload: dict[str, Any]) -> bool:
    return bool(payload.get("isValid", payload.get("valid")))


def _error_code(payload: dict[str, Any]) -> str | None:
    code = payload.get("userError")
    if code and code not in ("VALID", "INVALID"):
        return str(code)
    wrappers = payload.get("errorWrappers")
    if isinstance(wrappers, list) and wrappers and isinstance(wrappers[0], dict) and wrappers[0].get("error"):
        return str(wrappers[0]["error"])
    return None


ERROR_HELP = {
    "MS_UNAVAILABLE": "The member state's own VAT service is down. Try again later; VIES cannot say whether the number is valid.",
    "MS_MAX_CONCURRENT_REQ": "The member state is busy. Retry later with fewer numbers.",
    "GLOBAL_MAX_CONCURRENT_REQ": "VIES is busy. Retry later.",
    "TIMEOUT": "The member state did not answer in time. Retry later.",
    "SERVICE_UNAVAILABLE": "VIES is unavailable. Retry later.",
    "INVALID_INPUT": "VIES rejected the country code or number format.",
    "INVALID_REQUESTER_INFO": "The requester VAT number you supplied is not accepted. Check requester_vat_number.",
    "VAT_BLOCKED": "VIES has blocked lookups for this number.",
    "IP_BLOCKED": "VIES has temporarily blocked this IP address for too many requests. Wait before retrying.",
}


def interpret(payload: dict[str, Any], country: str, number: str, original: str) -> dict[str, Any]:
    """One VIES answer reduced to a status plus the few fields people use."""
    base: dict[str, Any] = {"input": original, "country": country, "vat_number": f"{country}{number}"}
    err = _error_code(payload)
    if err:
        status = "invalid" if err == "INVALID_INPUT" else "unavailable" if err in TRANSIENT_ERRORS else "error"
        return {**base, "status": status, "vies_code": err, "note": ERROR_HELP.get(err, f"VIES returned {err}.")}
    if not _is_valid(payload):
        return {**base, "status": "invalid", "note": "VIES has no active VAT registration for this number."}
    name, address = _text(payload.get("name")), _text(payload.get("address"))
    out = {**base, "status": "valid", "name": name, "address": address, "checked_at": payload.get("requestDate")}
    if name is None and address is None:
        out["note"] = f"Valid, but {country} does not publish the registered name or address through VIES."
    return _clean(out)


async def _check_one(client: ViesClient, raw: str, default_country: str | None, sem: asyncio.Semaphore) -> dict[str, Any]:
    country, number, problem = parse_vat(raw, default_country)
    if problem:
        return _clean({"input": raw, "country": country, "status": "malformed", "note": problem})
    assert country and number
    try:
        async with sem:
            payload = await client.check_number(country, number)
    except ViesError as exc:
        return {"input": raw, "country": country, "vat_number": f"{country}{number}", "status": "error", "note": str(exc)}
    return interpret(payload, country, number, raw)


async def validate_vat(client: ViesClient, vat_numbers: list[str], default_country: str | None = None) -> dict[str, Any]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in vat_numbers:
        key = normalise(raw)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(str(raw))
    if len(cleaned) > BULK_MAX:
        raise ViesError(f"At most {BULK_MAX} VAT numbers per call (got {len(cleaned)}).")
    sem = asyncio.Semaphore(CONCURRENCY)
    results = await asyncio.gather(*(_check_one(client, raw, default_country, sem) for raw in cleaned))
    summary: dict[str, int] = {}
    for r in results:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    out: dict[str, Any] = {"summary": summary, "results": list(results)}
    if summary.get("unavailable"):
        out["hint"] = "Some member-state services were down. Re-run those numbers later, or call vies_status."
    return out


def _match(value: Any) -> str | None:
    try:
        return MATCH_LABELS.get(int(value))
    except (TypeError, ValueError):
        return None


async def verify_with_proof(
    client: ViesClient,
    vat_number: str,
    requester_vat_number: str | None = None,
    trader_name: str | None = None,
    trader_street: str | None = None,
    trader_postal_code: str | None = None,
    trader_city: str | None = None,
    trader_company_type: str | None = None,
    default_country: str | None = None,
) -> dict[str, Any]:
    country, number, problem = parse_vat(vat_number, default_country)
    if problem:
        raise ViesError(f"VAT number '{vat_number}' {problem}.")
    assert country and number
    body: dict[str, Any] = {"countryCode": country, "vatNumber": number}
    if requester_vat_number:
        rc, rn, rproblem = parse_vat(requester_vat_number, default_country)
        if rproblem:
            raise ViesError(f"requester_vat_number '{requester_vat_number}' {rproblem}.")
        body.update(requesterMemberStateCode=rc, requesterNumber=rn)
    for key, value in (
        ("traderName", trader_name), ("traderStreet", trader_street), ("traderPostalCode", trader_postal_code),
        ("traderCity", trader_city), ("traderCompanyType", trader_company_type),
    ):
        if value:
            body[key] = value
    payload = await client.check_with_details(body)
    result = interpret(payload, country, number, vat_number)
    if result["status"] != "valid":
        return result
    ref = payload.get("requestIdentifier")
    if requester_vat_number:
        result["consultation_number"] = ref or None
        if not ref:
            result["note"] = "Valid, but VIES returned no consultation number; check that requester_vat_number is your own active EU VAT number."
    elif ref:
        result["consultation_number"] = ref
    approx = payload.get("viesApproximate") or {}
    matches = {
        "name": _match(approx.get("matchName")), "street": _match(approx.get("matchStreet")),
        "postal_code": _match(approx.get("matchPostalCode")), "city": _match(approx.get("matchCity")),
        "company_type": _match(approx.get("matchCompanyType")),
    }
    given = {"name": trader_name, "street": trader_street, "postal_code": trader_postal_code, "city": trader_city, "company_type": trader_company_type}
    asked = {k: matches[k] or "not_checked" for k, v in given.items() if v}
    if asked:
        result["details_match"] = asked
        result["closest_register_values"] = _clean({
            k: _text(approx.get(src)) for k, src in
            (("name", "name"), ("street", "street"), ("postal_code", "postalCode"), ("city", "city"), ("company_type", "companyType"))
            if k in asked
        })
    return _clean(result)


async def vies_status(client: ViesClient, country: str | None = None) -> dict[str, Any]:
    payload = await client.status()
    rows = payload.get("countries") or []
    online = sorted(r["countryCode"] for r in rows if str(r.get("availability", "")).lower() == "available")
    other = {r["countryCode"]: r.get("availability") for r in rows if str(r.get("availability", "")).lower() != "available"}
    if country:
        cc = COUNTRY_ALIASES.get(country.strip().upper(), country.strip().upper())
        found = next((r for r in rows if r.get("countryCode") == cc), None)
        if found is None:
            raise ViesError(f"'{country}' is not a VIES member-state code. Use e.g. DE, FR, EL (Greece), XI (Northern Ireland).")
        return {"country": cc, "availability": found.get("availability"), "vies_online": bool((payload.get("vow") or {}).get("available", True))}
    return _clean({
        "vies_online": bool((payload.get("vow") or {}).get("available", True)),
        "member_states_available": online,
        "member_states_not_available": other,
    })


def check_format(vat_numbers: list[str] | None, default_country: str | None = None) -> dict[str, Any]:
    if not vat_numbers:
        return {"formats": {cc: {"country": name, "pattern": expected} for cc, (_p, expected, name) in sorted(FORMATS.items())}}
    results = []
    for raw in vat_numbers:
        country, number, problem = parse_vat(raw, default_country)
        row = {"input": raw, "country": country, "normalised": f"{country}{number}" if country and number else normalise(raw)}
        row["format_ok"] = problem is None
        if problem:
            row["problem"] = problem
        results.append(_clean(row) | {"format_ok": problem is None})
    return {
        "results": results,
        "note": "Format check only (no lookup, no checksum). A well-formed number can still be unregistered; use validate_vat to ask VIES.",
    }
