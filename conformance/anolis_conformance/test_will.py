"""Capability **will** ([cap: will]) tests: the observe regime.

The provisional controller-loss clauses of `semantics.md` §13 that stage 1
needs: `supports_will`, SetWill in the observe regime with no calls, the
stage-1 refusal of `REGIME_ENFORCE`, Heartbeat in Legacy, and the observe-regime
silence timer and its report. The whole module is marked `capability("will")`,
so it runs only for a provider whose manifest lists `will` in `capabilities`,
at any conformance level, and is skipped otherwise.

Not covered: the enforce regime (stage 2), and the buffered-frames rule of the
silence timer, which needs a provider that stalls on purpose.
"""

from __future__ import annotations

import time

import pytest

from .checks import assert_status_present

pytestmark = pytest.mark.capability("will")

# A short silence timeout keeps the timer tests quick. The waits around it are
# wide margins, for a provider whose timer ticks coarsely or a loaded CI host.
_TIMEOUT_MS = 300
_SILENT_S = 3 * _TIMEOUT_MS / 1000.0
# A timeout no test outlasts, for the tests that need no loss.
_LONG_TIMEOUT_MS = 60_000


def _set_will_ok(client, codes, status_text, **kwargs):
    resp = client.set_will(**kwargs)
    assert_status_present(resp)
    assert resp.status.code == codes.OK, f"SetWill {kwargs} refused: {status_text(resp)}"
    return resp


def _heartbeat(client, codes, status_text):
    resp = client.heartbeat()
    assert_status_present(resp)
    assert resp.status.code == codes.OK, f"Heartbeat: {status_text(resp)}"
    assert resp.HasField("heartbeat"), "Heartbeat OK without a HeartbeatResponse"
    return resp.heartbeat


def _observe(client, protocol, codes, status_text, generation, timeout_ms=_LONG_TIMEOUT_MS):
    _set_will_ok(
        client, codes, status_text,
        generation=generation, regime=protocol.REGIME_OBSERVE, heartbeat_timeout_ms=timeout_ms,
    )


def _assert_refused_and_unchanged(
    client, protocol, codes, status_text, resp, generation, what, regime=None
):
    """A refused SetWill is CODE_INVALID_ARGUMENT and leaves the session as it was
    (``regime`` defaults to REGIME_OBSERVE)."""
    regime = protocol.REGIME_OBSERVE if regime is None else regime
    assert_status_present(resp)
    assert resp.status.code == codes.INVALID_ARGUMENT, (
        f"{what}: expected CODE_INVALID_ARGUMENT, got {status_text(resp)}"
    )
    hb = _heartbeat(client, codes, status_text)
    assert (hb.regime, hb.generation) == (regime, generation), (
        f"{what}: the refused SetWill changed the session "
        f"(regime {protocol.Regime.Name(hb.regime)}, generation {hb.generation})"
    )


def test_will_hello_advertises_supports_will(client, codes, status_text) -> None:
    resp = client.hello()
    assert resp.status.code == codes.OK, status_text(resp)
    value = resp.hello.metadata.get("supports_will")
    assert value == "true", (
        f"the manifest declares capability will, but Hello metadata supports_will is {value!r}"
    )


def test_will_heartbeat_in_legacy(ready_client, protocol, codes, status_text) -> None:
    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.state == protocol.SESSION_STATE_LEGACY, protocol.SessionState.Name(hb.state)
    assert hb.regime == protocol.REGIME_LEGACY, protocol.Regime.Name(hb.regime)
    assert not hb.HasField("report"), f"report before any SetWill: {hb.report}"


def test_will_set_will_observe_accepted(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=1)


def test_will_heartbeat_in_observe(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=7)
    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.state == protocol.SESSION_STATE_LEGACY, protocol.SessionState.Name(hb.state)
    assert hb.regime == protocol.REGIME_OBSERVE, protocol.Regime.Name(hb.regime)
    assert hb.generation == 7
    assert not hb.HasField("report"), f"report with no silence: {hb.report}"


def test_will_set_will_repeat_accepted(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=3)
    _observe(ready_client, protocol, codes, status_text, generation=3)
    hb = _heartbeat(ready_client, codes, status_text)
    assert (hb.regime, hb.generation) == (protocol.REGIME_OBSERVE, 3)


