"""The MCP server's tool catalog (checked against the real API description) and its calls to the API.

No containers: the API description comes from the app itself, and the API is a mock transport.
"""

import json

import httpx
import pytest

from app.main import create_app
from mcp_server import catalog
from mcp_server.client import MAX_TEXT, ApiClient


@pytest.fixture(scope="module")
def spec():
    return create_app(use_lifespan=False).openapi()


def _paths(spec):
    return {p.removeprefix("/api/v1"): {m.upper() for m in ops} for p, ops in spec["paths"].items()}


def test_every_listed_endpoint_exists_in_the_api(spec):
    """A renamed or removed endpoint must fail here, not silently drop a tool."""
    paths = _paths(spec)
    for method, path in {**catalog.READ, **catalog.WRITE}:
        assert method in paths.get(path, set()), f"{method} {path} is not in the API"


def test_tool_names_are_unique_and_tiers_nest(spec):
    everything = [*catalog.READ.values(), *catalog.WRITE.values()]
    assert len(everything) == len(set(everything))
    read, write = ({t.name for t in catalog.build_tools(spec, tier)} for tier in catalog.TIERS)
    assert read < write
    assert len(write) == len(everything)


def test_nothing_dangerous_is_reachable_in_any_tier():
    for key in {**catalog.READ, **catalog.WRITE}:
        method, path = key
        assert not path.startswith(catalog.NEVER), f"{method} {path} must never be a tool"
        assert not path.endswith((".pdf", ".csv", ".txt", "/file")), f"{path} is a download"


def test_the_read_tier_changes_nothing(spec):
    for tool in catalog.build_tools(spec, "read"):
        assert tool.read_only, tool.name
        assert tool.method == "GET" or tool.name in catalog.CHECK_ONLY


def test_nothing_that_costs_money_or_goes_out_is_a_tool(spec):
    names = {t.name for t in catalog.build_tools(spec, "write")}
    assert not names & {"start_check_session", "run_check", "send_review_report", "move_syllabus_stage"}
    assert "get_syllabus_text" in names and "get_rubric" in names  # what an AI needs to judge a syllabus
    with pytest.raises(ValueError):
        catalog.allowed("full")


def test_include_and_exclude_by_tool_name(spec):
    tools = catalog.build_tools(spec, "read", include={"create_study_plan"}, exclude={"get_me"})
    names = {t.name for t in tools}
    assert "create_study_plan" in names and "get_me" not in names
    with pytest.raises(ValueError):
        catalog.build_tools(
            spec, "read", include={"list_admin_users"}
        )  # not in the lists, so it cannot be switched on
    with pytest.raises(ValueError):
        catalog.allowed("everything")


def test_schemas_stand_alone(spec):
    for tool in catalog.build_tools(spec, "write"):
        schema = tool.input_schema
        assert schema["type"] == "object"
        text = json.dumps(schema)
        assert "#/components/" not in text, tool.name
        for ref in {part.split('"')[0] for part in text.split('"$ref": "#/$defs/')[1:]}:
            assert ref in schema.get("$defs", {}), f"{tool.name} lacks {ref}"
        assert set(tool.path_params) <= set(schema["properties"])
        assert tool.has_body == ("body" in schema["properties"])


def test_a_plan_tool_carries_its_body_schema(spec):
    tool = {t.name: t for t in catalog.build_tools(spec, "write")}["create_study_plan"]
    assert "body" in tool.input_schema["required"]
    assert tool.destructive is False and tool.read_only is False
    assert "PlanIn" in tool.input_schema["$defs"] and "PlanCourseIn" in tool.input_schema["$defs"]
    assert "changes data" in tool.description


def _client(handler, **kwargs):
    return ApiClient("http://api.test/api/v1", transport=httpx.MockTransport(handler), **kwargs)


async def test_a_call_fills_the_path_the_query_and_the_body(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "write")}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.raw_path.decode().split("?")[0],
                dict(request.url.params),
                request.content,
                request.headers.get("authorization"),
            )
        )
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, token="secret")
    out = await client.call(tools["list_study_plans"], {"q": "law", "intake_year": 2025, "status": None})
    assert not out.is_error and json.loads(out.text) == {"ok": True}
    assert seen[0][:3] == ("GET", "/api/v1/study-plans", {"q": "law", "intake_year": "2025"})
    assert seen[0][4] == "Bearer secret"
    await client.call(tools["update_study_plan"], {"plan_id": "a b/c", "body": {"note": "x"}})
    assert seen[1][1] == "/api/v1/study-plans/a%20b%2Fc"  # an id cannot escape its path segment
    assert json.loads(seen[1][3]) == {"note": "x"}
    await client.aclose()


