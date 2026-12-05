"""Request routing, plan validation and legacy tool result adapters for v3."""
import json
import re
from dataclasses import dataclass


def immediate_command(text):
    phrase = " ".join(text.casefold().strip().rstrip(".!").split())
    media = {"next track": "media_next_track", "previous track": "media_previous_track",
             "toggle playback": "media_play_pause", "toggle play/pause": "media_play_pause"}
    if phrase in media:
        name, args = media[phrase], {}
    elif phrase in {"volume up", "volume down"}:
        name = "volume_control"
        args = {"action": phrase.split()[1]}
    else:
        timer = re.fullmatch(r"set (?:a )?timer (?:for )?([1-9][0-9]{0,3}) (seconds?|minutes?)", phrase)
        if not timer:
            return None
        name = "set_timer"
        args = {timer[2].rstrip("s") + "s": int(timer[1])}
    return {"route": "single", "task": text, "tool": name, "args": args}


class PlanTooLong(ValueError):
    pass


def validate_plan(raw, routes, direct_tools, limit):
    # Providers sometimes surround the single JSON document with prose or a code fence.
    start = re.search(r"[\[{]", raw)
    end = max(raw.rfind("]"), raw.rfind("}"))
    if start is None or end < start.start():
        raise ValueError("Expected a JSON plan.")
    steps = json.loads(raw[start.start():end + 1])
    if isinstance(steps, dict):
        steps = steps.get("steps", steps.get("plan"))
    if not isinstance(steps, list) or not steps:
        raise ValueError("Expected a nonempty array of steps.")
    plan = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Expected a route and task for each step.")
        route, task = step.get("route"), step.get("task")
        if not isinstance(route, str) or route not in routes or not isinstance(task, str):
            raise ValueError("Each step needs a known route and a text task.")
        if route != "chat" and not task.strip():
            raise ValueError("An action step needs a task.")
        entry = {"route": route, "task": task}
        # Direct dispatch is an optimization. If its hint is unusable, the
        # existing executor still has the full task and the route's tool registry.
        name, args = step.get("tool"), step.get("args")
        if route == "single" and isinstance(name, str) and name in direct_tools and isinstance(args, dict):
            schema = direct_tools[name].get_input_schema()
            if args.keys() <= schema.model_fields.keys():
                try:
                    schema.model_validate(args, strict=True)
                except ValueError:
                    pass
                else:
                    entry.update(tool=name, args=args)
        plan.append(entry)
    if len(steps) > limit:
        tasks = " / ".join(s["task"] or "chat" for s in steps)
        raise PlanTooLong(f"This plan exceeds the {limit}-step limit. All steps are pending: {tasks}")
    return plan


@dataclass(frozen=True)
class ToolOutcome:
    status: str
    text: str


def tool_outcome(name, raw):
    if name == "research" and isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return ToolOutcome("unknown", "Research returned an unreadable result.")
    if isinstance(raw, dict):
        if raw.get("error"):
            return ToolOutcome("failed", str(raw["error"]))
        status = raw.get("status")
        if status == "needs_input":
            return ToolOutcome(status, raw.get("question") or raw.get("summary") or "More input is needed.")
        if status in {"failed", "aborted", "unknown"}:
            return ToolOutcome(status, raw.get("summary") or f"{name}: {status}")
        if status not in (None, "success", "succeeded") or (name == "computer_agent" and not status):
            return ToolOutcome("unknown", f"Could not verify the result of {name}.")
        return ToolOutcome("succeeded", json.dumps(raw, ensure_ascii=False, default=str))
    if raw is False:
        return ToolOutcome("failed", f"{name} reported failure.")
    if name in {"telegram_message_user", "whatsapp_send_message", "discord_send_message"}:
        return ToolOutcome("unknown", "The desktop send was attempted. Delivery is unconfirmed. Check the conversation before retrying.")
    if raw is None or not str(raw).strip():
        return ToolOutcome("unknown", f"{name} returned no confirmation.")
    text = str(raw)
    if text.startswith("Outcome unknown:"):
        return ToolOutcome("unknown", text)
    if re.match(r"^(?:error\b|(?:[\w -]+ )?(?:error|failed):|refused:|not (?:a file|a folder|found|scheduled)\b|"
                r"could not find\b|invalid (?:time|action)\b|unknown volume action:|no shortcut found\b|"
                r"please provide a valid time|i can't schedule\b|no upcoming event found matching|search query is empty)", text, re.I):
        return ToolOutcome("failed", text)
    return ToolOutcome("succeeded", text)
