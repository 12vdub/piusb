import subprocess

import pytest

from daemon import execute_allowlisted, process_agent_request


def test_agent_executes_only_configured_named_actions(monkeypatch):
    called = []

    def fake_run(command, **kwargs):
        called.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    allowlist = {
        "switch_output": {
            "command": "/usr/bin/audio-switch",
            "args": ["--name", "{arg0}"],
            "argument_count": 1,
        }
    }
    result = execute_allowlisted("switch_output", ["Speakers"], allowlist)
    assert result["ok"] is True
    assert called[0][0] == ["/usr/bin/audio-switch", "--name", "Speakers"]
    assert called[0][1]["shell"] is False


def test_agent_rejects_unknown_name_without_running_process(monkeypatch):
    def forbidden(*args, **kwargs):
        _ = args, kwargs
        pytest.fail("must not execute")

    monkeypatch.setattr(subprocess, "run", forbidden)
    with pytest.raises(PermissionError, match="not allowlisted"):
        execute_allowlisted("arbitrary", ["anything"], {})


def test_agent_rejects_argument_count_mismatch():
    allowlist = {"fixed": {"command": "/bin/true", "args": [], "argument_count": 0}}
    with pytest.raises(ValueError, match="expects 0 arguments"):
        execute_allowlisted("fixed", ["unexpected"], allowlist)


def test_agent_rejects_non_literal_allowlist_placeholders():
    allowlist = {
        "fixed": {
            "command": "/bin/echo",
            "args": ["{arg0.__class__}"],
            "argument_count": 1,
        }
    }
    with pytest.raises(ValueError, match="invalid placeholder"):
        execute_allowlisted("fixed", ["value"], allowlist)


def test_agent_requires_shared_token_for_http_and_serial_request(tmp_path):
    allowlist = tmp_path / "allowlist.json"
    allowlist.write_text("{}")
    with pytest.raises(PermissionError, match="invalid token"):
        process_agent_request({"name": "unknown", "args": [], "token": "wrong"}, "correct-token", allowlist)
