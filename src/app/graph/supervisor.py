"""Supervisor = LLM planner + deterministic policy (research R-08, ADR 0001).

The LLM only produces the structured plan. Whether to synthesize, replan, escalate or degrade is
decided by `decide`, a pure function, so routing and termination are testable without a model.
"""

import re
from typing import Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, Send

from app.core.config import Settings, get_settings
from app.core.llm import get_model
from app.core.prompts import load_prompt
from app.graph.memory import MEMORY_MAX_MESSAGES
from app.graph.partial import answer_passed, answered_part
from app.graph.state import REPLAN_ID, AgentResult, AgentState, PlanModel, current_results
from app.graph.synthesize import language_cues, settle_language
from app.observability.metrics import ROUTE_TAKEN

Decision = Literal["synthesize", "replan", "escalate", "degrade"]
# The planner sees every message the memory node has not folded into `summary` yet. With a
# smaller window (it was 6) a thread of 7-8 messages hid its first ones from the planner: they
# were neither in the last 6 nor in a summary (the fold only runs above MEMORY_MAX_MESSAGES).
RECENT_MESSAGES = MEMORY_MAX_MESSAGES


def decide(results: list[AgentResult], attempts: int, settings: Settings) -> Decision:
    """Replan below CONFIDENCE_REPLAN or on errors; escalate on a result below
    CONFIDENCE_ESCALATE_HARD or when a replanned round is still not good enough."""
    if not results:
        return "degrade"
    ok = [r for r in results if not r["error"]]
    if len(ok) == len(results) and min(r["confidence"] for r in ok) >= settings.confidence_replan:
        return "synthesize"
    if ok and min(r["confidence"] for r in ok) < settings.confidence_escalate_hard:
        return "escalate"
    if attempts >= 1:
        return "escalate"
    return "replan"


def _same_question(text: str) -> str:
    """A subtask query reduced to its words, so the same question is recognised across rounds."""
    return " ".join(re.findall(r"\w+", text.casefold()))


def settled_agents(state: AgentState, plan: PlanModel, settings: Settings) -> set[str]:
    """Specialists the replanned round does not need to run again: every result they have in
    force passed, and the new plan only asks them questions they already answered.

    The replan used to run the whole plan again. In the 49 replanned turns of 2026-11-28 and the
    67 of the load run of 2026-11-29 the second plan repeated the first, so a specialist that had
    answered with confidence 1.0 was called again for the same question: more tokens (17.9k of
    the 20k budget in the compound fee turn), more time, and a second answer that replaced the
    first and could differ from it. Its result of the earlier round stays in force
    (`current_results`). A new question for that specialist, or a result of its own below the
    bar, runs it again: the replan is still free to try another strategy or agent (REQ-ORC-03).
    """
    asked = {
        str(s.get("id")): _same_question(str(s.get("query") or ""))
        for s in (state.get("plan") or {}).get("subtasks") or []
    }
    in_force = current_results(state)
    settled: set[str] = set()
    for agent in {subtask.agent for subtask in plan.subtasks}:
        mine = [r for r in in_force if r["agent"] == agent]
        if not mine or not all(answer_passed(r, settings) for r in mine):
            continue
        answered = {asked[r["subtask_id"]] for r in mine if r["subtask_id"] in asked}
        if all(_same_question(s.query) in answered for s in plan.subtasks if s.agent == agent):
            settled.add(agent)
    return settled


def _planner_messages(state: AgentState) -> list[BaseMessage]:
    messages: list[BaseMessage] = [SystemMessage(content=load_prompt("supervisor"))]
    if state.get("summary"):
        messages.append(SystemMessage(content=f"Conversation summary: {state['summary']}"))
    # On a replan, tell the planner what did not work so it chooses a different strategy.
    prior = state.get("results") or []
    if prior:
        history = "; ".join(
            f"{r['agent']} confidence={r['confidence']:.2f}"
            + (f" error={r['error']}" if r["error"] else "")
            for r in prior
        )
        messages.append(SystemMessage(content=f"Previous attempts: {history}. Try another route."))
    messages.extend(state["messages"][-RECENT_MESSAGES:])
    return messages


def keep_query_language(plan: PlanModel, state: AgentState) -> None:
    """The planner copies the Portuguese routing examples as the subtask query, so an English
    question reached the specialists as "Quando cai o dinheiro de ontem?" and came back answered
    in Portuguese (smoke 03/en, 07/en). With one merchant message and one subtask, a query that
    reads Portuguese for an English message is replaced by the merchant's own sentence."""
    humans = [m for m in state["messages"] if isinstance(m, HumanMessage)]
    if len(humans) != 1 or len(plan.subtasks) != 1:
        return
    text = str(humans[0].content)
    if language_cues(text) == "en" and language_cues(plan.subtasks[0].query) == "pt":
        plan.subtasks[0].query = text[:1000]


