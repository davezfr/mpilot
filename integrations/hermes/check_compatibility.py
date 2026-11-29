#!/usr/bin/env python3
"""Offline qbot/Hermes contract probe. Run with the installed Hermes interpreter."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from concurrent.futures import Future
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class CompatibilityError(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise CompatibilityError(reason)


def load_plugin(profile_home: Path, name: str):
    path = profile_home / "plugins" / name / "__init__.py"
    require(path.is_file(), f"missing plugin: {name}")
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    require(spec is not None and spec.loader is not None, f"cannot load plugin: {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.modules["hermes_plugins." + name.replace("-", "_")] = module
    spec.loader.exec_module(module)
    return module


def clarify_arguments(schema, question):
    parameters = schema.get("parameters", {})
    properties = parameters.get("properties", {})
    if properties.get("questions", {}).get("type") == "array":
        item_schema = properties["questions"].get("items", {})
        item = item_schema.get("properties", {})
        require("question" in item and "choices" in item, "unsupported clarify question fields")
        require(set(parameters.get("required", [])) <= {"questions"}
                and set(item_schema.get("required", [])) <= set(question),
                "unsupported required clarify fields")
        return {"questions": [question]}
    require("question" in properties and "choices" in properties, "unsupported clarify schema")
    require(set(parameters.get("required", [])) <= set(question), "unsupported required clarify fields")
    return dict(question)


class Registration:
    """Capture the supported register(ctx) contract without loading other plugins."""

    def __init__(self):
        self.hooks = {}
        self.platforms = {}

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_platform(self, *, name, **kwargs):
        self.platforms[name] = kwargs


def gateway_callback(clarify_tool, single_callback):
    """Use the installed gateway batch dispatcher, including its Telegram skip hint."""
    if "question" in inspect.signature(clarify_tool).parameters:
        return single_callback

    def dispatch(questions):
        from gateway.config import Platform
        from gateway.run_turn_runner import TurnRunner

        runner = SimpleNamespace(
            _ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.TELEGRAM)),
            _approval_owner=None,
            _ask_clarify_question=lambda question, choices, multi_select, rearm=True:
                (single_callback(question, choices, multi_select), True),
        )
        return TurnRunner._clarify_callback_sync(runner, questions)

    return dispatch


async def check_rendering(adapter, question):
    adapter._bot = SimpleNamespace()
    adapter._send_message_with_thread_fallback = AsyncMock(return_value=SimpleNamespace(message_id=1))
    result = await adapter.send_clarify("1", question["question"], question["choices"], "probe", "probe")
    require(result.success, "custom clarify rendering failed")
    sent = adapter._send_message_with_thread_fallback.call_args
    require(sent is not None, "custom clarify sender was bypassed")
    buttons = [button for row in sent.kwargs["reply_markup"].inline_keyboard for button in row]
    require([b.text for b in buttons] == ["1", "2"], "custom clarify button labels changed")
    require([b.callback_data for b in buttons] == ["cl:probe:0", "cl:probe:1"], "clarify callback routing changed")
    require("<pre>" in sent.kwargs["text"], "clarify table rendering changed")
    require(adapter._clarify_state.get("probe") == "probe", "clarify session tracking changed")
    query = SimpleNamespace(data=buttons[0].callback_data, message=None,
                            from_user=SimpleNamespace(id=1, first_name="Probe"),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    with patch.object(adapter, "_handle_qbitlarr_choice_callback", new_callable=AsyncMock) as handler:
        await adapter._handle_callback_query(SimpleNamespace(callback_query=query), None)
        require(handler.await_count == 1, "custom clarify callback handler was bypassed")
    from tools import clarify_gateway

    clarify_gateway.register("probe", "probe", question["question"], question["choices"])
    try:
        with patch.object(adapter, "_is_callback_user_authorized", return_value=True), \
             patch.object(adapter, "_qbot_language_for_query", return_value="en"):
            await adapter._handle_qbitlarr_choice_callback(query, buttons[0].callback_data)
        entry = clarify_gateway._entries.get("probe")
        require(entry is not None and entry.event.is_set()
                and entry.response == question["choices"][0], "clarify selection did not resolve")
        require("probe" not in adapter._clarify_state, "resolved clarify state was not cleared")
    finally:
        clarify_gateway.clear_session("probe")


async def check_library_controls(adapter, *, vertical_destinations=False):
    query = SimpleNamespace(data="dl:" + "a" * 40 + ":library", message=None,
                            from_user=SimpleNamespace(id=1, first_name="Probe"),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    response = {"buttons": [{"text": "LGBT", "callback_data": "dl:opaque:move"},
                            {"text": "Movies - FR", "callback_data": "dl:french:move"}]}
    with patch.object(adapter, "_qbitlarr_api_request", new_callable=AsyncMock, return_value=response) as api, \
         patch.object(adapter, "_is_callback_user_authorized", return_value=True), \
         patch.object(adapter, "_qbot_language_for_query", return_value="en"):
        await adapter._handle_callback_query(SimpleNamespace(callback_query=query), None)
        require(api.await_count == 1 and api.call_args.kwargs.get("params") == {"requester_id": "telegram:1"},
                "movie library callback lost requester binding")
        sent = query.edit_message_text.call_args
        require(sent is not None and sent.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "dl:opaque:move",
                "movie library destination buttons changed")
        if vertical_destinations:
            rows = sent.kwargs["reply_markup"].inline_keyboard
            require(len(rows) == 2 and all(len(row) == 1 for row in rows),
                    "movie library destinations must remain readable on separate rows")
        query.data = "dl:opaque:move"
        api.return_value = {"status": "submitted", "name": "LGBT", "buttons": []}
        await adapter._handle_callback_query(SimpleNamespace(callback_query=query), None)
        require(api.call_args.args == ("POST", "/movie-library/moves/opaque"), "movie move callback changed")
    with patch.object(adapter, "_qbitlarr_api_request", new_callable=AsyncMock) as api, \
         patch.object(adapter, "_is_callback_user_authorized", return_value=False), \
         patch.object(adapter, "_qbot_language_for_query", return_value="en"):
        await adapter._handle_callback_query(SimpleNamespace(callback_query=query), None)
        require(api.await_count == 0, "unauthorized movie callback reached API")


def check_contracts(profile_home: Path):
    from tools.clarify_tool import CLARIFY_SCHEMA, clarify_tool
    from gateway.config import PlatformConfig
    from plugins.platforms.telegram.adapter import TelegramAdapter

    controls = load_plugin(profile_home, "qbot-download-controls")
    guard = load_plugin(profile_home, "qbot-requester-guard")
    registration = Registration()
    controls.register(registration)
    guard_registration = Registration()
    guard.register(guard_registration)
    require("telegram" in registration.platforms, "custom Telegram platform not registered")
    from plugins.platforms.telegram.adapter import register as register_telegram
    native_registration = Registration()
    register_telegram(native_registration)
    for field in ("env_overrides", "env_enable_credentials", "required_env",
                  "allowed_users_env", "allow_all_env", "allow_bots_env",
                  "group_allowed_chats_env", "allowlist_suppresses_pairing",
                  "apply_yaml_config_fn"):
        require(registration.platforms["telegram"].get(field)
                == native_registration.platforms["telegram"].get(field),
                f"custom Telegram registration lost native {field}")
    require("pre_tool_call" in guard_registration.hooks, "requester guard not registered")
    choices = ["1. Example A", "2. Example B"]
    table = "\n".join(choices)
    question = {"question": f"Choose a release\n```text\n{table}\n```", "choices": choices}
    expected = {"choices": choices, "display_table": table}
    arguments = clarify_arguments(CLARIFY_SCHEMA, question)
    require(guard._clarify_matches_fresh_result(arguments, expected), "guard rejects installed clarify schema")
    bad = clarify_arguments(CLARIFY_SCHEMA, {**question, "choices": ["unrelated"]})
    require(not guard._clarify_matches_fresh_result(bad, expected), "guard accepts mismatched choices")
    if "questions" in arguments:
        require(not guard._clarify_matches_fresh_result({"questions": [question, question]}, expected),
                "guard accepts unexpected extra questions")
    # PairingStore belongs to live runtime; this probe must never initialize it.
    with patch.object(controls, "_qbot_pairing_store", return_value=SimpleNamespace()):
        adapter = registration.platforms["telegram"]["adapter_factory"](
            PlatformConfig(enabled=True, token="probe-token"))
    require(isinstance(adapter, TelegramAdapter) and type(adapter) is not TelegramAdapter,
            "Telegram factory returned the base adapter")
    require(type(adapter) is controls.QbotDownloadControlsTelegramAdapter, "wrong custom Telegram adapter")
    if getattr(controls, "_QBOT_MOVIE_LIBRARY_CONTROLS_VERSION", 0):
        require(guard._REQUIRED_TELEGRAM_FIELDS.get("mcp__mpilot__acquisition_classify_movie") == ("requester_id",),
                "movie classifier requester binding missing")
        asyncio.run(check_library_controls(adapter, vertical_destinations=(
            getattr(controls, "_QBOT_MOVIE_LIBRARY_CONTROLS_VERSION", 0) >= 2)))
    check_dispatch(clarify_tool, arguments, adapter)
    modern_table = "1. Example A\n   WEB · 🧲 5\n\n2. Example B\n   WEB · 🧲 6"
    modern_question = {"question": f"Choose a release\n```text\n{modern_table}\n```",
                       "choices": ["1", "2"]}
    modern_args = clarify_arguments(CLARIFY_SCHEMA, modern_question)
    require(guard._clarify_matches_fresh_result(
        modern_args, {"choices": ["1", "2"], "display_table": modern_table}),
        "guard rejects numeric release choices")
    check_dispatch(clarify_tool, modern_args, adapter)
    check_complete_choices(controls, guard, adapter, clarify_tool, CLARIFY_SCHEMA)


def check_complete_choices(controls, guard, adapter, clarify_tool, schema):
    """Exercise the real host normalizer between freshness validation and rendering."""
    from tools import clarify_gateway
    from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS, InlineToolContext
    from gateway.run_turn_runner_clarify_delivery import _clarify_send_then_wait
    choices = ["1", "2", "3", "4", "5", "🔎"]
    table = "\n".join(f"{i}. Example {i} · 🧲 {i} · 💾 1GB" for i in range(1, 6))
    question = f"Choose a release\n```text\n{table}\n```"
    env = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_USER_ID": "1",
           "HERMES_SESSION_ID": "full-probe", "HERMES_SESSION_KEY": "probe-session"}

    async def render_and_select(text, offered, selected):
        require(not offered, "host bridge was not normalized as open-ended")
        entry = clarify_gateway.register("full-probe", "probe-session", text, offered)
        try:
            adapter._send_message_with_thread_fallback.reset_mock()
            result = await adapter.send_clarify("1", text, offered, "full-probe", "probe-session")
            require(result.success, "complete choice rendering failed")
            sent = adapter._send_message_with_thread_fallback.call_args
            require(sent is not None, "complete choice renderer was bypassed")
            rows = sent.kwargs["reply_markup"].inline_keyboard
            require(len(rows) == 1 and [b.text for b in rows[0]] == choices,
                    "complete choices were truncated or labels changed")
            require([b.callback_data for b in rows[0]] == [f"cl:full-probe:{i}" for i in range(6)],
                    "complete choice callback indices changed")
            require("<pre>" in sent.kwargs["text"] and "```" not in sent.kwargs["text"],
                    "complete choice table is not HTML preformatted")
            require(entry.choices == choices and not entry.awaiting_text,
                    "pending entry lost complete choice/text-response semantics")
            require(clarify_gateway._coerce_text_response(entry, "5") == "5"
                    and clarify_gateway._coerce_text_response(entry, "🔎") == "🔎",
                    "complete choice text selection changed")
            query = SimpleNamespace(data="", message=None,
                                    from_user=SimpleNamespace(id=2, first_name="Probe"),
                                    answer=AsyncMock(), edit_message_text=AsyncMock())
            with patch.object(adapter, "_is_callback_user_authorized", return_value=True), \
                 patch.object(adapter, "_qbot_language_for_query", return_value="en"):
                await adapter._handle_qbitlarr_choice_callback(query, "cl:full-probe:4")
                require(not entry.event.is_set(), "another requester resolved complete choices")
                query.from_user.id = 1
                await adapter._handle_qbitlarr_choice_callback(query, "cl:full-probe:6")
                require(not entry.event.is_set(), "out-of-range choice resolved")
                await adapter._handle_qbitlarr_choice_callback(query, "cl:full-probe:-1")
                require(not entry.event.is_set(), "negative choice resolved")
                await adapter._handle_qbitlarr_choice_callback(query, f"cl:full-probe:{selected}")
                require(entry.event.is_set() and entry.response == choices[selected],
                        "complete choice resolved to wrong token")
                await adapter._handle_qbitlarr_choice_callback(query, "cl:full-probe:0")
                require(entry.response == choices[selected], "stale callback changed response")
            return entry.response
        finally:
            clarify_gateway.clear_session("probe-session")
            adapter._clarify_state.pop("full-probe", None)
            adapter._qbitlarr_choice_clarifies.pop("full-probe", None)

    with patch.object(guard, "get_session_env", side_effect=lambda key, default="": env.get(key, default)):
        for selected in (4, 5):
            guard._SESSION_STATES["full-probe"] = {
                "failed": False, "guard_blocked": False, "user_id": "1",
                "agent_clarify": {"choices": choices, "display_table": table},
            }
            arguments = clarify_arguments(schema, {"question": question, "choices": choices})
            directive = guard._on_pre_tool_call("clarify", args=arguments, session_id="full-probe")
            require(isinstance(directive, dict) and directive.get("action") == "modify",
                    "fresh complete choices were not translated at the host boundary")
            failures = []
            def callback(text, offered, multi_select=False):
                try:
                    return asyncio.run(render_and_select(text, offered, selected))
                except Exception as exc:
                    failures.append(exc)
                    raise
            modified = directive["args"]
            raw = INLINE_TOOL_EXECUTORS["clarify"](
                SimpleNamespace(clarify_callback=gateway_callback(clarify_tool, callback)), modified,
                InlineToolContext(effective_task_id="full-probe"))
            if failures:
                raise failures[0]
            payload = json.loads(raw)
            response = payload["responses"][0] if "responses" in payload else payload
            require(response["choices_offered"] is None
                    and response["user_response"] == choices[selected],
                    "native open-ended result lost the validated selected token")
            guard._on_post_tool_call("clarify", result=raw, session_id="full-probe")
            require("clarify_card" not in guard._SESSION_STATES["full-probe"],
                    "inline post-tool hook did not retire the bridge")
        for invalid in ("expired", "invalidated", "foreign-session", "wrong-question"):
            guard._SESSION_STATES["full-probe"] = {
                "failed": False, "guard_blocked": False, "user_id": "1",
                "agent_clarify": {"choices": choices, "display_table": table},
            }
            arguments = clarify_arguments(schema, {"question": question, "choices": choices})
            guard._on_pre_tool_call("clarify", args=arguments, session_id="full-probe")
            state = guard._SESSION_STATES["full-probe"]
            session = "probe-session"
            sent_question = question
            if invalid == "expired":
                state["clarify_card"]["expires_at"] = 0
            elif invalid == "invalidated":
                state.pop("clarify_card")
            elif invalid == "foreign-session":
                session = "other-session"
            else:
                sent_question = "Different intro " + question
            clarify_gateway.register("invalid-probe", session, sent_question, None)
            adapter._send_message_with_thread_fallback.reset_mock()
            result = asyncio.run(adapter.send_clarify("1", sent_question, None, "invalid-probe", session))
            require(not result.success and adapter._send_message_with_thread_fallback.call_count == 0,
                    "invalid complete-choice card was sent")
            future = Future()
            future.set_result(result)
            with patch("gateway.run_turn_runner_clarify_delivery.logger"), \
                 patch("gateway.run.logger"):
                fallback = lambda: (_ for _ in ()).throw(CompatibilityError("invalid card used text fallback"))
                _notice, answered = _clarify_send_then_wait(
                    future, clarify_id="invalid-probe", session_key=session,
                    clarify_mod=clarify_gateway, fallback=fallback)
            require(not answered and clarify_gateway.get_pending_for_session(
                    session, include_choice_prompts=True) is None,
                    "invalid card remained answerable")
        with patch.object(controls.TelegramAdapter, "send_clarify", new_callable=AsyncMock,
                          return_value=SimpleNamespace(success=True)) as ordinary:
            asyncio.run(adapter.send_clarify("1", "Enter a season number", None, "ordinary", "probe-session"))
            require(ordinary.await_count == 1, "ordinary open-ended prompt was blocked")
        guard._SESSION_STATES.pop("full-probe", None)

    # A single verified release uses an unnumbered table and confirmation
    # tokens, not a numeric release list. It must retain native two-choice UI.
    confirmation = {"question": "Confirm release\n```text\nExample 1080p · 🧲 5\n```",
                    "choices": ["✅", "🔎"]}
    confirmation_args = clarify_arguments(schema, confirmation)
    with patch.object(guard, "get_session_env", side_effect=lambda key, default="": env.get(key, default)):
        guard._SESSION_STATES["full-probe"] = {
            "failed": False, "guard_blocked": False, "user_id": "1",
            "agent_clarify": {"choices": confirmation["choices"], "display_table": "Example 1080p · 🧲 5"},
        }
        require(guard._on_pre_tool_call("clarify", args=confirmation_args, session_id="full-probe") is None,
                "single-release confirmation was incorrectly bridged")
        offered_choices = []
        def confirm_callback(text, offered, multi_select=False):
            offered_choices.extend(offered)
            with patch.object(controls.TelegramAdapter, "send_clarify", new_callable=AsyncMock,
                              return_value=SimpleNamespace(success=True)) as native:
                asyncio.run(adapter.send_clarify("1", text, offered, "confirmation", "probe-session"))
                require(native.await_count == 1, "single-release confirmation lost native renderer")
            return "✅"
        raw = INLINE_TOOL_EXECUTORS["clarify"](
            SimpleNamespace(clarify_callback=gateway_callback(clarify_tool, confirm_callback)), confirmation_args,
            InlineToolContext(effective_task_id="full-probe"))
        from tools.clarify_tool import strip_recommended
        require([strip_recommended(c) for c in offered_choices] == ["✅", "🔎"],
                "single-release confirmation tokens changed")
        payload = json.loads(raw)
        response = payload["responses"][0] if "responses" in payload else payload
        require(response["user_response"] == "✅", "single-release confirmation response changed")
        guard._SESSION_STATES.pop("full-probe", None)


def check_dispatch(clarify_tool, arguments, adapter):
    dispatched = []
    failures = []

    def callback(text, offered, multi_select=False):
        dispatched.append(True)
        try:
            asyncio.run(check_rendering(adapter, {"question": text, "choices": offered}))
        except Exception as exc:
            failures.append(exc)
            raise
        return offered[0]

    # Exercise host normalization (including presentation labels), not just raw arguments.
    if "questions" in arguments and "question" in inspect.signature(clarify_tool).parameters:
        clarify_tool(question="", callback=callback, **arguments)
    else:
        clarify_tool(callback=gateway_callback(clarify_tool, callback), **arguments)
    require(dispatched, "installed clarify tool did not dispatch the callback")
    if failures:
        raise failures[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", required=True, type=Path)
    parser.add_argument("--profile-home", required=True, type=Path)
    args = parser.parse_args(argv)
    root, profile = args.hermes_root.resolve(), args.profile_home.resolve()
    try:
        require((root / "tools" / "clarify_tool.py").is_file(), "Hermes clarify module missing")
        for name in ("qbot-download-controls", "qbot-requester-guard"):
            require((profile / "plugins" / name / "__init__.py").is_file(), f"missing plugin: {name}")
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(root))
        # Activate the installed runtime before isolating data; otherwise importing
        # gateway.run would provision a second PM environment inside the probe.
        with patch.dict(os.environ, {"HERMES_HOME": str(profile), "HERMES_DISABLE_LAZY_INSTALLS": "1"}), \
             patch("socket.socket.connect", side_effect=CompatibilityError("network attempted during bootstrap")), \
             patch("socket.socket.connect_ex", side_effect=CompatibilityError("network attempted during bootstrap")), \
             patch("subprocess.Popen", side_effect=CompatibilityError("subprocess attempted during bootstrap")), \
             patch("os.execv", side_effect=CompatibilityError("relaunch attempted during bootstrap")):
            import hermes_bootstrap  # noqa: F401
        with tempfile.TemporaryDirectory(prefix="qbot-compat-") as temporary:
            # Never read the live profile config, dotenv, or inherited credentials.
            environment = {"PATH": os.defpath, "HOME": temporary, "HERMES_HOME": temporary,
                           "PYTHONDONTWRITEBYTECODE": "1", "MPILOT_HERMES_COMPAT_PROBE": "1",
                           "HERMES_DISABLE_LAZY_INSTALLS": "1"}
            previous = Path.cwd()
            try:
                os.chdir(temporary)
                with patch.dict(os.environ, environment, clear=True), \
                     patch("socket.socket.connect", side_effect=CompatibilityError("network attempted")), \
                     patch("socket.socket.connect_ex", side_effect=CompatibilityError("network attempted")), \
                     patch("subprocess.Popen", side_effect=CompatibilityError("subprocess attempted")), \
                     patch("os.execv", side_effect=CompatibilityError("relaunch attempted")), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    check_contracts(profile)
            finally:
                os.chdir(previous)
        print("qbot compatibility: OK (schema, guard, registration, button rendering)")
        return 0
    except CompatibilityError as exc:
        print(f"qbot compatibility: FAIL ({exc})", file=sys.stderr)
    except Exception as exc:
        # Imported dependency errors can embed credentials or private paths.
        print(f"qbot compatibility: FAIL ({type(exc).__name__} during contract probe)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
