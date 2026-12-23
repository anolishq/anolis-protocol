"""ADPP conformance **level 2** ([L2]) tests.

The strengthened bar from `semantics.md`: pre-Hello handling (§3.2), bounds →
`OUT_OF_RANGE` + non-finite → `INVALID_ARGUMENT` (§8.3), deadlines (§8.4) and value
timestamp/quality (§7.1). Hello/manifest level agreement applies at every level,
so it lives in test_adpp_core.py. The whole module is
marked `conformance_level(2)`, so the harness collects it only when the provider's
manifest declares `conformance_level >= 2`. An L1 provider never runs these.

Not covered generically (documented as manual coverage in ADPP-CONFORMANCE.md):
a deadline expiring *during* synchronous execution, which needs a deterministic
slow mock function. That an expired deadline never invokes the function is
checked only for a provider whose manifest names a `[deadline_probe]`.
"""

from __future__ import annotations

import math
import time
import warnings

import pytest

from .checks import assert_signalvalues_l2, assert_status_present
from .client import AdppClient

pytestmark = pytest.mark.conformance_level(2)

_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1
_UINT64_MAX = 2**64 - 1


# ---- discovery + value/argument synthesis ------------------------------
def _devices_with_caps(client: AdppClient):
    for d in client.list_devices().list_devices.devices:
        caps = client.describe_device(d.device_id).describe_device.capabilities
        yield d.device_id, caps


def _numeric_types(protocol):
    return (protocol.VALUE_TYPE_DOUBLE, protocol.VALUE_TYPE_INT64, protocol.VALUE_TYPE_UINT64)


def _make_value(protocol, vtype, number):
    v = protocol.Value()
    v.type = vtype
    if vtype == protocol.VALUE_TYPE_DOUBLE:
        v.double_value = float(number)
    elif vtype == protocol.VALUE_TYPE_INT64:
        v.int64_value = int(number)
    elif vtype == protocol.VALUE_TYPE_UINT64:
        v.uint64_value = int(number)
    return v


def _bound(arg, vtype, which, protocol):
    """The declared min/max bound for a numeric arg, or None if absent."""
    field = {
        protocol.VALUE_TYPE_DOUBLE: f"{which}_double",
        protocol.VALUE_TYPE_INT64: f"{which}_int64",
        protocol.VALUE_TYPE_UINT64: f"{which}_uint64",
    }[vtype]
    return getattr(arg, field) if arg.HasField(field) else None


def _just_above(vtype, bound, protocol):
    if vtype == protocol.VALUE_TYPE_DOUBLE:
        nxt = math.nextafter(bound, math.inf)
        return nxt if nxt != bound else None
    if vtype == protocol.VALUE_TYPE_INT64:
        return bound + 1 if bound < _INT64_MAX else None
    return bound + 1 if bound < _UINT64_MAX else None


def _just_below(vtype, bound, protocol):
    if vtype == protocol.VALUE_TYPE_DOUBLE:
        nxt = math.nextafter(bound, -math.inf)
        return nxt if nxt != bound else None
    if vtype == protocol.VALUE_TYPE_INT64:
        return bound - 1 if bound > _INT64_MIN else None
    return bound - 1 if bound > 0 else None


def _synth_value(protocol, arg):
    """A valid in-bounds Value for an ArgSpec, or None if not synthesizable."""
    v = protocol.Value()
    v.type = arg.type
    if arg.type == protocol.VALUE_TYPE_BOOL:
        v.bool_value = False
    elif arg.type == protocol.VALUE_TYPE_INT64:
        # The min if declared, else 0 clamped to the max: a max below 0 would
        # otherwise make the synthesized value itself out of range.
        if arg.HasField("min_int64"):
            v.int64_value = arg.min_int64
        else:
            v.int64_value = min(0, arg.max_int64) if arg.HasField("max_int64") else 0
    elif arg.type == protocol.VALUE_TYPE_UINT64:
        v.uint64_value = arg.min_uint64 if arg.HasField("min_uint64") else 0
    elif arg.type == protocol.VALUE_TYPE_DOUBLE:
        if arg.HasField("min_double"):
            v.double_value = arg.min_double
        elif arg.HasField("max_double"):
            v.double_value = arg.max_double
        else:
            v.double_value = 0.0
    elif arg.type == protocol.VALUE_TYPE_STRING:
        v.string_value = arg.allowed_values[0] if arg.allowed_values else ""
    elif arg.type == protocol.VALUE_TYPE_BYTES:
        v.bytes_value = b""
    else:
        return None
    return v


