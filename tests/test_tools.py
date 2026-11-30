import json

import httpx
import pytest
import respx
from mcp import Client

from vies_vat_mcp import server, tools

BASE = "https://ec.europa.eu/taxation_customs/vies/rest-api"
APPROX_NONE = {
    "name": "---", "street": "---", "postalCode": "---", "city": "---", "companyType": "---",
    "matchName": 3, "matchStreet": 3, "matchPostalCode": 3, "matchCity": 3, "matchCompanyType": 3,
}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setenv("VIES_RETRY_DELAY", "0")
    monkeypatch.delenv("VIES_BASE_URL", raising=False)
    monkeypatch.delenv("VIES_MAX_CHARS", raising=False)


async def call(tool, args=None):
    async with Client(server.mcp) as c:
        return await c.call_tool(tool, args or {})


def data(result):
    return json.loads("".join(x.text for x in result.content))


def reply(valid, code, name="---", address="---", number="x", ident="", approx=None):
    """Shape of a live VIES answer (captured 2026-11-30)."""
    return {
        "isValid": valid, "requestDate": "2026-11-30T07:17:25.895Z", "userError": code, "name": name, "address": address,
        "requestIdentifier": ident, "originalVatNumber": number, "vatNumber": number, "viesApproximate": approx or APPROX_NONE,
    }


IE_OK = reply(True, "VALID", "GOOGLE IRELAND LIMITED", "3RD FLOOR, GORDON HOUSE, BARROW STREET, DUBLIN 4", "6388047V")
DE_OK = reply(True, "VALID", number="169838187")
FR_BAD = reply(False, "INVALID", number="00000000000")


# parsing and format

@pytest.mark.parametrize("raw,expected", [
    ("IE6388047V", ("IE", "6388047V", None)),
    ("de 169.838.187", ("DE", "169838187", None)),
    ("GR123456789", ("EL", "123456789", None)),
    ("NL 0000.99998.B57", ("NL", "000099998B57", None)),
    ("XIGD123", ("XI", "GD123", None)),
    ("ATU12345678", ("AT", "U12345678", None)),
])
def test_parse_ok(raw, expected):
    assert tools.parse_vat(raw) == expected


def test_parse_problems():
    assert tools.parse_vat("")[2] == "empty value"
    assert "no recognised country prefix" in tools.parse_vat("123456789")[2]
    cc, num, problem = tools.parse_vat("DE12345")
    assert cc == "DE" and "9 digits" in problem
    assert tools.parse_vat("GB123456789")[2]  # Great Britain is not a VIES member


def test_parse_default_country():
    assert tools.parse_vat("169838187", "de") == ("DE", "169838187", None)
    assert "unknown default country" in tools.parse_vat("169838187", "ZZ")[2]
    # a prefix in the text wins over the default
    assert tools.parse_vat("IE6388047V", "DE")[0] == "IE"


def test_check_format_listing_and_results():
    listing = tools.check_format(None)
    assert listing["formats"]["EL"]["country"] == "Greece" and "XI" in listing["formats"]
    out = tools.check_format(["IE6388047V", "DE123"])
    assert out["results"][0]["format_ok"] is True
    assert out["results"][1]["format_ok"] is False and "problem" in out["results"][1]


# validate_vat

@respx.mock
async def test_validate_vat_buckets():
    respx.get(f"{BASE}/ms/IE/vat/6388047V").respond(200, json=IE_OK)
    respx.get(f"{BASE}/ms/DE/vat/169838187").respond(200, json=DE_OK)
    respx.get(f"{BASE}/ms/FR/vat/00000000000").respond(200, json=FR_BAD)
    out = data(await call("validate_vat", {"vat_numbers": ["ie 6388047v", "DE169838187", "FR00000000000", "DE12", "6388047V", "ie 6388047v"]}))
    assert out["summary"] == {"valid": 2, "invalid": 1, "malformed": 2}
    by = {r["input"]: r for r in out["results"]}
    assert by["ie 6388047v"]["name"] == "GOOGLE IRELAND LIMITED"
    assert "address" in by["ie 6388047v"]
    assert "name" not in by["DE169838187"] and "does not publish" in by["DE169838187"]["note"]
    assert by["FR00000000000"]["status"] == "invalid"
    assert by["DE12"]["status"] == "malformed"
    assert len(out["results"]) == 5  # duplicate collapsed


