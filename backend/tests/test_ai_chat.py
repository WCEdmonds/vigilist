"""Unit tests for the AI Agent streaming tool loop, with a fake client."""

import asyncio
import json

from app.services import ai_chat
from app.services.ai_tools import ToolRun


class _Block:
    def __init__(self, type, id=None, name=None, input=None, text=None):
        self.type = type
        self.id = id
        self.name = name
        self.input = input or {}
        self.text = text


class _FinalMessage:
    def __init__(self, stop_reason, content):
        self.stop_reason = stop_reason
        self.content = content


class _FakeStream:
    """One streamed turn: yields text chunks, then a final message."""
    def __init__(self, texts, final):
        self._texts = texts
        self._final = final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def text_stream(self):
        async def gen():
            for t in self._texts:
                yield t
        return gen()

    async def get_final_message(self):
        return self._final


class _FakeMessages:
    def __init__(self, turns):
        self._turns = list(turns)
        self.calls = []

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return self._turns.pop(0)


class _FakeClient:
    def __init__(self, turns):
        self.messages = _FakeMessages(turns)


async def _collect(agen):
    out = []
    async for item in agen:
        out.append(item)
    return out


def _events(sse_strings):
    evts = []
    for s in sse_strings:
        assert s.startswith("data: ") and s.endswith("\n\n")
        evts.append(json.loads(s[len("data: "):].strip()))
    return evts


def _describe(name, tool_input):
    return f"calling {name}"


def test_plain_answer_no_tools():
    turn = _FakeStream(["Hello ", "world"], _FinalMessage("end_turn", [_Block("text", text="Hello world")]))
    client = _FakeClient([turn])

    async def run_tool(name, tool_input):
        raise AssertionError("should not be called")

    events = _events(asyncio.run(_collect(
        ai_chat.stream_chat_events(client, "sys", [{"role": "user", "content": "hi"}],
                                   _describe, run_tool, tools=[])
    )))
    types = [e["type"] for e in events]
    assert types == ["delta", "delta", "done"]


def test_one_tool_round_then_answer():
    turn1 = _FakeStream(
        ["Let me look. "],
        _FinalMessage("tool_use", [_Block("tool_use", id="t1", name="search_documents",
                                          input={"query": "x"})]),
    )
    turn2 = _FakeStream(["Found it."], _FinalMessage("end_turn", [_Block("text", text="Found it.")]))
    client = _FakeClient([turn1, turn2])

    async def run_tool(name, tool_input):
        assert name == "search_documents"
        return ToolRun(result='{"total": 3}', result_summary="3 documents found")

    events = _events(asyncio.run(_collect(
        ai_chat.stream_chat_events(client, "sys", [{"role": "user", "content": "find x"}],
                                   _describe, run_tool, tools=[{"name": "search_documents"}])
    )))
    types = [e["type"] for e in events]
    assert "tool_use" in types and "tool_result" in types
    assert types[-1] == "done"
    tr = next(e for e in events if e["type"] == "tool_result")
    assert tr["ok"] is True and tr["summary"] == "3 documents found"
    assert types.index("tool_use") < types.index("tool_result")
    tu = next(e for e in events if e["type"] == "tool_use")
    assert tu["name"] == "search_documents"
    assert tu["summary"] == "calling search_documents"


def test_max_rounds_terminates():
    # Every turn asks for a tool -> would loop forever without the cap.
    def make_tool_turn():
        return _FakeStream([], _FinalMessage("tool_use",
            [_Block("tool_use", id="t", name="search_documents", input={"query": "x"})]))
    # max_rounds turns that call tools + 1 final no-tool turn
    turns = [make_tool_turn() for _ in range(2)]
    turns.append(_FakeStream(["done"], _FinalMessage("end_turn", [_Block("text", text="done")])))
    client = _FakeClient(turns)

    async def run_tool(name, tool_input):
        return ToolRun(result="{}", result_summary="ok")

    events = _events(asyncio.run(_collect(
        ai_chat.stream_chat_events(client, "sys", [{"role": "user", "content": "x"}],
                                   _describe, run_tool, tools=[{"name": "search_documents"}],
                                   max_rounds=2)
    )))
    assert events[-1]["type"] == "done"
    # At the cap the tools stay declared (the history uses them) but can't be
    # called, and the model is told to answer.
    last = client.messages.calls[-1]
    assert "tool_choice" not in client.messages.calls[0]
    assert last["tools"] and last["tool_choice"] == {"type": "none"}
    content = last["messages"][-1]["content"]
    assert [b["type"] for b in content] == ["tool_result", "text"]