async def test_errors_come_back_as_text_not_exceptions(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "read")}
    answers = iter(
        [
            httpx.Response(403, json={"detail": "Only the Provost Office can do this"}),
            httpx.Response(422, json={"detail": [{"msg": "Input should be a valid UUID"}]}),
            httpx.Response(204),
        ]
    )
    client = _client(lambda request: next(answers))
    forbidden = await client.call(tools["get_study_plan"], {"plan_id": "x"})
    assert forbidden.is_error and forbidden.text == "403: Only the Provost Office can do this"
    bad = await client.call(tools["get_study_plan"], {"plan_id": "x"})
    assert bad.is_error and "valid UUID" in bad.text
    assert (await client.call(tools["get_study_plan"], {"plan_id": "x"})).text == "Done."
    missing = await client.call(tools["get_study_plan"], {})
    assert missing.is_error and "plan_id" in missing.text
    await client.aclose()


async def test_an_unreachable_api_and_a_huge_answer_are_handled(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "read")}

    def down(request):
        raise httpx.ConnectError("refused")

    out = await _client(down).call(tools["get_me"], {})
    assert out.is_error and "cannot be reached" in out.text
    big = await _client(lambda r: httpx.Response(200, json={"text": "x" * (MAX_TEXT + 10)})).call(
        tools["get_me"], {}
    )
    assert not big.is_error and len(big.text) < MAX_TEXT + 200 and "cut after" in big.text


async def test_signing_in_by_password_and_again_after_a_401(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "read")}
    log: list[str] = []
    state = {"valid": False}

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/auth/login"):
            state["valid"] = True
            return httpx.Response(204, headers={"set-cookie": "session=abc; Path=/"})
        if not state["valid"]:
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, json={"me": True})

    client = _client(handler, email="mcp@demo.narxoz.kz", password="pw")
    assert not (await client.call(tools["get_me"], {})).is_error
    assert log == ["POST /api/v1/auth/login", "GET /api/v1/me"]
    state["valid"] = False  # the session expired
    assert not (await client.call(tools["get_me"], {})).is_error
    assert log[-3:] == ["GET /api/v1/me", "POST /api/v1/auth/login", "GET /api/v1/me"]
    await client.aclose()


async def test_http_mode_calls_the_api_with_each_persons_own_token(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "write")}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("authorization"), request.headers.get("cookie")))
        return httpx.Response(200, json={"ok": True}, headers={"set-cookie": "session=leak; Path=/"})

    client = _client(handler, email="shared@demo.narxoz.kz", password="pw")
    await client.call(tools["get_me"], {}, token="mcp_at_anna")
    await client.call(tools["get_me"], {}, token="mcp_at_boris")
    assert seen == [
        ("Bearer mcp_at_anna", None),
        ("Bearer mcp_at_boris", None),
    ]  # no sign-in, no shared cookie
    await client.aclose()


def test_http_mode_offers_writing_but_requires_only_reading(spec):
    """Clients ask for the scopes the resource metadata lists. Listing only reading meant nobody could connect with
    write access, since the backend never grants more than was asked."""
    from starlette.testclient import TestClient

    from mcp_server.__main__ import http_app
    from mcp_server.server import build_server

    server = build_server(catalog.build_tools(spec, "write"), _client(lambda r: httpx.Response(200, json={})))
    app = http_app(
        server,
        api_url="http://api.test/api/v1",
        public_url="https://syllabus.test",
        issuer=None,
        host="127.0.0.1",
        port=8765,
    )
    with TestClient(app, base_url="https://syllabus.test") as http:
        meta = http.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"] == "https://syllabus.test/mcp"
        assert [s.rstrip("/") for s in meta["authorization_servers"]] == ["http://api.test"]
        assert meta["scopes_supported"] == ["mcp:read", "mcp:write"]
        no_token = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert no_token.status_code == 401
        assert "oauth-protected-resource/mcp" in no_token.headers["www-authenticate"]