def _synth_required_args(protocol, fn):
    out = {}
    for a in fn.args:
        if not a.required:
            continue
        value = _synth_value(protocol, a)
        if value is None:
            return None
        out[a.name] = value
    return out


# Longest a test waits out a function's min_interval_ms between two calls to it.
# A provider may enforce the interval (§6.3) and refuse an early call for rate,
# which is not the behaviour under test. So a function declaring more gets ONE
# call per test: every test has its own provider process, so that call is the
# function's first and cannot be early.
_MAX_INTERVAL_WAIT_S = 2.0
# Added to every wait, for a provider whose clock ticks coarsely (about 16 ms on
# Windows): waiting exactly the interval can read as just short of it.
_INTERVAL_MARGIN_S = 0.05


def _interval_too_long(fn) -> bool:
    return fn.policy.min_interval_ms / 1000.0 > _MAX_INTERVAL_WAIT_S


def _label(fn) -> str:
    return f"{fn.name} ({fn.policy.min_interval_ms} ms)"


def _too_long_note(once: list[str]) -> str:
    """Which functions got a single call, for a skip message ('' when none did)."""
    if not once:
        return ""
    return (
        f"; called only once, because min_interval_ms is above the {_MAX_INTERVAL_WAIT_S:g} s "
        f"wait cap: {', '.join(once)}"
    )


def _warn_too_long(what: str, once: list[str]) -> None:
    """Say so when a test that PASSES did not fully judge some functions: a skip
    message is only seen when the whole test skips."""
    if once:
        warnings.warn(f"{what} not fully checked{_too_long_note(once)}", stacklevel=2)


def _wait(fn) -> None:
    """Wait out fn's declared interval; callers have checked it is within the cap."""
    if fn.policy.min_interval_ms > 0:
        time.sleep(fn.policy.min_interval_ms / 1000.0 + _INTERVAL_MARGIN_S)


# ---- §3.2 pre-Hello (every non-Hello request kind) ---------------------
@pytest.mark.parametrize(
    "send",
    ["list_devices", "describe_device", "read_signals", "call", "wait_ready", "get_health"],
)
def test_l2_request_before_hello_rejected(
    client: AdppClient, codes, status_text, send
) -> None:
    # A non-Hello request before a successful Hello → FAILED_PRECONDITION, not processed.
    dispatch = {
        "list_devices": lambda: client.list_devices(),
        "describe_device": lambda: client.describe_device("x"),
        "read_signals": lambda: client.read_signals("x"),
        "call": lambda: client.call("x", function_id=1),
        "wait_ready": lambda: client.wait_ready(),
        "get_health": lambda: client.get_health(),
    }
    resp = dispatch[send]()  # deliberately no Hello first
    assert resp.status.code == codes.FAILED_PRECONDITION, (
        f"{send} before Hello must be CODE_FAILED_PRECONDITION; got {status_text(resp)}"
    )


# ---- §7.1 value timestamp + quality (all devices, default + explicit) --
def test_l2_ok_signalvalues_have_timestamp_and_quality(
    ready_client: AdppClient, codes, status_text
) -> None:
    exercised = 0
    for dev, caps in _devices_with_caps(ready_client):
        default = ready_client.read_signals(dev)
        if default.status.code == codes.OK:
            assert_signalvalues_l2(default)
            exercised += 1
        signal_ids = [s.signal_id for s in caps.signals]
        if signal_ids:
            explicit = ready_client.read_signals(dev, signal_ids)
            if explicit.status.code == codes.OK:  # includes the partial-success form
                assert_signalvalues_l2(explicit)
                exercised += 1
    if exercised == 0:
        pytest.skip("no device produced an OK read to validate")


def _past_bounds(protocol, fn, base):
    """(arg, which, bound, past, args) for each declared bound of fn that has a
    representable value beyond it, args being a call that is only wrong there."""
    for arg in fn.args:
        if arg.type not in _numeric_types(protocol):
            continue
        for which, past_of in (("min", _just_below), ("max", _just_above)):
            bound = _bound(arg, arg.type, which, protocol)
            past = None if bound is None else past_of(arg.type, bound, protocol)
            if past is not None:
                yield arg, which, bound, past, {**base, arg.name: _make_value(protocol, arg.type, past)}


