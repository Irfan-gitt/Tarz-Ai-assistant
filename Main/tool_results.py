"""Normalize the different return formats of TARZ tools before reporting a result."""
import json
import re


_FAILURE = re.compile(
    r"^(?:error\b|failed\b|aborted\b|blocked\b|refused\b|outcome unknown\b|"
    r"[\w -]+ (?:error|failed):|not (?:a file|a folder|found|scheduled)\b|"
    r"could not\b|invalid (?:time|action)\b|unknown (?:volume action|operation)\b|"
    r"no shortcut found\b|please provide a valid time|i can't schedule\b|"
    r"no upcoming event found matching|search query is empty)", re.I)

_GUI_SEND = {"telegram_message_user", "whatsapp_send_message", "discord_send_message"}


def tool_result(name: str, result) -> tuple[str, bool]:
    """Return a user-facing receipt or failure. Never infer success from silence."""
    label = name.replace("_", " ").capitalize()
    unknown = (f"I couldn't confirm the result of {label}.", False)
    if name == "research" and isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return (result, False) if _FAILURE.match(result) else unknown

    if isinstance(result, dict):
        status = str(result.get("status") or "").strip().lower()
        summary = str(result.get("summary") or result.get("message") or "").strip()
        if status == "needs_input":
            return str(result.get("question") or summary or "I need more information."), False
        if result.get("error") or result.get("ok") is False or result.get("success") is False:
            return str(result.get("error") or summary or f"{label} failed."), False
        if status in ("failed", "aborted", "error", "cancelled", "canceled", "partial"):
            return summary or f"{label} reported {status}.", False
        if status and status not in ("success", "succeeded", "ok"):
            return unknown
        if name == "computer_agent":
            evidence = result.get("evidence")
            if status != "success" or not summary or not evidence or not str(evidence).strip():
                return unknown
            return summary, True
        if name == "research" and result.get("answer"):
            return str(result["answer"]), True
        if status or result.get("ok") is True or result.get("success") is True:
            return summary or f"{label} succeeded.", True
        return unknown

    if result is False or (isinstance(result, str) and result.strip().lower() == "false"):
        return f"{label} reported failure.", False
    if isinstance(result, str) and _FAILURE.match(result.strip()):
        return result.strip(), False
    if name in _GUI_SEND:
        return "I attempted to send the message. Delivery is unconfirmed. Check the conversation before retrying.", False
    if name in {"computer_agent", "research"}:
        return unknown
    if result is True:
        return f"{label} reported success.", True
    if isinstance(result, str) and result.strip():
        return result.strip(), True
    return unknown