def test_will_set_will_lower_generation_refused(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=5)
    resp = ready_client.set_will(
        generation=4, regime=protocol.REGIME_OBSERVE, heartbeat_timeout_ms=_LONG_TIMEOUT_MS
    )
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 5, "a generation below the last"
    )


def test_will_set_will_same_generation_different_will_refused(
    ready_client, protocol, codes, status_text
) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=5)
    resp = ready_client.set_will(
        generation=5, regime=protocol.REGIME_OBSERVE, heartbeat_timeout_ms=_LONG_TIMEOUT_MS + 1
    )
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 5,
        "the last generation with a different will",
    )


def test_will_set_will_lower_regime_refused(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=5)
    resp = ready_client.set_will(generation=6, regime=protocol.REGIME_LEGACY)
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 5, "a regime below the session's"
    )


@pytest.mark.parametrize("name", ["REGIME_UNSPECIFIED", "REGIME_LEGACY"])
def test_will_set_will_regime_not_sent_refused(ready_client, protocol, codes, status_text, name) -> None:
    # The runtime sends only OBSERVE or ENFORCE (semantics.md §13.2). From
    # Legacy, neither regime is below the session's, so this is its own rule.
    resp = ready_client.set_will(
        generation=1, regime=protocol.Regime.Value(name), heartbeat_timeout_ms=_LONG_TIMEOUT_MS
    )
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 0, f"{name} from Legacy",
        regime=protocol.REGIME_LEGACY,
    )


def test_will_set_will_enforce_refused_in_stage_1(ready_client, protocol, codes, status_text) -> None:
    # Provisional (semantics.md §13.2): a provider that does not implement the
    # enforce regime refuses it.
    _observe(ready_client, protocol, codes, status_text, generation=5)
    resp = ready_client.set_will(
        generation=6, regime=protocol.REGIME_ENFORCE, heartbeat_timeout_ms=_LONG_TIMEOUT_MS
    )
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 5, "REGIME_ENFORCE in stage 1"
    )


def test_will_observe_silence_reported_once(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=_TIMEOUT_MS)
    hb = _heartbeat(ready_client, codes, status_text)
    assert not hb.HasField("report"), f"report with no silence: {hb.report}"

    # Other requests do not count as heartbeats: keep the session busy with
    # GetHealth through the silence.
    end = time.monotonic() + _SILENT_S
    while time.monotonic() < end:
        assert ready_client.get_health().status.code == codes.OK
        time.sleep(_TIMEOUT_MS / 4000.0)

    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.HasField("report"), (
        f"no EpisodeReport after {_SILENT_S:.1f} s without a heartbeat "
        f"(heartbeat_timeout_ms {_TIMEOUT_MS}; GetHealth in between does not count)"
    )
    report = hb.report
    assert report.cause == protocol.EpisodeReport.CAUSE_HEARTBEAT_SILENCE, (
        protocol.EpisodeReport.Cause.Name(report.cause)
    )
    assert report.disposition == protocol.EpisodeReport.DISPOSITION_CANCELLED, (
        protocol.EpisodeReport.Disposition.Name(report.disposition)
    )
    assert len(report.outcomes) == 0, f"observe-regime report with outcomes: {report.outcomes}"
    assert report.episode >= 1, "episodes count from 1"
    assert report.generation == 2
    assert hb.state == protocol.SESSION_STATE_LEGACY, protocol.SessionState.Name(hb.state)
    assert hb.regime == protocol.REGIME_OBSERVE, protocol.Regime.Name(hb.regime)

    hb = _heartbeat(ready_client, codes, status_text)
    assert not hb.HasField("report"), f"the loss was reported twice: {hb.report}"


def test_will_repeat_set_will_does_not_restart_silence(
    ready_client, protocol, codes, status_text
) -> None:
    # The timer runs from the first accepted SetWill of a generation. Each wait is
    # 300 ms below the timeout, their sum 400 ms above it.
    timeout_ms = 1000
    part = 0.7 * timeout_ms / 1000.0
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=timeout_ms)
    time.sleep(part)
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=timeout_ms)
    time.sleep(part)
    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.HasField("report"), (
        "no EpisodeReport: a repeated SetWill of the same generation restarted the silence timer"
    )
    assert hb.report.cause == protocol.EpisodeReport.CAUSE_HEARTBEAT_SILENCE
