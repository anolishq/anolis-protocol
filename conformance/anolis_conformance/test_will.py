"""Capability **will** ([cap: will]) tests: the observe regime.

The provisional controller-loss clauses of `semantics.md` §13 that stage 1
needs: `supports_will`, SetWill in the observe regime with no calls, the
stage-1 refusals (`REGIME_UNSPECIFIED`, `REGIME_LEGACY`, `REGIME_ENFORCE`, and
an observe SetWill with calls), Heartbeat in Legacy, and the observe-regime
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

# The silence timeout of the timer tests. A conformant provider fails only if the
# runner stalls longer than this between a SetWill or heartbeat and the next
# heartbeat; the silences waited are three times it.
_TIMEOUT_MS = 1000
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
    assert hb.generation == 0, f"generation {hb.generation} before any SetWill"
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


def test_will_set_will_observe_with_calls_refused(ready_client, protocol, codes, status_text) -> None:
    # Stage 1 (semantics.md §13.2): the observe regime runs no calls, and a
    # SetWill that carries one is refused without validating it.
    _observe(ready_client, protocol, codes, status_text, generation=5)
    call = protocol.WillCall(
        delay_ms=0, budget_ms=1000,
        call=protocol.CallRequest(device_id="will_probe_device", function_id=1),
    )
    resp = ready_client.set_will(
        generation=6, regime=protocol.REGIME_OBSERVE, heartbeat_timeout_ms=_LONG_TIMEOUT_MS,
        calls=[call],
    )
    _assert_refused_and_unchanged(
        ready_client, protocol, codes, status_text, resp, 5, "an observe SetWill with calls"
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


def _silence_then_report(client, protocol, codes, status_text, generation, episode):
    """Stay silent for _SILENT_S, with GetHealth in between (other requests do not
    count as heartbeats), then require the next heartbeat's reply to carry the
    loss once and the reply after it none."""
    end = time.monotonic() + _SILENT_S
    while time.monotonic() < end:
        assert client.get_health().status.code == codes.OK
        time.sleep(_TIMEOUT_MS / 4000.0)

    hb = _heartbeat(client, codes, status_text)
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
    assert report.episode == episode, f"episode {report.episode}, expected {episode}"
    assert report.generation == generation
    assert hb.state == protocol.SESSION_STATE_LEGACY, protocol.SessionState.Name(hb.state)
    assert hb.regime == protocol.REGIME_OBSERVE, protocol.Regime.Name(hb.regime)

    hb = _heartbeat(client, codes, status_text)
    assert not hb.HasField("report"), f"the loss was reported twice: {hb.report}"


def test_will_observe_silence_reported_once(ready_client, protocol, codes, status_text) -> None:
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=_TIMEOUT_MS)
    hb = _heartbeat(ready_client, codes, status_text)
    assert not hb.HasField("report"), f"report with no silence: {hb.report}"
    _silence_then_report(ready_client, protocol, codes, status_text, generation=2, episode=1)


def test_will_observe_second_silence_is_episode_2(ready_client, protocol, codes, status_text) -> None:
    # The heartbeat that took the first report restarts the timer, so a second
    # silence is a new episode (semantics.md §13.3).
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=_TIMEOUT_MS)
    _silence_then_report(ready_client, protocol, codes, status_text, generation=2, episode=1)
    _silence_then_report(ready_client, protocol, codes, status_text, generation=2, episode=2)


def test_will_repeat_set_will_does_not_restart_silence(
    ready_client, protocol, codes, status_text
) -> None:
    # The timer runs from the SetWill that began the generation. Its own 3 s
    # timeout and two 2 s waits: a conformant provider sees 4 s of silence, so
    # its own timer may run 1 s late, and one that restarts the timer on the
    # repeat slips through only if the runner stalls 1 s or more.
    timeout_ms = 3000
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=timeout_ms)
    time.sleep(2.0)
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=timeout_ms)
    time.sleep(2.0)
    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.HasField("report"), (
        "no EpisodeReport: a repeated SetWill of the same generation restarted the silence timer"
    )
    assert hb.report.cause == protocol.EpisodeReport.CAUSE_HEARTBEAT_SILENCE


def test_will_new_generation_restarts_silence(ready_client, protocol, codes, status_text) -> None:
    # A SetWill that begins a generation restarts the timer (semantics.md §13.2).
    # With T = 2 s and waits of 0.6 T, the heartbeat comes 1.2 s after the new
    # generation, 0.8 s inside T, and 2.4 s after the first heartbeat, 0.4 s past
    # it. A conformant provider fails only if the runner stalls 0.8 s or more;
    # one that keeps the old timer reports a loss however the runner runs.
    timeout_ms = 2000
    _observe(ready_client, protocol, codes, status_text, generation=1, timeout_ms=timeout_ms)
    _heartbeat(ready_client, codes, status_text)
    time.sleep(1.2)
    _observe(ready_client, protocol, codes, status_text, generation=2, timeout_ms=timeout_ms)
    time.sleep(1.2)
    hb = _heartbeat(ready_client, codes, status_text)
    assert not hb.HasField("report"), (
        f"a loss 1.2 s after a new generation, on a {timeout_ms} ms timeout: the SetWill "
        f"that began generation 2 did not restart the silence timer ({hb.report})"
    )
    time.sleep(1.5 * timeout_ms / 1000.0)
    hb = _heartbeat(ready_client, codes, status_text)
    assert hb.HasField("report"), (
        f"no EpisodeReport after {1.5 * timeout_ms / 1000.0:.1f} s without a heartbeat"
    )
    assert hb.report.cause == protocol.EpisodeReport.CAUSE_HEARTBEAT_SILENCE
    assert hb.report.generation == 2
    hb = _heartbeat(ready_client, codes, status_text)
    assert not hb.HasField("report"), f"the loss was reported twice: {hb.report}"
