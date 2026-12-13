"""
LangGraph StateGraph for the FreeCAD agent.

Graph topology:

  START → reason ──► [route] ──► run_tools ──────► post_tool ──► reason (loop)
                              ├─► confirm_and_run ─► post_tool ──► reason (loop)
                              ├─► halt ──► END  (step limit hit with tool calls pending)
                              └─► END

confirm_and_run pauses with interrupt(); callers see an "__interrupt__" stream
event and resume with Command(resume="yes" | "no").

post_tool diffs the FreeCAD document after every execute_script batch and
merges FeatureEntry dicts into state["feature_tree"].
"""

import logging
import os
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from agent.audit import AuditEventType
from agent.config import UserConfig
from agent.history import steps_since_last_human, trim_history
from agent.llm import get_llm
from agent.prompts import (
    SYSTEM_PROMPT,
    VISION_RULE,
    format_feature_tree_context,
    format_matched_skills_context,
    format_memory_context,
    format_skills_index,
    format_tutorial_context,
)
from agent.safety import confirmation_message, is_destructive
from agent.state import AgentState, make_feature_entry
from agent.tools import get_client, make_freecad_tools
from agent.vision import render_review_message

logger = logging.getLogger(__name__)

CHECKPOINTS_PATH = Path(
    os.environ.get("CHECKPOINTS_DB") or Path(__file__).parent.parent / "checkpoints.db"
)
MAX_ITERATIONS = 20  # hard stop per user message to prevent infinite loops
QUERY_CACHE_SIZE = 64  # per-query tutorial / matched-skill results kept per graph
_ERROR_PREFIXES = ("FREECAD ERROR:", "CONNECTION ERROR:", "MEMORY ERROR:")

# (thread_id, turn_index) pairs that already have a session summary, to avoid
# duplicates. turn_index restarts at 0 in every thread, so it can't be the key alone.
_saved_summaries: set[tuple[str, int]] = set()
_saved_summaries_lock = threading.Lock()

_checkpointer: SqliteSaver | None = None
_checkpointer_lock = threading.Lock()