async def plan_turn(state: AgentState) -> tuple[PlanModel | None, int]:
    """Chama o planner com um span dedicado anotado com a versão do prompt (REQ-OBS-02)."""
    from app.observability.tracing import get_tracer, set_prompt_version

    with get_tracer().start_as_current_span("supervisor.plan") as span:
        set_prompt_version(span, "supervisor")
        planner = get_model("supervisor").with_structured_output(PlanModel, include_raw=True)
        # One retry: the planner sometimes lists `route: [support]` while also planning a knowledge
        # subtask (a ValidationError), and 3 of 8 identical "Minha máquina não conecta" turns ended
        # in `degraded_response` with no tool called. A second sample almost always validates.
        tokens = 0
        parsed: Any = None
        for _attempt in (1, 2):
            try:
                out = await planner.ainvoke(_planner_messages(state))
            except Exception as exc:
                span.record_exception(exc)
                continue
            usage = getattr(out.get("raw"), "usage_metadata", None) or {}
            used = int(usage.get("total_tokens", 0))
            tokens += used
            if used:  # getnet_tokens_total is counted by the llm.supervisor span (TracedModel)
                span.set_attribute("llm.tokens", tokens)
            parsed = out.get("parsed")
            if isinstance(parsed, PlanModel):
                break
        if isinstance(parsed, PlanModel):
            keep_query_language(parsed, state)
            last_user = next(
                (m for m in reversed(state["messages"]) if isinstance(m, HumanMessage)), None
            )
            if last_user is not None:
                parsed.language = settle_language(str(last_user.content), parsed.language)
            span.set_attribute("plan.route", ",".join(parsed.route))
            span.set_attribute("plan.language", parsed.language or "")
            return parsed, tokens
        return None, tokens


def _dispatch(
    plan: PlanModel, update: dict[str, Any], settled: frozenset[str] = frozenset()
) -> Command[Any]:
    """Sends each subtask to its specialist. `settled` names specialists whose earlier results
    stay in force (a replanned round): their subtasks stay in the plan and are not sent."""
    if "escalation" in plan.route or plan.sensitive:
        ROUTE_TAKEN.labels("escalation").inc()
        if plan.sensitive:  # without this the escalation node files it as "human_request"
            update["escalation"] = {
                "reason": "sensitive_topic",
                "status": "awaiting_human",
                "ticket_id": None,
                "summary": "",
                "pending_action": None,
            }
        # The escalation node pauses on interrupt() before it can append its own step, so the
        # route of a handoff turn would never show `escalation`. Record it here, as the
        # decide → escalate branch does.
        update["route_trace"] = ["supervisor", "escalation"]
        return Command(goto="escalation", update=update)
    subtasks = [st for st in plan.subtasks if st.agent not in settled]
    sends = [
        Send(st.agent, {"subtask": st.model_dump(), "language": plan.language}) for st in subtasks
    ]
    for st in subtasks:
        ROUTE_TAKEN.labels(st.agent).inc()
    return Command(goto=sends, update=update)


async def supervisor(state: AgentState, config: RunnableConfig) -> Command[Any]:
    settings = get_settings()
    step = state.get("step", 0) + 1
    update: dict[str, Any] = {"step": step, "route_trace": ["supervisor"]}
    spent = state.get("tokens_used", 0)
    if step > settings.max_steps or spent >= settings.token_budget_per_run:
        return Command(goto="degraded_response", update=update)

    if state.get("plan") is None:
        preplan = state.get("preplan")
        plan: PlanModel | None
        if preplan is not None:  # planned by input_guardrail, in parallel with the classifier
            plan, tokens = PlanModel.model_validate(preplan["plan"]), int(preplan["tokens"])
        else:
            plan, tokens = await plan_turn(state)
        update["tokens_used"] = tokens
        if plan is None:
            return Command(goto="degraded_response", update=update)
        # The ids `r<n>-<k>` mark replanned rounds (current_results); a first-round id shaped like
        # one is renamed, so it is never read as a later round.
        for index, subtask in enumerate(plan.subtasks, 1):
            if REPLAN_ID.match(subtask.id):
                subtask.id = f"s{index}"
        update |= {"plan": plan.model_dump(), "language": plan.language}
        if spent + tokens >= settings.token_budget_per_run:
            return Command(goto="degraded_response", update=update)
        return _dispatch(plan, update)

    results = state.get("results") or []
    attempts = state.get("attempts", 0)
    # The round in force only: a replanned round is judged on its own results (current_results).
    decision = decide(current_results(state), attempts, settings)
    if decision == "synthesize":
        return Command(goto="synthesize", update=update)
    if decision == "escalate":
        update["escalation"] = {
            "reason": "repeated_failures" if any(r["error"] for r in results) else "low_confidence",
            "status": "awaiting_human",
            "ticket_id": None,
            "summary": "",
            "pending_action": None,
        }
        # Marca 'escalation' no route_trace antes do interrupt(). Sem isso, o eval
        # reportava 'escalation' ausente na rota (achado 1 do eval.md) porque o
        # escalation_node pausa com interrupt e nunca chega a emitir o seu proprio
        # route_trace na primeira passada.
        update["route_trace"] = ["supervisor", "escalation"]
        # What the turn did answer well is shown now, verified; only the rest waits for the
        # operator (app/graph/partial.py).
        update |= await answered_part(state)
        return Command(goto="escalation", update=update)
    if decision == "replan":
        # Replan with a second strategy: give the planner the history of what did not work so
        # it chooses a different route (REQ-ORC-03). Results from the previous round are kept
        # on the state; the next round appends to it via the reducer.
        plan, tokens = await plan_turn(state)
        update["tokens_used"] = tokens
        update["attempts"] = attempts + 1
        if plan is None or spent + tokens >= settings.token_budget_per_run:
            return Command(goto="degraded_response", update=update)
        # Ids of this round's own: the planner numbers subtasks from 1 again, and the results of
        # the rounds are told apart by subtask id (current_results, result_round).
        for index, subtask in enumerate(plan.subtasks, 1):
            subtask.id = f"r{attempts + 1}-{index}"
        update |= {"plan": plan.model_dump(), "language": plan.language}
        settled = settled_agents(state, plan, settings)
        if settled >= {subtask.agent for subtask in plan.subtasks}:
            settled = set()  # nothing left to run: the round runs as planned
        return _dispatch(plan, update, frozenset(settled))
    return Command(goto="degraded_response", update=update)
