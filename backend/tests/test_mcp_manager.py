import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import HTTPException

from app.config import Settings
from app.connectors.mcp_manager import MCPManager, openai_tool_schema
from app.connectors.mcp_service import McpService
from app.db import Database
from app.executions.repository import ExecutionRepository
from app.planning.schemas import ExecutionPlan, PlannedTask
from tests.test_api import make_client


class _Annotations:
    readOnlyHint = True
    destructiveHint = False


def _tool(name="search"):
    return SimpleNamespace(
        name=name, description="Search", inputSchema={"type": "object", "properties": {"q": {"type": "string"}}},
        annotations=_Annotations(),
    )


def _resource():
    return SimpleNamespace(name="guide", description="Guide", uri="https://example.com/guide?token=secret")


class _Session:
    def __init__(self, server_id: str, calls: list[str]):
        self.server_id = server_id
        self.calls = calls

    async def list_tools(self):
        return SimpleNamespace(tools=[_tool()])

    async def list_resources(self):
        return SimpleNamespace(resources=[_resource()])

    async def call_tool(self, name, arguments):
        self.calls.append(self.server_id)
        if self.server_id == "slow":
            await asyncio.sleep(1)
        if self.server_id == "broken":
            raise ConnectionError("down")
        return {"content": {"server": self.server_id, "tool": name}, "isError": False}


def _manager(tmp_path, calls: list[str] | None = None) -> tuple[MCPManager, Database]:
    database = Database(tmp_path / "mcp.sqlite3")
    database.initialize()
    recorded = calls if calls is not None else []

    @asynccontextmanager
    async def opener(endpoint):
        if endpoint.id == "broken":
            raise ConnectionError("down")
        yield _Session(endpoint.id, recorded)

    settings = Settings(
        _env_file=None, database_path=database.path, mcp_servers_path=tmp_path / "missing.json",
        mcp_operation_timeout_seconds=0.2,
    )
    return MCPManager(database, settings, opener=opener), database


def test_openai_schema_uses_the_mcp_input_schema():
    schema = openai_tool_schema("docs", "search", "Search", {"type": "object", "properties": {"q": {"type": "string"}}})

    assert schema["name"].startswith("mcp_")
    assert schema["parameters"]["properties"]["q"]["type"] == "string"


def test_discovery_lists_tools_and_resources_and_isolates_a_down_server(tmp_path):
    manager, _database = _manager(tmp_path)
    manager.load_document({"servers": [
        {"id": "docs", "name": "Docs", "transport": "stdio", "command": "python", "args": ["server.py"], "enabled": True},
        {"id": "broken", "name": "Broken", "transport": "stdio", "command": "python", "args": ["broken.py"], "enabled": True},
    ]})

    asyncio.run(manager.refresh_user("local-user"))
    servers = {item.id: item for item in manager.public_servers("local-user")}

    assert servers["docs"].status == "ready"
    assert servers["docs"].tools[0].name == "search"
    assert servers["docs"].resources[0].name == "guide"
    assert "token" not in servers["docs"].resources[0].uri
    assert servers["broken"].status == "error"
    assert "command" not in servers["docs"].model_dump()
    assert "python" not in json.dumps(servers["docs"].model_dump())