# ---- §8.3 bounds → OUT_OF_RANGE (all numeric types, inclusive) ---------
def test_l2_numeric_bounds_enforced(
    ready_client: AdppClient, codes, status_text, protocol
) -> None:
    numeric = _numeric_types(protocol)
    exercised = 0
    once: list[str] = []
    for dev, caps in _devices_with_caps(ready_client):
        for fn in caps.functions:
            base = _synth_required_args(protocol, fn)
            if base is None:
                continue
            if _interval_too_long(fn):
                # One call, past the first bound that has a value beyond it. With
                # no baseline a refusal proves nothing, but CODE_OK is a violation.
                probe = next(_past_bounds(protocol, fn, base), None)
                if probe is not None:
                    once.append(_label(fn))
                    arg, which, bound, past, oob = probe
                    r = ready_client.call(dev, function_id=fn.function_id, args=oob)
                    assert r.status.code != codes.OK, (
                        f"{fn.name}/{arg.name}: value {past} past the {which} bound ({bound}) "
                        f"must be CODE_OUT_OF_RANGE; got {status_text(r)}"
                    )
                continue
            # Sanity: with all required args valid the call must be accepted (OK,
            # not UNAVAILABLE) so a later out-of-bounds result isolates the bound.
            if ready_client.call(dev, function_id=fn.function_id, args=base).status.code != codes.OK:
                continue
            for arg in fn.args:
                if arg.type not in numeric:
                    continue
                for which, past_of in (("min", _just_below), ("max", _just_above)):
                    bound = _bound(arg, arg.type, which, protocol)
                    if bound is None:
                        continue
                    # Inclusive: the value AT the bound is valid.
                    _wait(fn)
                    at = dict(base)
                    at[arg.name] = _make_value(protocol, arg.type, bound)
                    r = ready_client.call(dev, function_id=fn.function_id, args=at)
                    assert r.status.code == codes.OK, (
                        f"{fn.name}/{arg.name}: value AT the {which} bound ({bound}) is valid; "
                        f"got {status_text(r)}"
                    )
                    past = past_of(arg.type, bound, protocol)
                    if past is None:
                        continue  # no representable value beyond this bound
                    _wait(fn)
                    oob = dict(base)
                    oob[arg.name] = _make_value(protocol, arg.type, past)
                    r2 = ready_client.call(dev, function_id=fn.function_id, args=oob)
                    assert r2.status.code == codes.OUT_OF_RANGE, (
                        f"{fn.name}/{arg.name}: value {past} past the {which} bound ({bound}) "
                        f"must be CODE_OUT_OF_RANGE; got {status_text(r2)}"
                    )
                    exercised += 1
    if exercised == 0:
        pytest.skip("no isolatable bounded numeric argument to exercise" + _too_long_note(once))
    _warn_too_long("numeric bounds", once)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"])
def test_l2_non_finite_double_is_invalid_argument(
    ready_client: AdppClient, codes, status_text, protocol, bad
) -> None:
    once: list[str] = []
    for dev, caps in _devices_with_caps(ready_client):
        for fn in caps.functions:
            arg = next(
                (
                    a
                    for a in fn.args
                    if a.type == protocol.VALUE_TYPE_DOUBLE
                    and (a.HasField("min_double") or a.HasField("max_double"))
                ),
                None,
            )
            if arg is None:
                continue
            base = _synth_required_args(protocol, fn)
            if base is None:
                continue
            args = dict(base)
            args[arg.name] = _make_value(protocol, protocol.VALUE_TYPE_DOUBLE, bad)
            if _interval_too_long(fn):
                # One call, as in the bounds test: only CODE_OK is conclusive.
                once.append(_label(fn))
                resp = ready_client.call(dev, function_id=fn.function_id, args=args)
                assert resp.status.code != codes.OK, (
                    f"{fn.name}/{arg.name}: non-finite double must be CODE_INVALID_ARGUMENT; "
                    f"got {status_text(resp)}"
                )
                continue
            if ready_client.call(dev, function_id=fn.function_id, args=base).status.code != codes.OK:
                continue
            _wait(fn)
            resp = ready_client.call(dev, function_id=fn.function_id, args=args)
            assert resp.status.code == codes.INVALID_ARGUMENT, (
                f"{fn.name}/{arg.name}: non-finite double must be CODE_INVALID_ARGUMENT; "
                f"got {status_text(resp)}"
            )
            _warn_too_long("non-finite doubles", once)
            return
    pytest.skip("no isolatable bounded-double function to exercise" + _too_long_note(once))


