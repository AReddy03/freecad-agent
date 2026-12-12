"""
Offline tests for agent/graph.py.

A scripted fake LLM and an in-memory fake FreeCAD stand in for the real
services, so these run without API keys or a FreeCAD instance.
"""

import base64
import itertools
import json
from pathlib import Path

import pytest
from langchain_core.documents import Document
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import Field

import agent.graph as graph_module
import agent.tools as tools_module
from agent.audit import AuditEventType, AuditStore
from agent.config import UserConfig
from agent.memory import MemoryStore, MemoryType
from agent.prompts import SYSTEM_PROMPT, VISION_RULE
from agent.skills import Skill

def _screenshot_b64() -> str:
    """A real PNG: agent/vision.py re-encodes the render, so a fake one would
    silently exercise the fallback path instead of the normal one."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (640, 480), (90, 110, 130)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


SCREENSHOT_B64 = _screenshot_b64()
_call_ids = itertools.count()


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class ScriptedLLM(GenericFakeChatModel):
    """Replies with pre-scripted AIMessages and records every prompt it receives."""

    prompts: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class FakeFreeCAD:
    """In-memory document that understands scripts like 'add Box' / 'del Box'."""

    def __init__(self):
        self.objects: dict[str, str] = {}
        self.list_calls = 0
        self.cleared = 0

    def execute_script(self, code: str) -> str:
        op, name = code.split()
        if op == "add":
            self.objects[name] = "Part::Box"
        else:
            self.objects.pop(name, None)
        return ""

    def list_objects(self) -> list[dict]:
        self.list_calls += 1
        return [{"name": n, "label": n.lower(), "type": t} for n, t in self.objects.items()]

    def get_screenshot_base64(self, direction: str = "iso") -> str:
        return SCREENSHOT_B64

    def clear_document(self) -> None:
        self.objects.clear()
        self.cleared += 1

    def save_document(self, path: str = "") -> str:
        return path


class CountingRetriever:
    def __init__(self):
        self.calls = 0

    def invoke(self, query: str) -> list[Document]:
        self.calls += 1
        return [Document(page_content="Pad the sketch.", metadata={"title": "Pads"})]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def freecad(monkeypatch):
    fake = FakeFreeCAD()
    monkeypatch.setattr(tools_module, "get_client", lambda config: fake)
    monkeypatch.setattr(graph_module, "get_client", lambda config: fake)
    return fake


def ai_tool(name: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{next(_call_ids)}"}])


def make_graph(monkeypatch, replies, provider="openai", model="test", **kwargs):
    llm = ScriptedLLM(messages=iter(replies))
    monkeypatch.setattr(graph_module, "get_llm", lambda config: llm)
    config = UserConfig(provider=provider, model=model, api_key="test")
    graph = graph_module.build_graph(config, checkpointer=InMemorySaver(), **kwargs)
    return graph, llm


def image_blocks(messages) -> list[dict]:
    """Every image content block across a list of messages."""
    return [
        block
        for m in messages
        if isinstance(getattr(m, "content", None), list)
        for block in m.content
        if isinstance(block, dict) and block.get("type") in ("image", "image_url")
    ]


def thread(name: str = "t") -> dict:
    return {"configurable": {"thread_id": name}}


def ask(graph, text: str, cfg: dict) -> dict:
    return graph.invoke({"messages": [HumanMessage(text)]}, cfg)


def assert_tool_calls_answered(messages) -> None:
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    for m in messages:
        if isinstance(m, AIMessage):
            for tc in m.tool_calls:
                assert tc["id"] in answered, f"tool call {tc['name']} has no result"


# ---------------------------------------------------------------------------
# Screenshots and visual feedback
# ---------------------------------------------------------------------------

def test_the_render_is_shown_to_the_model_and_the_raw_png_is_not(monkeypatch, freecad):
    """The default: the render reaches the model as an image, once."""
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("get_screenshot"), ai_tool("list_objects"), AIMessage("done")],
    )
    state = ask(graph, "show me", thread())

    # The step straight after the screenshot gets the render, last in the request.
    review = llm.prompts[1][-1]
    assert isinstance(review, HumanMessage)
    assert len(image_blocks([review])) == 1
    assert "inspect it" in review.content[0]["text"].lower()

    # The PNG itself never becomes message content: it is re-encoded for the
    # request and stays an artifact everywhere else.
    tool_msg = next(m for m in state["messages"] if isinstance(m, ToolMessage))
    assert SCREENSHOT_B64 not in str(tool_msg.content)
    assert all(SCREENSHOT_B64 not in str(m.content) for m in llm.prompts[1])

    # The next step does not get it: the injection is per-request, not persisted.
    assert not image_blocks(llm.prompts[2])
    assert not image_blocks(state["messages"])
    assert state["render_reviews"] == 1


def test_the_ui_still_gets_the_untouched_png(monkeypatch, freecad):
    graph, _ = make_graph(monkeypatch, [ai_tool("get_screenshot"), AIMessage("done")])
    state = ask(graph, "show me", thread())
    assert state["last_screenshot"] == SCREENSHOT_B64


def test_send_renders_false_restores_the_blind_agent(monkeypatch, freecad):
    """The ablation arm the performance harness measures against."""
    graph, llm = make_graph(
        monkeypatch, [ai_tool("get_screenshot"), AIMessage("done")], send_renders=False
    )
    state = ask(graph, "show me", thread())

    assert not image_blocks(llm.prompts[1])
    assert state["last_screenshot"] == SCREENSHOT_B64   # the UI is unaffected
    assert state.get("render_reviews", 0) == 0


def test_a_text_only_model_opts_itself_out(monkeypatch, freecad):
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("get_screenshot"), AIMessage("done")],
        provider="ollama", model="llama3.2",
    )
    state = ask(graph, "show me", thread())

    assert not image_blocks(llm.prompts[1])
    assert state["last_screenshot"] == SCREENSHOT_B64   # the UI still gets it


def test_a_vision_capable_ollama_model_opts_itself_in(monkeypatch, freecad):
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("get_screenshot"), AIMessage("done")],
        provider="ollama", model="llama3.2-vision",
    )
    ask(graph, "show me", thread())
    assert len(image_blocks(llm.prompts[1])) == 1


def test_a_failed_render_is_never_shown(monkeypatch, freecad):
    def boom(self, direction="iso"):
        raise RuntimeError("no 3D view")

    monkeypatch.setattr(FakeFreeCAD, "get_screenshot_base64", boom)
    graph, llm = make_graph(monkeypatch, [ai_tool("get_screenshot"), AIMessage("sorry")])
    state = ask(graph, "show me", thread())

    assert state.get("last_screenshot") is None
    assert not image_blocks(llm.prompts[1])
    assert state.get("render_reviews", 0) == 0


def test_a_stale_render_is_not_resent_on_a_later_turn(monkeypatch, freecad):
    graph, llm = make_graph(
        monkeypatch,
        [
            ai_tool("get_screenshot"), AIMessage("done"),
            ai_tool("list_objects"), AIMessage("still done"),
        ],
    )
    cfg = thread()
    ask(graph, "show me", cfg)
    state = ask(graph, "what is in the document?", cfg)

    assert state["last_screenshot"] == SCREENSHOT_B64   # still there for the UI
    assert len(image_blocks(llm.prompts[1])) == 1       # turn 1, after the screenshot
    assert not image_blocks(llm.prompts[3])             # turn 2, no new render
    assert state["render_reviews"] == 1


def test_a_declined_batch_does_not_re_show_the_previous_render(monkeypatch, freecad):
    """
    A cancelled confirmation still answers every tool call, get_screenshot
    included. That answer carries no artifact, so nothing may be injected —
    otherwise the model is shown the pre-clear viewport as if it were current.
    """
    risky = AIMessage(content="", tool_calls=[
        {"name": "clear_document", "args": {}, "id": "call_clear"},
        {"name": "get_screenshot", "args": {}, "id": "call_shot"},
    ])
    graph, llm = make_graph(
        monkeypatch,
        [
            ai_tool("get_screenshot"), AIMessage("here it is"),   # turn 1
            risky, AIMessage("left it alone"),                    # turn 2
        ],
    )
    cfg = thread()
    ask(graph, "show me", cfg)                       # turn 1 captures a render
    graph.invoke({"messages": [HumanMessage("wipe it")]}, cfg)    # pauses on confirm
    state = graph.invoke(Command(resume="no"), cfg)

    assert freecad.cleared == 0
    assert state["last_screenshot"] == SCREENSHOT_B64    # still in state for the UI
    assert len(image_blocks(llm.prompts[1])) == 1        # turn 1 saw its own render
    assert not image_blocks(llm.prompts[-1])             # the declined batch showed none
    assert state["render_reviews"] == 1
    assert_tool_calls_answered(state["messages"])


def test_the_vision_rule_is_in_the_prompt_unless_the_model_is_blind(monkeypatch, freecad):
    seeing, llm_seeing = make_graph(monkeypatch, [AIMessage("hi")])
    ask(seeing, "hello", thread())
    assert "## Visual verification" in llm_seeing.prompts[0][0].content

    blind, llm_blind = make_graph(
        monkeypatch, [AIMessage("hi")], provider="ollama", model="llama3.2"
    )
    ask(blind, "hello", thread())
    assert "## Visual verification" not in llm_blind.prompts[0][0].content


def test_screenshot_tool_description_tracks_whether_renders_are_sent():
    from agent.tools import VISION_SCREENSHOT_DESCRIPTION, make_freecad_tools

    def description(**kwargs) -> str:
        config = UserConfig(provider="openai", model="gpt-4o", api_key="k")
        tools = {t.name: t for t in make_freecad_tools(config, **kwargs)}
        return tools["get_screenshot"].description

    assert description() == VISION_SCREENSHOT_DESCRIPTION    # the default
    assert "not to you" in description(send_renders=False)


# ---------------------------------------------------------------------------
# Confirmation flow
# ---------------------------------------------------------------------------

def test_destructive_call_pauses_until_confirmed(monkeypatch, freecad):
    freecad.objects["Box"] = "Part::Box"
    graph, _ = make_graph(monkeypatch, [ai_tool("clear_document"), AIMessage("cleared")])
    cfg = thread()

    events = list(graph.stream({"messages": [HumanMessage("clear it")]}, cfg, stream_mode="updates"))
    interrupts = [e["__interrupt__"] for e in events if "__interrupt__" in e]
    assert interrupts, "stream should surface the confirmation as an __interrupt__ event"
    assert "all objects" in interrupts[0][0].value["question"]
    assert freecad.cleared == 0
    assert graph.get_state(cfg).next == ("confirm_and_run",)

    state = graph.invoke(Command(resume="yes"), cfg)
    assert freecad.cleared == 1
    assert state["messages"][-1].content == "cleared"
    assert_tool_calls_answered(state["messages"])


def test_declined_confirmation_answers_every_tool_call(monkeypatch, freecad):
    graph, _ = make_graph(monkeypatch, [ai_tool("clear_document"), AIMessage("left it alone")])
    cfg = thread()

    ask(graph, "clear it", cfg)  # pauses at the confirmation
    state = graph.invoke(Command(resume="no"), cfg)

    assert freecad.cleared == 0
    assert any(
        isinstance(m, ToolMessage) and m.content == "Action cancelled by user."
        for m in state["messages"]
    )
    assert state["messages"][-1].content == "left it alone"
    assert_tool_calls_answered(state["messages"])


# ---------------------------------------------------------------------------
# Step limit
# ---------------------------------------------------------------------------

def test_step_limit_halts_cleanly_and_resets_per_message(monkeypatch, freecad):
    monkeypatch.setattr(graph_module, "MAX_ITERATIONS", 2)
    graph, _ = make_graph(monkeypatch, [
        ai_tool("list_objects"), ai_tool("list_objects"),  # turn 1: 2nd step hits the limit
        ai_tool("list_objects"), AIMessage("all good"),    # turn 2: fresh budget
    ])
    cfg = thread()

    state = ask(graph, "loop forever", cfg)
    assert "stopped after 2 steps" in state["messages"][-1].content
    assert_tool_calls_answered(state["messages"])

    state = ask(graph, "try again", cfg)
    assert state["messages"][-1].content == "all good"
    assert state["iteration"] == 2


# ---------------------------------------------------------------------------
# Feature tree
# ---------------------------------------------------------------------------

def test_feature_tree_tracks_deletes_and_recreation(monkeypatch, freecad):
    graph, _ = make_graph(monkeypatch, [
        ai_tool("execute_script", code="add Box"),
        ai_tool("execute_script", code="add Cyl"),
        ai_tool("execute_script", code="del Box"),
        AIMessage("done"),
        ai_tool("execute_script", code="add Box"),
        AIMessage("done again"),
    ])
    cfg = thread()

    state = ask(graph, "build", cfg)
    assert {e["name"]: e["valid"] for e in state["feature_tree"]} == {"Box": False, "Cyl": True}

    state = ask(graph, "bring the box back", cfg)
    assert {e["name"]: e["valid"] for e in state["feature_tree"]} == {"Box": True, "Cyl": True}
    assert len(state["feature_tree"]) == 2


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------

def test_tool_calls_are_audited(monkeypatch, freecad, tmp_path):
    audit_store = AuditStore(db_path=tmp_path / "audit.db")
    graph, _ = make_graph(
        monkeypatch,
        [ai_tool("execute_script", code="add Box"), AIMessage("done")],
        audit_store=audit_store,
    )
    ask(graph, "build a box", thread())

    started = audit_store.get_events(event_type=AuditEventType.TOOL_CALL_STARTED)
    completed = audit_store.get_events(event_type=AuditEventType.TOOL_CALL_COMPLETED)
    assert len(started) == 1
    assert len(completed) == 1
    assert started[0]["tool_name"] == "execute_script"
    assert started[0]["tool_call_id"] == completed[0]["tool_call_id"]
    assert started[0]["thread_id"] == "t"


def test_confirmation_flow_is_audited_without_duplication(monkeypatch, freecad, tmp_path):
    audit_store = AuditStore(db_path=tmp_path / "audit.db")
    graph, _ = make_graph(
        monkeypatch,
        [ai_tool("clear_document"), AIMessage("cleared")],
        audit_store=audit_store,
    )
    cfg = thread()

    list(graph.stream({"messages": [HumanMessage("clear it")]}, cfg, stream_mode="updates"))
    requested = audit_store.get_events(event_type=AuditEventType.CONFIRMATION_REQUESTED)
    assert len(requested) == 1, "confirmation_requested should be logged once before interrupt()"

    graph.invoke(Command(resume="yes"), cfg)

    requested_after = audit_store.get_events(event_type=AuditEventType.CONFIRMATION_REQUESTED)
    assert len(requested_after) == 1, (
        "the interrupt()-triggered replay of confirm_and_run must not duplicate "
        "confirmation_requested"
    )

    resolved = audit_store.get_events(event_type=AuditEventType.CONFIRMATION_RESOLVED)
    assert len(resolved) == 1
    assert resolved[0]["payload"]["confirmed"] is True

    completed = audit_store.get_events(event_type=AuditEventType.TOOL_CALL_COMPLETED)
    assert any(e["tool_name"] == "clear_document" for e in completed)


def test_declined_confirmation_is_audited(monkeypatch, freecad, tmp_path):
    audit_store = AuditStore(db_path=tmp_path / "audit.db")
    graph, _ = make_graph(
        monkeypatch,
        [ai_tool("clear_document"), AIMessage("left it alone")],
        audit_store=audit_store,
    )
    cfg = thread()

    ask(graph, "clear it", cfg)
    graph.invoke(Command(resume="no"), cfg)

    resolved = audit_store.get_events(event_type=AuditEventType.CONFIRMATION_RESOLVED)
    assert len(resolved) == 1
    assert resolved[0]["payload"]["confirmed"] is False

    started = audit_store.get_events(event_type=AuditEventType.TOOL_CALL_STARTED)
    assert not any(e["tool_name"] == "clear_document" for e in started)


def test_step_limit_halt_is_audited(monkeypatch, freecad, tmp_path):
    monkeypatch.setattr(graph_module, "MAX_ITERATIONS", 2)
    audit_store = AuditStore(db_path=tmp_path / "audit.db")
    graph, _ = make_graph(
        monkeypatch,
        [ai_tool("list_objects"), ai_tool("list_objects")],
        audit_store=audit_store,
    )
    ask(graph, "loop forever", thread())

    halts = audit_store.get_events(event_type=AuditEventType.STEP_LIMIT_HALT)
    assert len(halts) == 1
    assert halts[0]["payload"]["max_iterations"] == 2
    assert halts[0]["payload"]["skipped_tool_calls"]


def test_chain_valid_after_full_graph_run(monkeypatch, freecad, tmp_path):
    audit_store = AuditStore(db_path=tmp_path / "audit.db")
    graph, _ = make_graph(
        monkeypatch,
        [
            ai_tool("execute_script", code="add Box"),
            ai_tool("get_screenshot"),
            AIMessage("first turn done"),
            ai_tool("clear_document"),
            AIMessage("cleared"),
        ],
        audit_store=audit_store,
    )
    cfg = thread()

    ask(graph, "build a box and screenshot it", cfg)
    ask(graph, "clear it", cfg)
    graph.invoke(Command(resume="yes"), cfg)

    result = audit_store.verify_chain()
    assert result.valid is True
    assert result.checked > 0


def test_audit_store_none_is_a_no_op(monkeypatch, freecad):
    graph, _ = make_graph(monkeypatch, [ai_tool("execute_script", code="add Box"), AIMessage("done")])
    state = ask(graph, "build", thread())
    assert state["messages"][-1].content == "done"


def test_post_tool_only_lists_objects_after_execute_script(monkeypatch, freecad):
    graph, _ = make_graph(monkeypatch, [
        ai_tool("execute_script", code="add Box"),
        ai_tool("get_screenshot"),
        AIMessage("done"),
    ])
    ask(graph, "build", thread())
    assert freecad.list_calls == 1


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

def test_tutorial_retrieval_runs_once_per_user_message(monkeypatch, freecad):
    retriever = CountingRetriever()
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("list_objects"), ai_tool("list_objects"), AIMessage("done")],
        tutorial_retriever=retriever,
    )
    ask(graph, "make a pad", thread())

    assert len(llm.prompts) == 3
    assert retriever.calls == 1
    assert all("Pad the sketch." in str(prompt[0].content) for prompt in llm.prompts)


def test_anthropic_system_prompt_has_cache_breakpoint(monkeypatch, freecad):
    graph, llm = make_graph(monkeypatch, [AIMessage("hi")], provider="anthropic")
    ask(graph, "hello", thread())

    static, dynamic = llm.prompts[0][0].content
    assert static["cache_control"] == {"type": "ephemeral"}
    # The vision rule is static per graph, so it belongs inside the cached block.
    assert static["text"] == f"{SYSTEM_PROMPT}\n\n{VISION_RULE}"
    assert "Current document state" in dynamic["text"]


class FakeSkills:
    def __init__(self):
        self.match_calls = 0

    def list_all(self) -> list[dict]:
        return [{"name": "sketching", "description": "Sketch constraints guidance. Details."}]

    def match_skills(self, query: str, top_k: int = 2) -> list[Skill]:
        self.match_calls += 1
        return [Skill(name="sketching", description="", content="Fully constrain every sketch.", path=Path("SKILL.md"))]

    def skill_names(self) -> list[str]:
        return ["sketching"]


def test_skills_index_is_static_and_matched_skills_are_computed_once(monkeypatch, freecad):
    skills = FakeSkills()
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("list_objects"), ai_tool("list_objects"), AIMessage("done")],
        provider="anthropic",
        skills_registry=skills,
    )
    ask(graph, "sketch a bracket", thread())

    static, dynamic = llm.prompts[0][0].content
    assert static["text"].startswith(SYSTEM_PROMPT)
    assert "`sketching`" in static["text"]          # index sits in the cached block
    assert "Fully constrain every sketch." in dynamic["text"]
    assert skills.match_calls == 1                  # 3 reason steps, 1 match


def test_memory_is_injected_and_session_summary_saved(monkeypatch, freecad, tmp_path):
    store = MemoryStore(db_path=tmp_path / "memory.db")
    store.save("User prefers millimetres", MemoryType.PREFERENCE)
    monkeypatch.setattr(graph_module, "_saved_summaries", set())
    graph, llm = make_graph(
        monkeypatch,
        [ai_tool("execute_script", code="add Box"), AIMessage("Built a box.")],
        memory_store=store,
    )
    ask(graph, "build a box", thread())

    assert "User prefers millimetres" in llm.prompts[0][0].content
    summaries = store.get_session_summaries()
    assert len(summaries) == 1
    assert "build a box" in summaries[0]["content"]


def test_session_summaries_are_deduplicated_per_thread(monkeypatch, freecad, tmp_path):
    store = MemoryStore(db_path=tmp_path / "memory.db")
    monkeypatch.setattr(graph_module, "_saved_summaries", set())
    graph, _ = make_graph(
        monkeypatch,
        [
            ai_tool("execute_script", code="add Box"), AIMessage("Built a box."),
            ai_tool("execute_script", code="add Cyl"), AIMessage("Built a cylinder."),
        ],
        memory_store=store,
    )

    # Two sessions whose terminal answers land on the same turn_index
    ask(graph, "build a box", thread("session-a"))
    ask(graph, "build a cylinder", thread("session-b"))

    summaries = store.get_session_summaries()
    assert len(summaries) == 2
    assert {json.loads(s["metadata"])["session_id"] for s in summaries} == {"session-a", "session-b"}


def test_other_providers_get_plain_system_prompt(monkeypatch, freecad):
    graph, llm = make_graph(monkeypatch, [AIMessage("hi")], provider="openai")
    ask(graph, "hello", thread())

    content = llm.prompts[0][0].content
    assert isinstance(content, str)
    assert content.startswith(SYSTEM_PROMPT)
    assert "Current document state" in content
