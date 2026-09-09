from pathlib import Path
import importlib.util

import pytest


PATH = Path(__file__).resolve().parents[2] / "integrations/hermes/check_compatibility.py"
SPEC = importlib.util.spec_from_file_location("hermes_compatibility_probe", PATH)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def test_current_and_legacy_schema_mapping():
    question = {"question": "Choose", "choices": ["A", "B"]}
    legacy = {"parameters": {"properties": {"question": {}, "choices": {}}}}
    current = {"parameters": {"properties": {"questions": {
        "type": "array", "items": {"properties": {"question": {}, "choices": {}}}}}}}
    assert probe.clarify_arguments(legacy, question) == question
    assert probe.clarify_arguments(current, question) == {"questions": [question]}


@pytest.mark.parametrize("schema", [{}, {"parameters": {"properties": {"questions": {"type": "array"}}}}])
def test_schema_drift_fails(schema):
    with pytest.raises(probe.CompatibilityError, match="unsupported clarify"):
        probe.clarify_arguments(schema, {})


def test_new_required_field_fails():
    schema = {"parameters": {"required": ["new_field"],
                             "properties": {"question": {}, "choices": {}}}}
    with pytest.raises(probe.CompatibilityError, match="unsupported required"):
        probe.clarify_arguments(schema, {"question": "Choose", "choices": ["A"]})


def test_missing_plugin_is_nonzero_and_redacted(tmp_path, capsys):
    root = tmp_path / "hermes"
    (root / "tools").mkdir(parents=True)
    (root / "tools/clarify_tool.py").write_text("")
    assert probe.main(["--hermes-root", str(root), "--profile-home", str(tmp_path / "private")]) == 1
    output = capsys.readouterr()
    assert "missing plugin: qbot-download-controls" in output.err
    assert str(tmp_path) not in output.err


def test_missing_host_is_nonzero(tmp_path, capsys):
    assert probe.main(["--hermes-root", str(tmp_path), "--profile-home", str(tmp_path)]) == 1
    assert "Hermes clarify module missing" in capsys.readouterr().err


def test_host_cannot_hide_rendering_failure(monkeypatch):
    async def broken_rendering(*args):
        raise probe.CompatibilityError("custom clarify button labels changed")

    def swallowing_host(*, callback, question, **kwargs):
        try:
            callback(question, ["A (Recommended)", "B"])
        except Exception:
            return {"error": "host converted the exception to a tool result"}

    monkeypatch.setattr(probe, "check_rendering", broken_rendering)
    with pytest.raises(probe.CompatibilityError, match="button labels changed"):
        probe.check_dispatch(swallowing_host, {"question": "Choose"}, object())


def test_host_must_dispatch():
    with pytest.raises(probe.CompatibilityError, match="did not dispatch"):
        probe.check_dispatch(lambda **kwargs: {"error": "schema changed"}, {"questions": []}, object())