# ---- §8.4 deadlines ----------------------------------------------------
def test_l2_deadline_metadata_well_formed(client: AdppClient) -> None:
    value = dict(client.hello().hello.metadata).get("supports_deadlines")
    if value is not None:
        assert value in ("true", "false"), (
            f"supports_deadlines metadata must be 'true' or 'false'; got {value!r}"
        )


def _ready_for_calls(client: AdppClient, codes, status_text):
    """Hello (+WaitReady, when advertised) and return the Hello metadata.

    A handshake that is not CODE_OK is a handshake failure, reported as one: the
    deadline tests must not blame deadline handling for a provider that never
    became ready, nor skip as "does not advertise supports_deadlines" because a
    failed Hello carried no metadata. WaitReady is asserted only for a provider
    that takes part in deadlines, so a provider that does not is unaffected.
    """
    resp = client.hello()
    assert_status_present(resp)
    assert resp.status.code == codes.OK, f"hello failed: {status_text(resp)}"
    meta = dict(resp.hello.metadata)
    if meta.get("supports_deadlines") != "true":
        return meta
    if meta.get("supports_wait_ready") == "true":
        wr = client.wait_ready()
        assert wr.status.code == codes.OK, f"wait_ready failed: {status_text(wr)}"
    return meta


def _check_bad_deadline(client: AdppClient, codes, status_text, protocol, deadline, want, what: str) -> None:
    """Call functions with a bad ``deadline`` until one proves how it is handled.

    The bad call goes FIRST, so a function that changes state when it succeeds
    (``start``: OK once, then "already started") is judged before this harness has
    changed anything. CODE_OK to it is a violation at once. Any other answer is
    the deadline's doing only if the same call with no deadline is CODE_OK, so
    that call follows, after the function's min_interval_ms. If it is not OK
    (backend UNAVAILABLE, arguments the function refuses), the function proves
    nothing and the next one is tried. A wrong code followed by CODE_OK is checked
    once more, because the first call may have failed for a reason of its own.
    The test stops at the first function that proves something, and skips when
    none does.

    A function whose min_interval_ms is past the wait cap gets only the bad call.
    """
    once: list[str] = []
    for dev, caps in _devices_with_caps(client):
        for fn in caps.functions:
            args = _synth_required_args(protocol, fn)
            if args is None:
                continue
            resp = client.call(dev, function_id=fn.function_id, args=args, deadline=deadline)
            assert resp.status.code != codes.OK, f"{fn.name}: {what}; got {status_text(resp)}"
            if _interval_too_long(fn):
                once.append(_label(fn))
                continue
            _wait(fn)
            if client.call(dev, function_id=fn.function_id, args=args).status.code != codes.OK:
                continue
            if resp.status.code != want:
                # Or the first call failed for its own reason (a backend waking up,
                # one bus error) and spent it. Ask again: the right answer,
                # now that a plain call works, settles it.
                _wait(fn)
                again = client.call(dev, function_id=fn.function_id, args=args, deadline=deadline)
                assert again.status.code == want, (
                    f"{fn.name}: {what}; got {status_text(resp)}, then CODE_OK with no deadline, "
                    f"then {status_text(again)} with the same bad deadline"
                )
            _warn_too_long("deadlines", once)
            return
    pytest.skip("no function answers CODE_OK without a deadline to compare with" + _too_long_note(once))


def test_l2_expired_deadline_exceeded(
    client: AdppClient, codes, status_text, protocol
) -> None:
    if _ready_for_calls(client, codes, status_text).get("supports_deadlines") != "true":
        pytest.skip("provider does not advertise supports_deadlines")
    past = (int(time.time()) - 3600, 0)  # an hour ago — already expired
    _check_bad_deadline(
        client, codes, status_text, protocol, past, codes.DEADLINE_EXCEEDED,
        "an already-expired deadline must yield CODE_DEADLINE_EXCEEDED",
    )


def _probe_value(protocol, arg, raw):
    """`raw`, a TOML scalar from the manifest, as a Value of the arg's type."""
    v = protocol.Value()
    v.type = arg.type
    try:
        return _fill_probe_value(protocol, v, arg, raw)
    except ValueError:  # protobuf refuses an out-of-range integer
        return None


