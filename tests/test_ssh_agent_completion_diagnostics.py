import json
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from provelume import mirror_ssh_agent_diagnostics as diagnostics
from provelume import mirror_ssh_agent_process as process
from provelume.mirror_contract import MirrorError


def test_missing_completion_retains_closed_worker_phase_without_weakening_refusal(
    tmp_path, monkeypatch
):
    worker = process.AgentWorker(b"s" * 32, host_public_blob=b"synthetic", username="synthetic")
    worker.output = tmp_path / "ready.json"
    worker.output.write_text("{}")
    worker.process = SimpleNamespace(poll=lambda: None)
    (tmp_path / "worker-errors.bin").write_text(
        json.dumps(
            {
                "schema": diagnostics.SCHEMA,
                "phase": "SESSION",
                "untrusted": "SYNTHETIC_SECRET/private/path",
            }
        )
        + "\n"
    )
    clock = [0.0]
    monkeypatch.setattr(
        process,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda _: clock.__setitem__(0, 2.0),
        ),
    )
    closed = []
    monkeypatch.setattr(worker, "close", lambda: closed.append(True))
    with pytest.raises(MirrorError) as failure:
        worker.__exit__(None)
    assert failure.value.code == "ssh_credentials" and closed == [True]
    evidence = failure.value.agent_evidence
    assert evidence["worker_state"] == "RUNNING"
    assert evidence["completion"] == "ABSENT"
    assert evidence["trace"]["phase"] == "SESSION"
    rendered = json.dumps(evidence) + "".join(failure.value.__notes__)
    assert "SYNTHETIC_SECRET" not in rendered and str(tmp_path) not in rendered


def test_worker_error_diagnostics_exclude_unknown_codes_messages_and_native_values(capsys):
    error = MirrorError("SYNTHETIC_SECRET/private/path")
    error.winerror = 1234567
    diagnostics.emit("SESSION", error)
    rendered = capsys.readouterr().err
    value = json.loads(rendered)
    assert value["error_code"] == value["native_error"] == "OTHER"
    assert "SYNTHETIC_SECRET" not in rendered and "1234567" not in rendered


def test_transport_failure_retains_the_workers_signature_observation(tmp_path, monkeypatch):
    worker = process.AgentWorker(b"s" * 32, host_public_blob=b"synthetic", username="synthetic")
    worker.output = tmp_path / "ready.json"
    worker.process = SimpleNamespace(poll=lambda: 2)

    def close():
        worker.report = {"signatures": 0}

    monkeypatch.setattr(worker, "close", close)
    failure = MirrorError("ssh_command_failed")
    worker.__exit__(MirrorError, failure)
    assert failure.code == "ssh_command_failed"
    assert failure.agent_evidence["worker_state"] == "EXIT_2"
    assert failure.agent_evidence["signature_observation"] == "NO_SIGNATURE"


@pytest.mark.parametrize(("deadline", "expected_ticks"), [(0.25, 25), (30, 100)])
def test_completion_polls_under_stop_lock_within_existing_budget(
    tmp_path, monkeypatch, deadline, expected_ticks
):
    ticks = 0

    def sleep(duration):
        nonlocal ticks
        assert duration == 0.01 and not worker.lock.locked()
        ticks += 1
        assert ticks <= expected_ticks

    monkeypatch.setattr(
        process, "time", SimpleNamespace(monotonic=lambda: ticks / 100, sleep=sleep)
    )
    worker = process.AgentWorker(
        b"s" * 32, host_public_blob=b"host", username="test", deadline=deadline
    )
    worker.output = tmp_path / "ready.json"

    def poll():
        assert worker.lock.locked()
        return None

    worker.process = SimpleNamespace(poll=poll)
    monkeypatch.setattr(worker, "stop_process", lambda: None)
    with pytest.raises(MirrorError) as failure:
        worker.__exit__(None)
    assert failure.value.code == "ssh_credentials"
    assert failure.value.agent_evidence["worker_state"] == "RUNNING"
    assert ticks == expected_ticks


def test_completion_observation_does_not_wait_for_stop(tmp_path, monkeypatch):
    worker = process.AgentWorker(b"s" * 32, host_public_blob=b"host", username="test")
    worker.output = tmp_path / "ready.json"

    def busy(blocking=True):
        assert not blocking
        return False

    worker.lock = SimpleNamespace(acquire=busy)
    worker.process = SimpleNamespace(poll=lambda: pytest.fail("polled during stop"))
    monkeypatch.setattr(worker, "stop_process", lambda: None)
    monkeypatch.setattr(process, "time", SimpleNamespace(monotonic=lambda: 0))
    failure = MirrorError("ssh_command_failed")
    worker.__exit__(MirrorError, failure)
    assert failure.agent_evidence["worker_state"] == "UNAVAILABLE"


@pytest.mark.parametrize("fault", ["observation", "stop", "report"])
def test_secondary_failure_releases_resources_and_preserves_transport_error(
    tmp_path, monkeypatch, fault
):
    worker = process.AgentWorker(b"s" * 32, host_public_blob=b"host", username="test")
    worker.output = tmp_path / "ready.json"
    events = []
    worker.watch = SimpleNamespace(
        join=lambda timeout: events.append(("join", timeout)), is_alive=lambda: False
    )
    worker.resources.callback(events.append, "released")

    def fail(*_args):
        raise OSError("SYNTHETIC_SECRET/private/path")

    def stop():
        events.append("stop")
        if fault == "stop":
            fail()

    monkeypatch.setattr(worker, "stop_process", stop)
    if fault == "observation":
        monkeypatch.setattr(process, "observe", fail)
    if fault == "report":
        (tmp_path / "ready.json.done").write_bytes(b"invalid")

    original = MirrorError("ssh_command_failed")
    with pytest.raises(MirrorError) as failure, ExitStack() as scope:
        scope.push(worker)
        raise original
    assert failure.value is original and original.code == "ssh_command_failed"
    assert events == ["stop", ("join", 1), "released"]
    assert worker.closed and worker.stopped.is_set() and not worker.request
    assert "SYNTHETIC_SECRET" not in str(getattr(original, "__notes__", []))


def test_failed_observation_after_success_still_closes_worker(tmp_path, monkeypatch):
    worker = process.AgentWorker(b"s" * 32, host_public_blob=b"host", username="test")
    worker.output = tmp_path / "ready.json"
    report = {
        "schema": "provelume-ssh-agent-result/v1",
        "signatures": 1,
        "host_bound": True,
        "private_key_logged": False,
    }
    (tmp_path / "ready.json.done").write_text(json.dumps(report))
    closed = []
    worker.resources.callback(closed.append, True)
    original = OSError("observation failed")

    def fail(_path):
        raise original

    monkeypatch.setattr(process, "observe", fail)
    with pytest.raises(OSError) as failure:
        worker.__exit__(None)
    assert failure.value is original
    assert closed == [True] and not worker.request


def test_phase_logging_is_optional_in_a_frozen_windowless_worker(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(diagnostics.sys, "stderr", None)
        assert diagnostics.emit("SESSION") is None


@pytest.mark.parametrize(
    "value",
    [
        {"phase": ["SYNTHETIC_SECRET"]},
        {"phase": "SYNTHETIC_SECRET", "error_code": [], "native_error": {}},
    ],
)
def test_foreign_trace_fields_are_never_rendered(tmp_path, value):
    path = tmp_path / "trace"
    path.write_text(json.dumps({"schema": diagnostics.SCHEMA, **value}) + "\n")
    result = diagnostics.observe(path)
    assert result["phase"] == "OTHER" and "SYNTHETIC_SECRET" not in json.dumps(result)
