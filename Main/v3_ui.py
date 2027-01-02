"""Desktop chat and speech settings bridge for the TARZ v3 graph."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
import uuid

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
os.environ["TARZ_UI_DOCK"] = "1"

import sounddevice as sd
import webview
import keyboard

import v3
from Main.chat_history import ChatHistory
from config_settings.config import LIVE_STT_MODELS, LIVE_TTS_MODELS, live_speech_models
from Audio.stt import live_listen
from Audio.tts import speak
from Audio.orb_overlay import get_orb, use_external_dock, _ApprovalPopup
from Audio.desktop_overlay import DesktopOverlay
from Audio.wake_word import wait_for_wake_word, wake_hotkey_event
from Tools.cancel_state import TaskCancelled, cancel_event

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "config_settings" / "voice_settings.json"
DEFAULT_SETTINGS = {
    "theme": "light", "humor": 75, "honesty": 90,
    "stt_provider": "auto", "tts_provider": "groq", "tts_enabled": False,
    "background_listening": False,
    "dock_enabled": True,
    "input_device": None, "output_device": None, "speed": 1.0, "volume": 1.0,
}
VOICE_ALLOW = {"allow", "allow it"}
VOICE_DENY = {"deny", "deny it", "cancel", "stop", "no"}
_MOUSE_TOOLS = {"computer_agent", "click", "whatsapp_send_message", "whatsapp_call",
                *v3.SPOTIFY_NAMES}


class Api:
    _chats = None
    _turn = None
    _live = None
    _starting_voice = None
    _voice_request = None
    _closing = False
    _overlay = None
    _mouse_control = False
    _capturing = None
    _reading = None

    def __init__(self):
        v3.require_core_chat_provider()
        self._dialog_condition = threading.Condition()
        self._dialog_answers = {}
        self._dialog_waiting = {}
        v3.set_ui_hooks(ask=self._ask_from_ui, confirm=self._confirm_from_ui,
                        personality=lambda: (self._settings["humor"], self._settings["honesty"]))
        v3.PRINT_OUTPUT = False
        self._graph = v3.build_graph()
        v3.GRAPH = self._graph
        self._history: list = []
        self._lock = threading.Lock()
        self._request_running = threading.Event()
        self._voice_activity_lock = threading.Lock()
        self._voice_activity = "idle"
        self._dock_lock = threading.Lock()
        self._dock_state = {"state": "idle", "title": "", "active": "",
                            "step_label": "", "steps": []}
        self._main_window = None
        self._overlay = DesktopOverlay(self)
        use_external_dock(True, self._overlay)
        v3.set_progress_hook(self._on_agent_progress)
        self._events_lock = threading.Lock()
        self._events = []
        self._chat_id = uuid.uuid4().hex
        self._chats = ChatHistory(Path(os.environ["LOCALAPPDATA"]) / "TARZ" / "chats.sqlite3")
        self._hotkeys = []
        try:
            self._hotkeys.append(keyboard.add_hotkey("ctrl+shift+space", self.stop_current_task))
            self._hotkeys.append(keyboard.add_hotkey("ctrl+alt+space", self._wake))
            self._hotkeys.append(keyboard.add_hotkey("esc", self._dismiss_overlay))
        except Exception as exc:
            self._events.append({"error": f"Global shortcut unavailable: {exc}"})
        self._listener_stop = threading.Event()
        self._listener_thread = None
        try:
            self._settings = {**DEFAULT_SETTINGS,
                              **json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))}
        except (OSError, ValueError):
            self._settings = dict(DEFAULT_SETTINGS)
        self._voice_activity = "listening" if self._settings.get(
            "background_listening") else "idle"
        v3.start_scheduler(v3.run_scheduled, confirm=self._confirm_from_ui)

    def get_voice_settings(self) -> dict:
        return dict(self._settings)

    def recent_chats(self):
        return self._chats.recent()

    def open_chat(self, chat_id: str, undo_id: str = ""):
        if self._request_running.is_set() or self._capturing:
            return {"error": "Finish this request first."}
        with self._lock, v3.graph_lock:
            turns, history, mapping = self._chats.open(chat_id, undo_id)
            if not turns and not undo_id:
                return {"error": "Chat unavailable."}
            self._chat_id, self._history, v3.session_map = chat_id, history, mapping
            self._display("idle", user="")
            return {"id": chat_id, "turns": turns}

    def _trace(self, **event):
        if self._turn is not None:
            self._turn["events"].append(event)
            self._event(progress=event)

    def _publish_reply(self, text):
        if self._turn is None or self._turn.get("reply") or not text:
            return
        self._turn["reply"] = text
        # No raw model tokens, tool payloads or unverified drafts cross the bridge.
        with self._events_lock:
            self._events.extend({"delta": text[i:i+160]} for i in range(0, len(text), 160))

    def _finish_turn(self, status, text):
        if self._turn is None:
            return
        self._publish_reply(text)
        turn, self._turn = self._turn, None
        turn["status"] = status
        saved = False
        try:
            tags = {m.group() for msg in self._history for m in v3.TAG.finditer(str(msg.content))}
            self._chats.append(turn, self._history, {
                k: v for k, v in v3.session_map.items() if k in tags and not k.startswith("<SECRET_")})
            saved = True
        except Exception as exc:
            self._event(error=f"Chat could not be saved ({type(exc).__name__}).")
        self._event(complete=status, saved=saved)

    def get_voice_activity(self) -> dict:
        with self._voice_activity_lock:
            return {"state": self._voice_activity}

    def _set_voice_activity(self, state: str):
        with self._voice_activity_lock:
            self._voice_activity = state
        if not self._request_running.is_set():
            with self._dock_lock:
                if self._dock_state.get("state") not in {"working", "done", "error"}:
                    self._dock_state.update({"state": state, "active": ""})

    def _display(self, state=None, **data):
        if self._overlay:
            self._overlay._emit(state, **data)

    def _set_mouse_control(self, active: bool):
        if self._mouse_control != active:
            self._mouse_control = active
            self._display(stopOnly=active)

    def _dismiss_overlay(self):
        self._display(dismiss=True)

    def _wake(self):
        if (self._settings.get("background_listening") and not self._live
                and not self._capturing and not self._request_running.is_set()):
            wake_hotkey_event.set()

    def _sync_overlay(self):
        if self._settings.get("dock_enabled", True) and not self._closing:
            try:
                self._overlay._show()
                if self._mouse_control and not self._dialog_waiting:
                    self._display(stopOnly=True)
            except OSError as exc:
                self._event(error=f"Could not start the overlay: {exc}")
        else:
            self._overlay._hide()

    def set_main_window(self, window):
        self._main_window = window
        window.events.before_load += self._leave_voice

    def _leave_voice(self):
        with self._dialog_condition:
            self._starting_voice = None
            voice = self._live
        if voice:
            self.stop_live_voice(voice.id)

    def close_dock(self):
        """Hide the dock until the user enables it again in Speech options."""
        self._settings["dock_enabled"] = False
        try:
            SETTINGS_PATH.write_text(json.dumps(self._settings, indent=2), encoding="utf-8")
            self._sync_overlay()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": f"Could not close the dock: {exc}"}

    def open_main_window(self):
        if self._main_window is not None:
            self._main_window.show()
            self._main_window.restore()
        return True

    def get_dock_state(self) -> dict:
        with self._dock_lock:
            if (self._dock_state.get("state") == "done"
                    and time.monotonic() - self._dock_state.get("done_at", 0) > 10.0):
                listening = bool(self._settings.get("background_listening"))
                self._dock_state = {"state": "listening" if listening else "idle",
                                    "title": "", "active": "", "step_label": "", "steps": []}
                self._dock_state["done_at"] = 0
            state = dict(self._dock_state)
            state["steps"] = [dict(step) for step in state.get("steps", [])]
        return state

    def _set_dock_state(self, state: str, title: str = "", active: str = "", steps=None):
        with self._dock_lock:
            self._dock_state = {"state": state, "title": title,
                                "active": active, "step_label": active if steps else "",
                                "steps": list(steps or [])}
            if state == "done":
                self._dock_state["done_at"] = time.monotonic()

    def _on_agent_progress(self, event: dict):
        kind = event.get("type")
        if kind == "result":
            self._set_mouse_control(False)
            self._trace(**event)
            return
        if cancel_event.is_set():
            return
        if kind == "tool" and event.get("name") in _MOUSE_TOOLS:
            self._set_mouse_control(True)
        if kind == "reply":
            self._publish_reply(event["text"])
        if kind in {"tool", "plan", "planner"}:
            self._trace(**event)
        if kind == "plan":
            self._display("thinking", caption=event.get("active", "Planning…"))
            self._set_dock_state("working", event.get("title", "Working"),
                                  event.get("active", "Working…"), event.get("steps", []))
        elif kind == "activity":
            self._display("acting", caption=event.get("text") or "Working…")
            with self._dock_lock:
                if self._dock_state.get("state") == "working":
                    self._dock_state["active"] = event.get("text", "Working…")
        elif kind == "finished":
            if event.get("statuses"):
                self._trace(type="steps", statuses=event["statuses"])
            with self._dock_lock:
                ok = event.get("ok")
                self._dock_state.update({"state": "done" if ok else "error",
                                         "active": "Task complete" if ok else "Task incomplete"})
                self._dock_state["done_at"] = time.monotonic()

    def get_audio_devices(self) -> dict:
        inputs, outputs = [], []
        for index, device in enumerate(sd.query_devices()):
            label = f"{device['name']} (device {index})"
            if device["max_input_channels"] > 0:
                inputs.append({"id": index, "label": label})
            if device["max_output_channels"] > 0:
                outputs.append({"id": index, "label": label})
        return {"inputs": inputs, "outputs": outputs}

    def get_events(self) -> dict:
        # The chat page polls this endpoint. Follow-ups are NOT pushed from here:
        # they are asked naturally in the reply when the user greets TARZ.
        with self._events_lock:
            end = next((i + 1 for i, e in enumerate(self._events) if "delta" in e), len(self._events))
            events, self._events = self._events[:end], self._events[end:]
            return {"events": events, "more": bool(self._events)}

    def _event(self, **data):
        with self._events_lock:
            # Keep only the latest recognition hypothesis between chat polls.
            if "preview" in data and self._events and "preview" in self._events[-1]:
                self._events.pop()
            self._events.append(data)

    def start_live_voice(self, session_id: str, sdp: str) -> dict:
        """Exchange SDP over the existing WebView bridge. Only audio uses WebRTC."""
        if not any(live_speech_models(LIVE_STT_MODELS)):
            return {"ok": False, "error": "Live recognition needs a Cartesia, Gemini or Groq key."}
        if not any(live_speech_models(LIVE_TTS_MODELS)):
            return {"ok": False, "error": "Enable Windows Speech or configure a Cartesia or Groq playback key."}
        if not session_id or not sdp or len(sdp) > 65536 or "m=audio " not in sdp:
            return {"ok": False, "error": "Invalid audio offer."}
        with self._dialog_condition:
            if self._closing or self._live or self._starting_voice or self._request_running.is_set():
                return {"ok": False, "error": "Finish the current session or task first."}
            self._starting_voice = session_id
        try:
            from Audio.live_voice import LiveVoice
            with self._dialog_condition:
                if self._starting_voice != session_id or self._closing or self._request_running.is_set():
                    return {"ok": False, "error": "Live voice start cancelled."}
                self._live = voice = LiveVoice(self, session_id)
            self._sync_listener()
            answer = voice.start(sdp)
            return {"ok": True, "sdp": answer}
        except ImportError as exc:
            return {"ok": False, "error": f"Install the voice requirements ({exc.name} missing)."}
        except Exception as exc:
            self.stop_live_voice(session_id)
            return {"ok": False, "error": f"Could not start Live voice ({type(exc).__name__})."}
        finally:
            with self._dialog_condition:
                if self._starting_voice == session_id:
                    self._starting_voice = None

    def stop_live_voice(self, session_id: str):
        with self._dialog_condition:
            if self._starting_voice == session_id:
                self._starting_voice = None
            voice = self._live
        if voice and voice.id == session_id:
            self._voice_ended(voice, "")
            voice.close()

    def _voice_ended(self, voice, error):
        with self._dialog_condition:
            if self._live is not voice:
                return
            self._live = None
            if self._voice_request is voice:
                cancel_event.set()
            self._dismiss_dialogs()
        self._display("idle")
        self._event(live_id=voice.id, state="closed", error=error)
        if not self._closing:
            self._sync_listener()

    def _voice_state(self, voice, state):
        if voice is self._live:
            self._set_voice_activity(state)
            self._event(live_id=voice.id, state=state)

    def _voice_started(self, voice):
        # Bind this utterance to the dialog visible at speech onset. Late
        # transcripts must never answer a new prompt or start a second action.
        with self._dialog_condition:
            if voice is not self._live:
                return None
            dialog_id = next(iter(self._dialog_waiting), None)
            if not dialog_id:
                voice.turn += 1
                if self._voice_request is voice:
                    cancel_event.set()
            self._display("listening")
            self._voice_state(voice, "listening")
            return voice.turn, dialog_id

    def _voice_transcript(self, voice, turn, text):
        number, dialog_id = turn
        choice = text.casefold().strip(" .,!?:;")
        with self._dialog_condition:
            if not text or voice is not self._live or not voice.ready or voice.turn != number:
                return
            self._display(caption=text, partial=False)
            if dialog_id:
                kind = self._dialog_waiting.get(dialog_id)
                if not kind or dialog_id in self._dialog_answers:
                    return
                if kind == "confirm":
                    if choice not in VOICE_ALLOW and choice not in VOICE_DENY:
                        voice.speak("I didn't catch a clear decision. Use the phrases or buttons on screen.")
                        return
                    self._resolve_dialog(dialog_id, choice in VOICE_ALLOW)
                    get_orb().close_notification(dialog_id)
                elif choice in {"cancel", "stop"}:
                    self.stop_current_task()
                else:
                    self._event(user=text)
                    self._resolve_dialog(dialog_id, text)
                return
            if self._dialog_waiting or choice in VOICE_ALLOW or choice in VOICE_DENY - {"no"}:
                return
            self._event(user=text)
            self._voice_state(voice, "thinking")
        # A blocking graph (including the approval wait) must never block audio.
        threading.Thread(target=self._run_voice_turn, args=(voice, number, text),
                         name="tarz-voice-turn", daemon=True).start()

    def _run_voice_turn(self, voice, number, text):
        result = self._send_message(text, voice, number)
        with self._dialog_condition:
            if voice is not self._live or voice.turn != number or not voice.ready:
                return
            reply = result.get("reply") or result.get("error")
            if reply:
                self._event(assistant=reply)
                if result.get("cancelled"):
                    self._voice_state(voice, "listening")
                else:
                    voice.speak(reply)

    def send_message_from_dock(self, text: str) -> dict:
        """Run a dock request and mirror both sides into the main chat transcript."""
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "Type a message first."}
        with self._events_lock:
            self._events.append({"user": text})
        result = self.send_message(text)
        reply = result.get("reply") or result.get("error") or "TARZ could not answer."
        with self._events_lock:
            self._events.append({"assistant": reply})
        return result

    def _request_dialog(self, kind: str, message: str):
        dialog_id = uuid.uuid4().hex
        with self._dialog_condition:
            if self._closing or cancel_event.is_set():
                return False if kind == "confirm" else ""
            self._dialog_waiting[dialog_id] = kind
            self._display("acting", caption="Approval needed" if kind == "confirm" else message,
                          stopOnly=False)
        if kind == "answer":
            # Clarifying questions belong in the chat, not a system-wide popup.
            self._event(question={"id": dialog_id, "text": message})
            self._trace(type="question", text=v3._SECRET.sub("[hidden]", message))
        else:
            action, args = _ApprovalPopup._parse_action(message)
            self._event(approval={"id": dialog_id, "text": message,
                                  "action": _ApprovalPopup._humanize_action(action) if action else "",
                                  "fields": {k: str(v) for k, v in (args or {}).items()}})
            with self._dock_lock:
                self._dock_state.update({"state": "approval", "title": "Approval needed",
                                         "active": message})
            try:
                get_orb().show_notification(
                    dialog_id, "TARZ needs approval", message, kind,
                    lambda response: self._resolve_dialog(dialog_id, response),
                )
            except Exception:
                self._resolve_dialog(dialog_id, False)
        with self._dialog_condition:
            live = self._live
            spoken = live and live.ready and dialog_id not in self._dialog_answers
            if spoken:
                prompt = message
                if kind == "confirm":
                    if action:
                        # Keep private tool arguments on screen, out of speech synthesis.
                        prompt = _ApprovalPopup._humanize_action(action)
                        recipient = (args or {}).get("contact") or (args or {}).get("user")
                        if recipient:
                            prompt += f" for {recipient}"
                    # Don't synthesize the words that grant permission.
                    prompt = f"Please review the details on screen. {prompt.rstrip('?.')}. Do you approve?"
                live.speak(prompt)
            timeout = 45 if spoken and kind == "confirm" else None
            if not self._dialog_condition.wait_for(lambda: dialog_id in self._dialog_answers, timeout):
                self._resolve_dialog(dialog_id, False)
                get_orb().close_notification(dialog_id)
            self._dialog_waiting.pop(dialog_id, None)
            return self._dialog_answers.pop(dialog_id)

    def _resolve_dialog(self, dialog_id: str, response):
        with self._dialog_condition:
            if dialog_id not in self._dialog_waiting or dialog_id in self._dialog_answers:
                return False
            kind = self._dialog_waiting[dialog_id]
            if kind == "confirm":
                response = response is True and not cancel_event.is_set()
            if self._live:
                self._live.interrupt()
            self._dialog_answers[dialog_id] = response
            if not cancel_event.is_set():
                self._display("thinking", caption="Continuing…", stopOnly=self._mouse_control)
            if kind == "answer":
                if response:
                    self._trace(type="answer", text=v3._SECRET.sub("[hidden]", response))
                self._event(question_closed=dialog_id)
            else:
                self._event(approval_closed=dialog_id)
                self._trace(type="decision", allowed=response)
            self._dialog_condition.notify_all()
        with self._dock_lock:
            if self._request_running.is_set() and self._dock_state.get("state") == "approval":
                self._dock_state["state"] = "working"
                self._dock_state["active"] = "Continuing task…"
        return True

    def answer_approval(self, dialog_id: str, allow: bool) -> dict:
        with self._dialog_condition:
            if (type(allow) is not bool or self._dialog_waiting.get(dialog_id) != "confirm"
                    or not self._resolve_dialog(dialog_id, allow)):
                return {"ok": False, "error": "Approval no longer pending."}
        get_orb().close_notification(dialog_id)
        return {"ok": True}

    def answer_question(self, question_id: str, answer: str) -> dict:
        answer = (answer or "").strip()
        if not answer:
            return {"ok": False, "error": "Type a reply first."}
        with self._dialog_condition:
            if (self._dialog_waiting.get(question_id) != "answer"
                    or not self._resolve_dialog(question_id, answer)):
                return {"ok": False, "error": "That question is no longer waiting for a reply."}
        return {"ok": True}

    def _confirm_from_ui(self, question: str) -> bool:
        return bool(self._request_dialog("confirm", question))

    def _ask_from_ui(self, question: str) -> str:
        return str(self._request_dialog("answer", question) or "")

    def _sync_listener(self):
        enabled = not self._closing and self._live is None and self._settings.get("background_listening")
        previous = self._listener_thread
        if enabled and (self._listener_stop.is_set() or previous is None or not previous.is_alive()):
            self._set_voice_activity("listening")
            self._listener_stop = threading.Event()
            self._listener_thread = threading.Thread(target=self._listen_in_background,
                                                     args=(self._listener_stop, previous),
                                                     name="tarz-wake-listener", daemon=True)
            self._listener_thread.start()
        elif not enabled:
            self._listener_stop.set()
            if self._capturing and previous and previous.is_alive():
                self._capturing.set()
            if not self._live:
                self._set_voice_activity("idle")
            if self._listener_thread is not None:
                get_orb().hide()

    def _dismiss_dialogs(self):
        with self._dialog_condition:
            for dialog_id, kind in self._dialog_waiting.items():
                self._resolve_dialog(dialog_id, False if kind == "confirm" else "")
                if kind == "confirm":
                    get_orb().close_notification(dialog_id)

    def close(self):
        self._closing = True
        self._listener_stop.set()
        self._leave_voice()
        self._dismiss_dialogs()
        v3.set_progress_hook(None)
        use_external_dock(False)
        self._overlay._hide()
        for stop in (self._capturing, self._reading):
            if stop:
                stop.set()
        for handle in self._hotkeys:
            keyboard.remove_hotkey(handle)
        self._hotkeys.clear()

    def stop_current_task(self) -> dict:
        """Request cancellation of the active chat or speech task."""
        with self._dialog_condition:
            for stop in (self._capturing, self._reading):
                if stop:
                    stop.set()
            if self._live:
                self._live.turn += 1
                self._live.interrupt()
                self._voice_state(self._live, "listening")
            elif not (self._request_running.is_set() or self._capturing or self._reading):
                return {"ok": False, "message": "TARZ is not working on a request."}
            if self._request_running.is_set():
                cancel_event.set()
            self._dismiss_dialogs()
            self._set_mouse_control(False)
            self._display("idle")
        return {"ok": True, "message": "Stopping TARZ..."}

    def _listen_in_background(self, stop, previous):
        if previous:
            previous.join()
        while not stop.is_set():
            try:
                self._set_voice_activity("listening")
                heard_wake_word = wait_for_wake_word(
                    stop, self._settings.get("input_device"))
                if not heard_wake_word or stop.is_set():
                    continue
                transcript = self._capture()
                if not transcript or stop.is_set():
                    get_orb().hide()
                    continue
                with self._events_lock:
                    self._events.append({"user": transcript})
                result = self.send_message(transcript)
                with self._events_lock:
                    self._events.append({"assistant": result.get("reply") or result.get("error", "TARZ could not answer.")})
                get_orb().hide()
            except Exception as exc:
                get_orb().hide()
                with self._events_lock:
                    self._events.append({"error": f"Background listening stopped: {type(exc).__name__}: {exc}"})
                stop.set()

    def save_voice_settings(self, settings: dict) -> dict:
        settings = {**self._settings, **settings}
        if settings.get("theme") not in ("light", "dark", "system") or any(
                type(settings.get(key)) is not int or not 0 <= settings[key] <= 100
                for key in ("humor", "honesty")):
            return {"ok": False, "error": "Invalid theme or personality setting."}
        stt = settings.get("stt_provider", self._settings["stt_provider"])
        tts = settings.get("tts_provider", self._settings["tts_provider"])
        if stt not in {"auto", "gemini", "cartesia"}:
            return {"ok": False, "error": "Choose a valid speech-to-text provider."}
        if tts not in {"groq", "cartesia", "windows", "off"}:
            return {"ok": False, "error": "Choose a valid text-to-speech provider."}
        try:
            speed = min(1.5, max(0.5, float(settings.get("speed", 1.0))))
            volume = min(1.0, max(0.0, float(settings.get("volume", 1.0))))
            changed = any(settings[k] != self._settings[k] for k in ("input_device", "output_device"))
            devices = self.get_audio_devices() if changed else None
            input_device = settings.get("input_device")
            output_device = settings.get("output_device")
            input_device = int(input_device) if input_device not in (None, "") else None
            output_device = int(output_device) if output_device not in (None, "") else None
            if devices and input_device is not None and input_device not in {d["id"] for d in devices["inputs"]}:
                raise ValueError("Selected microphone is not available.")
            if devices and output_device is not None and output_device not in {d["id"] for d in devices["outputs"]}:
                raise ValueError("Selected speaker is not available.")
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        updated = {
            "theme": settings["theme"], "humor": settings["humor"], "honesty": settings["honesty"],
            "stt_provider": stt, "tts_provider": tts,
            "tts_enabled": bool(settings.get("tts_enabled", self._settings["tts_enabled"])),
            "background_listening": bool(settings.get("background_listening", self._settings["background_listening"])),
            "dock_enabled": bool(settings.get("dock_enabled", self._settings.get("dock_enabled", True))),
            "input_device": input_device, "output_device": output_device,
            "speed": speed, "volume": volume,
        }
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(updated, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)
        self._settings = updated
        self._sync_listener()
        self._sync_overlay()
        return {"ok": True, "settings": dict(self._settings)}

    def _capture(self):
        with self._dialog_condition:
            if self._capturing or self._live:
                return ""
            self._capturing = stop = threading.Event()
            self._display("listening")
        try:
            text = live_listen(timeout=8, provider=self._settings["stt_provider"],
                               input_device=self._settings["input_device"], stop=stop)
            return "" if stop.is_set() else text.strip()
        finally:
            self._capturing = None

    def listen_once(self) -> dict:
        if self._live:
            return {"ok": False, "error": "End Live voice before using dictation."}
        self._set_dock_state("listening", "Voice input", "Listening…")
        try:
            text = self._capture()
            self._display("done" if text else "idle", user=text, caption="Transcribed" if text else "")
            result = {"ok": bool(text), "text": text,
                      "error": "No speech was recognized." if not text else ""}
            if not text:
                self._set_dock_state("idle", "", "No speech was recognized.")
            return result
        except Exception as exc:
            self._display("idle")
            self._set_dock_state("idle", "", f"Voice input failed: {type(exc).__name__}")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _read_aloud(self, text, ok=True):
        self._reading = stop = threading.Event()
        self._display("speaking", caption=text)
        try:
            speak(text, provider=self._settings["tts_provider"],
                  output_device=self._settings["output_device"], speed=self._settings["speed"],
                  volume=self._settings["volume"], stop=stop,
                  on_level=lambda level: self._overlay._audio("speaking", level))
        finally:
            self._reading = None
            if not stop.is_set():
                self._display("done", caption=text, error=not ok)

    def test_voice(self) -> dict:
        if self._settings["tts_provider"] == "off":
            return {"ok": False, "error": "Select a text-to-speech provider first."}
        try:
            self._read_aloud("TARZ voice test. Your speech settings are working.")
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def send_message(self, text: str) -> dict:
        return self._send_message(text)

    def _send_message(self, text, voice=None, number=None):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "Type a message first."}
        with self._lock, v3.graph_lock:
            if voice:
                with self._dialog_condition:
                    if voice is not self._live or number != voice.turn or not voice.ready:
                        return {"ok": False, "cancelled": True}
                    cancel_event.clear()
                    self._voice_request = voice
                    self._request_running.set()
            else:
                cancel_event.clear()
                self._request_running.set()
            self._set_dock_state("working", text, "Thinking…")
            if self._chats:
                self._turn = {"id": uuid.uuid4().hex, "chat": self._chat_id,
                              "user": v3._SECRET.sub("[hidden]", text), "events": []}
                self._event(start={**self._turn, "events": []})
            self._display("thinking", user=text, caption="Thinking…")
            background_voice = not self._live and not voice and bool(self._settings.get("background_listening"))
            try:
                if background_voice:
                    self._set_voice_activity("thinking")
                result = self._graph.invoke(
                    {"user_text": text, "messages": self._history}, config={"recursion_limit": 40})
                if voice and (voice is not self._live or voice.turn != number or cancel_event.is_set()):
                    raise TaskCancelled()
                self._history = result["messages"][-v3.WINDOW:]
                reply = result.get("spoken") or result.get("final") or v3.UNCONFIRMED
                ok = bool(result.get("last", {}).get("ok")) and not result.get("blocked")
                with self._dock_lock:
                    self._dock_state.update({"state": "done" if ok else "error", "active": reply[:220]})
                    self._dock_state["done_at"] = time.monotonic()
                live = self._live
                read_aloud = not voice and self._settings["tts_enabled"] and self._settings["tts_provider"] != "off"
                if cancel_event.is_set():
                    raise TaskCancelled()
                self._publish_reply(reply)
                if not voice and not read_aloud:
                    self._display("done", caption=reply, error=not ok)
                if read_aloud and live:
                    live.speak(reply)
                elif read_aloud:
                    if background_voice:
                        self._set_voice_activity("speaking")
                    try:
                        self._read_aloud(reply, ok)
                    except Exception as exc:
                        # A playback failure cannot undo a completed action.
                        print(f"[speech] Playback stopped: {type(exc).__name__}")
                self._finish_turn("done" if ok else "error", reply)
                return {"ok": True, "reply": reply} if ok else {"ok": False, "error": reply}
            except TaskCancelled:
                if not voice or voice.turn == number:
                    self._display("idle")
                self._set_dock_state("error", text, "Stopped.")
                self._finish_turn("stopped", "Stopped. Completed steps are shown in Activity.")
                return {"ok": False, "error": "Request cancelled.", "cancelled": True}
            except Exception as exc:
                self._display("done", caption="Task failed", error=True)
                self._set_dock_state("error", text, f"Task failed: {type(exc).__name__}")
                self._finish_turn("error", f"Task failed ({type(exc).__name__}).")
                if voice:
                    return {"ok": False, "error": "I couldn't finish that request."}
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                self._set_mouse_control(False)
                self._voice_request = None
                self._request_running.clear()
                if background_voice:
                    self._set_voice_activity("listening")

    def new_chat(self) -> bool:
        if self._request_running.is_set() or self._capturing:
            return False
        with self._lock, v3.graph_lock:
            self._chat_id = uuid.uuid4().hex
            self._history = []
            v3.session_map = {}
            self._display("idle", user="")
        return True


if __name__ == "__main__":
    os.chdir(ROOT)
    api = Api()
    page = ROOT / "tarz-ui" / "screens" / "chat.html"
    theme = api.get_voice_settings()["theme"]
    window = webview.create_window("TARZ", page.as_uri() + "#" + theme, js_api=api, width=1280, height=800,
                                   hidden=True,
                                   background_color="#14161A" if theme == "dark" else "#FAFAF8",
                                   min_size=(720, 560), resizable=True)
    window.events.loaded += window.show
    window.events.loaded += api._sync_overlay
    api.set_main_window(window)
    window.events.loaded += api._sync_listener
    window.events.closed += api.close
    webview.start()
