from argparse import Namespace
import json

import pytest

from mpilot.subtitles import cli
from mpilot.subtitles.model_routes import DEFAULT_MODEL_ROUTE, RETIRED_CODEX_MODEL, resolve_model_route
from mpilot.subtitles.translate import TranslationOptions
from mpilot.subtitles.workflow import WorkflowOptions


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("MPILOT_SUBTITLE_MODEL", "BABELARR_MODEL", "SUBTRANS_MODEL",
                "MPILOT_SUBTITLE_BACKEND", "BABELARR_BACKEND", "SUBTRANS_BACKEND"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("kind", ["plex", "video"])
def test_job_freezes_model_and_recovery_only_remaps_legacy_settings(kind, tmp_path, monkeypatch):
    argv = (["job-create", "--rating-key", "42"] if kind == "plex" else
            ["job-create-video", "--video-path", "/test/one.mkv"])
    args = cli.build_parser().parse_args(argv + ["--target-language", "zh"])
    create, resume = ((cli.job_request_from_args, cli.translate_plex_args_from_job) if kind == "plex"
                      else (cli.video_job_request_from_args, cli.translate_video_args_from_job))
    assert args.model == "route:luna-latest"
    req = create(args)
    assert req["translation"]["model"] == "test-luna"
    table = tmp_path / "routes.json"
    table.write_text(json.dumps({"luna-latest": {"provider": "codex-cli", "model": "next-luna"}}))
    monkeypatch.setenv("MPILOT_SUBTITLE_MODEL_ROUTES_FILE", str(table))
    assert resume({"request": req}, Namespace()).model == "test-luna"
    assert create(args)["translation"]["model"] == "next-luna"
    for old in (RETIRED_CODEX_MODEL, DEFAULT_MODEL_ROUTE, "", None):
        req["translation"]["model"] = old
        assert resume({"request": req}, Namespace()).model == "next-luna"
        assert req["translation"]["model"] == old
    del req["translation"]["model"]
    assert resume({"request": req}, Namespace()).model == "next-luna"


@pytest.mark.parametrize("options", [WorkflowOptions, TranslationOptions])
def test_direct_api_and_environment_precedence(options, monkeypatch):
    assert options("en", "zh").model == "test-luna"
    assert options("en", "zh", model=DEFAULT_MODEL_ROUTE).model == "test-luna"
    assert options("en", "zh", model=RETIRED_CODEX_MODEL).model == "test-luna"
    monkeypatch.setenv("SUBTRANS_MODEL", "other")
    monkeypatch.setenv("BABELARR_MODEL", "route:luna-latest")
    monkeypatch.setenv("MPILOT_SUBTITLE_MODEL", "  ")
    assert options("en", "zh").model == "test-luna"
    monkeypatch.setenv("MPILOT_SUBTITLE_MODEL", "operator")
    assert options("en", "zh").model == "operator"
    assert options("en", "zh", model="pinned").model == "pinned"


def test_invalid_registry_never_uses_retired_model(tmp_path, monkeypatch):
    path = tmp_path / "routes.json"
    monkeypatch.setenv("MPILOT_SUBTITLE_MODEL_ROUTES_FILE", str(path))
    with pytest.raises(ValueError, match="unavailable"):
        resolve_model_route(RETIRED_CODEX_MODEL, "codex-cli")
    for value in (None, {}, {"provider": "openai-compatible", "model": "x"},
                  {"provider": "codex-cli", "model": DEFAULT_MODEL_ROUTE},
                  {"provider": "codex-cli", "model": RETIRED_CODEX_MODEL}):
        path.write_text(json.dumps({"luna-latest": value}))
        with pytest.raises(ValueError, match="route"):
            resolve_model_route(None, "codex-cli")
    assert resolve_model_route(None, "fake") == "fake"
    assert resolve_model_route("pinned", "openai-compatible") == "pinned"
