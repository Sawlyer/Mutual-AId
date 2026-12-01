import asyncio
from types import SimpleNamespace

from app.agents.service import AgentService
from app.config import Settings
from app.db import Database
from app.planning.router import RequestRouter
from app.planning.schemas import PlannedAgent, PlannedTask, PlanningDecision, PlanningRequest, PlanValidationError


class FakePlanner:
    def __init__(self):
        self.decision = PlanningDecision(
            summary="Analyser les issues, synthétiser les blocages et vérifier les recommandations.",
            tasks=[
                PlannedTask(
                    id="collect",
                    title="Lire les issues",
                    description="Récupérer les issues et leurs références sans modifier le dépôt.",
                    agent_proposal_id="github_analysis",
                ),
                PlannedTask(
                    id="review",
                    title="Vérifier la synthèse",
                    description="Contrôler que les conclusions restent liées aux données collectées.",
                    dependencies=["collect"],
                    agent_proposal_id="github_analysis",
                ),
            ],
            proposed_agents=[
                PlannedAgent(
                    id="github_analysis",
                    name="Analyste GitHub",
                    domain="github_analysis",
                    description="Analyse les issues et synthétise leurs éléments vérifiables.",
                    skill_catalog_ids=["analysis.structured-review"],
                )
            ],
            requires_orchestration=True,
        )

    async def plan(self, *_args):
        return self.decision


def test_router_creates_then_reuses_a_proposed_specialist_from_the_local_catalog(tmp_path):
    database = Database(tmp_path / "planned-agent.sqlite3")
    database.initialize()
    agents = AgentService(database)
    router = RequestRouter(FakePlanner(), agents)
    request = PlanningRequest(
        user_id="user",
        conversation_id="conversation",
        message="Analyse les issues ouvertes et vérifie la synthèse.",
    )

    created = asyncio.run(router.route(request, [], []))

    assert created.tasks[0].agent_profile_id
    assert created.tasks[0].agent_profile_id == created.tasks[1].agent_profile_id
    assert "créé automatiquement" in created.tasks[0].agent_assignment_reason.lower()
    assert "créé automatiquement" in created.tasks[1].agent_assignment_reason.lower()
    assert "Analyste GitHub (créé automatiquement)" in created.summary
    profiles = agents.list_profiles("user")
    assert len(profiles) == 1
    profile = profiles[0]
    assert profile.name == "Analyste GitHub"
    assert profile.origin == "auto_created"
    assert profile.capability_ids == []
    assert len(profile.skills) == 1
    assert profile.skills[0].catalog_id == "analysis.structured-review"
    assert "outils explicitement attachés" in profile.instructions

    reused = asyncio.run(router.route(request, agents.list_profiles("user"), []))

    assert reused.tasks[0].agent_profile_id == profile.id
    assert "réutilisé" in reused.tasks[0].agent_assignment_reason.lower()
    assert len(agents.list_profiles("user")) == 1


def test_planner_prompt_uses_only_curated_local_skills_and_encourages_specialist_routing(tmp_path, monkeypatch):
    from app.planning import service as planning_service

    captured = []

    async def fake_run(_agent, user_input, **_kwargs):
        captured.append(user_input)
        return SimpleNamespace(final_output=PlanningDecision(
            summary="Réponse directe", tasks=[], requires_orchestration=False
        ))

    monkeypatch.setattr(planning_service.Runner, "run", fake_run)
    planner = planning_service.Planner(Settings(openai_api_key="test-key", openai_model="test-model"))
    asyncio.run(planner.plan(
        PlanningRequest(user_id="user", conversation_id="conversation", message="Analyse les issues."),
        [],
        [],
    ))

    assert "analysis.structured-review" in captured[0]
    assert "writing.clear-briefs" in captured[0]
    assert "Local skills marketplace (curated, no internet lookup)" in captured[0]
    assert "Do not omit a specialist just because no matching profile exists" in planning_service.PLANNER_INSTRUCTIONS
    assert "backend appends verified agent assignments" in planning_service.PLANNER_INSTRUCTIONS


def test_direct_answer_cannot_create_orphan_agent_profiles(tmp_path):
    database = Database(tmp_path / "direct-plan.sqlite3")
    database.initialize()
    proposal = PlannedAgent(
        id="researcher",
        name="Researcher",
        domain="researcher",
        description="Researches and summarizes information.",
    )

    class FakePlanner:
        async def plan(self, *_args):
            return PlanningDecision(summary="Direct answer", proposed_agents=[proposal], requires_orchestration=False)

    router = RequestRouter(FakePlanner(), AgentService(database))
    request = PlanningRequest(user_id="user", conversation_id="conversation", message="Question.")

    try:
        asyncio.run(router.route(request, [], []))
    except PlanValidationError as error:
        assert "cannot create tasks or agent profiles" in str(error)
    else:
        raise AssertionError("A direct answer must not create an unused specialist")

    assert database.list_agent_profiles("user") == []