@respx.mock
async def test_unavailable_member_state_is_not_invalid():
    route = respx.get(f"{BASE}/ms/IT/vat/12345678901").respond(200, json=reply(False, "MS_UNAVAILABLE"))
    out = data(await call("validate_vat", {"vat_numbers": ["IT12345678901"]}))
    assert out["results"][0]["status"] == "unavailable"
    assert out["results"][0]["vies_code"] == "MS_UNAVAILABLE"
    assert "hint" in out
    assert route.call_count == 3  # first try plus two retries


@respx.mock
async def test_retries_then_succeeds():
    route = respx.get(f"{BASE}/ms/IE/vat/6388047V")
    route.side_effect = [httpx.Response(503), httpx.Response(200, json=reply(False, "TIMEOUT")), httpx.Response(200, json=IE_OK)]
    out = data(await call("validate_vat", {"vat_numbers": ["IE6388047V"]}))
    assert out["results"][0]["status"] == "valid"


@respx.mock
async def test_error_wrapper_body():
    body = {"actionSucceed": False, "errorWrappers": [{"error": "MS_UNAVAILABLE", "message": "down"}]}
    respx.get(f"{BASE}/ms/ES/vat/B12345678").respond(500, json=body)
    out = data(await call("validate_vat", {"vat_numbers": ["ESB12345678"]}))
    assert out["results"][0]["status"] == "unavailable"


@respx.mock
async def test_invalid_input_from_vies():
    respx.get(f"{BASE}/ms/DE/vat/123456789").respond(200, json=reply(False, "INVALID_INPUT"))
    out = data(await call("validate_vat", {"vat_numbers": ["DE123456789"]}))
    assert out["results"][0]["status"] == "invalid" and out["results"][0]["vies_code"] == "INVALID_INPUT"


@respx.mock
async def test_network_failure_is_reported_per_number():
    respx.get(f"{BASE}/ms/IE/vat/6388047V").mock(side_effect=httpx.ConnectError("boom"))
    respx.get(f"{BASE}/ms/DE/vat/169838187").respond(200, json=DE_OK)
    out = data(await call("validate_vat", {"vat_numbers": ["IE6388047V", "DE169838187"]}))
    assert out["summary"] == {"error": 1, "valid": 1}


@respx.mock
async def test_non_json_response():
    respx.get(f"{BASE}/ms/IE/vat/6388047V").respond(200, text="<html>maintenance</html>")
    out = data(await call("validate_vat", {"vat_numbers": ["IE6388047V"]}))
    assert out["results"][0]["status"] == "error"


async def test_too_many_numbers_rejected():
    nums = [f"DE{100000000 + i}" for i in range(30)]
    res = await call("validate_vat", {"vat_numbers": nums})
    assert res.is_error


async def test_malformed_makes_no_request():
    with respx.mock(assert_all_called=False) as m:
        out = data(await call("validate_vat", {"vat_numbers": ["hello", "123"], "default_country": "DE"}))
        assert not m.calls
    assert out["summary"] == {"malformed": 2}


@respx.mock
async def test_default_country_is_used():
    respx.get(f"{BASE}/ms/DE/vat/169838187").respond(200, json=DE_OK)
    out = data(await call("validate_vat", {"vat_numbers": ["169838187"], "default_country": "DE"}))
    assert out["results"][0]["vat_number"] == "DE169838187"


@respx.mock
async def test_base_url_override(monkeypatch):
    monkeypatch.setenv("VIES_BASE_URL", "https://vies.example.test/api/")
    respx.get("https://vies.example.test/api/ms/IE/vat/6388047V").respond(200, json=IE_OK)
    out = data(await call("validate_vat", {"vat_numbers": ["IE6388047V"]}))
    assert out["results"][0]["status"] == "valid"


@respx.mock
async def test_output_truncation(monkeypatch):
    monkeypatch.setenv("VIES_MAX_CHARS", "200")
    respx.get(url__regex=rf"{BASE}/ms/DE/vat/\d+").respond(200, json=DE_OK)
    nums = [f"DE{169838187 + i}" for i in range(10)]
    res = await call("validate_vat", {"vat_numbers": nums})
    assert "[truncated" in "".join(x.text for x in res.content)


