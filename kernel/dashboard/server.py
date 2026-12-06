"""Local JARVIS dashboard: typed interaction over the existing kernel pipeline.

There is no separate conversation engine here. Typed input is handed to the
same ``KernelProcessorAdapter`` the voice loop uses, so intent classification,
reasoning, capability selection, authorization, execution, and verified
responses are identical for both surfaces.

The server is intentionally small and local-first: standard library only,
loopback bind, same-origin + CSRF protected, bounded request bodies, and no
conversation content in logs.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import queue
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from kernel.conversation.store import (
    DEFAULT_HISTORY_MESSAGES,
    ConversationStore,
    default_store_path,
)
from kernel.dashboard.briefing import BriefingService
from kernel.dashboard.capabilities import (
    CapabilityRegistry,
    finance_source_configured,
    gmail_connector_configured,
    ocr_supported,
    screen_capture_supported,
)
from kernel.dashboard.reports import (
    DashboardStore,
    category_definitions,
)
from kernel.dashboard.screen import ScreenContextAdapter
from kernel.voice.backends_adapter import KernelProcessorAdapter

try:
    from kernel.voice.event_bus import VoiceEvent, VoiceEventType, voice_event_bus
except Exception:  # pragma: no cover - voice module optional
    VoiceEvent = None  # type: ignore[assignment,misc]
    VoiceEventType = None  # type: ignore[assignment,misc]
    voice_event_bus = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 32_768
MAX_MESSAGE_CHARS = 4_000
DEFAULT_REQUEST_TIMEOUT_SECONDS = 120.0
MAX_SESSIONS = 64
SESSION_COOKIE = "jarvis_session"
CSRF_HEADER = "X-Jarvis-Csrf"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/voice-orb.js": ("voice-orb.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

# Controller state -> published dashboard state.  Used only to adopt the
# controller's current state when the dashboard attaches to an already
# running session; live transitions still come from the event bus.
_CONTROLLER_STATE_MAP = {
    "IDLE": "IDLE",
    "LISTENING": "LISTENING",
    "SPEECH_DETECTED": "LISTENING",
    "TRANSCRIBING": "THINKING",
    "THINKING": "THINKING",
    "SYNTHESIZING": "THINKING",
    "PLAYING": "SPEAKING",
    "USER_INTERRUPTED": "INTERRUPTED",
    "STOP_PLAYBACK": "INTERRUPTED",
    "ERROR": "ERROR",
    "FINISHED": "IDLE",
}

# User-facing states.  Raw status codes stay in ``status`` for diagnostics;
# the interface renders one of these instead of internal vocabulary such as
# "Capability reported: FAILED".
UI_COMPLETED = "completed"
UI_NEEDS_CLARIFICATION = "needs_clarification"
UI_AUTHORIZATION_REQUIRED = "authorization_required"
UI_TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
UI_FAILED = "failed"

_TEMPORARILY_UNAVAILABLE_FAILURES = frozenset(
    {
        "resource_deferred",
        "model_unavailable",
        "provider_unavailable",
        "quota_exhausted",
        "timeout",
        "context_budget_exceeded",
    }
)
_CLARIFICATION_STATUSES = frozenset(
    {
        "ambiguous",
        "clarification_required",
        "missing_bundle_id",
        "not_found",
        "needs_clarification",
        "unsupported_target",
    }
)


def user_facing_status(
    *,
    success: bool,
    authorization_required: bool,
    status: str,
    failure_class: str | None,
    response_source: str,
) -> str:
    """Map internal execution vocabulary to one understandable state."""

    if authorization_required:
        return UI_AUTHORIZATION_REQUIRED
    if success:
        return UI_COMPLETED
    if failure_class:
        if failure_class == "authorization_denied":
            return UI_AUTHORIZATION_REQUIRED
        if failure_class in _TEMPORARILY_UNAVAILABLE_FAILURES:
            return UI_TEMPORARILY_UNAVAILABLE
    if status in _CLARIFICATION_STATUSES:
        return UI_NEEDS_CLARIFICATION
    if response_source == "model_unavailable":
        return UI_TEMPORARILY_UNAVAILABLE
    return UI_FAILED


class DashboardError(Exception):
    """Safe, client-facing dashboard error."""

    def __init__(self, status: int, message: str, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


class DashboardServer:
    """Serve the local dashboard and run typed commands through the kernel."""

    def __init__(
        self,
        engine: Any,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        store: ConversationStore | None = None,
        processor: Any | None = None,
        max_message_chars: int = MAX_MESSAGE_CHARS,
        max_body_bytes: int = MAX_BODY_BYTES,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        max_history_messages: int = DEFAULT_HISTORY_MESSAGES,
        voice_controller: Any | None = None,
        voice_loop: asyncio.AbstractEventLoop | None = None,
        dashboard_store: DashboardStore | None = None,
        screen_adapter: ScreenContextAdapter | None = None,
        task_manager: Any | None = None,
        research_available: bool | None = None,
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("Dashboard must bind to a loopback host")
        self._host = host
        self._port = int(port)
        self._engine = engine
        self._store = store or ConversationStore(default_store_path())
        self._processor = processor or KernelProcessorAdapter(engine)
        self._max_message_chars = int(max_message_chars)
        self._max_body_bytes = int(max_body_bytes)
        self._request_timeout = float(request_timeout_seconds)
        self._max_history_messages = int(max_history_messages)
        self._csrf_token = secrets.token_urlsafe(32)
        self._sessions: OrderedDict[str, str] = OrderedDict()
        self._session_locks: dict[str, threading.Lock] = {}
        self._sessions_lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._static: dict[str, tuple[bytes, str]] = self._load_static()
        # Voice state tracking
        self._voice_state: str = "IDLE"
        self._voice_session_id: str = ""
        self._voice_transcript: str = ""
        self._voice_error: str = ""
        self._voice_seq: int = 0
        self._voice_listeners: list[queue.Queue] = []
        self._voice_lock = threading.Lock()
        self._voice_subscribed = False
        self._voice_shutdown = threading.Event()
        # The authoritative orchestrator (VoiceSessionOrchestrator) that owns
        # the single VoiceSessionController.  Never constructed here: the
        # voice composition root attaches its own instance.
        self._voice_controller: Any = voice_controller
        self._voice_loop: asyncio.AbstractEventLoop | None = voice_loop
        # Report/activity subsystem and read-only screen context.  Both are
        # dashboard services: they never reason, route models or execute
        # capabilities.
        self._store_services = dashboard_store or DashboardStore()
        self._screen = screen_adapter or ScreenContextAdapter()
        self._task_manager = task_manager
        # Research is only claimed when the runtime that would serve it says
        # it can.  An explicit flag wins (tests and custom compositions);
        # otherwise the engine's own adapter registry is the source of truth.
        self._research_available = (
            bool(research_available)
            if research_available is not None
            else self._engine_supports_intent("research")
        )
        self._started_at = time.monotonic()

    def _engine_supports_intent(self, intent: str) -> bool:
        """Ask the attached ExecutiveEngine's adapter registry (read-only)."""
        manager = getattr(self._engine, "adapters", None)
        checker = getattr(manager, "can_handle", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(intent))
        except Exception:  # pragma: no cover - defensive boundary
            return False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._port

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self.port}/"

    @property
    def csrf_token(self) -> str:
        return self._csrf_token

    def attach_voice_controller(
        self,
        controller: Any,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Attach the voice runtime's orchestrator to this dashboard.

        ``controller`` is the existing ``VoiceSessionOrchestrator`` (or a bare
        ``VoiceSessionController``); the dashboard never builds one.  ``loop``
        must be the loop the voice runtime runs on, so control coroutines
        execute where the controller's locks, queues and audio tasks live.
        """
        self._voice_controller = controller
        self._voice_loop = loop
        # Adopt an already-running session immediately, so a control surface
        # that attaches to a live runtime never shows a stale IDLE mirror.
        self._seed_voice_state_from_controller()

    def _seed_voice_state_from_controller(self) -> None:
        """Adopt the controller's current state without publishing an event.

        The live voice runtime starts its session before this dashboard
        subscribes to the ``VoiceEventBus``, so the ``SESSION_STARTED`` frame
        can already have been emitted when the first snapshot is built.
        Reading the authoritative controller here makes the mirror truthful
        from the first frame.  This never starts a session, never mutates
        controller lifecycle state and never fabricates a ``VoiceEvent``;
        normal event handling continues to own every later transition.
        """
        controller = self._voice_controller
        if controller is None:
            return
        target = getattr(controller, "session_controller", None) or controller
        # The controller is not paused for this read: state and session id are
        # two separate attributes, so re-read until both agree (bounded) and a
        # transition cannot seed a state/id pair from different instants.
        seeded_session_id = ""
        seeded_state = None
        for _ in range(3):
            try:
                state = getattr(target, "state", None)
                session_id = getattr(target, "session_id", None)
                stable = (
                    getattr(target, "state", None) is state
                    and getattr(target, "session_id", None) == session_id
                )
            except Exception:  # pragma: no cover - defensive boundary
                return
            state_name = state if isinstance(state, str) else getattr(state, "name", None)
            seeded_state = _CONTROLLER_STATE_MAP.get(str(state_name or "").upper())
            seeded_session_id = session_id if isinstance(session_id, str) else ""
            if stable:
                break
        with self._voice_lock:
            self._voice_session_id = seeded_session_id
            if seeded_state is not None:
                self._voice_state = seeded_state
            if self._voice_state in ("IDLE", "LISTENING"):
                self._voice_error = ""

    def start(self) -> None:
        if self._httpd is not None:
            return
        self._voice_shutdown.clear()
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="jarvis-dashboard-asyncio", daemon=True
        )
        self._loop_thread.start()

        server = ThreadingHTTPServer((self._host, self._port), _DashboardHandler)
        server.daemon_threads = True
        server.dashboard = self  # type: ignore[attr-defined]
        self._httpd = server
        self._subscribe_voice_events()
        thread = threading.Thread(
            target=server.serve_forever,
            name="jarvis-dashboard-http",
            daemon=True,
        )
        thread.start()
        logger.info("JARVIS dashboard listening on %s", self.url)

    def serve_forever(self) -> None:
        """Serve until ``stop()`` is called (blocking)."""

        self.start()
        assert self._httpd is not None
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:  # pragma: no cover - interactive
            pass

    def stop(self) -> None:
        try:
            self._screen.shutdown()
        except Exception:  # pragma: no cover - defensive boundary
            pass
        self._stop_voice_streams()
        self._unsubscribe_voice_events()
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            finally:
                httpd.server_close()
        loop = self._loop
        self._loop = None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            if self._loop_thread is not None:
                self._loop_thread.join(timeout=5.0)
            try:
                loop.close()
            except RuntimeError:  # pragma: no cover - loop already closed
                pass
        self._loop_thread = None

    def _stop_voice_streams(self) -> None:
        """End every active SSE generator and release its listener queue.

        The shutdown flag wakes a generator parked on ``Queue.get`` and the
        sentinel wakes it immediately instead of after the heartbeat timeout.
        Registration is cleared under the same lock publishers use, so no
        broadcast can race the teardown.  Safe to call repeatedly.
        """
        self._voice_shutdown.set()
        with self._voice_lock:
            listeners = list(self._voice_listeners)
            self._voice_listeners.clear()
        for listener in listeners:
            try:
                listener.put_nowait(None)
            except Exception:  # pragma: no cover - queue already unusable
                pass

    def _run_loop(self) -> None:
        loop = self._loop
        assert loop is not None
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def _load_static(self) -> dict[str, tuple[bytes, str]]:
        loaded: dict[str, tuple[bytes, str]] = {}
        for route, (filename, content_type) in _STATIC_ROUTES.items():
            path = _STATIC_DIR / filename
            try:
                loaded[route] = (path.read_bytes(), content_type)
            except OSError:  # pragma: no cover - packaging error
                logger.error("Dashboard asset missing: %s", filename)
        return loaded

    # ------------------------------------------------------------------
    # Request handling
    # ------------------------------------------------------------------
    def handle_state(self, session_token: str) -> dict[str, Any]:
        conversation_id = self._conversation_for_session(session_token)
        turns = self._store.messages(conversation_id)
        return {
            "csrf_token": self._csrf_token,
            "conversation_id": conversation_id,
            "messages": [
                {
                    "turn_id": turn.turn_id,
                    "role": turn.role,
                    "text": turn.text,
                    "source": turn.source,
                    "created_at": turn.created_at,
                }
                for turn in turns
            ],
            "limits": {"max_message_chars": self._max_message_chars},
        }

    def handle_new_conversation(self, session_token: str) -> dict[str, Any]:
        conversation_id = self._store.begin_conversation()
        with self._sessions_lock:
            self._sessions[session_token] = conversation_id
            self._sessions.move_to_end(session_token)
        return self.handle_state(session_token)

    def handle_command(self, session_token: str, message: str) -> dict[str, Any]:
        if not isinstance(message, str):
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Message must be text.", "invalid_message")
        text = message.strip()
        if not text:
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Type a command first.", "empty_message")
        if len(text) > self._max_message_chars:
            raise DashboardError(
                HTTPStatus.BAD_REQUEST,
                f"That message is longer than {self._max_message_chars} characters.",
                "message_too_long",
            )

        lock = self._session_lock(session_token)
        if not lock.acquire(blocking=False):
            raise DashboardError(
                HTTPStatus.CONFLICT,
                "A request is already in progress.",
                "busy",
            )
        try:
            conversation_id = self._conversation_for_session(session_token)
            history = self._store.history(conversation_id, self._max_history_messages)
            user_turn = self._store.append(
                conversation_id, "user", text, source="text"
            )
            correlation_id = uuid.uuid4().hex
            started = time.monotonic()
            try:
                answer = self._submit(
                    self._processor.process(
                        text,
                        history=history,
                        conversation_id=conversation_id,
                        voice_session_id=f"text:{session_token[:8]}",
                        turn_id=user_turn.turn_id,
                        correlation_id=correlation_id,
                    )
                )
            except asyncio.TimeoutError:
                raise DashboardError(
                    HTTPStatus.GATEWAY_TIMEOUT,
                    "JARVIS took too long to respond. Please try again.",
                    "timeout",
                ) from None
            except DashboardError:
                raise
            except Exception as exc:
                logger.warning(
                    "Dashboard command failed (error_type=%s)", type(exc).__name__
                )
                raise DashboardError(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "JARVIS could not process that request.",
                    "pipeline_error",
                ) from None

            if not isinstance(answer, str) or not answer.strip():
                raise DashboardError(
                    HTTPStatus.BAD_GATEWAY,
                    "JARVIS returned no response. Please try again.",
                    "empty_response",
                )
            assistant_turn = self._store.append(
                conversation_id, "assistant", answer, source="text"
            )
            # Activity records metadata only; the message text stays in the
            # conversation store and is never copied into the activity log.
            self._record_activity(
                kind="text_turn",
                summary="Answered a typed request.",
                source="dashboard",
                metadata={
                    "conversation_id": conversation_id,
                    "intent": str(getattr(self._processor, "last_turn_info", {}).get("intent") or ""),
                },
            )
            info = dict(getattr(self._processor, "last_turn_info", {}) or {})
            response_source = str(info.get("response_source") or "unknown")
            status = str(info.get("status") or "")
            authorization_required = status in (
                "PENDING_APPROVAL",
                "approval_pending",
                "AUTHORIZATION_REQUIRED",
            )
            # A model failure must never be reported as success. ``ok`` still
            # means "the request was handled and this is the truthful reply",
            # while ``success`` reports whether a model actually produced it.
            route_completed = info.get("route_completed")
            if route_completed is None:
                route_completed = response_source in (
                    "kernel_capability",
                    "llm_router",
                ) and status != "FAILED"
            success = (
                response_source in ("kernel_capability", "llm_router")
                and not authorization_required
                and bool(route_completed)
            )
            route = info.get("route") if isinstance(info.get("route"), dict) else {}
            ui_status = user_facing_status(
                success=success,
                authorization_required=authorization_required,
                status=status,
                failure_class=info.get("failure_class"),
                response_source=response_source,
            )
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            # Diagnostics are a separate structure: the answer text stays
            # readable and provider/model/attempt detail remains available.
            provider = info.get("model_gateway") or route.get("provider") or ""
            model = info.get("model") or route.get("model") or ""
            if provider == "unselected":
                provider = ""
            diagnostics = {
                "ui_status": ui_status,
                "provider": provider,
                "model": model,
                "failure_class": info.get("failure_class"),
                "route_completed": bool(route_completed),
                "attempts": route.get("attempts")
                if isinstance(route.get("attempts"), list)
                else [],
                "elapsed_ms": elapsed_ms,
                "status": status,
                # Admission decisions (and the resource reason behind them)
                # stay inside diagnostics, never in the spoken/displayed text.
                "admission": info.get("admission"),
            }
            return {
                "ok": True,
                "answer": answer,
                "success": success,
                "ui_status": ui_status,
                "diagnostics": diagnostics,
                "route_completed": bool(route_completed),
                "failure_class": info.get("failure_class"),
                "route": route,
                "authorization_required": authorization_required,
                "conversation_id": conversation_id,
                "turn_id": assistant_turn.turn_id,
                "user_turn_id": user_turn.turn_id,
                "correlation_id": correlation_id,
                "task_id": info.get("task_id"),
                "response_source": response_source,
                "intent": info.get("intent"),
                "status": status or ("completed" if success else "failed"),
                "elapsed_ms": elapsed_ms,
            }
        finally:
            lock.release()

    def _submit(self, coroutine: Any) -> Any:
        loop = self._loop
        if loop is None:
            coroutine.close()
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "JARVIS is not ready yet.",
                "not_ready",
            )
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        try:
            return future.result(timeout=self._request_timeout)
        except TimeoutError:
            future.cancel()
            raise

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def _conversation_for_session(self, session_token: str) -> str:
        with self._sessions_lock:
            conversation_id = self._sessions.get(session_token)
            if conversation_id is not None:
                self._sessions.move_to_end(session_token)
                conversation = self._store
                # A session that has not spoken yet follows the active
                # conversation so typed input can continue a voice exchange.
                if not conversation.messages(conversation_id):
                    conversation_id = conversation.active_id()
                    self._sessions[session_token] = conversation_id
                return conversation_id
            conversation_id = self._store.active_id()
            self._sessions[session_token] = conversation_id
            self._sessions.move_to_end(session_token)
            while len(self._sessions) > MAX_SESSIONS:
                oldest, _ = self._sessions.popitem(last=False)
                if oldest != session_token:
                    self._session_locks.pop(oldest, None)
            return conversation_id

    def _session_lock(self, session_token: str) -> threading.Lock:
        with self._sessions_lock:
            lock = self._session_locks.get(session_token)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_token] = lock
            return lock

    def _new_session_token(self) -> str:
        return secrets.token_urlsafe(24)

    # ── Voice Event Bus Subscription ─────────────────────────────────────

    def _subscribe_voice_events(self) -> None:
        """Subscribe to the global VoiceEventBus for state updates."""
        if voice_event_bus is None:
            return
        if self._voice_subscribed:
            return
        # Adopt an already-running session BEFORE registering, so the first
        # snapshot is truthful and a later frame cannot be mistaken for the
        # start of the session.
        self._seed_voice_state_from_controller()
        # Only events with a real producer in kernel/voice/session_controller.py
        # are subscribed.  WAKE_DETECTED has no emitter (the controller only
        # logs it), so nothing here depends on it.
        try:
            voice_event_bus.subscribe(VoiceEventType.SESSION_STARTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.SESSION_FINISHED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.TURN_FINISHED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.SPEECH_STARTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.SPEECH_STOPPED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.TRANSCRIPT_FINAL, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.RESPONSE_STARTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.SYNTHESIS_STARTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.AUDIO_STARTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.AUDIO_FINISHED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.INTERRUPTION_DETECTED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.PLAYBACK_CANCELLED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.TURN_CANCELLED, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.LISTENING_AFTER_INTERRUPTION, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.STOP_OUTPUT, self._on_voice_event)
            voice_event_bus.subscribe(VoiceEventType.ERROR, self._on_voice_event)
            self._voice_subscribed = True
            logger.info("Subscribed to VoiceEventBus")
        except Exception as e:
            logger.warning(f"Failed to subscribe to VoiceEventBus: {e}")

    def _unsubscribe_voice_events(self) -> None:
        """Unsubscribe from the VoiceEventBus."""
        if voice_event_bus is None or not self._voice_subscribed:
            return
        try:
            voice_event_bus.unsubscribe(VoiceEventType.SESSION_STARTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.SESSION_FINISHED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.TURN_FINISHED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.SPEECH_STARTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.SPEECH_STOPPED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.TRANSCRIPT_FINAL, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.RESPONSE_STARTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.SYNTHESIS_STARTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.AUDIO_STARTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.AUDIO_FINISHED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.INTERRUPTION_DETECTED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.PLAYBACK_CANCELLED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.TURN_CANCELLED, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.LISTENING_AFTER_INTERRUPTION, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.STOP_OUTPUT, self._on_voice_event)
            voice_event_bus.unsubscribe(VoiceEventType.ERROR, self._on_voice_event)
            self._voice_subscribed = False
            logger.info("Unsubscribed from VoiceEventBus")
        except Exception as e:
            logger.warning(f"Failed to unsubscribe from VoiceEventBus: {e}")

    # ── Voice State Management ──────────────────────────────────────────

    def _on_voice_event(self, event: Any) -> None:
        """Handle a VoiceEvent and update dashboard state."""
        if voice_event_bus is None or VoiceEventType is None:
            return
        try:
            event_type = event.event_type
            event_name = getattr(event_type, "value", None)
            session_id = str(getattr(event, "session_id", "") or "")
            payload = getattr(event, "payload", None)
            # VoiceEvent.payload is a plain dict, never an object.
            text = ""
            error_text = ""
            if isinstance(payload, dict):
                text = str(payload.get("transcript") or payload.get("text") or "")
                raw_error = payload.get("error")
                if raw_error:
                    error_text = str(raw_error)
            
            # Assign monotonic seq for stale event rejection
            with self._voice_lock:
                # Candidate sequence for this frame; committed only when the
                # frame actually changes what clients see, so a published seq
                # number always names a distinct frame.
                seq = self._voice_seq + 1
                
                # Map event type to state transition
                new_error = ""
                if event_name == "error" and error_text:
                    new_error = error_text
                new_state, new_transcript, new_session_id = self._map_event_to_state(
                    event_type, text, session_id
                )
                
                # Session isolation: a frame from a session that is not the
                # tracked one belongs to an earlier conversation and must not
                # overwrite this one.  Only SESSION_STARTED may adopt a new id.
                tracked_session = self._voice_session_id
                if (
                    session_id
                    and tracked_session
                    and session_id != tracked_session
                    and event_name != "session_started"
                ):
                    return
                # ``seq`` was just incremented, so this frame is the newest one.
                
                # Publish only real changes so a seq number always names a
                # distinct frame; clients rely on strict monotonic growth.
                if (
                    new_state == self._voice_state
                    and new_transcript == self._voice_transcript
                    and new_session_id == self._voice_session_id
                    and not new_error
                ):
                    return
                self._voice_state = new_state
                self._voice_transcript = new_transcript
                self._voice_session_id = new_session_id
                self._voice_seq = seq
                if new_error:
                    self._voice_error = new_error
                elif new_state != "ERROR":
                    self._voice_error = ""
                
                # Broadcast to all SSE listeners
                self._broadcast_voice_state()
        except Exception as e:
            logger.warning(
                "Error handling voice event (event_type=%s): %s",
                getattr(getattr(event, "event_type", None), "value", "unknown"),
                type(e).__name__,
            )

    def _map_event_to_state(
        self,
        event_type: Any,
        text: str | None,
        session_id: str,
    ) -> tuple[str, str, str]:
        """Map a VoiceEvent to a dashboard voice state.
        
        Returns (state, transcript, session_id).
        """
        # Default to current state preservation
        current_state = self._voice_state
        current_transcript = self._voice_transcript
        current_session_id = self._voice_session_id
        
        # Initialize event_type safely
        # VoiceEventType is a plain Enum: the payload name is ``.value``.
        raw_value = getattr(event_type, "value", None)
        if raw_value is None:
            return current_state, current_transcript, current_session_id
        
        event_name = str(raw_value)
        
        # Base state logic
        # SYNTHESIS_STARTED must not trigger SPEAKING - SPEAKING only from audio_started
        # See Phase 6: state mapping
        
        if event_name == "session_started":
            return "LISTENING", text or "", session_id or ""
        
        if event_name == "speech_started":
            return "LISTENING", text or "", session_id or ""
        
        if event_name == "speech_stopped":
            # After speech stops, stay in LISTENING if we have an active session
            # or return to IDLE if session ended
            return current_state, current_transcript, current_session_id
        
        if event_name == "transcript_final":
            # Final transcript triggers THINKING (request processing)
            return "THINKING", text or "", session_id or ""
        
        if event_name == "response_started":
            # Response generation starts - THINKING
            return "THINKING", text or "", session_id or ""
        
        if event_name == "synthesis_started":
            # Phase 6: SYNTHESIS_STARTED must NOT trigger SPEAKING
            # SPEAKING must be driven by actual playback-start events
            return "THINKING", text or "", session_id or ""
        
        if event_name == "audio_started":
            # Actual audio playback - SPEAKING
            return "SPEAKING", text or "", session_id or ""
        
        if event_name == "audio_finished":
            # Playback ended but the session did not: the conversation stays
            # open and listening.  Only SESSION_FINISHED terminates a session.
            if current_state in ("SPEAKING", "THINKING"):
                return "LISTENING", text or "", session_id or ""
            return current_state, current_transcript, current_session_id
        
        if event_name == "interruption_detected":
            # User interrupted - INTERRUPTED
            return "INTERRUPTED", text or "", session_id or ""
        
        if event_name == "playback_cancelled":
            # Playback cancelled during interruption
            return "INTERRUPTED", text or "", session_id or ""
        
        if event_name == "turn_cancelled":
            # Turn cancelled - return to listening
            return "LISTENING", text or "", session_id or ""
        
        if event_name == "listening_after_interruption":
            # Resumed listening after interruption
            return "LISTENING", text or "", session_id or ""
        
        if event_name == "turn_finished":
            # One listen->respond cycle ended; the session continues.
            if text:
                return "LISTENING", text, session_id or ""
            return "LISTENING", current_transcript, session_id or ""

        if event_name == "stop_output":
            # Local "stop speaking" exits to wake-word waiting.
            return "IDLE", "", ""

        if event_name == "error":
            # Any error - ERROR state with transcript
            return "ERROR", text or "", session_id or ""
        
        # Session finished - return to IDLE
        if event_name == "session_finished":
            return "IDLE", "", ""
        
        # Unknown event - preserve current state
        return current_state, current_transcript, current_session_id

    def _voice_snapshot_locked(self) -> dict[str, Any]:
        """Build the published voice snapshot.  Caller holds ``_voice_lock``."""
        return {
            "type": "voice_state",
            "state": self._voice_state,
            "session_id": self._voice_session_id,
            "transcript": self._voice_transcript,
            "error": self._voice_error,
            "seq": self._voice_seq,
        }

    def _broadcast_voice_state(self) -> None:
        """Broadcast the current voice state to all SSE listeners.

        Callers already hold ``_voice_lock``; holding it across the enqueue
        is what makes a listener registration and its initial snapshot
        atomic with respect to delivery.
        """
        message = json.dumps(self._voice_snapshot_locked())
        
        # Send to all listeners; remove dead ones
        dead: list[queue.Queue] = []
        for q in self._voice_listeners:
            try:
                q.put_nowait(message)
            except Exception:
                dead.append(q)
        
        for q in dead:
            self._voice_listeners.remove(q)

    def _sse_voice_generator(self) -> Iterator[str]:
        """Yield Server-Sent Events for the voice state stream.

        Registering the listener and capturing the initial snapshot happen
        inside one ``_voice_lock`` section: an event published while that
        lock is held is therefore either already in the snapshot or queued
        for this listener afterwards -- never lost, and never delivered with
        a sequence number older than the snapshot it follows.
        """
        q: queue.Queue = queue.Queue()
        with self._voice_lock:
            self._voice_listeners.append(q)
            snapshot = self._voice_snapshot_locked()

        try:
            yield f"data: {json.dumps(snapshot)}\n\n"
            while not self._voice_shutdown.is_set():
                try:
                    data = q.get(timeout=1.0)
                except queue.Empty:
                    # Send heartbeat keepalive
                    yield f"data: {json.dumps({'type': 'heartbeat', 'seq': self._voice_seq})}\n\n"
                    continue
                if data is None:
                    # Shutdown sentinel: end the stream instead of leaving
                    # the generator (and its heartbeat loop) orphaned.
                    break
                yield f"data: {data}\n\n"
        finally:
            with self._voice_lock:
                if q in self._voice_listeners:
                    self._voice_listeners.remove(q)

    # ── Voice Control Endpoints ─────────────────────────────────────────

    def _controller_session_flag(self, controller: Any) -> bool | None:
        """The controller's own session-ownership flag, or None if absent.

        Authoritative when present: it reflects a live conversation even
        before the session id reaches this mirror.
        """
        target = getattr(controller, "session_controller", None) or controller
        active = getattr(target, "has_active_session", None)
        return active if isinstance(active, bool) else None

    def _require_voice_controller(self) -> Any:
        """Return the attached orchestrator, or fail truthfully."""
        controller = self._voice_controller
        if controller is None:
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice is not running in this process. Start the dashboard with "
                "the voice runtime: python live_voice.py --dashboard",
                "voice_unavailable",
            )
        return controller

    def _voice_dispatch(self, call: Callable[[], Any]) -> Any:
        """Run one controller call on the loop that owns the voice runtime.

        The dashboard serves requests from its own thread and event loop while
        the orchestrator lives on the voice runtime's loop.  Awaiting a
        controller coroutine on the wrong loop would bind its locks, queues and
        audio tasks to that loop, so control calls are submitted to the owning
        loop instead.
        """
        loop = self._voice_loop
        if loop is not None and loop.is_running():

            async def _invoke() -> Any:
                result = call()
                if inspect.isawaitable(result):
                    return await result
                return result

            future = asyncio.run_coroutine_threadsafe(_invoke(), loop)
            return future.result(timeout=self._request_timeout)
        result = call()
        if inspect.isawaitable(result):
            close = getattr(result, "close", None)
            if callable(close):
                close()
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice runtime is not available on a running loop.",
                "voice_unavailable",
            )
        return result

    def _publish_voice_state(
        self,
        *,
        state: str | None = None,
        session_id: str | None = None,
        transcript: str | None = None,
        error: str | None = None,
    ) -> None:
        """Update the published snapshot and notify SSE listeners."""
        with self._voice_lock:
            if state is not None:
                self._voice_state = state
            if session_id is not None:
                self._voice_session_id = session_id
            if transcript is not None:
                self._voice_transcript = transcript
            if error is not None:
                self._voice_error = error
            if self._voice_state in ("IDLE", "LISTENING"):
                self._voice_error = ""
            self._voice_seq += 1
            self._broadcast_voice_state()

    def handle_voice_start(self, session_token: str) -> dict[str, Any]:
        """Start a voice session through the authoritative orchestrator."""
        controller = self._require_voice_controller()
        # Already running is not an error: the interface must adopt the live
        # session instead of showing "already active" as a failed Start.
        if self._controller_session_flag(controller):
            with self._voice_lock:
                state = self._voice_state
                session_id = self._voice_session_id
            return {
                "ok": True,
                "already_active": True,
                "state": state,
                "session_id": session_id,
                "message": "Voice session is already active.",
            }
        if getattr(controller, "is_initialized", True) is False:
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice engine is not initialized.",
                "voice_unavailable",
            )
        starter = getattr(controller, "start_listening", None)
        if not callable(starter):
            starter = getattr(controller, "start_session", None)
        if not callable(starter):
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice controller cannot start a session.",
                "voice_unsupported",
            )
        try:
            session_id = self._voice_dispatch(starter)
        except DashboardError:
            raise
        except (TimeoutError, asyncio.TimeoutError):
            raise DashboardError(
                HTTPStatus.GATEWAY_TIMEOUT,
                "Voice session start timed out.",
                "voice_timeout",
            ) from None
        except RuntimeError:
            raise DashboardError(
                HTTPStatus.CONFLICT,
                "A voice session is already active.",
                "voice_conflict",
            ) from None
        except Exception as exc:
            logger.warning("Voice start failed (error_type=%s)", type(exc).__name__)
            raise DashboardError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Voice session could not start.",
                "voice_start_failed",
            ) from None
        if not isinstance(session_id, str) or not session_id:
            raise DashboardError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Voice session did not start.",
                "voice_start_failed",
            )
        self._publish_voice_state(
            state="LISTENING", session_id=session_id, error=""
        )
        self._record_activity(
            kind="voice_session_started",
            summary="Started a voice session.",
            source="voice",
            metadata={"session_id": session_id},
        )
        return {
            "ok": True,
            "state": "LISTENING",
            "session_id": session_id,
            "message": "Voice session started.",
        }

    def handle_voice_stop(self, session_token: str) -> dict[str, Any]:
        """Stop the active voice session through the orchestrator."""
        controller = self._require_voice_controller()
        # Truthful stop: with nothing running, terminating is not a success
        # and must not publish a fabricated IDLE transition.  The published
        # session id stands in only when the controller exposes no flag
        # (a minimal control double), never as a second authority.
        active = self._controller_session_flag(controller)
        if active is None:
            with self._voice_lock:
                active = bool(self._voice_session_id)
        if not active:
            raise DashboardError(
                HTTPStatus.CONFLICT,
                "No voice session is active.",
                "voice_idle",
            )
        stopper = getattr(controller, "stop_listening", None)
        if not callable(stopper):
            stopper = getattr(controller, "stop_session", None)
        if not callable(stopper):
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice controller cannot stop a session.",
                "voice_unsupported",
            )
        try:
            self._voice_dispatch(stopper)
        except DashboardError:
            raise
        except (TimeoutError, asyncio.TimeoutError):
            raise DashboardError(
                HTTPStatus.GATEWAY_TIMEOUT,
                "Voice session stop timed out.",
                "voice_timeout",
            ) from None
        except Exception as exc:
            logger.warning("Voice stop failed (error_type=%s)", type(exc).__name__)
            raise DashboardError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Voice session could not stop.",
                "voice_stop_failed",
            ) from None
        if self._controller_session_flag(controller):
            raise DashboardError(
                HTTPStatus.CONFLICT,
                "Voice session is still active.",
                "voice_stop_failed",
            )
        self._publish_voice_state(state="IDLE", session_id="", transcript="")
        self._record_activity(
            kind="voice_session_stopped",
            summary="Stopped the voice session.",
            source="voice",
        )
        return {
            "ok": True,
            "state": "IDLE",
            "message": "Voice session stopped.",
        }

    def handle_voice_interrupt(self, session_token: str) -> dict[str, Any]:
        """Interrupt current playback through the session controller.

        The controller's own barge-in machinery does the work; the dashboard
        only asks for it.  Emitting an event on the bus (the previous
        implementation) signalled nobody: the controller is the producer of
        interruption events, never a consumer of them.
        """
        controller = self._require_voice_controller()
        target = getattr(controller, "session_controller", None) or controller
        interrupt = getattr(target, "interrupt_output", None)
        if not callable(interrupt):
            raise DashboardError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Voice controller cannot interrupt output.",
                "voice_unsupported",
            )
        try:
            interrupted = self._voice_dispatch(interrupt)
        except DashboardError:
            raise
        except (TimeoutError, asyncio.TimeoutError):
            raise DashboardError(
                HTTPStatus.GATEWAY_TIMEOUT,
                "Voice interruption timed out.",
                "voice_timeout",
            ) from None
        except Exception as exc:
            logger.warning("Voice interrupt failed (error_type=%s)", type(exc).__name__)
            raise DashboardError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Voice output could not be interrupted.",
                "voice_interrupt_failed",
            ) from None
        if not interrupted:
            raise DashboardError(
                HTTPStatus.CONFLICT,
                "JARVIS is not speaking.",
                "voice_idle",
            )
        with self._voice_lock:
            state = self._voice_state
        return {
            "ok": True,
            "state": state,
            "message": "Playback interrupted.",
        }

    # ── Dashboard Voice State Endpoint ──────────────────────────────────

    def handle_voice_state(self, session_token: str) -> dict[str, Any]:
        """Return current authoritative voice state snapshot."""
        with self._voice_lock:
            snapshot = {
                "ok": True,
                "state": self._voice_state,
                "session_id": self._voice_session_id,
                "transcript": self._voice_transcript,
                "error": self._voice_error,
                "seq": self._voice_seq,
                # Truthful availability: the interface disables the controls
                # when no voice runtime is attached to this process.
                "available": self._voice_controller is not None,
            }
        
        # Emit initial snapshot to SSE if not already connected
        # (clients will get it on connect)
        return snapshot

    # ── Command-centre services ─────────────────────────────────────────

    def _record_activity(
        self,
        kind: str,
        summary: str,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Append one bounded activity record; never stores message text."""
        try:
            self._store_services.append_activity(
                kind=kind, summary=summary, source=source, metadata=metadata
            )
        except Exception:  # pragma: no cover - observability must not fail a turn
            logger.debug("Activity record failed")

    def _capability_registry(self) -> CapabilityRegistry:
        supported, detail = screen_capture_supported()
        return CapabilityRegistry(
            voice_available=self._voice_controller is not None,
            reports_available=bool(self._store_services.health().get("available")),
            store_available=self._store is not None,
            screen_available=supported,
            screen_detail=detail,
            ocr_available=ocr_supported(),
            task_available=self._task_manager is not None,
            research_available=self._research_available,
            gmail_configured=gmail_connector_configured(),
            finance_configured=finance_source_configured(),
        )

    def _briefing_service(self) -> BriefingService:
        return BriefingService(
            store=self._store_services,
            conversation_store=self._store,
            voice_available=self._voice_controller is not None,
            screen_status=self._screen.status(),
            task_available=self._task_manager is not None,
            research_available=self._research_available,
            gmail_configured=gmail_connector_configured(),
            finance_configured=finance_source_configured(),
        )

    def handle_overview(self, session_token: str) -> dict[str, Any]:
        with self._voice_lock:
            voice = {
                "available": self._voice_controller is not None,
                "state": self._voice_state,
                "session_id": self._voice_session_id,
            }
        latest = self._briefing_service().latest()
        try:
            conversations = self._store.list_conversations()
        except Exception:  # pragma: no cover - defensive boundary
            conversations = []
        activity = self._activity_feed(limit=8)
        return {
            "ok": True,
            "server_time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "voice": voice,
            "capabilities": self._capability_registry().snapshot(),
            "counts": {
                "conversations": len(conversations),
                "reports": self._store_services.count_reports(),
                "activity": len(activity),
            },
            "latest_briefing": latest,
            "recent_activity": activity[:6],
        }

    def handle_conversations(self, query: str = "") -> dict[str, Any]:
        summaries = self._store.list_conversations()
        needle = (query or "").strip().lower()
        if needle:
            summaries = [
                item
                for item in summaries
                if needle in str(item.get("title", "")).lower()
            ]
        return {"ok": True, "conversations": summaries}

    def handle_conversation_detail(self, conversation_id: str) -> dict[str, Any]:
        turns = self._store.messages(conversation_id)
        if not turns and not self._store.is_known(conversation_id):
            raise DashboardError(HTTPStatus.NOT_FOUND, "Conversation not found.", "not_found")
        return {
            "ok": True,
            "conversation_id": conversation_id,
            "messages": [
                {
                    "turn_id": turn.turn_id,
                    "role": turn.role,
                    "text": turn.text,
                    "source": turn.source,
                    "created_at": turn.created_at,
                }
                for turn in turns
            ],
        }

    def handle_select_conversation(
        self, session_token: str, conversation_id: str
    ) -> dict[str, Any]:
        try:
            selected = self._store.select(conversation_id)
        except KeyError:
            raise DashboardError(
                HTTPStatus.NOT_FOUND, "Conversation not found.", "not_found"
            ) from None
        except ValueError:
            raise DashboardError(
                HTTPStatus.BAD_REQUEST,
                "conversation_id is required.",
                "invalid_conversation",
            ) from None
        with self._sessions_lock:
            self._sessions[session_token] = selected
            self._sessions.move_to_end(session_token)
        return self.handle_state(session_token)

    def handle_reports(self, category: str = "", query: str = "") -> dict[str, Any]:
        reports = self._store_services.list_reports(
            category=category or None, query=query or None, limit=100
        )
        return {
            "ok": True,
            "categories": category_definitions(),
            "reports": [report.to_dict(include_details=False) for report in reports],
        }

    def handle_report_detail(self, report_id: str) -> dict[str, Any]:
        report = self._store_services.get_report(report_id)
        if report is None:
            raise DashboardError(HTTPStatus.NOT_FOUND, "Report not found.", "not_found")
        return {"ok": True, "report": report.to_dict()}

    def handle_report_export(self, report_id: str) -> tuple[str, str]:
        report = self._store_services.get_report(report_id)
        if report is None:
            raise DashboardError(HTTPStatus.NOT_FOUND, "Report not found.", "not_found")
        lines = [
            f"# {report.title}",
            "",
            f"- Category: {report.category}",
            f"- Created: {report.created_at}",
            f"- Period: {report.period_start} -> {report.period_end}",
            "",
            report.summary,
            "",
        ]
        details = report.details if isinstance(report.details, dict) else {}
        sections = details.get("sections")
        if isinstance(sections, dict):
            for key, items in sections.items():
                lines.append(f"## {str(key).replace('_', ' ').title()}")
                if not items:
                    lines.append("_No recorded items._")
                for item in items if isinstance(items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    lines.append(
                        f"- [{item.get('kind', 'fact')}] {item.get('text', '')} "
                        f"({item.get('source', 'unknown')}, {item.get('timestamp', '')})"
                    )
                lines.append("")
        lines.append("## Sources")
        for source in report.sources:
            if isinstance(source, dict):
                lines.append(
                    f"- {source.get('label')}: {source.get('status')} -- {source.get('detail')}"
                )
        filename = (
            re.sub(r"[^A-Za-z0-9_.-]+", "-", report.title).strip("-")
            or report.report_id
        )
        return f"{filename}.md", "\n".join(lines) + "\n"

    def handle_briefing(self, kind: str = "daily") -> dict[str, Any]:
        try:
            return self._briefing_service().generate(kind)
        except ValueError as exc:
            raise DashboardError(
                HTTPStatus.BAD_REQUEST, str(exc), "invalid_briefing"
            ) from None

    def handle_briefing_overview(self) -> dict[str, Any]:
        service = self._briefing_service()
        return {
            "ok": True,
            "latest": service.latest(),
            "history": [
                report.to_dict(include_details=False)
                for report in self._store_services.list_reports(limit=20)
                if report.category in ("daily_briefing", "weekly_briefing")
            ],
        }

    def _activity_feed(self, limit: int = 50) -> list[dict[str, Any]]:
        try:
            items = self._store_services.list_activity(limit=limit)
        except Exception:  # pragma: no cover - defensive boundary
            items = []
        voice_items: list[dict[str, Any]] = []
        if voice_event_bus is not None:
            try:
                for event in voice_event_bus.get_history(limit=limit):
                    event_type = getattr(event.event_type, "value", str(event.event_type))
                    voice_items.append(
                        {
                            "id": f"voice:{event.event_id}",
                            "timestamp": time.strftime(
                                "%Y-%m-%dT%H:%M:%S%z", time.localtime(event.timestamp)
                            ),
                            "kind": f"voice_{event_type}",
                            "summary": f"Voice event: {str(event_type).replace('_', ' ')}",
                            "source": "voice_runtime",
                            "metadata": {},
                        }
                    )
            except Exception:  # pragma: no cover - defensive boundary
                voice_items = []
        merged = items + voice_items
        merged.sort(key=lambda item: str(item.get("timestamp", "")), reverse=True)
        return merged[:limit]

    def handle_activity(self, limit: int = 50) -> dict[str, Any]:
        return {"ok": True, "activity": self._activity_feed(limit=limit)}

    def handle_integrations(self) -> dict[str, Any]:
        return {
            "ok": True,
            "capabilities": self._capability_registry().snapshot(),
            "gmail": {
                "configured": gmail_connector_configured(),
                "mode": "read-only",
                "account": "not configured",
                "detail": "No Gmail connector is configured; JARVIS will not invent email data.",
            },
            "finance": {
                "configured": finance_source_configured(),
                "mode": "reporting-only",
                "detail": "No financial account is authorized; no balances or transactions are shown.",
            },
        }

    def _health_checks(self) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        store_health = self._store_services.health()
        checks.append(
            {
                "id": "report_store",
                "label": "Report & activity storage",
                "status": "ok" if store_health.get("available") else "error",
                "detail": "Writable local database."
                if store_health.get("available")
                else "Unavailable.",
            }
        )
        try:
            self._store.active_id()
            conversation_ok = True
        except Exception:  # pragma: no cover - defensive boundary
            conversation_ok = False
        checks.append(
            {
                "id": "conversation_store",
                "label": "Conversation store",
                "status": "ok" if conversation_ok else "error",
                "detail": "Shared store readable." if conversation_ok else "Not readable.",
            }
        )
        checks.append(
            {
                "id": "voice_runtime",
                "label": "Voice runtime",
                "status": "ok" if self._voice_controller is not None else "degraded",
                "detail": "Attached."
                if self._voice_controller is not None
                else "Not attached to this process.",
            }
        )
        screen_status = self._screen.status()
        checks.append(
            {
                "id": "screen_context",
                "label": "Screen context",
                "status": "ok" if screen_status.get("supported") else "unavailable",
                "detail": "Read-only capture available."
                if screen_status.get("supported")
                else "Unsupported on this host.",
            }
        )
        return checks

    def handle_system_health(self) -> dict[str, Any]:
        checks = self._health_checks()
        return {
            "ok": True,
            "checks": checks,
            "overall": "ok" if all(c["status"] == "ok" for c in checks) else "degraded",
            "screen": self._screen.status(),
            "uptime_seconds": round(time.monotonic() - self._started_at, 1),
        }

    def handle_system_health_report(self) -> dict[str, Any]:
        """Persist an observed system-health report (no simulated metrics)."""
        checks = self._health_checks()
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        failing = [check for check in checks if check.get("status") != "ok"]
        items = [
            {
                "id": check["id"],
                "text": f"{check['label']}: {check['detail']}",
                "timestamp": now,
                "source": "system_health",
                "kind": "fact",
            }
            for check in checks
        ]
        report = self._store_services.create_report(
            category="system_health",
            title=f"System Health — {time.strftime('%d %b %Y %H:%M')}",
            summary=(
                f"{len(checks) - len(failing)} of {len(checks)} checks healthy."
                if failing
                else f"All {len(checks)} checks healthy."
            ),
            details={
                "kind": "system_health",
                "checks": checks,
                "sections": {"system_issues": items if failing else []},
                "coverage": [
                    {
                        "id": "runtime",
                        "label": "Dashboard runtime",
                        "status": "connected",
                        "detail": "Checks read from this process.",
                    }
                ],
                "interpretation_definition": "No model interpretation; checks are observed.",
            },
            sources=[
                {
                    "id": "runtime",
                    "label": "Dashboard runtime",
                    "status": "connected",
                    "detail": "Observed health checks.",
                }
            ],
            period_start=now,
            period_end=now,
        )
        self._record_activity(
            kind="report_created",
            summary="Generated a system health report.",
            source="reports",
            metadata={"report_id": report.report_id},
        )
        payload = report.to_dict()
        payload["ok"] = True
        return payload

    def handle_tasks(self) -> dict[str, Any]:
        if self._task_manager is None:
            return {
                "ok": True,
                "available": False,
                "detail": "No task manager is attached to this dashboard process.",
                "tasks": [],
            }
        try:
            loop = self._loop
            if loop is None:
                raise RuntimeError("Dashboard event loop not running")
            tasks = asyncio.run_coroutine_threadsafe(
                self._list_tasks(), loop
            ).result(timeout=10.0)
            return {
                "ok": True,
                "available": True,
                "detail": "Task manager attached.",
                "tasks": [t.to_dict() for t in tasks],
            }
        except Exception as exc:
            return {
                "ok": True,
                "available": True,
                "detail": f"Task manager attached, but listing failed: {type(exc).__name__}",
                "tasks": [],
            }

    async def _list_tasks(self) -> list:
        """List all tasks from the task manager."""
        return await self._task_manager.list_tasks()
    async def handle_task_create(self) -> dict[str, Any]:
        """Create a new task."""
        try:
            # Parse request body for task details
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length > 0:
                body = self.rfile.read(content_length)
                data = json.loads(body)
            else:
                data = {}

            name = data.get("name", "")
            if not name:
                return {"ok": False, "error": "Task name is required", "code": "validation_error"}

            scheduled_at = data.get("scheduled_at")
            if scheduled_at:
                # Parse the datetime string
                from datetime import UTC, datetime
                parsed = datetime.fromisoformat(scheduled_at)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                scheduled_at = parsed
            else:
                scheduled_at = None

            max_attempts = data.get("max_attempts", 1)
            idempotency_key = data.get("idempotency_key")

            task = await self._task_manager.create_task(
                name,
                scheduled_at=scheduled_at,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
            )
            return {"ok": True, "task": task.to_dict()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    async def handle_task_list(self, state: str = "", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """List tasks, optionally filtered by state."""
        try:
            state_enum = None
            if state:
                from kernel.interfaces.task_manager import TaskState
                state_enum = TaskState(state)
            tasks = asyncio.run_coroutine_threadsafe(
                self._task_manager.list_tasks(state=state_enum, limit=limit, offset=offset),
                self._loop,
            ).result(timeout=10.0)
            return {"ok": True, "tasks": [t.to_dict() for t in tasks]}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    async def handle_task_detail(self, task_id: str) -> dict[str, Any]:
        """Get details of a specific task."""
        try:
            task = asyncio.run_coroutine_threadsafe(
                self._task_manager.get_task(task_id), self._loop
            ).result(timeout=10.0)
            if task is None:
                return {"ok": False, "error": "Task not found", "code": "not_found"}
            return {"ok": True, "task": task.to_dict()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    async def handle_task_cancel(self, task_id: str) -> dict[str, Any]:
        """Cancel a task."""
        try:
            task = asyncio.run_coroutine_threadsafe(
                self._task_manager.cancel_task(task_id), self._loop
            ).result(timeout=10.0)
            return {"ok": True, "task": task.to_dict()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    async def handle_task_retry(self, task_id: str) -> dict[str, Any]:
        """Retry a failed task."""
        try:
            task = asyncio.run_coroutine_threadsafe(
                self._task_manager.list_tasks(state=TaskState.FAILED), self._loop
            ).result(timeout=10.0)
            # Find the task and retry it
            for t in tasks:
                if t.task_id == task_id:
                    # Reset to QUEUED state
                    new_task = await self._task_manager._transition(
                        task_id, TaskState.QUEUED, increment_attempt=False
                    )
                    return {"ok": True, "task": new_task.to_dict()}
            return {"ok": False, "error": "Task not found or not in FAILED state", "code": "validation_error"}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    async def handle_task_enable(self, task_id: str) -> dict[str, Any]:
        """Enable a task."""
        try:
            task = asyncio.run_coroutine_threadsafe(
                self._task_manager.list_tasks(), self._loop
            ).result(timeout=10.0)
            for t in task:
                if t.task_id == task_id:
                    # Ensure task is not disabled
                    new_task = await self._task_manager._transition(
                        task_id, TaskState.QUEUED, increment_attempt=False
                    )
                    return {"ok": True, "task": new_task.to_dict()}
            return {"ok": False, "error": "Task not found", "code": "not_found"}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "code": "execution_error"}

    def handle_research(self) -> dict[str, Any]:
        reports = self._store_services.list_reports(category="research", limit=50)
        return {
            "ok": True,
            "available": self._research_available,
            "detail": "Research backend attached."
            if self._research_available
            else "No research backend is attached to this dashboard process.",
            "reports": [report.to_dict(include_details=False) for report in reports],
        }

    def handle_screen_status(self) -> dict[str, Any]:
        return {"ok": True, **self._screen.status()}

    def handle_screen_capture(self, include_image: bool = True) -> dict[str, Any]:
        result = self._screen.capture(include_image=include_image)
        if result.get("ok"):
            context = result.get("context") or {}
            self._record_activity(
                kind="screen_capture",
                summary="Captured screen context on request.",
                source="visual_intelligence",
                metadata={
                    "application": context.get("application", ""),
                    "has_text": bool(context.get("text")),
                },
            )
        return result

    def handle_screen_monitor(
        self, action: str, interval_seconds: float = 15.0
    ) -> dict[str, Any]:
        if action == "start":
            result = self._screen.start_monitoring(interval_seconds)
            if result.get("ok") and not result.get("already_active"):
                self._record_activity(
                    kind="screen_monitoring_started",
                    summary=(
                        "Started explicit screen monitoring at "
                        f"{result.get('interval_seconds')}s intervals."
                    ),
                    source="visual_intelligence",
                )
            return result
        if action == "stop":
            result = self._screen.stop_monitoring()
            self._record_activity(
                kind="screen_monitoring_stopped",
                summary="Stopped screen monitoring.",
                source="visual_intelligence",
            )
            return result
        raise DashboardError(
            HTTPStatus.BAD_REQUEST,
            "action must be 'start' or 'stop'.",
            "invalid_action",
        )


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "JarvisDashboard/1.0"

    @property
    def dashboard(self) -> DashboardServer:
        return self.server.dashboard  # type: ignore[attr-defined]

    # No request bodies, cookies, or messages in the access log.
    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("%s %s", self.command, self.path)

    def do_GET(self) -> None:
        try:
            self._guard_host_and_origin()
            path = urlparse(self.path).path
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"status": "ok"})
                return
            if path in _STATIC_ROUTES:
                self._send_static(path)
                return
            if path == "/api/state":
                session = self._session()
                self._send_json(HTTPStatus.OK, self.dashboard.handle_state(session))
                return
            if path == "/api/voice/state":
                session = self._session()
                self._send_json(HTTPStatus.OK, self.dashboard.handle_voice_state(session))
                return
            if path == "/api/voice/events":
                # SSE endpoint for voice state stream
                # Set headers for SSE
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")  # disable nginx buffering
                self.end_headers()
                # Generate SSE stream
                try:
                    for line in self.dashboard._sse_voice_generator():
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Normal browser reconnect/close: the client went away.
                    # No traceback and no noisy warning is warranted here.
                    self.close_connection = True
                    logger.debug("SSE client disconnected")
                except Exception as e:
                    self.close_connection = True
                    logger.warning("SSE voice stream error: %s", type(e).__name__)
                return
            if path == "/api/overview":
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_overview(self._session())
                )
                return
            if path == "/api/conversations":
                self._send_json(
                    HTTPStatus.OK,
                    self.dashboard.handle_conversations(
                        self._query_param("q") or ""
                    ),
                )
                return
            if path.startswith("/api/conversations/"):
                conversation_id = path[len("/api/conversations/") :]
                self._send_json(
                    HTTPStatus.OK,
                    self.dashboard.handle_conversation_detail(conversation_id),
                )
                return
            if path == "/api/reports":
                self._send_json(
                    HTTPStatus.OK,
                    self.dashboard.handle_reports(
                        category=self._query_param("category") or "",
                        query=self._query_param("q") or "",
                    ),
                )
                return
            if path.startswith("/api/reports/"):
                remainder = path[len("/api/reports/") :]
                if remainder.endswith("/export"):
                    report_id = remainder[: -len("/export")]
                    filename, body = self.dashboard.handle_report_export(report_id)
                    self._send_download(filename, body)
                    return
                self._send_json(
                    HTTPStatus.OK,
                    self.dashboard.handle_report_detail(remainder),
                )
                return
            if path == "/api/briefing":
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_briefing_overview()
                )
                return
            if path == "/api/activity":
                limit = self._query_param("limit") or "50"
                try:
                    bounded = max(1, min(int(limit), 200))
                except ValueError:
                    bounded = 50
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_activity(limit=bounded)
                )
                return
            if path == "/api/integrations":
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_integrations()
                )
                return
            if path == "/api/system/health":
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_system_health()
                )
                return
            if path == "/api/tasks":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_tasks())
                return
            if path == "/api/task/create":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_task_create())
                return
            if path == "/api/task/list":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_task_list())
                return
            if path == "/api/task/detail":
                # Get task_id from query string
                from urllib.parse import urlparse, parse_qs
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                task_id = qs.get("id", [None])[0]
                if task_id:
                    self._send_json(HTTPStatus.OK, self.dashboard.handle_task_detail(task_id))
                else:
                    self._send_json(HTTPStatus.BadRequest, {"error": "Missing task id", "code": "validation_error"})
                return
            if path == "/api/task/cancel":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_task_cancel())
                return
            if path == "/api/task/retry":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_task_retry())
                return
            if path == "/api/task/enable":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_task_enable())
                return
            if path == "/api/research":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_research())
                return
            if path == "/api/screen/status":
                self._send_json(
                    HTTPStatus.OK, self.dashboard.handle_screen_status()
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found.", "code": "not_found"})
        except DashboardError as exc:
            self._send_json(exc.status, {"error": exc.message, "code": exc.code})
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.warning("Dashboard GET failed (error_type=%s)", type(exc).__name__)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Internal error.", "code": "internal_error"},
            )

    def do_POST(self) -> None:
        body_read = False
        try:
            self._guard_host_and_origin()
            path = urlparse(self.path).path
            post_paths = (
                "/api/command",
                "/api/conversation/new",
                "/api/voice/start",
                "/api/voice/stop",
                "/api/voice/interrupt",
                "/api/conversations/select",
                "/api/briefing",
                "/api/reports/system_health",
                "/api/screen/capture",
                "/api/screen/monitor",
                "/api/task/cancel",
                "/api/task/retry",
            )
            if path not in post_paths:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found.", "code": "not_found"})
                return
            self._guard_csrf()
            # Drain the request body exactly once, before dispatch.  On a
            # keep-alive connection an unread body is parsed as the next
            # request line (e.g. "{}GET /api/voice/state" -> 501), so even
            # endpoints that ignore the payload must consume it.
            body = self._read_request_body()
            body_read = True
            session = self._session()
            if path == "/api/conversation/new":
                self._send_json(HTTPStatus.OK, self.dashboard.handle_new_conversation(session))
                return
            if path == "/api/voice/start":
                result = self.dashboard.handle_voice_start(session)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/voice/stop":
                result = self.dashboard.handle_voice_stop(session)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/voice/interrupt":
                result = self.dashboard.handle_voice_interrupt(session)
                self._send_json(HTTPStatus.OK, result)
                return
            payload = self._decode_json_body(body)
            if path == "/api/conversations/select":
                result = self.dashboard.handle_select_conversation(
                    session, str(payload.get("conversation_id") or "")
                )
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/briefing":
                kind = str(payload.get("kind") or "daily")
                result = self.dashboard.handle_briefing(kind)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/reports/system_health":
                result = self.dashboard.handle_system_health_report()
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/screen/capture":
                result = self.dashboard.handle_screen_capture(
                    include_image=bool(payload.get("include_image", True))
                )
                self._send_json(
                    HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT,
                    result,
                )
                return
            if path == "/api/screen/monitor":
                action = str(payload.get("action") or "")
                try:
                    interval = float(payload.get("interval_seconds") or 15.0)
                except (TypeError, ValueError):
                    interval = 15.0
                result = self.dashboard.handle_screen_monitor(action, interval)
                self._send_json(
                    HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT,
                    result,
                )
                return
            message = payload.get("message")
            result = self.dashboard.handle_command(session, message)
            self._send_json(HTTPStatus.OK, result)
        except DashboardError as exc:
            if not body_read:
                # The rejected request may still carry an unread body; do not
                # reuse this connection and desync the next request line.
                self.close_connection = True
            self._send_json(exc.status, {"error": exc.message, "code": exc.code})
        except Exception as exc:  # pragma: no cover - defensive boundary
            self.close_connection = True
            logger.warning("Dashboard POST failed (error_type=%s)", type(exc).__name__)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Internal error.", "code": "internal_error"},
            )

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------
    def _guard_host_and_origin(self) -> None:
        host = self.headers.get("Host", "")
        parsed = urlparse(f"//{host}")
        if parsed.hostname not in _LOOPBACK_HOSTS:
            raise DashboardError(HTTPStatus.FORBIDDEN, "Forbidden.", "bad_host")
        if self.dashboard.port and parsed.port not in (None, self.dashboard.port):
            raise DashboardError(HTTPStatus.FORBIDDEN, "Forbidden.", "bad_host")
        origin = self.headers.get("Origin")
        if origin:
            origin_url = urlparse(origin)
            if (
                origin_url.scheme != "http"
                or origin_url.hostname not in _LOOPBACK_HOSTS
                or origin_url.netloc != host
            ):
                raise DashboardError(HTTPStatus.FORBIDDEN, "Cross-origin request refused.", "bad_origin")
        referer = self.headers.get("Referer")
        if referer and not origin:
            referer_url = urlparse(referer)
            if referer_url.netloc != host:
                raise DashboardError(
                    HTTPStatus.FORBIDDEN, "Cross-origin request refused.", "bad_origin"
                )

    def _guard_csrf(self) -> None:
        supplied = self.headers.get(CSRF_HEADER, "")
        if not supplied or not secrets.compare_digest(supplied, self.dashboard.csrf_token):
            raise DashboardError(HTTPStatus.FORBIDDEN, "Invalid request token.", "bad_csrf")
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise DashboardError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "Expected application/json.",
                "bad_content_type",
            )

    def _session(self) -> str:
        cookie_header = self.headers.get("Cookie")
        if cookie_header:
            try:
                cookie = SimpleCookie()
                cookie.load(cookie_header)
                token = cookie.get(SESSION_COOKIE)
                if token and _TOKEN_PATTERN.match(token.value):
                    return token.value
            except Exception:  # pragma: no cover - malformed cookie
                pass
        token = secrets.token_urlsafe(24)
        self._set_cookie = token
        return token

    def _read_request_body(self) -> bytes:
        """Read this request's body exactly once, whatever the endpoint."""
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise DashboardError(HTTPStatus.LENGTH_REQUIRED, "Content-Length required.", "no_length")
        try:
            length = int(raw_length)
        except ValueError:
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.", "bad_length") from None
        if length > self.dashboard._max_body_bytes:
            raise DashboardError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request too large.", "too_large")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _decode_json_body(self, body: bytes) -> dict[str, Any]:
        if not body:
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Empty request body.", "empty_body")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Invalid JSON body.", "bad_json") from None
        if not isinstance(payload, dict):
            raise DashboardError(HTTPStatus.BAD_REQUEST, "Invalid request body.", "bad_body")
        return payload

    # ------------------------------------------------------------------
    # Responses
    # ------------------------------------------------------------------
    def _send_static(self, route: str) -> None:
        asset = self.dashboard._static.get(route)
        if asset is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found.", "code": "not_found"})
            return
        body, content_type = asset
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; "
            # The vendored ShipNotes orb injects one fixed inline shadow-root
            # stylesheet; allow exactly that hash, not inline styles generally.
            "style-src 'self' 'sha256-YFBBVByiEFBSio+HcEuLW4XwwoQQSYr8takMRjW6EiM='; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_download(self, filename: str, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/markdown; charset=utf-8")
        self.send_header(
            "Content-Disposition", f'attachment; filename="{filename}"'
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _query_param(self, name: str) -> str | None:
        params = parse_qs(urlparse(self.path).query)
        values = params.get(name)
        return values[0] if values else None

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        token = getattr(self, "_set_cookie", None)
        if token:
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict",
            )
        self.end_headers()
        self.wfile.write(body)
