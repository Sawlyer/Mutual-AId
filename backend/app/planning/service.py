import logging
from collections.abc import Sequence

from agents import Agent, RunConfig, Runner
from openai import AuthenticationError

from app.agents.models import AgentProfileRead
from app.config import Settings
from app.connectors.registry import Connector
from app.db import Database
from app.model_settings import model_settings_for
from app.planning.schemas import ExecutionPlan, PlanningDecision, PlanningRequest, PlanValidationError, PlannedTask, validate_dag
from app.usage import record_model_run_usage

logger = logging.getLogger(__name__)

PLANNER_INSTRUCTIONS = """You are Mutual-AId's task planner. Decide whether the user's request needs multiple concrete steps.
Return a concise user-facing summary and, only for complex work, a small task DAG with stable IDs, dependency IDs,
capability IDs, connector IDs, and agent profile IDs. When a known enabled profile's name, description, or skills
fit a task, set its exact agent_profile_id. Use capability IDs for template-based automatic profile selection only
when no known profile is a good fit; do not invent a profile. Use only capability IDs and connector IDs listed in
the input. When a task must read external data, assign the listed connector whose tools can provide it;
do not leave that lookup with an empty connector list. Never invent tools, OAuth scopes, connector access, or completed actions. You have no tools and must not attempt
external actions. Use approval_required for any proposed external write. For simple requests, and for any
request that cannot be expressed with the allowed capability IDs and connector IDs, set
requires_orchestration=false and return no tasks. Ask a concise clarification when the goal is materially ambiguous.
For wellness topics, organize general habits only: no diagnosis or treatment recommendations. Never include hidden
reasoning; return only the structured plan fields."""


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
        input_text = (
            f"User request:\n{request.message}\n\n"
            f"Known profiles:\n{profile_summary}\n\n"
            f"Allowed capability IDs: {capability_ids}\n"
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
            if not decision.requires_orchestration and decision.tasks:
                raise PlanValidationError("Simple requests cannot create tasks")
            allowed_capabilities = set(capability_ids)
            allowed_connectors = set(connector_ids)
            for task in decision.tasks:
                if not set(task.capability_ids).issubset(allowed_capabilities):
                    raise PlanValidationError("unknown capability")
                if not set(task.connector_ids).issubset(allowed_connectors):
                    raise PlanValidationError("connector is not enabled or available")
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
