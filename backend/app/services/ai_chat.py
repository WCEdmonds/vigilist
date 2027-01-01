"""The AI Agent streaming tool loop: model <-> tools, serialized to SSE.

Provider-agnostic and dependency-injected so it can be tested with a fake
client and fake tool runner (no network, no database).
"""

import asyncio
import json
import logging

from app.services.ai import CHAT_MODEL

logger = logging.getLogger(__name__)

# Broad questions (a privilege sweep, a deposition outline) take many searches.
MAX_TOOL_ROUNDS = 20

# Tries per model call, while the turn has shown no text yet.
_ATTEMPTS = 3
_RETRY_DELAY_S = 2.0
# Errors another try can't fix: bad request (incl. no credit), auth, size.
_NO_RETRY = {400, 401, 402, 403, 404, 413}

_ANSWER_NOW = (
    "Stop searching and answer my question now, from what you have already "
    "found. Say briefly what you did not get to check."
)

# max_tokens bounds thinking AND response text together, so it needs real
# headroom now that thinking is on. At 4096 the model spent the budget
# reasoning and the answer was cut off mid-sentence. Nothing is billed for
# headroom the model doesn't use.
_MAX_TOKENS = 32000

# Omitting `thinking` on Opus 4.8 means thinking is OFF — and with it off the
# model writes its reasoning into the visible response, which is how chain of
# thought was reaching users. Adaptive thinking moves that reasoning into
# thinking blocks, which `stream.text_stream` does not yield.
_THINKING = {"type": "adaptive"}


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


async def _model_turn(client, **params):
    """One model turn: yields ("text", str) as the model writes, then
    ("final", message). Failures that can pass (overload, a dropped stream) are
    retried, but only while the turn has shown no text, so nothing repeats."""
    for attempt in range(1, _ATTEMPTS + 1):
        pending = ""  # leading whitespace, held until there is real text
        shown = False
        try:
            async with client.messages.stream(**params) as stream:
                async for text in stream.text_stream:
                    pending += text
                    if shown or pending.strip():
                        shown = True
                        yield "text", pending
                        pending = ""
                final = await stream.get_final_message()
            if final.stop_reason is None:  # closed early; the SDK doesn't raise
                raise RuntimeError("AI stream ended before the turn finished")
        except Exception as e:
            if (shown or attempt == _ATTEMPTS
                    or getattr(e, "status_code", None) in _NO_RETRY):
                raise
            logger.warning("AI chat stream failed, retrying", exc_info=True)
            await asyncio.sleep(_RETRY_DELAY_S * attempt)
        else:
            yield "final", final
            return


def _failure_message(e: Exception) -> str:
    status = getattr(e, "status_code", None)
    text = str(e).lower()
    if status == 402 or "credit balance" in text:
        return "The AI account is out of credit, so the question wasn't answered."
    if "usage limits" in text:
        return "The AI account has reached its spending limit, so the question wasn't answered."
    if status == 429:
        return "The AI service is at its usage limit. Wait a minute and ask again."
    if status in (401, 403):
        return "The AI service rejected Vigilist's API key."
    return "The AI service failed before finishing the answer. Please ask again."


_CUT_SHORT = {
    "refusal": "The AI declined to answer this question. Try rephrasing it.",
    "max_tokens": "The answer was cut off at the length limit. Try a narrower question.",
    "model_context_window_exceeded":
        "The search found too much text to answer at once. Try a narrower question.",
}


async def stream_chat_events(
    client, system, messages, describe_call, run_tool,
    *, tools, model=CHAT_MODEL, max_rounds=MAX_TOOL_ROUNDS,
):
    """Drive the tool loop, yielding SSE frame strings. Ends with "done" only
    after an answer; otherwise with an "error" saying why there is none.

    - describe_call(name, input) -> str : human phrase shown before a tool runs.
    - run_tool(name, input) -> ToolRun  : awaitable that executes the tool.
    """
    convo = list(messages)
    wrote = False       # some text already sent
    answer_now = False  # no more tools: this turn must be the answer

    for round_no in range(max_rounds + 1):
        answer_now = answer_now or round_no == max_rounds
        params = dict(model=model, max_tokens=_MAX_TOKENS, system=system,
                      thinking=_THINKING, tools=tools, messages=convo)
        if answer_now:
            # The tools stay declared (the history uses them) but can't be called.
            if tools:
                params["tool_choice"] = {"type": "none"}
            last = convo[-1]
            content = last["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            params["messages"] = convo[:-1] + [
                {**last, "content": [*content, {"type": "text", "text": _ANSWER_NOW}]}]
        has_text = False
        final = None
        try:
            async for kind, value in _model_turn(client, **params):
                if kind == "final":
                    final = value
                    continue
                if wrote and not has_text:  # a new paragraph after the last turn's note
                    yield _sse({"type": "delta", "text": "\n\n"})
                has_text = wrote = True
                yield _sse({"type": "delta", "text": value})
        except Exception as e:
            logger.warning("AI chat stream failed", exc_info=True)
            yield _sse({"type": "error", "message": _failure_message(e)})
            return

        calls = [b for b in final.content if getattr(b, "type", None) == "tool_use"]
        if final.stop_reason == "tool_use" and calls and not answer_now:
            convo.append({"role": "assistant", "content": final.content})
            tool_results = []
            for block in calls:
                yield _sse({"type": "tool_use", "name": block.name,
                            "summary": describe_call(block.name, block.input)})
                run = await run_tool(block.name, block.input)
                yield _sse({"type": "tool_result", "name": block.name,
                            "ok": run.ok, "summary": run.result_summary})
                tool_results.append({
                    "type": "tool_result", "tool_use_id": block.id, "content": run.result,
                })
            convo.append({"role": "user", "content": tool_results})
            continue

        if final.stop_reason in _CUT_SHORT:
            yield _sse({"type": "error", "message": _CUT_SHORT[final.stop_reason]})
            return
        if has_text:
            yield _sse({"type": "done"})
            return
        if answer_now:
            break
        # Ended with no text: the notes before its searches aren't an answer.
        logger.warning("AI chat turn ended empty (%s); asking for the answer",
                       final.stop_reason)
        answer_now = True

    yield _sse({"type": "error",
                "message": "The AI finished searching but wrote no answer. Please ask again."})
