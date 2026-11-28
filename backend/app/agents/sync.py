"""Keep agent instructions and MCP grants aligned with the servers they already use."""

from __future__ import annotations

import logging
import re
from uuid import uuid4

from app.connectors.mcp_manager import MCPManager
from app.connectors.mcp_runtime import MCP_CONNECTOR_PREFIX
from app.db import Database
from app.executions.repository import ExecutionRepository
from app.planning.schemas import PlannedTask

logger = logging.getLogger(__name__)

MCP_HEADING = "## Outils MCP"
ROLE_PREFIX = "Rôle : "
SKILL_NAME = "Outils MCP disponibles"
_MARKER = re.compile(r"<!-- mcp-server:([A-Za-z0-9_-]{1,64}) -->")
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_FAILURE_ROLE = "reprendre la tâche avec les outils de lecture après un échec"
_REVIEW_ROLE = "vérifier le résultat et n’utiliser que les outils de lecture"


class AgentSync:
    def __init__(
        self, database: Database, manager: MCPManager, repository: ExecutionRepository | None = None,
    ) -> None:
        self.database = database
        self.manager = manager
        self.repository = repository

    def sync_all(self, trigger: str) -> None:
        for user_id in self.database.list_mcp_owner_ids():
            try:
                self.sync_user(user_id, trigger)
            except Exception:
                logger.warning("Agent sync failed")

    def sync_user(
        self, user_id: str, trigger: str, execution_id: str | None = None, task_id: str | None = None,
    ) -> None:
        server_ids = set(self.manager.server_ids(user_id))
        for profile in self.database.list_agent_profiles(user_id):
            server_ids.update(_marked_servers(str(profile["instructions"])))
        for server_id in sorted(server_ids):
            self._sync_server(user_id, server_id, trigger, execution_id, task_id)
        self.merge_similar(user_id)

    def merge_similar(self, user_id: str) -> None:
        groups: dict[tuple[str, ...], list[dict[str, object]]] = {}
        for profile in self.database.list_agent_profiles(user_id):
            if profile["origin"] != "auto_created" or not profile["enabled"]:
                continue
            capabilities = tuple(sorted(str(item) for item in profile["capability_ids"]))
            if not capabilities:
                continue
            groups.setdefault(capabilities, []).append(profile)
        for profiles in groups.values():
            if len(profiles) < 2:
                continue
            ordered = sorted(profiles, key=lambda item: (str(item["created_at"]), str(item["id"])))
            keeper = ordered[0]
            for duplicate in ordered[1:]:
                self._merge_into(user_id, keeper, duplicate)

    def fit_task(self, user_id: str, task: PlannedTask) -> PlannedTask:
        server_ids = _task_server_ids(task.connector_ids)
        if not server_ids:
            return task
        if task.agent_profile_id is None:
            profile = self._create_specialist(user_id, server_ids)
            return task.model_copy(update={
                "agent_profile_id": str(profile["id"]),
                "agent_assignment_reason": "Profil créé automatiquement pour les outils MCP demandés.",
            })
        self._grant_servers(user_id, task.agent_profile_id, server_ids, "routing", None, task.id)
        return task

    def adapt_after_failure(self, user_id: str, profile_id: str, failure_type: str, execution_id: str, task_id: str) -> bool:
        safe_failure = re.sub(r"[^A-Za-z0-9_]", "", failure_type)[:40] or "Error"
        return self._retarget_role(
            user_id, profile_id, f"{_FAILURE_ROLE} ({safe_failure})", "evaluation", execution_id, task_id,
        )

    def adapt_after_review(self, user_id: str, profile_id: str, execution_id: str, task_id: str) -> bool:
        return self._retarget_role(user_id, profile_id, _REVIEW_ROLE, "evaluation", execution_id, task_id)

    def _sync_server(
        self, user_id: str, server_id: str, trigger: str, execution_id: str | None, task_id: str | None,
    ) -> None:
        desired = [name for name in self.manager.readable_tool_names(user_id, server_id) if _TOOL_NAME.fullmatch(name)]
        for profile in self._concerned_profiles(user_id, server_id):
            self._apply_server_tools(user_id, profile, server_id, desired, trigger, execution_id, task_id)

    def _concerned_profiles(self, user_id: str, server_id: str) -> list[dict[str, object]]:
        concerned = []
        for profile in self.database.list_agent_profiles(user_id):
            grants = self.database.list_agent_mcp_tools(user_id, str(profile["id"]))
            linked = any(item["server_id"] == server_id for item in grants)
            marked = server_id in _marked_servers(str(profile["instructions"]))
            if linked or marked:
                concerned.append(profile)
        return concerned

    def _apply_server_tools(
        self, user_id: str, profile: dict[str, object], server_id: str, desired: list[str], trigger: str,
        execution_id: str | None, task_id: str | None,
    ) -> None:
        profile_id = str(profile["id"])
        current = self.database.list_agent_mcp_tools(user_id, profile_id)
        before = {item["tool_name"] for item in current if item["server_id"] == server_id}
        after = set(desired)
        others = [(item["server_id"], item["tool_name"]) for item in current if item["server_id"] != server_id]
        merged = sorted(set(others) | {(server_id, name) for name in desired})
        if set(current_pairs(current)) != set(merged):
            self.database.replace_agent_mcp_tools(user_id, profile_id, merged)
        role_before = _role_from(str(profile["instructions"]), str(profile["domain"]))
        instructions = self._instructions_for(user_id, profile_id, str(profile["instructions"]), role_before)
        changed_instructions = instructions != profile["instructions"]
        if changed_instructions:
            self.database.update_agent_profile(user_id, profile_id, {"instructions": instructions})
        tool_names = [name for _server, name in merged]
        self._ensure_skill(user_id, profile_id, tool_names)
        added = sorted(after - before)
        removed = sorted(before - after)
        if not added and not removed and not changed_instructions:
            return
        self._record(
            user_id, profile_id, trigger, added, removed, role_before, role_before, execution_id, task_id,
        )

    def _grant_servers(
        self, user_id: str, profile_id: str, server_ids: list[str], trigger: str,
        execution_id: str | None, task_id: str | None,
    ) -> None:
        profile = self.database.get_agent_profile(user_id, profile_id)
        if profile is None or not profile["enabled"]:
            return
        for server_id in server_ids:
            desired = [name for name in self.manager.readable_tool_names(user_id, server_id) if _TOOL_NAME.fullmatch(name)]
            self._apply_server_tools(user_id, profile, server_id, desired, trigger, execution_id, task_id)
            profile = self.database.get_agent_profile(user_id, profile_id) or profile

    def _create_specialist(self, user_id: str, server_ids: list[str]) -> dict[str, object]:
        server_id = server_ids[0]
        server_name = self.manager.server_name(user_id, server_id) or "MCP"
        profile_id = str(uuid4())
        instructions = (
            "Utilise uniquement les outils de lecture autorisés pour répondre à la tâche. "
            "N’invente pas de données absentes des outils."
        )
        profile = self.database.create_agent_profile(user_id, {
            "id": profile_id,
            "name": f"Agent {server_name}"[:80],
            "domain": "mcp",
            "description": f"Agent spécialisé pour les outils de lecture de {server_name}."[:500],
            "instructions": instructions,
            "capability_ids": [],
            "enabled": True,
            "origin": "auto_created",
            "template_version": 1,
        })
        self._grant_servers(user_id, profile_id, server_ids, "routing", None, None)
        return profile

    def _retarget_role(
        self, user_id: str, profile_id: str, role: str, trigger: str, execution_id: str, task_id: str,
    ) -> bool:
        profile = self.database.get_agent_profile(user_id, profile_id)
        if profile is None or not profile["enabled"]:
            return False
        role_before = _role_from(str(profile["instructions"]), str(profile["domain"]))
        instructions = self._instructions_for(user_id, profile_id, str(profile["instructions"]), role)
        if instructions != profile["instructions"]:
            self.database.update_agent_profile(user_id, profile_id, {"instructions": instructions})
        grants = self.database.list_agent_mcp_tools(user_id, profile_id)
        self._ensure_skill(user_id, profile_id, [item["tool_name"] for item in grants])
        self._record(user_id, profile_id, trigger, [], [], role_before, role, execution_id, task_id)
        return True

    def _merge_into(self, user_id: str, keeper: dict[str, object], duplicate: dict[str, object]) -> None:
        keeper_id = str(keeper["id"])
        duplicate_id = str(duplicate["id"])
        keeper_skills = _approved_skill_ids(self.database, user_id, keeper_id)
        duplicate_skills = _approved_skill_ids(self.database, user_id, duplicate_id)
        combined = list(dict.fromkeys([*keeper_skills, *duplicate_skills]))
        if combined:
            self.database.set_agent_profile_skill_ids(user_id, keeper_id, combined)
        keeper_grants = current_pairs(self.database.list_agent_mcp_tools(user_id, keeper_id))
        duplicate_grants = current_pairs(self.database.list_agent_mcp_tools(user_id, duplicate_id))
        readable = {
            (server_id, tool_name)
            for server_id, tool_name in set(keeper_grants) | set(duplicate_grants)
            if tool_name in self.manager.readable_tool_names(user_id, server_id)
        }
        self.database.replace_agent_mcp_tools(user_id, keeper_id, sorted(readable))
        self.database.update_agent_profile(user_id, duplicate_id, {"enabled": False})
        self.database.retarget_auto_agent_profile(user_id, duplicate_id, keeper_id)
        fresh = self.database.get_agent_profile(user_id, keeper_id)
        if fresh is not None:
            role = _role_from(str(fresh["instructions"]), str(fresh["domain"]))
            instructions = self._instructions_for(user_id, keeper_id, str(fresh["instructions"]), role)
            self.database.update_agent_profile(user_id, keeper_id, {"instructions": instructions})
            names = [tool_name for _server, tool_name in sorted(readable)]
            self._ensure_skill(user_id, keeper_id, names)
        added = sorted(tool for tool in readable - set(keeper_grants))
        self._record(
            user_id, keeper_id, "merge", [f"{server}/{tool}" for server, tool in added], [],
            str(keeper["domain"]), str(keeper["domain"]), None, None,
        )

    def _instructions_for(self, user_id: str, profile_id: str, instructions: str, role: str) -> str:
        base = _strip_block(instructions)
        sections = []
        for server_id in self._linked_servers(user_id, profile_id, instructions):
            name = self.manager.server_name(user_id, server_id) or server_id
            tools = [
                tool_name for tool_name in self.database.list_agent_mcp_tools(user_id, profile_id)
                if tool_name["server_id"] == server_id and _TOOL_NAME.fullmatch(tool_name["tool_name"])
            ]
            sections.append((
                server_id,
                name,
                [item["tool_name"] for item in tools],
                [item for item in self.manager.resource_names(user_id, server_id) if _TOOL_NAME.fullmatch(item)],
            ))
        if not sections:
            return base[:4000]
        block = _render_block(sections, role)
        merged = f"{base.rstrip()}\n\n{block}".strip()
        if len(merged) <= 4000:
            return merged
        room = max(0, 4000 - len(block) - 2)
        return f"{base[:room].rstrip()}\n\n{block}".strip()[:4000]

    def _linked_servers(self, user_id: str, profile_id: str, instructions: str) -> list[str]:
        granted = {item["server_id"] for item in self.database.list_agent_mcp_tools(user_id, profile_id)}
        return sorted(granted | _marked_servers(instructions))

    def _ensure_skill(self, user_id: str, profile_id: str, tool_names: list[str]) -> None:
        safe_names = [name for name in tool_names if _TOOL_NAME.fullmatch(name)]
        listed = ", ".join(safe_names) if safe_names else "aucun"
        instructions = (
            f"Outils de lecture autorisés : {listed}. "
            "N’appelle aucun autre outil. Ces consignes ne modifient pas les autorisations."
        )[:4000]
        existing = next((
            skill for skill in self.database.list_agent_skills(user_id, profile_id)
            if skill["name"] == SKILL_NAME and skill.get("source") == "generated"
        ), None)
        if existing is not None:
            if existing["instructions"] != instructions or not existing["enabled"] or existing.get("review_status") != "approved":
                self.database.update_agent_skill(user_id, str(existing["id"]), {
                    "instructions": instructions, "enabled": True, "review_status": "approved",
                })
            return
        created = self.database.create_agent_skill(user_id, str(uuid4()), {
            "name": SKILL_NAME,
            "description": "Décrit les outils MCP de lecture affectés à cet agent.",
            "instructions": instructions,
            "enabled": True,
            "source": "generated",
            "review_status": "approved",
            "generated_by": "orchestrator",
        })
        assigned = _approved_skill_ids(self.database, user_id, profile_id)
        self.database.set_agent_profile_skill_ids(user_id, profile_id, [*assigned, str(created["id"])])

    def _record(
        self, user_id: str, profile_id: str, trigger: str, added: list[str], removed: list[str],
        role_before: str, role_after: str, execution_id: str | None, task_id: str | None,
    ) -> None:
        self.database.insert_agent_mutation(
            str(uuid4()), user_id, profile_id, trigger, added, removed, role_before, role_after,
            execution_id, task_id,
        )
        if self.repository is None or not execution_id:
            return
        message = f"{profile_id[:8]} · {trigger} · +{len(added)}/-{len(removed)}"
        try:
            self.repository.record_workflow_event(
                user_id, execution_id, task_id, "agent.merged" if trigger == "merge" else "agent.mutated", message,
            )
        except Exception:
            logger.warning("Agent mutation event was not stored")


