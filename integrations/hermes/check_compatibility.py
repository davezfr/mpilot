#!/usr/bin/env python3
"""Offline qbot/Hermes contract probe. Run with the installed Hermes interpreter."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import io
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
    if "questions" in arguments:
        clarify_tool(question="", callback=callback, **arguments)
    else:
        clarify_tool(callback=callback, **arguments)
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
        with tempfile.TemporaryDirectory(prefix="qbot-compat-") as temporary:
            # Never read the live profile config, dotenv, or inherited credentials.
            environment = {"PATH": os.defpath, "HOME": temporary, "HERMES_HOME": temporary,
                           "PYTHONDONTWRITEBYTECODE": "1", "MPILOT_HERMES_COMPAT_PROBE": "1"}
            previous = Path.cwd()
            try:
                os.chdir(temporary)
                with patch.dict(os.environ, environment, clear=True), \
                     patch("socket.socket.connect", side_effect=CompatibilityError("network attempted")), \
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
