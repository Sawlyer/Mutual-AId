import asyncio

from app.agents.sync import AgentSync
from app.config import Settings
from app.connectors.mcp_manager import MCPManager
from app.db import Database
from app.executions.repository import ExecutionRepository
from app.executions.scheduler import DagScheduler
from app.planning.schemas import ExecutionPlan, PlannedTask


def _ready_server(database: Database, user_id: str, server_id: str, tools: list[str]) -> None:
    database.create_mcp_server(server_id, user_id, "Docs", "https://example.com/mcp", None)
    database.update_mcp_server_tools(user_id, server_id, [
        {"name": name, "description": name, "input_schema": {"type": "object", "properties": {}}, "access": "read", "requires_human_approval": False}
        for name in tools
    ])
    database.set_mcp_server_approved_tools(user_id, server_id, tools)
    database.set_mcp_server_enabled(user_id, server_id, True)


def _profile(database: Database, user_id: str, profile_id: str, *, origin: str = "auto_created", capability_ids: list[str] | None = None) -> None:
    database.create_agent_profile(user_id, {
        "id": profile_id, "name": profile_id, "domain": "docs", "description": "Lit la documentation.",
        "instructions": f"Lis les sources.\n\n## Outils MCP\n<!-- mcp-server:server-1 -->\n- Docs : search",
        "capability_ids": capability_ids if capability_ids is not None else ["schedule_planning"],
        "enabled": True, "origin": origin, "template_version": 1,
    })


def _sync(tmp_path) -> tuple[AgentSync, Database, ExecutionRepository]:
    database = Database(tmp_path / "agents.sqlite3")
    database.initialize()
    settings = Settings(_env_file=None, database_path=database.path, mcp_servers_path=tmp_path / "missing.json")
    repository = ExecutionRepository(database)
    return AgentSync(database, MCPManager(database, settings, opener=None), repository), database, repository


def test_refresh_updates_grants_instructions_and_records_the_change(tmp_path):
    sync, database, _repository = _sync(tmp_path)
    _ready_server(database, "local-user", "server-1", ["search"])
    _profile(database, "local-user", "agent-1")
    database.replace_agent_mcp_tools("local-user", "agent-1", [("server-1", "search")])
    database.update_mcp_server_tools("local-user", "server-1", [
        {"name": "lookup", "description": "Lookup", "input_schema": {}, "access": "read", "requires_human_approval": False},
    ])
    database.set_mcp_server_approved_tools("local-user", "server-1", ["lookup"])

    sync.sync_user("local-user", "refresh")

    grants = database.list_agent_mcp_tools("local-user", "agent-1")
    instructions = database.get_agent_profile("local-user", "agent-1")["instructions"]
    mutation = database.list_agent_mutations("local-user")[0]
    assert grants == [{"server_id": "server-1", "tool_name": "lookup"}]
    assert "lookup" in instructions
    assert "<!-- mcp-server:server-1 -->" in instructions
    assert mutation["trigger"] == "refresh"
    assert mutation["tools_added"] == ["lookup"]
    assert mutation["tools_removed"] == ["search"]


def test_sync_does_not_merge_agents_without_user_confirmation(tmp_path):
    sync, database, _repository = _sync(tmp_path)
    _ready_server(database, "local-user", "server-1", ["search", "lookup"])
    _profile(database, "local-user", "a-keeper")
    _profile(database, "local-user", "b-duplicate")
    _profile(database, "local-user", "user-agent", origin="user_created")
    database.replace_agent_mcp_tools("local-user", "a-keeper", [("server-1", "search")])
    database.replace_agent_mcp_tools("local-user", "b-duplicate", [("server-1", "lookup")])
    skill = database.create_agent_skill("local-user", "skill-1", {
        "name": "Citer", "description": "Citer les sources.", "instructions": "Cite les sources.",
        "enabled": True, "source": "user", "review_status": "approved",
    })
    database.set_agent_profile_skill_ids("local-user", "b-duplicate", [str(skill["id"])])

    sync.sync_user("local-user", "refresh")

    assert database.get_agent_profile("local-user", "a-keeper")["enabled"] is True
    assert database.get_agent_profile("local-user", "b-duplicate")["enabled"] is True
    assert database.get_agent_profile("local-user", "user-agent")["enabled"] is True
    assert "b-duplicate" in database.list_agent_skill_assignments("local-user", "skill-1")
    assert all(item["trigger"] != "merge" for item in database.list_agent_mutations("local-user"))


def test_routing_grants_missing_tools_and_can_create_a_specialist(tmp_path):
    sync, database, _repository = _sync(tmp_path)
    _ready_server(database, "local-user", "server-1", ["search"])
    _profile(database, "local-user", "agent-1", capability_ids=[])
    database.update_agent_profile("local-user", "agent-1", {"instructions": "Lis les sources."})

    fitted = sync.fit_task("local-user", PlannedTask(
        id="read", title="Lire", connector_ids=["mcp:server-1"], agent_profile_id="agent-1",
    ))
    created = sync.fit_task("local-user", PlannedTask(id="more", title="Encore", connector_ids=["mcp:server-1"]))
    reused = sync.fit_task("local-user", PlannedTask(id="again", title="Encore", connector_ids=["mcp:server-1"]))

    assert fitted.agent_profile_id == "agent-1"
    assert database.list_agent_mcp_tools("local-user", "agent-1") == [{"server_id": "server-1", "tool_name": "search"}]
    assert created.agent_profile_id
    created_profile = database.get_agent_profile("local-user", created.agent_profile_id)
    assert created_profile["origin"] == "auto_created"
    assert database.list_agent_mcp_tools("local-user", created.agent_profile_id) == [{"server_id": "server-1", "tool_name": "search"}]
    assert reused.agent_profile_id == created.agent_profile_id
    assert len([profile for profile in database.list_agent_profiles("local-user") if profile["origin"] == "auto_created"]) == 1


def test_failed_mcp_task_adapts_the_agent_once_and_retries(tmp_path):
    sync, database, repository = _sync(tmp_path)
    _ready_server(database, "local-user", "server-1", ["search"])
    _profile(database, "local-user", "agent-1")
    database.replace_agent_mcp_tools("local-user", "agent-1", [("server-1", "search")])
    conversation = database.create_conversation("Test", "local-user")
    execution = repository.create("local-user", conversation.id, ExecutionPlan(summary="Lire", tasks=[
        PlannedTask(id="read", title="Lire", connector_ids=["mcp:server-1"], agent_profile_id="agent-1"),
    ]))
    calls = {"count": 0}

    async def handler(_task):
        calls["count"] += 1
        if calls["count"] == 1:
            raise TimeoutError("hidden")
        return "résultat"

    async def adapt(task, failure_type):
        return sync.adapt_after_failure("local-user", task.agent_profile_id, failure_type, execution.id, task.id)

    asyncio.run(DagScheduler(
        repository, handler, "local-user", execution.id, max_attempts=1, agent_adaptor=adapt,
    ).run())

    updated = repository.get("local-user", execution.id)
    assert calls["count"] == 2
    assert updated.tasks[0].status == "completed"
    assert "après un échec" in database.get_agent_profile("local-user", "agent-1")["instructions"]
    assert any(item["trigger"] == "evaluation" for item in database.list_agent_mutations("local-user"))
    assert repository.has_task_event("local-user", execution.id, "read", "agent.adapted")