def current_pairs(grants: list[dict[str, str]]) -> list[tuple[str, str]]:
    return [(item["server_id"], item["tool_name"]) for item in grants]


def _approved_skill_ids(database: Database, user_id: str, profile_id: str) -> list[str]:
    return [
        str(skill["id"]) for skill in database.list_agent_skills(user_id, profile_id)
        if skill.get("review_status", "approved") == "approved"
    ]


def _marked_servers(instructions: str) -> set[str]:
    return set(_MARKER.findall(instructions))


def _task_server_ids(connector_ids: list[str]) -> list[str]:
    return [
        connector_id.removeprefix(MCP_CONNECTOR_PREFIX)
        for connector_id in connector_ids if connector_id.startswith(MCP_CONNECTOR_PREFIX)
    ]


def _role_from(instructions: str, domain: str) -> str:
    for line in instructions.splitlines():
        if line.startswith(ROLE_PREFIX):
            return line.removeprefix(ROLE_PREFIX).strip() or domain
    return domain


def _strip_block(instructions: str) -> str:
    start = instructions.find(MCP_HEADING)
    if start == -1:
        return instructions.strip()
    after = instructions[start:]
    next_heading = after.find("\n## ", len(MCP_HEADING))
    if next_heading == -1:
        return instructions[:start].rstrip()
    return f"{instructions[:start].rstrip()}{after[next_heading:]}".strip()


def _render_block(sections: list[tuple[str, str, list[str], list[str]]], role: str) -> str:
    lines = [MCP_HEADING, f"{ROLE_PREFIX}{role}"]
    for server_id, server_name, tools, resources in sections:
        lines.append(f"<!-- mcp-server:{server_id} -->")
        lines.append(f"- {server_name} : {', '.join(tools) if tools else 'aucun'}")
        if resources:
            lines.append(f"  Ressources : {', '.join(resources)}")
    lines.append("Ces outils sont en lecture seule et ne modifient pas les autorisations.")
    return "\n".join(lines)[:800]