def _tool_turn(texts=()):
    return _FakeStream(list(texts), _FinalMessage("tool_use", [
        _Block("tool_use", id="t", name="search_documents", input={"query": "x"})]))


def _end(text="", stop="end_turn"):
    return _FakeStream([text] if text else [],
                       _FinalMessage(stop, [_Block("text", text=text)] if text else []))


class _Broken:
    """A stream that dies after some text."""
    def __init__(self, exc, text=""):
        self._exc, self._text = exc, text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def text_stream(self):
        async def gen():
            if self._text:
                yield self._text
            raise self._exc
        return gen()


def _run(turns, monkeypatch=None, **kw):
    if monkeypatch:
        monkeypatch.setattr(ai_chat, "_RETRY_DELAY_S", 0)
    client = _FakeClient(turns)

    async def run_tool(name, tool_input):
        return ToolRun(result="{}", result_summary="ok")

    events = _events(asyncio.run(_collect(ai_chat.stream_chat_events(
        client, "sys", [{"role": "user", "content": "x"}], _describe, run_tool,
        tools=[{"name": "search_documents"}], **kw))))
    return events, client


def _text(events):
    return "".join(e["text"] for e in events if e["type"] == "delta")


def test_a_turn_with_no_text_after_searching_is_asked_for_the_answer():
    events, client = _run([_tool_turn(["I'll search."]), _end(), _end("The answer.")])
    assert _text(events) == "I'll search.\n\nThe answer."
    assert events[-1]["type"] == "done"
    assert client.messages.calls[-1]["tool_choice"] == {"type": "none"}


def test_no_answer_at_all_is_an_error_not_done():
    events, client = _run([_tool_turn(["I'll search."]), _end(), _end()])
    assert events[-1]["type"] == "error" and "no answer" in events[-1]["message"]
    assert len(client.messages.calls) == 3


def test_a_stream_dropped_before_any_text_is_retried(monkeypatch):
    for text in ("", "\n"):
        events, _c = _run([_Broken(RuntimeError("overloaded"), text), _end("Whole.")],
                          monkeypatch)
        assert _text(events) == "Whole." and events[-1]["type"] == "done"


def test_a_stream_dropped_mid_answer_says_so_and_repeats_nothing(monkeypatch):
    for turn in (_Broken(RuntimeError("overloaded"), "Part"), _end("Part", stop=None)):
        events, client = _run([turn, _end("Whole.")], monkeypatch)
        assert _text(events) == "Part" and events[-1]["type"] == "error"
        assert len(client.messages.calls) == 1


def test_text_is_sent_while_the_model_is_still_writing():
    async def go():
        gate = asyncio.Event()

        class Slow(_FakeStream):
            @property
            def text_stream(self):
                async def gen():
                    yield "First"
                    await gate.wait()
                    yield " last"
                return gen()
        client = _FakeClient([Slow([], _FinalMessage("end_turn", []))])
        frames = ai_chat.stream_chat_events(
            client, "s", [{"role": "user", "content": "x"}], _describe, None, tools=[])
        first = await asyncio.wait_for(anext(frames), 1)  # the turn is still open
        gate.set()
        return [first] + [f async for f in frames]
    events = _events(asyncio.run(go()))
    assert [e.get("text") for e in events] == ["First", " last", None]


def test_an_error_retrying_cannot_fix_is_reported_at_once(monkeypatch):
    exc = RuntimeError("Your credit balance is too low")
    exc.status_code = 400
    events, client = _run([_Broken(exc)], monkeypatch)
    assert [e["type"] for e in events] == ["error"]
    assert "out of credit" in events[0]["message"] and len(client.messages.calls) == 1


def test_a_stream_that_closes_early_is_retried(monkeypatch):
    events, _c = _run([_end(stop=None), _end("Whole.")], monkeypatch)
    assert _text(events) == "Whole." and events[-1]["type"] == "done"


def test_account_limits_are_named():
    for status, msg, want in ((402, "billing_error", "out of credit"),
                              (400, "You have reached your specified API usage limits",
                               "spending limit")):
        exc = RuntimeError(msg)
        exc.status_code = status
        events, client = _run([_Broken(exc)])
        assert want in events[0]["message"] and len(client.messages.calls) == 1


def test_a_cut_off_or_declined_answer_says_so():
    for stop in ("refusal", "max_tokens"):
        events, _c = _run([_end("Part", stop=stop)])
        assert _text(events) == "Part" and events[-1]["type"] == "error"


def test_chat_system_prompt_includes_entity_cite_scheme():
    from app.services.ai import CHAT_SYSTEM_PROMPT
    assert "entity:" in CHAT_SYSTEM_PROMPT and "lookup_entity" in CHAT_SYSTEM_PROMPT