# verify_vat_with_proof

@respx.mock
async def test_proof_with_requester_and_matching():
    approx = {
        "name": "GOOGLE IRELAND LIMITED", "street": "---", "postalCode": "---", "city": "DUBLIN", "companyType": "---",
        "matchName": 1, "matchStreet": 3, "matchPostalCode": 3, "matchCity": 2, "matchCompanyType": 3,
    }
    post = IE_OK | {"valid": True, "requestIdentifier": "WAPIAAAAZ1234567", "viesApproximate": approx}
    route = respx.post(f"{BASE}/check-vat-number").respond(200, json=post)
    out = data(await call("verify_vat_with_proof", {
        "vat_number": "IE6388047V", "requester_vat_number": "DE 169838187",
        "trader_name": "Google Ireland Limited", "trader_city": "Cork",
    }))
    sent = json.loads(route.calls[0].request.content)
    assert sent == {
        "countryCode": "IE", "vatNumber": "6388047V", "requesterMemberStateCode": "DE", "requesterNumber": "169838187",
        "traderName": "Google Ireland Limited", "traderCity": "Cork",
    }
    assert out["status"] == "valid" and out["consultation_number"] == "WAPIAAAAZ1234567"
    assert out["details_match"] == {"name": "match", "city": "no_match"}
    assert out["closest_register_values"] == {"name": "GOOGLE IRELAND LIMITED", "city": "DUBLIN"}


@respx.mock
async def test_proof_without_requester_has_no_consultation_number():
    respx.post(f"{BASE}/check-vat-number").respond(200, json=IE_OK)
    out = data(await call("verify_vat_with_proof", {"vat_number": "IE6388047V"}))
    assert "consultation_number" not in out and "details_match" not in out


@respx.mock
async def test_proof_requester_not_accepted():
    respx.post(f"{BASE}/check-vat-number").respond(200, json=IE_OK | {"requestIdentifier": ""})
    out = data(await call("verify_vat_with_proof", {"vat_number": "IE6388047V", "requester_vat_number": "DE169838187"}))
    assert out["status"] == "valid" and "no consultation number" in out["note"]


@respx.mock
async def test_proof_invalid_requester_error():
    respx.post(f"{BASE}/check-vat-number").respond(200, json=reply(False, "INVALID_REQUESTER_INFO"))
    out = data(await call("verify_vat_with_proof", {"vat_number": "IE6388047V", "requester_vat_number": "DE169838187"}))
    assert out["status"] == "error" and "requester_vat_number" in out["note"]


async def test_proof_rejects_malformed_numbers():
    assert (await call("verify_vat_with_proof", {"vat_number": "DE1"})).is_error
    assert (await call("verify_vat_with_proof", {"vat_number": "IE6388047V", "requester_vat_number": "nope"})).is_error


# vies_status

STATUS = {"vow": {"available": True}, "countries": [
    {"countryCode": "AT", "availability": "Available"},
    {"countryCode": "IT", "availability": "Unavailable"},
    {"countryCode": "XI", "availability": "Available"},
]}


@respx.mock
async def test_status_overview_and_single():
    respx.get(f"{BASE}/check-status").respond(200, json=STATUS)
    out = data(await call("vies_status"))
    assert out["member_states_available"] == ["AT", "XI"]
    assert out["member_states_not_available"] == {"IT": "Unavailable"}
    one = data(await call("vies_status", {"country": "it"}))
    assert one == {"country": "IT", "availability": "Unavailable", "vies_online": True}
    assert (await call("vies_status", {"country": "US"})).is_error


# tool surface

async def test_tool_list_is_read_only():
    async with Client(server.mcp) as c:
        listed = (await c.list_tools()).tools
    assert {t.name for t in listed} == {"validate_vat", "verify_vat_with_proof", "check_vat_format", "vies_status"}
    assert all(t.annotations.read_only_hint for t in listed)


async def test_check_vat_format_tool():
    out = data(await call("check_vat_format", {"vat_numbers": ["NL000099998B57", "xx1"]}))
    assert [r["format_ok"] for r in out["results"]] == [True, False]
    assert "EL" in data(await call("check_vat_format"))["formats"]