def test_tool_routing_timeout_and_private_audit(tmp_path):
    calls: list[str] = []
    manager, database = _manager(tmp_path, calls)
    manager.load_document({"servers": [
        {"id": "docs", "name": "Docs", "transport": "stdio", "command": "python", "args": ["server.py"], "enabled": True},
        {"id": "slow", "name": "Slow", "transport": "stdio", "command": "python", "args": ["slow.py"], "enabled": True},
    ]})
    asyncio.run(manager.refresh_user("local-user"))
    conversation = database.create_conversation("Test", "local-user")
    database.set_conversation_connector_ids("local-user", conversation.id, ["mcp:docs", "mcp:slow"])
    repository = ExecutionRepository(database)
    execution = repository.create("local-user", conversation.id, ExecutionPlan(summary="Lire", tasks=[
        PlannedTask(id="read", title="Lire", connector_ids=["mcp:docs"]),
    ]))
    tools = manager.function_tools(
        "local-user", ["mcp:docs"], conversation_id=conversation.id, agent_profile_id=None,
        execution_id=execution.id, task_id="read", repository=repository,
    )

    async def invoke_both():
        started = asyncio.get_running_loop().time()
        routed, slow = await asyncio.gather(
            tools[0].on_invoke_tool(None, json.dumps({"q": "docs", "token": "secret"})),
            manager.call_tool(
                "local-user", "slow", "search", {"q": "late"}, conversation_id=conversation.id, agent_profile_id=None,
                execution_id=None, task_id=None, repository=None,
            ),
        )
        return routed, slow, asyncio.get_running_loop().time() - started

    routed, slow, elapsed = asyncio.run(invoke_both())

    assert set(calls) == {"docs", "slow"}
    assert json.loads(routed)["ok"] is True
    assert json.loads(routed)["content"]["server"] == "docs"
    assert slow.ok is False
    assert elapsed < 0.7
    event = next(item for item in repository.list_events("local-user", execution.id) if item.event_type == "mcp.tool")
    assert event.message == "Docs · search · done"
    assert "secret" not in event.message
    stored = database.list_mcp_invocations("local-user")
    routed_call = next(item for item in stored if item["server_id"] == "docs")
    assert routed_call["arguments"]["q"] == "docs"
    assert routed_call["arguments"]["token"] == "[redacted]"
    assert repository.get("local-user", execution.id).tasks[0].tools_used == ["Docs/search"]


def test_orchestration_only_offers_explicitly_selected_connectors():
    from app.main import _orchestration_connector_ids

    offered = _orchestration_connector_ids(["google_calendar"])

    assert offered == ["google_calendar"]


def test_file_mcp_requires_explicit_conversation_selection(tmp_path):
    manager, database = _manager(tmp_path)
    manager.load_document({"servers": [
        {"id": "docs", "name": "Docs", "transport": "stdio", "command": "python", "args": ["server.py"], "enabled": True},
    ]})
    asyncio.run(manager.refresh_user("local-user"))
    conversation = database.create_conversation("Test", "local-user")
    endpoint = manager._endpoint_for("local-user", "docs")

    assert endpoint is not None
    assert manager._conversation_allows("local-user", conversation.id, endpoint) is False
    database.set_conversation_connector_ids("local-user", conversation.id, ["mcp:docs"])
    assert manager._conversation_allows("local-user", conversation.id, endpoint) is True


def test_refresh_does_not_approve_new_read_tools_automatically(tmp_path):
    from app.connectors.mcp_manager import CachedResource, CachedTool

    manager, database = _manager(tmp_path)
    database.create_mcp_server("docs", "local-user", "Docs", "https://example.com/mcp", None)
    database.update_mcp_server_tools("local-user", "docs", [
        {"name": "approved", "description": "Approved", "input_schema": {}, "access": "read", "requires_human_approval": False},
    ])
    database.set_mcp_server_approved_tools("local-user", "docs", ["approved"])
    database.set_mcp_server_enabled("local-user", "docs", True)
    endpoint = manager._endpoint_for("local-user", "docs")

    assert endpoint is not None
    manager._store_ready(endpoint, [
        CachedTool("approved", "Approved", {}, True),
        CachedTool("new-tool", "New", {}, True),
    ], [CachedResource("guide", "Guide", "https://example.com/guide")])

    row = database.get_mcp_server("local-user", "docs")
    assert json.loads(row["approved_tools_json"]) == ["approved"]


def test_active_server_api_hides_another_users_server(tmp_path):
    with make_client(tmp_path, mcp_servers_path=tmp_path / "missing.json") as client:
        database = client.app.state.database
        user_id = database.get_local_workspace_user().id
        database.create_mcp_server("mine", user_id, "Mine", "https://example.com/mcp", None)
        database.create_mcp_server("theirs", "other-user", "Theirs", "https://example.com/other", None)

        listed = client.get("/api/mcp/servers")
        refreshed = client.post("/api/mcp/refresh")

        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()} == {"mine"}
        assert refreshed.status_code == 200
        assert "theirs" not in {item["id"] for item in refreshed.json()}
        try:
            McpService(database, client.app.state.settings).get_server(user_id, "theirs")
        except HTTPException as error:
            assert error.status_code == 404
        else:
            raise AssertionError("foreign MCP server was visible")
