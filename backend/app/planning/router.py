from collections.abc import Sequence

from app.agents.models import AgentProfileRead
from app.agents.service import AgentService
from app.agents.skill_catalog import catalog_skill
from app.agents.sync import AgentSync
from app.connectors.registry import Connector
from app.planning.schemas import PlanningDecision, PlanningRequest, PlanValidationError, validate_dag


class RequestRouter:
    def __init__(self, planner, agent_service: AgentService, agent_sync: AgentSync | None = None):
        self.planner = planner
        self.agent_service = agent_service
        self.agent_sync = agent_sync

    async def requires_orchestration(self, message: str, request: PlanningRequest, profiles, connectors) -> bool:
        decision = await self.planner.plan(request.model_copy(update={"message": message}), profiles, connectors)
        return decision.requires_orchestration

    async def route(
        self,
        request: PlanningRequest,
        profiles: Sequence[AgentProfileRead],
        connector_catalog: Sequence[Connector],
    ) -> PlanningDecision:
        decision = await self.planner.plan(request, profiles, connector_catalog)
        if not decision.requires_orchestration:
            if decision.tasks or decision.proposed_agents:
                raise PlanValidationError("Simple requests cannot create tasks or agent profiles")
            return decision
        validate_dag(decision.tasks)
        proposed_agents = {agent.id: agent for agent in decision.proposed_agents}
        if len(proposed_agents) != len(decision.proposed_agents):
            raise PlanValidationError("duplicate proposed agent id")
        available_connectors = set(request.enabled_connector_ids) & {
            connector.id for connector in connector_catalog if connector.availability == "available"
        }
        known_capabilities = {item.id for item in self.agent_service.capabilities()}
        capability_labels = {item.id: item.label for item in self.agent_service.capabilities()}
        updated_tasks = []
        profiles_by_id = {profile.id: profile for profile in profiles if profile.enabled}
        used_proposals: set[str] = set()
        resolved_proposals: dict[str, tuple[AgentProfileRead, bool]] = {}
        agent_assignments: dict[str, str] = {}
        for task in decision.tasks:
            if not set(task.connector_ids).issubset(available_connectors):
                raise PlanValidationError("connector is not enabled or available")
            if not set(task.capability_ids).issubset(known_capabilities):
                raise PlanValidationError("unknown capability")
            if task.agent_profile_id and task.agent_proposal_id:
                raise PlanValidationError("task cannot select and propose an agent at the same time")
            if task.agent_profile_id:
                profile = profiles_by_id.get(task.agent_profile_id)
                if profile is None:
                    raise PlanValidationError("unknown or disabled agent profile")
                reason = (
                    f"Profil réutilisé : {profile.name} correspond aux compétences et à la description de la tâche."
                )
                task = task.model_copy(update={"agent_assignment_reason": reason})
                agent_assignments.setdefault(profile.id, f"{profile.name} (réutilisé)")
            elif task.agent_proposal_id:
                if task.capability_ids:
                    raise PlanValidationError("a proposed agent cannot replace a known capability")
                proposal = proposed_agents.get(task.agent_proposal_id)
                if proposal is None:
                    raise PlanValidationError("task references an unknown proposed agent")
                if any(catalog_skill(skill_id) is None for skill_id in proposal.skill_catalog_ids):
                    raise PlanValidationError("proposed agent references an unknown marketplace skill")
                if proposal.id in resolved_proposals:
                    profile, created = resolved_proposals[proposal.id]
                else:
                    profile, created = self.agent_service.ensure_auto_specialist(
                        request.user_id,
                        name=proposal.name,
                        domain=proposal.domain,
                        description=proposal.description,
                        skill_catalog_ids=proposal.skill_catalog_ids,
                    )
                    resolved_proposals[proposal.id] = (profile, created)
                used_proposals.add(proposal.id)
                assignment = "créé automatiquement" if created else "réutilisé"
                reason = f"Agent spécialisé {assignment} : {profile.name}."
                task = task.model_copy(update={
                    "agent_profile_id": profile.id,
                    "agent_proposal_id": None,
                    "agent_assignment_reason": reason,
                })
                profiles_by_id[profile.id] = profile
                agent_assignments.setdefault(profile.id, f"{profile.name} ({assignment})")
            elif task.capability_ids:
                profile = None
                selected_capability = None
                reused = False
                for capability_id in task.capability_ids:
                    existing = any(
                        candidate.enabled and capability_id in candidate.capability_ids
                        for candidate in profiles
                    )
                    profile = self.agent_service.ensure_for_capability(request.user_id, capability_id)
                    if profile is not None:
                        selected_capability = capability_id
                        reused = existing
                        break
                if profile is None:
                    raise PlanValidationError("no enabled profile for the requested capability")
                label = capability_labels.get(selected_capability or "", selected_capability or "cette tâche")
                reason = (
                    f"Profil réutilisé : {profile.name} couvre {label}."
                    if reused else f"Profil créé automatiquement : aucun agent actif ne couvrait {label}."
                )
                task = task.model_copy(update={
                    "agent_profile_id": profile.id,
                    "agent_assignment_reason": reason,
                })
                profiles_by_id[profile.id] = profile
                agent_assignments.setdefault(profile.id, f"{profile.name} ({'réutilisé' if reused else 'créé automatiquement'})")
            if self.agent_sync is not None:
                task = self.agent_sync.fit_task(request.user_id, task)
            updated_tasks.append(task)
        if used_proposals != set(proposed_agents):
            raise PlanValidationError("unused proposed agent")
        summary = decision.summary
        if agent_assignments:
            summary = f"{summary.rstrip()} Agents spécialisés : {', '.join(agent_assignments.values())}."
        return decision.model_copy(update={"tasks": updated_tasks, "proposed_agents": [], "summary": summary})