def _fill_probe_value(protocol, v, arg, raw):
    if arg.type == protocol.VALUE_TYPE_BOOL and isinstance(raw, bool):
        v.bool_value = raw
    elif arg.type == protocol.VALUE_TYPE_INT64 and isinstance(raw, int) and not isinstance(raw, bool):
        v.int64_value = raw
    elif arg.type == protocol.VALUE_TYPE_UINT64 and isinstance(raw, int) and not isinstance(raw, bool):
        v.uint64_value = raw
    elif arg.type == protocol.VALUE_TYPE_DOUBLE and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v.double_value = float(raw)
    elif arg.type == protocol.VALUE_TYPE_STRING and isinstance(raw, str):
        v.string_value = raw
    else:
        return None
    return v


def _shown(value) -> str:
    kind = value.WhichOneof("kind")
    return repr(getattr(value, kind)) if kind else "unset"


def _read_one(client: AdppClient, codes, status_text, device: str, signal: str):
    resp = client.read_signals(device, [signal])
    assert resp.status.code == codes.OK, f"reading the probe signal {device}/{signal}: {status_text(resp)}"
    values = [sv.value for sv in resp.read_signals.values if sv.signal_id == signal]
    assert len(values) == 1, f"the probe read returned no value for {signal!r}"
    return values[0]


# §8.4: a provider MUST NOT invoke the function when the deadline has already
# expired. The status code alone cannot show it, so a provider names a probe in
# its manifest: a function whose call changes a signal (protocol#109).
def test_l2_expired_deadline_never_invokes_the_function(
    client: AdppClient, codes, status_text, protocol, profile
) -> None:
    probe = profile.deadline_probe
    if probe is None:
        pytest.skip("the manifest names no [deadline_probe]")
    meta, _dev, _fns = _ready_for_calls(client)
    if meta.get("supports_deadlines") != "true":
        pytest.skip("provider does not advertise supports_deadlines")
    caps = client.describe_device(probe.device).describe_device.capabilities
    fn = next((f for f in caps.functions if f.name == probe.function), None)
    assert fn is not None, f"device {probe.device!r} has no function {probe.function!r}"
    args = _synth_required_args(protocol, fn) or {}
    for arg in fn.args:
        if arg.name in probe.args:
            value = _probe_value(protocol, arg, probe.args[arg.name])
            assert value is not None, f"[deadline_probe] args.{arg.name} does not fit its type"
            args[arg.name] = value
    unknown = set(probe.args) - {a.name for a in fn.args}
    assert not unknown, f"[deadline_probe] args name no argument of {probe.function}: {sorted(unknown)}"

    before = _read_one(client, codes, status_text, probe.device, probe.signal)
    past = (int(time.time()) - 3600, 0)
    expired = client.call(probe.device, function_id=fn.function_id, args=args, deadline=past)
    assert expired.status.code == codes.DEADLINE_EXCEEDED, (
        f"an already-expired deadline must yield CODE_DEADLINE_EXCEEDED; got {status_text(expired)}"
    )
    after = _read_one(client, codes, status_text, probe.device, probe.signal)
    assert after == before, (
        f"{probe.function} ran although its deadline had expired: "
        f"{probe.signal} went from {_shown(before)} to {_shown(after)}"
    )

    # The probe must work, or the check above proves nothing.
    ok = client.call(probe.device, function_id=fn.function_id, args=args)
    assert ok.status.code == codes.OK, f"the probe call without a deadline failed: {status_text(ok)}"
    changed = _read_one(client, codes, status_text, probe.device, probe.signal)
    assert changed != before, (
        f"[deadline_probe] does not observe its call: {probe.signal} stayed {_shown(before)} after "
        f"{probe.function} ran; choose args that change it from that value"
    )


def test_l2_malformed_deadline_is_invalid_argument(
    client: AdppClient, codes, status_text, protocol
) -> None:
    if _ready_for_calls(client, codes, status_text).get("supports_deadlines") != "true":
        pytest.skip("provider does not advertise supports_deadlines")
    malformed = (int(time.time()), 2_000_000_000)  # nanos out of [0, 1e9)
    _check_bad_deadline(
        client, codes, status_text, protocol, malformed, codes.INVALID_ARGUMENT,
        "a malformed deadline (nanos out of range) must yield CODE_INVALID_ARGUMENT",
    )