async def test_an_ended_connection_tells_the_model_to_connect_again(spec):
    tools = {t.name: t for t in catalog.build_tools(spec, "read")}
    client = _client(lambda r: httpx.Response(401, json={"detail": "Invalid or expired token"}))
    out = await client.call(tools["get_me"], {}, token="mcp_at_old")
    assert out.is_error and "connect the app again" in out.text


async def test_the_verifier_asks_the_backend_and_remembers_for_a_moment():
    pytest.importorskip("mcp", reason="the optional mcp extra is not installed")
    from mcp_server.auth import BackendTokenVerifier

    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.content)
        if b"mcp_at_good" in request.content:
            return httpx.Response(
                200,
                json={"active": True, "scope": "mcp:read", "client_id": "c", "sub": "u", "exp": 4102444800},
            )
        return httpx.Response(200, json={"active": False})

    verifier = BackendTokenVerifier(
        "http://api.test/api/v1/oauth/introspect", transport=httpx.MockTransport(handler)
    )
    good = await verifier.verify_token("mcp_at_good")
    assert good and good.scopes == ["mcp:read"] and good.subject == "u"
    await verifier.verify_token("mcp_at_good")
    assert len(asked) == 1  # the second answer came from memory
    assert await verifier.verify_token("mcp_at_bad") is None

    def down(request):
        raise httpx.ConnectError("refused")

    assert (
        await BackendTokenVerifier("http://x/i", transport=httpx.MockTransport(down)).verify_token("t")
        is None
    )

    def write(request):
        return httpx.Response(200, json={"active": True, "scope": "mcp:write"})

    both = await BackendTokenVerifier("http://x/i", transport=httpx.MockTransport(write)).verify_token("t")
    assert both.scopes == ["mcp:read", "mcp:write"]


async def test_check_results_are_asked_for_in_the_compact_form(spec):
    """A full result is 85-95 thousand characters, more than one answer may hold: the model gets it without the
    translations, and is not offered the switch."""
    tools = {t.name: t for t in catalog.build_tools(spec, "read")}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"results": []})

    client = _client(handler, token="t")
    for name, args in (("get_check_run", {"run_id": "x"}), ("get_latest_check", {"version_id": "y"})):
        assert "compact" not in tools[name].input_schema["properties"], name
        assert tools[name].fixed_query == {"compact": True}
        await client.call(tools[name], args)
    assert [p["compact"] for p in seen] == ["true", "true"]
    await client.aclose()


def test_the_catalog_can_be_edited_through_mcp_but_not_deleted(spec):
    write = {t.name: t for t in catalog.build_tools(spec, "write")}
    read = {t.name: t for t in catalog.build_tools(spec, "read")}
    editing = {
        "create_program",
        "update_program",
        "add_program_outcome",
        "update_program_outcome",
        "delete_program_outcome",
        "add_program_course",
        "update_program_course",
        "delete_program_course",
        "set_school_course_programs",
        "apply_course_programs_csv",
        "set_syllabus_inclusion",
    }
    assert editing <= set(write) and not editing & set(read)  # only with the write scope
    assert {
        "get_program_syllabus_coverage",
        "get_school_syllabus_coverage",
        "list_school_course_programs",
    } <= set(read)
    # Checking a CSV changes nothing, so it is a read tool; applying it is not.
    assert (
        read["preview_course_programs_csv"].read_only
        and "changes data" not in read["preview_course_programs_csv"].description
    )
    assert not write["apply_course_programs_csv"].read_only
    assert (
        "delete_program" not in write
    )  # an imported program would come back, a made one is gone: people do this


def test_a_connected_app_may_edit_the_catalog_only_with_the_write_scope():
    from app.auth import scopes

    assert scopes.permits("mcp:write", "POST", "/programs") and scopes.permits(
        "mcp:write", "PATCH", "/programs/{program_id}"
    )
    assert not scopes.permits("mcp:read", "POST", "/programs")
    assert scopes.permits(
        "mcp:read", "POST", "/schools/{school_id}/course-programs/csv"
    )  # only checks the rows
    assert not scopes.permits("mcp:write", "DELETE", "/programs/{program_id}")