def get_checkpointer() -> SqliteSaver:
    """Process-wide SqliteSaver, so every compiled graph shares one connection."""
    global _checkpointer
    with _checkpointer_lock:
        if _checkpointer is None:
            CHECKPOINTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(CHECKPOINTS_PATH), check_same_thread=False)
            _checkpointer = SqliteSaver(conn)
        return _checkpointer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _system_message(static_prompt: str, dynamic_context: str, cache_static_prompt: bool) -> SystemMessage:
    """
    Static prompt first, per-turn context after it.

    With Anthropic, the static block carries a cache breakpoint so the tool
    schemas + static prompt prefix is served from the prompt cache; memory,
    matched skills, tutorials and the feature tree change between calls, so
    they live in a separate block after the breakpoint.
    """
    if not cache_static_prompt:
        return SystemMessage(content=f"{static_prompt}\n\n{dynamic_context}")
    return SystemMessage(content=[
        {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": dynamic_context},
    ])


def _latest_human_text(messages: list[BaseMessage]) -> str:
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            if isinstance(m.content, str):
                return m.content
            return " ".join(
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in m.content
            )
    return ""


def _current_tool_batch(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Messages produced after the most recent AIMessage (its tool results)."""
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], AIMessage):
            return messages[i + 1:]
    return []


def _render_awaiting_review(history: list[BaseMessage]) -> str | None:
    """
    The base64 render captured by the newest tool batch, or None.

    Read off the ToolMessage artifact rather than from state["last_screenshot"],
    which also holds renders from earlier turns. A batch the user declined, or
    one skipped at the step limit, still answers its get_screenshot call with a
    plain ToolMessage — so trusting state there would show the model a stale
    frame labelled as the current viewport. Only a real capture has an artifact.

    Scans the trailing run of ToolMessages because get_screenshot usually shares
    a batch with execute_script, in whatever order the model asked for them.
    """
    for msg in reversed(history):
        if not isinstance(msg, ToolMessage):
            return None       # reached the AIMessage that issued the batch
        if msg.name == "get_screenshot" and getattr(msg, "artifact", None):
            return msg.artifact
    return None


def _skipped_tool_results(tool_calls: list[dict], reason: str) -> list[ToolMessage]:
    """Answer tool calls that won't run, so the history stays valid for the provider."""
    return [
        ToolMessage(content=reason, tool_call_id=tc["id"], name=tc["name"])
        for tc in tool_calls
    ]


def _with_screenshot(result: dict) -> dict:
    """Copy the newest get_screenshot artifact (base64 PNG) into last_screenshot."""
    screenshot = None
    for msg in result.get("messages", []):
        if isinstance(msg, ToolMessage) and msg.name == "get_screenshot" and msg.artifact:
            screenshot = msg.artifact
    return {**result, "last_screenshot": screenshot} if screenshot else result


def _thread_id(config: RunnableConfig) -> str:
    return str(config.get("configurable", {}).get("thread_id", ""))


def _tool_call_failed(msg: ToolMessage) -> bool:
    """True if a ToolMessage represents a failed call (raised, or an error-prefixed result)."""
    if getattr(msg, "status", None) == "error":
        return True
    return str(msg.content or "").startswith(_ERROR_PREFIXES)


def _audit(audit_store, event: AuditEventType, thread_id: str, turn_index: int, once: bool = False, **kwargs) -> None:
    """
    Record one audit event, or nothing when auditing is disabled.

    Audit-write failures are logged and swallowed: a CAD action the user asked
    for is never blocked by a logging problem, matching how memory and skills
    failures are handled in reason().
    """
    if audit_store is None:
        return
    try:
        write = audit_store.record_once if once else audit_store.record
        write(event, thread_id, turn_index, **kwargs)
    except Exception:
        logger.warning("audit: failed to record %s", event.value, exc_info=True)


def _audit_batch(audit_store, thread_id: str, turn_index: int, entries: list[dict]) -> None:
    """Record a batch of events in one transaction (one commit, not one per event)."""
    if audit_store is None or not entries:
        return
    try:
        audit_store.record_many(entries, thread_id, turn_index)
    except Exception:
        logger.warning("audit: failed to record a batch of %d event(s)", len(entries), exc_info=True)


def _audit_started(audit_store, thread_id: str, turn_index: int, tool_calls: list[dict]) -> None:
    """Record tool_call_started for every pending tool call."""
    _audit_batch(audit_store, thread_id, turn_index, [
        {
            "event_type": AuditEventType.TOOL_CALL_STARTED,
            "tool_name": tc["name"],
            "tool_call_id": tc["id"],
            "payload": {"args": tc["args"]},
        }
        for tc in tool_calls
    ])


def _audit_completed(audit_store, thread_id: str, turn_index: int, messages: list) -> None:
    """Record tool_call_completed/failed for every ToolMessage in a batch."""
    _audit_batch(audit_store, thread_id, turn_index, [
        {
            "event_type": (
                AuditEventType.TOOL_CALL_FAILED if _tool_call_failed(msg)
                else AuditEventType.TOOL_CALL_COMPLETED
            ),
            "tool_name": msg.name,
            "tool_call_id": msg.tool_call_id,
            "payload": {"result": str(msg.content or "")},
        }
        for msg in messages
        if isinstance(msg, ToolMessage)
    ])


def _maybe_save_session_summary(memory_store, state, final_answer: str, thread_id: str) -> None:
    """
    Save a compact session summary to long-term memory when the agent
    produces a terminal answer (no tool calls) and the feature tree is non-empty.
    Only saved once per (thread, turn) to prevent duplicates on graph re-runs.
    Errors are silently swallowed — memory failure must never crash the graph.
    """
    from agent.memory import MemoryType

    key = (thread_id, state.get("turn_index", 0))
    with _saved_summaries_lock:
        if key in _saved_summaries:
            return
        _saved_summaries.add(key)

    try:
        last_human = _latest_human_text(state["messages"])[:120] or "(no prompt)"
        feature_tree = state.get("feature_tree") or []
        obj_count = len([e for e in feature_tree if e.get("valid", True)])

        summary = (
            f"Task: {last_human} | "
            f"Objects created: {obj_count} | "
            f"Result: {final_answer[:200]}"
        )
        memory_store.save(
            content=summary,
            memory_type=MemoryType.SESSION_SUMMARY,
            importance=1.0,
            session_id=thread_id,
        )
    except Exception:
        with _saved_summaries_lock:
            _saved_summaries.discard(key)  # allow a retry on the next terminal answer


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------

def build_graph(
    config: UserConfig,
    rag_tool=None,
    tutorial_retriever=None,
    memory_store=None,
    skills_registry=None,
    audit_store=None,
    checkpointer=None,
    send_renders=True,
):
    """
    Build and compile the agent graph for the given user config.

    Args:
        config:             user's LLM provider / model / API key config
        rag_tool:           optional LangChain @tool for RAG search (added when ChromaDB is ready)
        tutorial_retriever: optional retriever whose results are injected into the system prompt
        memory_store:       optional MemoryStore for cross-session memory
        skills_registry:    optional SkillsRegistry for CAD best-practice skills
        audit_store:        optional AuditStore for a durable, hash-chained action log
        checkpointer:       defaults to the shared SQLite checkpointer
        send_renders:       feed each render back to the model (default). Pass
                            False only to measure the agent without vision; a
                            model that cannot accept images opts out anyway.
    """
    send_renders = send_renders and config.supports_vision
    freecad_tools = make_freecad_tools(
        config,
        memory_store=memory_store,
        skills_registry=skills_registry,
        send_renders=send_renders,
    )
    all_tools = freecad_tools + ([rag_tool] if rag_tool else [])

    llm = get_llm(config).bind_tools(all_tools)
    tool_node = ToolNode(all_tools)
    cache_static_prompt = config.provider == "anthropic"

    # The skills index only depends on the registry, which is fixed for the
    # graph's lifetime — so it belongs in the cacheable static prompt.
    skills_index = ""
    if skills_registry is not None:
        try:
            skills_index = format_skills_index(skills_registry)
        except Exception:
            pass
    static_prompt = "\n\n".join(
        part
        for part in (SYSTEM_PROMPT, VISION_RULE if send_renders else "", skills_index)
        if part
    )

    # Tutorials and matched skills are keyed on the latest user message, which
    # stays the same for every reason step of a turn — compute once, not per step.
    @lru_cache(maxsize=QUERY_CACHE_SIZE)
    def tutorial_context_for(query: str) -> str:
        return format_tutorial_context(tutorial_retriever.invoke(query))

    @lru_cache(maxsize=QUERY_CACHE_SIZE)
    def matched_skills_for(query: str) -> str:
        return format_matched_skills_context(skills_registry.match_skills(query, top_k=2))

    # -----------------------------------------------------------------------
    # Nodes
    # -----------------------------------------------------------------------

    def reason(state: AgentState, config: RunnableConfig) -> dict:
        """Ask the LLM what to do next, injecting memory, skills, tutorials, and feature tree."""
        # `config` here is LangGraph's per-run config (injected by parameter
        # name), not the UserConfig passed to build_graph.
        thread_id = _thread_id(config)

        history = [m for m in state["messages"] if not isinstance(m, SystemMessage)]
        feature_tree = state.get("feature_tree") or []
        query = _latest_human_text(history)

        # Order: memory → matched skills → tutorials → feature tree
        context_parts = []
        if memory_store is not None:
            # Not cached: memory_save can change it in the middle of a turn.
            try:
                context_parts.append(format_memory_context(memory_store, query=query))
            except Exception:
                pass  # memory failure is non-fatal
        if skills_registry is not None and query:
            try:
                context_parts.append(matched_skills_for(query))
            except Exception:
                pass
        if tutorial_retriever is not None and query:
            try:
                context_parts.append(tutorial_context_for(query))
            except Exception:
                pass  # retrieval failure is non-fatal
        context_parts.append(format_feature_tree_context(feature_tree))
        dynamic_context = "\n\n".join(part for part in context_parts if part)

        messages = [_system_message(static_prompt, dynamic_context, cache_static_prompt)]
        messages += trim_history(history)

        # The render rides along with this one request and is never written back
        # to state — agent/vision.py explains why that is load-bearing.
        render = _render_awaiting_review(history) if send_renders else None
        if render:
            messages.append(render_review_message(render))

        response = llm.invoke(messages)

        # Auto-save a session summary when the agent produces a terminal answer
        # (no tool calls) and real work was done (feature_tree is non-empty).
        if memory_store is not None:
            tool_calls = getattr(response, "tool_calls", []) or []
            if not tool_calls and feature_tree and isinstance(response.content, str):
                _maybe_save_session_summary(memory_store, state, response.content, thread_id)

        updates = {
            "messages": [response],
            "iteration": steps_since_last_human(history) + 1,
            "turn_index": state.get("turn_index", 0) + 1,
        }
        if render:
            updates["render_reviews"] = state.get("render_reviews", 0) + 1
        return updates

    def run_tools(state: AgentState, config: RunnableConfig) -> dict:
        """Execute safe tool calls and capture screenshots into state."""
        thread_id = _thread_id(config)
        turn_index = state.get("turn_index", 0)
        tool_calls = state["messages"][-1].tool_calls

        _audit_started(audit_store, thread_id, turn_index, tool_calls)
        result = _with_screenshot(tool_node.invoke(state))
        _audit_completed(audit_store, thread_id, turn_index, result.get("messages", []))
        return result

    def confirm_and_run(state: AgentState, config: RunnableConfig) -> dict:
        """
        For destructive tool calls: pause via interrupt() until the caller resumes
        with Command(resume=<answer>), then run or cancel all pending tool calls.
        The node re-runs from the top on resume, so nothing before interrupt()
        may have side effects. confirmation_requested is logged via record_once(),
        which durably dedupes by (thread_id, turn_index, tool_call_id, event_type)
        so the top-of-function replay on resume never double-logs it.
        """
        thread_id = _thread_id(config)
        turn_index = state.get("turn_index", 0)
        tool_calls = state["messages"][-1].tool_calls

        # Find the first destructive call to build the confirmation prompt
        destructive_tc = next(
            tc for tc in tool_calls if is_destructive(tc["name"], tc["args"])
        )
        prompt = confirmation_message(destructive_tc["name"], destructive_tc["args"])

        _audit(
            audit_store, AuditEventType.CONFIRMATION_REQUESTED, thread_id, turn_index, once=True,
            tool_call_id=destructive_tc["id"], tool_name=destructive_tc["name"],
            payload={"args": destructive_tc["args"], "prompt": prompt},
        )

        user_response = interrupt({"question": prompt})
        confirmed = str(user_response).strip().lower() in ("yes", "y")

        _audit(
            audit_store, AuditEventType.CONFIRMATION_RESOLVED, thread_id, turn_index,
            tool_call_id=destructive_tc["id"], tool_name=destructive_tc["name"],
            payload={
                "response": str(user_response),
                "confirmed": confirmed,
                "batch_tool_call_ids": [tc["id"] for tc in tool_calls],
            },
        )

        if confirmed:
            _audit_started(audit_store, thread_id, turn_index, tool_calls)
            result = _with_screenshot(tool_node.invoke(state))
            _audit_completed(audit_store, thread_id, turn_index, result.get("messages", []))
            return result
        return {"messages": _skipped_tool_results(tool_calls, "Action cancelled by user.")}

    def halt(state: AgentState, config: RunnableConfig) -> dict:
        """Step limit reached: answer the pending tool calls and tell the user."""
        thread_id = _thread_id(config)
        turn_index = state.get("turn_index", 0)
        tool_calls = state["messages"][-1].tool_calls

        _audit(
            audit_store, AuditEventType.STEP_LIMIT_HALT, thread_id, turn_index,
            payload={
                "max_iterations": MAX_ITERATIONS,
                "skipped_tool_calls": [{"name": tc["name"], "id": tc["id"]} for tc in tool_calls],
            },
        )

        skipped = _skipped_tool_results(
            tool_calls, f"Not executed: step limit ({MAX_ITERATIONS}) reached."
        )
        notice = AIMessage(
            content=f"I stopped after {MAX_ITERATIONS} steps without finishing. "
                    "Tell me how you'd like to continue."
        )
        return {"messages": [*skipped, notice]}

    def post_tool(state: AgentState) -> dict:
        """
        Runs after every tool call batch.
        If the batch ran execute_script, diffs the FreeCAD document against the
        feature tree: new or re-created objects get fresh entries, and entries
        for deleted objects are marked invalid.
        """
        batch = _current_tool_batch(state.get("messages", []))
        had_execute = any(
            isinstance(m, ToolMessage) and m.name == "execute_script" for m in batch
        )
        if not had_execute:
            return {}

        try:
            current_objects = get_client(config).list_objects()
        except Exception:
            return {}

        feature_tree: list[dict] = state.get("feature_tree") or []
        valid_names = {e["name"] for e in feature_tree if e.get("valid", True)}
        current_names = {o["name"] for o in current_objects}
        turn = state.get("turn_index", 0)

        created = [
            make_feature_entry(
                name=o["name"],
                type_id=o["type"],
                label=o["label"],
                operation_summary=f"Created {o['label']} [{o['type']}]",
                turn_index=turn,
            )
            for o in current_objects
            if o["name"] not in valid_names
        ]
        deleted = [
            {**e, "valid": False}
            for e in feature_tree
            if e.get("valid", True) and e["name"] not in current_names
        ]

        updates = created + deleted
        return {"feature_tree": updates} if updates else {}

    # -----------------------------------------------------------------------
    # Routing
    # -----------------------------------------------------------------------

    def route_after_reason(state: AgentState) -> str:
        tool_calls = getattr(state["messages"][-1], "tool_calls", None)

        if not tool_calls:
            return END

        if state.get("iteration", 0) >= MAX_ITERATIONS:
            return "halt"

        if any(is_destructive(tc["name"], tc["args"]) for tc in tool_calls):
            return "confirm_and_run"

        return "run_tools"

    # -----------------------------------------------------------------------
    # Graph assembly
    # -----------------------------------------------------------------------

    g = StateGraph(AgentState)
    g.add_node("reason", reason)
    g.add_node("run_tools", run_tools)
    g.add_node("confirm_and_run", confirm_and_run)
    g.add_node("halt", halt)
    g.add_node("post_tool", post_tool)

    g.add_edge(START, "reason")
    g.add_conditional_edges(
        "reason",
        route_after_reason,
        {"run_tools": "run_tools", "confirm_and_run": "confirm_and_run", "halt": "halt", END: END},
    )
    g.add_edge("run_tools", "post_tool")
    g.add_edge("confirm_and_run", "post_tool")
    g.add_edge("post_tool", "reason")
    g.add_edge("halt", END)

    return g.compile(checkpointer=checkpointer or get_checkpointer())
