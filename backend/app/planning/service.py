import logging
from collections.abc import Sequence

from agents import Agent, RunConfig, Runner
from openai import AuthenticationError

from app.agents.models import AgentProfileRead
from app.agents.skill_catalog import SKILL_CATALOG
from app.config import Settings
from app.connectors.registry import Connector
from app.db import Database
from app.model_settings import model_settings_for
from app.planning.schemas import ExecutionPlan, PlanningDecision, PlanningRequest, PlanValidationError, PlannedTask, validate_dag
from app.usage import record_model_run_usage

logger = logging.getLogger(__name__)

PLANNER_INSTRUCTIONS = """You are Mutual-AId's task planner. Decide whether the user's request needs multiple concrete steps.
Return a concise user-facing summary and, for complex work, a small task DAG with stable IDs, dependency IDs,
capability IDs, connector IDs, existing agent profile IDs, and optional proposed agent IDs.
Keep the summary focused on the user's goal and safety scope; the backend appends verified agent assignments.

Use orchestration when a request combines distinct deliverables or domains, needs connector data followed by
analysis/planning, or asks for separate specialist work and a consistency check. Do not send such work directly
merely because one assistant could produce a plausible answer. Simple questions and one-step transformations
should remain direct answers.

For each task, first reuse an enabled known profile when its name, description, or skills fit; set its exact
agent_profile_id. If no profile fits but one of the listed capability IDs fits, use that capability ID so the
backend can create/reuse its reviewed built-in specialist. Otherwise, propose a specialist in proposed_agents and
reference it with agent_proposal_id. Proposals contain only a stable id, name, domain slug, short description,
and zero or more IDs from the local skills marketplace. Do not write system instructions, invent skills, or
propose a profile when an existing profile fits. A proposed profile receives a fixed safe instruction scaffold.
Do not omit a specialist just because no matching profile exists.

Use only capability IDs, connector IDs, profile IDs, and local marketplace skill IDs listed in the input.
When a task must read external data, assign the listed connector whose tools can provide it; do not leave that
lookup with an empty connector list. Never invent tools, OAuth scopes, connector access, or completed actions.
You have no tools and must not attempt external actions. Use approval_required for any proposed external write.
Ask a concise clarification when the goal is materially ambiguous. For wellness topics, organize general habits
only: no diagnosis or treatment recommendations. Never include hidden reasoning; return only structured plan fields."""


class PlanningUnavailable(RuntimeError):
    """Safe user-facing planning failure; provider diagnostics are logged by the caller."""


class PlanningAuthenticationError(PlanningUnavailable):
    """The configured OpenAI credential was rejected by the provider."""


class Planner:
    def __init__(self, settings: Settings, database: Database | None = None):
        self.settings = settings
        self.database = database

    async def plan(
        self,
        request: PlanningRequest,
        profiles: Sequence[AgentProfileRead],
        connector_catalog: Sequence[Connector],
    ) -> PlanningDecision:
        if not self.settings.openai_configured:
            raise PlanningUnavailable("Planning is unavailable")
        profile_summary = [
            {
                "id": profile.id, "name": profile.name, "description": profile.description,
                "skills": [
                    {"name": skill.name, "description": skill.description}
                    for skill in sorted(profile.skills, key=lambda item: (item.name.casefold(), item.id))
                    if skill.enabled
                ],
            }
            for profile in profiles if profile.enabled
        ]
        allowed_ids = set(request.enabled_connector_ids)
        connectors = [
            connector for connector in connector_catalog
            if connector.id in allowed_ids and connector.availability == "available"
        ]
        connector_ids = sorted(connector.id for connector in connectors)
        connector_summary = [
            f"{connector.id} ({connector.name}: {', '.join(tool.name for tool in connector.available_tools[:12]) or 'aucun'})"
            for connector in connectors
        ]
        capability_ids = ["wellness_planning", "schedule_planning"]
        marketplace_summary = [
            {"id": skill.id, "name": skill.name, "description": skill.description, "category": skill.category}
            for skill in SKILL_CATALOG
        ]
        input_text = (
            f"User request:\n{request.message}\n\n"
            f"Known profiles:\n{profile_summary}\n\n"
            f"Allowed capability IDs: {capability_ids}\n"
            f"Local skills marketplace (curated, no internet lookup):\n{marketplace_summary}\n"
            f"Enabled connectors: {connector_summary or ['none']}\n"
            "Return a plan with at most 12 tasks."
        )
        try:
            agent = Agent(
                name="Mutual-AId Planner", instructions=PLANNER_INSTRUCTIONS,
                model=self.settings.openai_model.strip(), model_settings=model_settings_for(self.settings),
                output_type=PlanningDecision, tools=[],
            )
            result = await Runner.run(
                agent, input_text, max_turns=1,
                run_config=RunConfig(tracing_disabled=True),
            )
            if self.database is not None:
                record_model_run_usage(
                    self.database, self.settings, request.conversation_id, "planning", result,
                )
            decision = result.final_output
            if not isinstance(decision, PlanningDecision):
                raise PlanValidationError("Planner returned an invalid structured result")
            validate_dag(decision.tasks)
            if decision.requires_orchestration and not decision.tasks:
                raise PlanValidationError("Complex plans must contain tasks")
            if not decision.requires_orchestration and (decision.tasks or decision.proposed_agents):
                raise PlanValidationError("Simple requests cannot create tasks or agent profiles")
            allowed_capabilities = set(capability_ids)
            allowed_connectors = set(connector_ids)
            proposals = {proposal.id: proposal for proposal in decision.proposed_agents}
            if len(proposals) != len(decision.proposed_agents):
                raise PlanValidationError("duplicate proposed agent id")
            referenced_proposals: set[str] = set()
            for task in decision.tasks:
                if not set(task.capability_ids).issubset(allowed_capabilities):
                    raise PlanValidationError("unknown capability")
                if not set(task.connector_ids).issubset(allowed_connectors):
                    raise PlanValidationError("connector is not enabled or available")
                if task.agent_proposal_id:
                    if task.agent_proposal_id not in proposals:
                        raise PlanValidationError("task references an unknown proposed agent")
                    referenced_proposals.add(task.agent_proposal_id)
            if referenced_proposals != set(proposals):
                raise PlanValidationError("unused proposed agent")
            skill_ids = {skill.id for skill in SKILL_CATALOG}
            if any(not set(proposal.skill_catalog_ids).issubset(skill_ids) for proposal in decision.proposed_agents):
                raise PlanValidationError("unknown marketplace skill")
            return decision
        except PlanningUnavailable:
            raise
        except PlanValidationError as error:
            logger.info("Planning skipped for conversation %s (%s)", request.conversation_id, error)
            return PlanningDecision(summary="Réponse directe", tasks=[], requires_orchestration=False)
        except AuthenticationError as error:
            logger.error("Planning authentication failed for conversation %s", request.conversation_id)
            raise PlanningAuthenticationError("Planning provider authentication failed") from error
        except Exception as error:
            logger.warning("Planning failed for conversation %s (%s)", request.conversation_id, type(error).__name__)
            raise PlanningUnavailable("Planning could not be completed") from error


class _PlannerPort:
    async def plan(self, *_args, **_kwargs):
        raise NotImplementedError
