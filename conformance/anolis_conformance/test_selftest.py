"""Verifier self-tests: drive the harness against deliberately-faulty fake
providers and prove it REJECTS them. Hermetic — no external binary, no provider
options required. This is what makes the harness trustworthy as a verifier.
"""

from __future__ import annotations

import os
import stat
import struct
import sys
import time

import pytest

from .checks import (
    ConformanceFailure,
    assert_check_host_envelope,
    assert_config_schema_envelope,
    assert_controlled_malformed,
    assert_freshness_hint_not_fatal,
    assert_get_health,
    assert_function_ids_per_type_from_one,
    assert_signal_ids_snake_case,
    assert_signalvalues_l2,
    assert_status_present,
    assert_unavailable_not_caused_by_hint,
    check_host_implemented,
)
from .client import (
    AdppClient,
    CorrelationError,
    OversizedResponse,
    ProviderClosed,
    ProviderHang,
)
from .profiles import load_profile
from .test_l2 import _INT64_MAX, _INT64_MIN, _UINT64_MAX, _synth_value

# A single fake provider; FAKE_MODE selects the misbehavior. It reads one request
# frame, then acts. Response-building modes import the installed protobufs. The
# shebang is filled in with the test interpreter (which has protobuf available).
_FAKE_SRC = r'''import os, signal, sys, struct, time
mode = os.environ.get("FAKE_MODE", "good")
def read_exact(n):
    b = b""
    while len(b) < n:
        c = sys.stdin.buffer.read(n - len(b))
        if not c:
            sys.exit(0)
        b += c
    return b
body = read_exact(struct.unpack("<I", read_exact(4))[0])
out = sys.stdout.buffer
if mode == "hang":
    time.sleep(60)
elif mode == "crash_signal":
    os.kill(os.getpid(), signal.SIGKILL)         # negative returncode; SIGKILL dumps no core
elif mode == "exit_bad":
    sys.exit(7)                                  # undocumented exit code
elif mode == "oversized":
    out.write(struct.pack("<I", 1 << 30)); out.flush(); time.sleep(10)
elif mode == "drip":
    out.write(struct.pack("<I", 100)); out.flush()
    for _ in range(100):
        out.write(b"x"); out.flush(); time.sleep(0.5)
elif mode == "mid_frame":
    out.write(struct.pack("<I", 100)); out.write(b"abc"); out.flush(); sys.exit(0)
elif mode in ("respond_ok", "respond_unspecified", "respond_error",
              "respond_then_crash", "respond_error_then_exit_bad"):
    # Reply to a (malformed) frame without parsing it, to test the malformed-input
    # validator: success/unspecified statuses, respond-then-crash, and
    # respond-then-undocumented-exit must all be rejected.
    import protocol_pb2 as p
    resp = p.Response(); resp.request_id = 1
    if mode == "respond_ok":
        resp.status.code = p.Status.Code.Value("CODE_OK")
    elif mode == "respond_unspecified":
        resp.status.message = "unspecified"          # marks status present; code stays 0
    else:
        resp.status.code = p.Status.Code.Value("CODE_NOT_FOUND"); resp.status.message = "nope"
    data = resp.SerializeToString()
    out.write(struct.pack("<I", len(data)) + data); out.flush()
    if mode == "respond_then_crash":
        os.kill(os.getpid(), signal.SIGKILL)         # negative exit; no core dump
    if mode == "respond_error_then_exit_bad":
        sys.exit(7)                                  # undocumented exit after a response
    time.sleep(60)
else:
    import protocol_pb2 as p
    req = p.Request(); req.ParseFromString(body)
    resp = p.Response()
    resp.request_id = req.request_id + (1000 if mode == "wrong_id" else 0)
    if mode != "no_status":
        resp.status.code = p.Status.Code.Value("CODE_OK")
    resp.hello.protocol_version = "v1"; resp.hello.provider_name = "fake"
    data = resp.SerializeToString()
    out.write(struct.pack("<I", len(data)) + data); out.flush()
    time.sleep(60)
'''


@pytest.fixture(scope="session")
def fake_provider(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("fake") / "fake_provider.py"
    # Run the fake with the SAME interpreter as the tests (it has protobuf).
    path.write_text(f"#!{sys.executable}\n{_FAKE_SRC}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IRWXU)
    return str(path)


@pytest.fixture
def make_client(protocol, fake_provider, tmp_path, monkeypatch):
    cfg = tmp_path / "dummy.yaml"
    cfg.write_text("{}\n")

    def _make(mode: str) -> AdppClient:
        monkeypatch.setenv("FAKE_MODE", mode)
        return AdppClient(protocol, fake_provider, cfg)

    return _make


def _send_hello(client: AdppClient) -> None:
    req = client.protocol.Request(request_id=1)
    req.hello.protocol_version = "v1"
    req.hello.client_name = "selftest"
    req.hello.client_version = "0.1"
    client.send_frame(req.SerializeToString())


def test_selftest_good_provider_accepted(make_client) -> None:
    client = make_client("good")
    try:
        assert client.hello().status.code != 0  # CODE_OK == 1; sanity that it round-trips
    finally:
        client.close()


def test_selftest_hang_detected(make_client) -> None:
    client = make_client("hang")
    try:
        _send_hello(client)
        with pytest.raises(ProviderHang):
            client.await_outcome(timeout=1.0)
    finally:
        client.close()


def test_selftest_crash_signal_detected(make_client) -> None:
    client = make_client("crash_signal")
    try:
        _send_hello(client)
        outcome, code = client.await_outcome(timeout=3.0)
        assert outcome == "exit" and code is not None and code < 0, (
            f"a signal-killed provider must surface a negative exit code; got {outcome},{code}"
        )
    finally:
        client.close()


def test_selftest_oversized_response_rejected(make_client) -> None:
    client = make_client("oversized")
    try:
        _send_hello(client)
        with pytest.raises(OversizedResponse):
            client.read_response(timeout=3.0)
    finally:
        client.close()


def test_selftest_drip_respects_deadline(make_client) -> None:
    client = make_client("drip")
    try:
        _send_hello(client)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            client.read_response(timeout=1.0)
        assert time.monotonic() - start < 3.0, "a byte-drip must not stretch the deadline"
    finally:
        client.close()


def test_selftest_mid_frame_close_detected(make_client) -> None:
    client = make_client("mid_frame")
    try:
        _send_hello(client)
        with pytest.raises(ProviderClosed):
            client.read_response(timeout=3.0)
    finally:
        client.close()


def test_selftest_wrong_request_id_detected(make_client) -> None:
    client = make_client("wrong_id")
    try:
        with pytest.raises(CorrelationError):
            client.hello()
    finally:
        client.close()


def test_selftest_missing_status_detected(make_client) -> None:
    # Drive the REAL validator the suite uses, and require it to reject a
    # response with no Status (semantics.md §10).
    client = make_client("no_status")
    try:
        resp = client.hello()
        with pytest.raises(ConformanceFailure):
            assert_status_present(resp)
    finally:
        client.close()


# --- malformed-input validator (the REAL check the framed-stdio suite runs) ---


@pytest.mark.parametrize(
    "mode",
    [
        "respond_ok",
        "respond_unspecified",
        "respond_then_crash",
        "respond_error_then_exit_bad",
        "crash_signal",
        "exit_bad",
    ],
)
def test_selftest_malformed_validator_rejects(make_client, codes, mode) -> None:
    client = make_client(mode)
    try:
        client.send_frame(b"\xde\xad not a valid request \x00\x01")
        with pytest.raises(ConformanceFailure):
            assert_controlled_malformed(client, codes, timeout=3.0)
    finally:
        client.close()


def test_selftest_malformed_validator_accepts_error_status(make_client, codes) -> None:
    # The conformant shape: a framed ERROR response, process stays alive.
    client = make_client("respond_error")
    try:
        client.send_frame(b"\xde\xad not a valid request \x00\x01")
        assert_controlled_malformed(client, codes, timeout=3.0)  # must NOT raise
    finally:
        client.close()


# --- L2 SignalValue check (the real §7.1 validator the L2 suite runs) ---


def _good_signal(protocol):
    resp = protocol.Response()
    sv = resp.read_signals.values.add()
    sv.signal_id = "temp"
    sv.timestamp.seconds = 1
    sv.quality = protocol.SignalValue.QUALITY_OK
    return resp, sv


def test_selftest_signalvalues_l2_validator(protocol) -> None:
    # missing timestamp -> rejected
    resp = protocol.Response()
    sv = resp.read_signals.values.add()
    sv.signal_id = "temp"
    with pytest.raises(ConformanceFailure):
        assert_signalvalues_l2(resp)
    sv.timestamp.seconds = 1  # present, but quality still UNSPECIFIED
    with pytest.raises(ConformanceFailure):
        assert_signalvalues_l2(resp)
    # a good value passes
    good, _ = _good_signal(protocol)
    assert_signalvalues_l2(good)


def test_selftest_signalvalues_l2_rejects_bad_quality(protocol) -> None:
    resp, sv = _good_signal(protocol)
    sv.quality = 999  # not a defined Quality enum value
    with pytest.raises(ConformanceFailure):
        assert_signalvalues_l2(resp)


@pytest.mark.parametrize("nanos,seconds", [(1_000_000_000, 1), (-1, 1), (0, 99_999_999_999_999)])
def test_selftest_signalvalues_l2_rejects_bad_timestamp(protocol, nanos, seconds) -> None:
    resp, sv = _good_signal(protocol)
    sv.timestamp.nanos = nanos
    sv.timestamp.seconds = seconds
    with pytest.raises(ConformanceFailure):
        assert_signalvalues_l2(resp)


# --- freshness-hint validator (the real §7.3 check the core suite runs) ---


def test_selftest_freshness_hint_validator(protocol, codes) -> None:
    # §7.3: an unmet min_timestamp hint must not be fatal. OK / UNAVAILABLE pass;
    # any error code (notably DEADLINE_EXCEEDED) is rejected.
    for accepted in ("CODE_OK", "CODE_UNAVAILABLE"):
        resp = protocol.Response()
        resp.status.code = protocol.Status.Code.Value(accepted)
        assert_freshness_hint_not_fatal(resp, codes)  # must NOT raise
    for rejected in ("CODE_DEADLINE_EXCEEDED", "CODE_INTERNAL", "CODE_FAILED_PRECONDITION"):
        resp = protocol.Response()
        resp.status.code = protocol.Status.Code.Value(rejected)
        with pytest.raises(ConformanceFailure):
            assert_freshness_hint_not_fatal(resp, codes)


# --- GetHealth validator (the real §9.1 check the core suite runs) ---


def _health(protocol, codes, *, state=None, devices=(), status="OK", payload=True):
    resp = protocol.Response()
    resp.status.code = getattr(codes, status)
    if payload:
        resp.get_health.SetInParent()
    if state is not None:
        resp.get_health.provider.state = state
    for device_id in devices:
        resp.get_health.devices.add().device_id = device_id
    return resp


def test_selftest_get_health_validator(protocol, codes) -> None:
    ph = protocol.ProviderHealth
    # §9.1: a ProviderHealth with a defined, non-UNSPECIFIED state passes, for every state.
    for state in (ph.STATE_OK, ph.STATE_DEGRADED, ph.STATE_FAULT):
        assert_get_health(_health(protocol, codes, state=state), codes, set())  # must NOT raise
    # Device entries naming listed devices pass.
    assert_get_health(_health(protocol, codes, state=ph.STATE_OK, devices=["d1"]), codes, {"d1", "d2"})

    for bad, listed in (
        (_health(protocol, codes, state=ph.STATE_OK, status="INTERNAL"), set()),  # not OK
        (_health(protocol, codes, payload=False), set()),  # OK with no get_health payload
        (_health(protocol, codes, state=ph.STATE_UNSPECIFIED), set()),  # ProviderHealth, state unset
        (_health(protocol, codes, state=999), set()),  # undefined state value
        (_health(protocol, codes, state=ph.STATE_OK, devices=["ghost"]), {"d1"}),  # unknown device
    ):
        with pytest.raises(ConformanceFailure):
            assert_get_health(bad, codes, listed)
    # A payload with no ProviderHealth names what is missing, not only that the
    # (defaulted) state is unspecified: that is what a provider author has to fix.
    with pytest.raises(ConformanceFailure, match="must return ProviderHealth"):
        assert_get_health(_health(protocol, codes), codes, set())


# --- capability-convention validators (executable profile §5) ---


def _caps(protocol, *, signal_ids=(), function_ids=()):
    caps = protocol.CapabilitySet()
    for sid in signal_ids:
        caps.signals.add().signal_id = sid
    for fid in function_ids:
        caps.functions.add().function_id = fid
    return caps


def test_selftest_signal_id_snake_case_validator(protocol) -> None:
    # snake_case passes; empty set passes vacuously
    assert_signal_ids_snake_case("d", _caps(protocol, signal_ids=["water_temp", "ph_value", "ch1"]))
    assert_signal_ids_snake_case("d", _caps(protocol))
    for bad in ("ph.value", "CamelCase", "Has_Upper", "1leading", "trailing-"):
        with pytest.raises(ConformanceFailure):
            assert_signal_ids_snake_case("d", _caps(protocol, signal_ids=[bad]))


def test_selftest_function_id_per_type_validator(protocol) -> None:
    # contiguous {1..N} passes (any order); empty set passes vacuously
    assert_function_ids_per_type_from_one("d", _caps(protocol, function_ids=[1, 2, 3]))
    assert_function_ids_per_type_from_one("d", _caps(protocol, function_ids=[3, 1, 2]))
    assert_function_ids_per_type_from_one("d", _caps(protocol))
    for bad in ([10], [1001, 1002, 1003], [0, 1], [1, 3], [2, 3]):
        with pytest.raises(ConformanceFailure):
            assert_function_ids_per_type_from_one("d", _caps(protocol, function_ids=bad))


# --- provider-profile loader (the generic schema; ships no implementer data) ---


def test_selftest_profile_loader_accepts_valid(tmp_path) -> None:
    f = tmp_path / "conformance.toml"
    f.write_text(
        'provider_name = "anolis-provider-example"\n'
        "has_mock_devices = false\n"
        "conformance_level = 2\n"
        "[waivers]\n"
        'test_cli_version_flag = "no --version (example/repo#1)"\n'
    )
    load_profile.cache_clear()
    p = load_profile(f)
    assert p.expected_provider_name == "anolis-provider-example"
    assert p.has_mock_devices is False
    assert p.conformance_level == 2
    assert p.xfail_reason("test_cli_version_flag") == "no --version (example/repo#1)"
    assert p.xfail_reason("test_unwaived") is None


def test_selftest_profile_loader_reads_a_deadline_probe(tmp_path) -> None:
    f = tmp_path / "probe.toml"
    f.write_text(
        'provider_name = "x"\n'
        "conformance_level = 2\n"
        "[deadline_probe]\n"
        'device = "heater0"\n'
        'function = "set_power"\n'
        'signal = "power"\n'
        "args = { power = 1.0 }\n"
    )
    load_profile.cache_clear()
    probe = load_profile(f).deadline_probe
    assert probe is not None
    assert (probe.device, probe.function, probe.signal) == ("heater0", "set_power", "power")
    assert probe.args == {"power": 1.0}


def test_selftest_profile_loader_defaults(tmp_path) -> None:
    f = tmp_path / "minimal.toml"
    f.write_text('provider_name = "x"\n')
    load_profile.cache_clear()
    p = load_profile(f)
    assert p.has_mock_devices is True and p.known_xfails == {}
    assert p.conformance_level == 1  # default
    assert p.capabilities == frozenset()  # default


def test_selftest_profile_loader_reads_capabilities(tmp_path) -> None:
    f = tmp_path / "caps.toml"
    f.write_text('provider_name = "x"\ncapabilities = ["will"]\n')
    load_profile.cache_clear()
    assert load_profile(f).capabilities == frozenset({"will"})


@pytest.mark.parametrize(
    "body",
    [
        'has_mock_devices = true\n',  # missing provider_name
        "provider_name = 42\n",  # non-string provider_name
        'provider_name = "x"\nhas_mock_devices = "yes"\n',  # non-bool flag
        'provider_name = "x"\n[waivers]\nt = 5\n',  # non-string waiver reason
        'provider_name = "x"\nnot valid toml\n',  # malformed TOML
        'provider_name = "x"\nhas_mock_device = true\n',  # unknown key (typo)
        'provider_name = "x"\nconformance_level = 0\n',  # level < 1
        'provider_name = "x"\nconformance_level = "2"\n',  # non-int level
        'provider_name = "x"\nconformance_level = true\n',  # bool is not a level
        'provider_name = "x"\nconformance_level = 3\n',  # above harness-supported max
        'provider_name = "x"\ncapabilities = "will"\n',  # not a list
        'provider_name = "x"\ncapabilities = [1]\n',  # not strings
        'provider_name = "x"\ncapabilities = ["wil"]\n',  # unknown capability (typo)
        'provider_name = "x"\n[deadline_probe]\ndevice = "d"\nfunction = "f"\n',  # probe without signal
        'provider_name = "x"\n[deadline_probe]\ndevice = "d"\nfunction = "f"\nsignal = "s"\n',  # no args
        'provider_name = "x"\n[deadline_probe]\ndevice = "d"\nfunction = "f"\nsignal = 3\n',  # non-string
        'provider_name = "x"\n[deadline_probe]\ndevice = "d"\nfunction = "f"\nsignal = "s"\nextra = 1\n',
        'provider_name = "x"\n[deadline_probe]\ndevice = "d"\nfunction = "f"\nsignal = "s"\nargs = { a = [1] }\n',
    ],
)
def test_selftest_profile_loader_rejects_invalid(tmp_path, body) -> None:
    f = tmp_path / "bad.toml"
    f.write_text(body)
    load_profile.cache_clear()
    with pytest.raises(SystemExit):
        load_profile(f)


def test_selftest_config_schema_envelope_validator() -> None:
    # Prove the real validator the executable-profile suite runs
    # (checks.assert_config_schema_envelope): a good envelope passes; every
    # malformed shape is rejected. Pure string in -> validator; no fake binary.
    import json

    good = json.dumps(
        {
            "config_schema_version": 1,
            "provider": "anolis-provider-x",
            "schema": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"},
        }
    )
    assert_config_schema_envelope(good)  # must NOT raise

    for bad in (
        "not json",  # unparseable
        json.dumps([1, 2, 3]),  # top-level not an object
        json.dumps({"schema": {"type": "object"}}),  # missing version
        json.dumps({"config_schema_version": 0, "schema": {}}),  # version < 1
        json.dumps({"config_schema_version": True, "schema": {}}),  # bool is not a version
        json.dumps({"config_schema_version": "1", "schema": {}}),  # non-int version
        json.dumps({"config_schema_version": 1}),  # missing schema
        json.dumps({"config_schema_version": 1, "schema": "x"}),  # schema not an object
    ):
        with pytest.raises(ConformanceFailure):
            assert_config_schema_envelope(bad)


def test_selftest_check_host_envelope_validator() -> None:
    # Prove the real validator the executable-profile suite runs
    # (checks.assert_check_host_envelope): well-formed envelopes with a matching
    # exit code pass; every malformed shape, and every exit code that disagrees
    # with the statuses, is rejected. Pure string + code in; no fake binary.
    import json

    def env(reqs, **extra):
        return json.dumps({"check_host_version": 1, "provider": "anolis-provider-x", "requirements": reqs, **extra})

    met = {"id": "bus.present", "status": "met", "detail": "/dev/i2c-1 exists"}
    unmet = {"id": "bus.access", "status": "unmet", "detail": "permission denied", "remedy": "add the user to group i2c"}
    unknown = {"id": "bus.clock", "status": "unknown", "detail": "clock not exposed on this platform"}

    for good, code in (
        (env([]), 0),  # nothing to check (e.g. a mock config)
        (env([met]), 0),
        (env([met, unknown]), 0),  # unknown is not unmet
        (env([met, unmet]), 1),
        (env([unmet], extra_key="provider-specific"), 1),  # extra keys allowed
    ):
        assert_check_host_envelope(good, code)  # must NOT raise

    for bad, code in (
        ("not json", 0),  # unparseable
        (json.dumps([met]), 0),  # top-level not an object
        (json.dumps({"requirements": []}), 0),  # missing version
        (json.dumps({"check_host_version": 0, "requirements": []}), 0),  # version < 1
        (json.dumps({"check_host_version": True, "requirements": []}), 0),  # bool is not a version
        (json.dumps({"check_host_version": 1}), 0),  # missing requirements
        (json.dumps({"check_host_version": 1, "requirements": {}}), 0),  # requirements not an array
        (env(["bus.present"]), 0),  # requirement not an object
        (env([{"status": "met"}]), 0),  # missing id
        (env([{"id": "", "status": "met"}]), 0),  # empty id
        (env([{"id": "bus.present", "status": "ok"}]), 0),  # status outside met/unmet/unknown
        (env([{"id": "bus.present"}]), 0),  # missing status
        (env([met]), 1),  # exit 1 with nothing unmet
        (env([unmet]), 0),  # exit 0 with something unmet
        (env([met]), 2),  # exit 2 is not an answer for a valid config
    ):
        with pytest.raises(ConformanceFailure):
            assert_check_host_envelope(bad, code)


def test_selftest_check_host_implemented() -> None:
    # The skip rule test_cli_check_host applies (checks.check_host_implemented):
    # a provider without the verb exits non-zero, and may print its usage text on
    # stdout (bread's and ezo's print_usage write to std::cout), which must SKIP,
    # not fail as an unparseable envelope.
    usage = (
        "Usage:\n  anolis-provider-bread --version\n  anolis-provider-bread --config-schema\n"
        "  anolis-provider-bread --check-config <path>\n  anolis-provider-bread --config <path>\n\n"
        "Implements ADPP v1 over BREAD-over-CRUMBS with config-seeded or hardware-backed inventory.\n"
    )
    envelope = '{"check_host_version": 1, "requirements": []}'
    for stdout, code, implemented in (
        ("", 1, False),  # rejected, nothing printed
        (usage, 1, False),  # rejected, usage text on stdout
        ("", 2, False),  # an argparse-style usage error
        (envelope, 0, True),
        (envelope, 1, True),  # answered; the validator then checks the exit code
        ("{}", 2, True),  # answered with JSON; the validator decides
        ("", 0, True),  # exit 0 claims an answer, so the validator must see it
    ):
        assert check_host_implemented(stdout, code) is implemented, (stdout[:20], code)


# --- end to end: the real provider-mode tests against a scripted provider ---
#
# The validator self-tests above prove a check rejects a bad value. These prove the
# provider-mode TEST that uses it reports FAILED, not SKIPPED or PASSED, when a
# provider misbehaves: they run `anolis-adpp-conformance` as a subprocess against
# a small conformant provider, with one misbehavior switched on per case. The good
# case runs too, so a test that fails for an unrelated reason is caught.

_MINI_SRC = r'''import os, signal, struct, sys
mode = os.environ.get("MINI_MODE", "good")
args = sys.argv[1:]
verb = args[0] if args else ""
if verb == "--version":
    print("mini 1.0.0"); sys.exit(0)
if verb == "--config-schema":
    if mode == "crash_config_schema":
        os.kill(os.getpid(), signal.SIGKILL)
    print('{"config_schema_version": 1, "provider": "mini", "schema": {"type": "object"}}'); sys.exit(0)
if verb == "--check-host":
    if mode == "crash_check_host":
        os.kill(os.getpid(), signal.SIGKILL)
    print('{"check_host_version": 1, "provider": "mini", "requirements": []}'); sys.exit(0)
if verb == "--check-config":
    if mode == "accept_any_config":
        sys.exit(0)
    with open(args[1]) as f:
        sys.exit(0 if f.read().strip() == "{}" else 1)  # the only valid config is {}
import protocol_pb2 as p
def read_exact(n):
    b = b""
    while len(b) < n:
        c = sys.stdin.buffer.read(n - len(b))
        if not c:
            sys.exit(0)
        b += c
    return b
out = sys.stdout.buffer
while True:
    req = p.Request(); req.ParseFromString(read_exact(struct.unpack("<I", read_exact(4))[0]))
    resp = p.Response(); resp.request_id = req.request_id
    resp.status.code = p.Status.Code.Value("CODE_OK")
    kind = req.WhichOneof("payload")
    if kind == "hello":
        resp.hello.protocol_version = "v1"; resp.hello.provider_name = "mini"
        md = resp.hello.metadata
        md["transport"] = "stdio+uint32_le"; md["max_frame_bytes"] = "1048576"
        md["supports_wait_ready"] = "false"
        md["conformance_level"] = "2" if mode == "level_disagrees" else "1"
    elif kind == "list_devices":
        resp.list_devices.SetInParent()
    elif kind == "get_health":
        if mode == "health_no_provider":
            resp.get_health.SetInParent()
        else:
            resp.get_health.provider.state = p.ProviderHealth.STATE_OK
    else:
        resp.status.code = p.Status.Code.Value("CODE_UNIMPLEMENTED")
    data = resp.SerializeToString()
    out.write(struct.pack("<I", len(data)) + data); out.flush()
'''


@pytest.fixture(scope="session")
def mini_provider(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("mini") / "mini_provider.py"
    path.write_text(f"#!{sys.executable}\n{_MINI_SRC}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IRWXU)
    return str(path)


def _harness_outcome(*args, **kwargs) -> str:
    """The outcome half of :func:`_harness_run`."""
    return _harness_run(*args, **kwargs)[0]


def _harness_run(
    mini_provider: str,
    tmp_path,
    mode: str,
    test_name: str,
    *,
    level: int = 1,
    env: dict | None = None,
    capabilities: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Run one provider-mode test through the console-script entry point and
    return its outcome, passed, failed, skipped or error (from the JUnit report),
    and what the harness printed.
    ``level`` is the conformance_level the provider's manifest declares,
    ``capabilities`` the capabilities it lists; ``env`` adds variables to the
    provider's environment."""
    import subprocess
    import xml.etree.ElementTree as ET

    cfg = tmp_path / "mini.yaml"
    cfg.write_text("{}\n")
    profile = tmp_path / "mini.toml"
    profile.write_text(
        f'provider_name = "mini"\nhas_mock_devices = false\nconformance_level = {level}\n'
        f"capabilities = [{', '.join(f'{c!r}' for c in capabilities)}]\n"
    )
    report = tmp_path / f"{mode}-{test_name}-{level}.xml"
    env = {**os.environ, "MINI_MODE": mode, **(env or {})}
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from anolis_conformance.cli import main; sys.exit(main())",
            "--provider-bin", mini_provider,
            "--provider-config", str(cfg),
            "--provider-profile", str(profile),
            "-k", test_name.split("[")[0], f"--junitxml={report}", "-p", "no:cacheprovider", "-rs",
        ],
        capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env,
    )
    cases = [c for c in ET.parse(report).iter("testcase") if c.get("name") == test_name] if report.exists() else []
    assert len(cases) == 1, (
        f"expected exactly one {test_name} result (mode {mode}); got {len(cases)}\n{proc.stdout[-3000:]}"
    )
    for tag in ("failure", "error", "skipped"):
        if cases[0].find(tag) is not None:
            return {"failure": "failed", "error": "error", "skipped": "skipped"}[tag], proc.stdout
    return "passed", proc.stdout


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_get_health_well_formed", "health_no_provider"),
        ("test_cli_config_schema", "crash_config_schema"),
        ("test_cli_check_host", "crash_check_host"),
        ("test_hello_conformance_level_matches_manifest", "level_disagrees"),
        ("test_cli_check_config_rejects_invalid", "accept_any_config"),
    ],
)
def test_selftest_e2e_gating(mini_provider, tmp_path, test_name, bad_mode) -> None:
    good = _harness_outcome(mini_provider, tmp_path, "good", test_name)
    assert good == "passed", f"{test_name} must pass a conformant provider at L1; got {good}"
    bad = _harness_outcome(mini_provider, tmp_path, bad_mode, test_name)
    assert bad == "failed", f"{test_name} must FAIL a provider in mode {bad_mode} at L1; got {bad}"


# --- L2 / device-bearing scripted provider ---
#
# A conformant L2 provider with one device, one signal and one function
# `set_x(x: double in [0, 10], required)`, that advertises supports_deadlines and
# enforces the bounds (§8.3).
# MINI_MODE selects one misbehavior (or a backend condition); MINI_INTERVAL_MS
# gives the function a min_interval_ms that the provider ENFORCES, answering a
# call made inside the interval with FAILED_PRECONDITION (§6.3 permits it).
# MINI_FIRST declares one more function, listed before set_x:
#   refuses    always FAILED_PRECONDITION, deadline or not
#   cold       UNAVAILABLE to its first call, deadline or not, then conformant
#   start      OK once, then FAILED_PRECONDITION; state is checked before the deadline
#   long_good  conformant, takes the same x, min_interval_ms = 5000
#   long_lax   the same, but accepts any x and ignores deadlines

_DEV_SRC = r'''import math, os, struct, sys, time
import protocol_pb2 as p
mode = os.environ.get("MINI_MODE", "good")
interval_ms = int(os.environ.get("MINI_INTERVAL_MS", "0"))
first = os.environ.get("MINI_FIRST", "")
started = warm = False
int_arg = mode.startswith("int_max")      # set_x(setpoint: int64, max_int64 = -5) instead
def read_exact(n):
    b = b""
    while len(b) < n:
        c = sys.stdin.buffer.read(n - len(b))
        if not c:
            sys.exit(0)
        b += c
    return b
out = sys.stdout.buffer
last_call = None
nreads = 0
while True:
    req = p.Request(); req.ParseFromString(read_exact(struct.unpack("<I", read_exact(4))[0]))
    resp = p.Response(); resp.request_id = req.request_id
    def status(name, message=""):
        resp.status.code = p.Status.Code.Value(name); resp.status.message = message
    status("CODE_OK")
    kind = req.WhichOneof("payload")
    if kind == "hello":
        if mode == "hello_fails":
            status("CODE_UNAVAILABLE", "starting")
        else:
            resp.hello.protocol_version = "v1"; resp.hello.provider_name = "mini"
            md = resp.hello.metadata
            md["transport"] = "stdio+uint32_le"; md["max_frame_bytes"] = "1048576"
            md["supports_wait_ready"] = "true" if mode == "wait_ready_unavailable" else "false"
            md["supports_deadlines"] = "false" if mode == "no_deadlines" else "true"
            md["conformance_level"] = "2"
    elif kind == "wait_ready":
        if mode == "wait_ready_unavailable":
            status("CODE_UNAVAILABLE", "backend not ready")
        else:
            resp.wait_ready.SetInParent()
    elif kind == "list_devices":
        d = resp.list_devices.devices.add(); d.device_id = "dev0"; d.provider_name = "mini"
    elif kind == "describe_device":
        caps = resp.describe_device.capabilities
        sig = caps.signals.add(); sig.signal_id = "s1"
        if first:
            f2 = caps.functions.add(); f2.function_id = 2; f2.name = first
            if first.startswith("long"):
                f2.policy.min_interval_ms = 5000
                a = f2.args.add(); a.name = "x"; a.required = True
                a.type = p.VALUE_TYPE_DOUBLE; a.min_double = 0.0; a.max_double = 10.0
        fn = caps.functions.add(); fn.function_id = 1; fn.name = "set_x"
        fn.policy.min_interval_ms = interval_ms
        a = fn.args.add(); a.required = True
        if int_arg:
            a.name = "setpoint"; a.type = p.VALUE_TYPE_INT64; a.max_int64 = -5
        else:
            a.name = "x"; a.type = p.VALUE_TYPE_DOUBLE; a.min_double = 0.0; a.max_double = 10.0
    elif kind == "read_signals":
        nreads += 1
        hinted = req.read_signals.HasField("min_timestamp")
        if mode == "hint_unavailable" and hinted:
            status("CODE_UNAVAILABLE", "freshness not met")        # the hint alone fails the read
        elif mode == "hint_deadline_exceeded" and hinted:
            status("CODE_DEADLINE_EXCEEDED", "freshness not met")
        elif mode == "unavailable_once_on_hint" and hinted and "seen" not in globals():
            seen = True; status("CODE_UNAVAILABLE", "blip")
        elif mode == "alternate" and nreads % 2 == 0:
            status("CODE_UNAVAILABLE", "every second read fails")   # hinted or not
        elif mode == "backend_goes_down" and nreads > 1:
            status("CODE_UNAVAILABLE", "backend down")               # hinted or not
        else:
            resp.read_signals.device_id = req.read_signals.device_id
            sv = resp.read_signals.values.add(); sv.signal_id = "s1"; sv.value.type = p.VALUE_TYPE_DOUBLE
            sv.timestamp.seconds = int(time.time()); sv.quality = p.SignalValue.QUALITY_STALE if hinted else p.SignalValue.QUALITY_OK
    elif kind == "call":
        c = req.call
        now = time.monotonic()
        if c.function_id == 2 and first == "long_lax":
            pass
        elif c.function_id == 2 and (first == "refuses" or started):
            status("CODE_FAILED_PRECONDITION", "already started" if started else "not now")
        elif c.function_id == 2 and first == "cold" and not warm:
            warm = True; status("CODE_UNAVAILABLE", "waking up")
        elif mode == "backend_unavailable":
            status("CODE_UNAVAILABLE", "backend not ready")
        elif interval_ms and last_call is not None and (now - last_call) * 1000 < interval_ms:
            status("CODE_FAILED_PRECONDITION", "min_interval not elapsed")
        else:
            last_call = now
            if c.HasField("deadline") and not (0 <= c.deadline.nanos < 1000000000):
                if mode == "deadline_wrong_code":
                    status("CODE_INTERNAL", "bad deadline")
                elif mode != "malformed_deadline_ignored":
                    status("CODE_INVALID_ARGUMENT", "malformed deadline")
            elif c.HasField("deadline") and c.deadline.seconds < time.time():
                if mode == "deadline_wrong_code":
                    status("CODE_INTERNAL", "bad deadline")
                elif mode != "expired_deadline_ignored":
                    status("CODE_DEADLINE_EXCEEDED", "deadline expired")
            elif c.function_id == 2 and first == "start":
                started = True
            elif int_arg:
                if c.args["setpoint"].int64_value > -5 and mode != "int_max_unenforced":
                    status("CODE_OUT_OF_RANGE", "setpoint above max")
            else:
                v = c.args["x"].double_value
                if not math.isfinite(v):
                    if mode != "non_finite_accepted":
                        status("CODE_INVALID_ARGUMENT", "non-finite")
                elif (v < 0 or v > 10) and mode != "bounds_unenforced":
                    status("CODE_OUT_OF_RANGE", "x out of range")
    else:
        status("CODE_UNIMPLEMENTED")
    data = resp.SerializeToString()
    out.write(struct.pack("<I", len(data)) + data); out.flush()
'''


@pytest.fixture(scope="session")
def dev_provider(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("dev") / "dev_provider.py"
    path.write_text(f"#!{sys.executable}\n{_DEV_SRC}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IRWXU)
    return str(path)


_DEADLINE_TESTS = ("test_l2_expired_deadline_exceeded", "test_l2_malformed_deadline_is_invalid_argument")


@pytest.mark.parametrize("test_name", _DEADLINE_TESTS)
def test_selftest_l2_deadline_conformant_provider_passes(dev_provider, tmp_path, test_name) -> None:
    assert _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2) == "passed"


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_l2_expired_deadline_exceeded", "expired_deadline_ignored"),
        ("test_l2_malformed_deadline_is_invalid_argument", "malformed_deadline_ignored"),
        ("test_l2_expired_deadline_exceeded", "deadline_wrong_code"),
        ("test_l2_malformed_deadline_is_invalid_argument", "deadline_wrong_code"),
    ],
)
def test_selftest_l2_deadline_violation_still_fails(dev_provider, tmp_path, test_name, bad_mode) -> None:
    # The OK baseline must not make the deadline tests lax: a provider that
    # accepts the call and ignores the bad deadline is a real violation, and so
    # is one that refuses it with another error code.
    assert _harness_outcome(dev_provider, tmp_path, bad_mode, test_name, level=2) == "failed"


@pytest.mark.parametrize("test_name", _DEADLINE_TESTS)
def test_selftest_l2_deadline_skips_when_backend_unavailable(dev_provider, tmp_path, test_name) -> None:
    # ADPP-CONFORMANCE.md: on a provider whose backend answers UNAVAILABLE the
    # deadline tests skip, as the bounds tests do. They may not report a deadline
    # mismatch for a call that fails with no deadline set at all.
    assert _harness_outcome(dev_provider, tmp_path, "backend_unavailable", test_name, level=2) == "skipped"


@pytest.mark.parametrize("test_name", _DEADLINE_TESTS)
@pytest.mark.parametrize("bad_mode", ["hello_fails", "wait_ready_unavailable"])
def test_selftest_l2_deadline_failed_handshake_fails(dev_provider, tmp_path, test_name, bad_mode) -> None:
    # A Hello or WaitReady that is not OK is a handshake failure. It is not a skip
    # ("does not advertise supports_deadlines": a failed Hello carries no metadata)
    # and not a pass (the call after a failed WaitReady works in this fake).
    assert _harness_outcome(dev_provider, tmp_path, bad_mode, test_name, level=2) == "failed"


@pytest.mark.parametrize("test_name", _DEADLINE_TESTS)
def test_selftest_l2_deadline_skips_without_supports_deadlines(dev_provider, tmp_path, test_name) -> None:
    assert _harness_outcome(dev_provider, tmp_path, "no_deadlines", test_name, level=2) == "skipped"


# --- L2 argument synthesis, and the bounds tests that depend on it ---


def _argspec(protocol, vtype, **bounds):
    a = protocol.ArgSpec(name="a", type=vtype, required=True)
    for k, v in bounds.items():
        setattr(a, k, v)
    return a


@pytest.mark.parametrize(
    "bounds",
    [
        {},
        {"min_int64": -5}, {"min_int64": 5}, {"min_int64": _INT64_MIN}, {"min_int64": _INT64_MAX},
        {"max_int64": -5}, {"max_int64": 0}, {"max_int64": 7}, {"max_int64": _INT64_MIN}, {"max_int64": _INT64_MAX},
        {"min_int64": -9, "max_int64": -3}, {"min_int64": 3, "max_int64": 9}, {"min_int64": -3, "max_int64": 3},
        {"min_int64": -4, "max_int64": -4}, {"min_int64": _INT64_MIN, "max_int64": _INT64_MAX},
    ],
)
def test_selftest_synth_value_int64_in_bounds(protocol, bounds) -> None:
    v = _synth_value(protocol, _argspec(protocol, protocol.VALUE_TYPE_INT64, **bounds))
    assert bounds.get("min_int64", _INT64_MIN) <= v.int64_value <= bounds.get("max_int64", _INT64_MAX), (bounds, v.int64_value)


@pytest.mark.parametrize(
    "bounds",
    [
        {},
        {"min_uint64": 5}, {"min_uint64": _UINT64_MAX},
        {"max_uint64": 0}, {"max_uint64": 7}, {"max_uint64": _UINT64_MAX},
        {"min_uint64": 3, "max_uint64": 9}, {"min_uint64": 4, "max_uint64": 4}, {"min_uint64": 0, "max_uint64": _UINT64_MAX},
    ],
)
def test_selftest_synth_value_uint64_in_bounds(protocol, bounds) -> None:
    v = _synth_value(protocol, _argspec(protocol, protocol.VALUE_TYPE_UINT64, **bounds))
    assert bounds.get("min_uint64", 0) <= v.uint64_value <= bounds.get("max_uint64", _UINT64_MAX), (bounds, v.uint64_value)


@pytest.mark.parametrize(
    "bounds",
    [{}, {"min_double": -2.5}, {"max_double": -2.5}, {"max_double": 6.5}, {"min_double": 1.5, "max_double": 9.5}],
)
def test_selftest_synth_value_double_in_bounds(protocol, bounds) -> None:
    v = _synth_value(protocol, _argspec(protocol, protocol.VALUE_TYPE_DOUBLE, **bounds))
    assert bounds.get("min_double", -float("inf")) <= v.double_value <= bounds.get("max_double", float("inf")), (bounds, v.double_value)


_BOUNDS_TEST = "test_l2_numeric_bounds_enforced"


def test_selftest_l2_bounds_exercise_int64_with_only_a_negative_max(dev_provider, tmp_path) -> None:
    # An INT64 argument with only max_int64 = -5. The synthesized baseline was 0,
    # which a correct provider rejects, so the function was skipped and its bound
    # never tested: the broken provider below passed the whole test.
    assert _harness_outcome(dev_provider, tmp_path, "int_max_only", _BOUNDS_TEST, level=2) == "passed"
    assert _harness_outcome(dev_provider, tmp_path, "int_max_unenforced", _BOUNDS_TEST, level=2) == "failed"


# --- freshness hint: a hint-caused CODE_UNAVAILABLE ---

_HINT_TEST = "test_min_timestamp_hint_is_not_fatal"


def test_selftest_freshness_hint_conformant_provider_passes(dev_provider, tmp_path) -> None:
    assert _harness_outcome(dev_provider, tmp_path, "good", _HINT_TEST, level=2) == "passed"


@pytest.mark.parametrize("bad_mode", ["hint_unavailable", "hint_deadline_exceeded"])
def test_selftest_freshness_hint_error_fails(dev_provider, tmp_path, bad_mode) -> None:
    # OK without the hint, an error with it. DEADLINE_EXCEEDED was always caught;
    # UNAVAILABLE passed on the strength of the exemption for a genuine failure.
    assert _harness_outcome(dev_provider, tmp_path, bad_mode, _HINT_TEST, level=2) == "failed"


@pytest.mark.parametrize("mode", ["unavailable_once_on_hint", "alternate", "backend_goes_down"])
def test_selftest_freshness_hint_transient_unavailable_passes(dev_provider, tmp_path, mode) -> None:
    # A failure that is not the hint: a blip, a backend that fails every second
    # read, a backend that goes down after the first read. Each is UNAVAILABLE on a
    # hinted read after an OK baseline and must stay exempt.
    assert _harness_outcome(dev_provider, tmp_path, mode, _HINT_TEST, level=2) == "passed"


def _scripted_reads(protocol, codes, script):
    """A read(hinted) callable answering each call from ``script``, a list of
    (expected_hinted, status name); it also fails the test on an unexpected call."""
    calls = iter(script)

    def read(hinted):
        want_hinted, name = next(calls)
        assert hinted is want_hinted, "reads must alternate hinted first, then hint-free"
        resp = protocol.Response()
        resp.status.code = protocol.Status.Code.Value(name)
        return resp

    return read


@pytest.mark.parametrize(
    "script,rejected",
    [
        ([(True, "CODE_UNAVAILABLE"), (False, "CODE_OK"), (True, "CODE_UNAVAILABLE"), (False, "CODE_OK")], True),
        ([(True, "CODE_OK")], False),  # recovered
        ([(True, "CODE_UNAVAILABLE"), (False, "CODE_UNAVAILABLE")], False),  # down either way
        ([(True, "CODE_UNAVAILABLE"), (False, "CODE_OK"), (True, "CODE_OK")], False),  # recovered on the second try
        ([(True, "CODE_UNAVAILABLE"), (False, "CODE_OK"), (True, "CODE_UNAVAILABLE"), (False, "CODE_INTERNAL")], False),
        ([(True, "CODE_DEADLINE_EXCEEDED")], True),  # a hint-caused error of another kind
    ],
)
def test_selftest_unavailable_not_caused_by_hint_validator(protocol, codes, script, rejected) -> None:
    read = _scripted_reads(protocol, codes, script)
    if rejected:
        with pytest.raises(ConformanceFailure):
            assert_unavailable_not_caused_by_hint(read, codes)
    else:
        assert_unavailable_not_caused_by_hint(read, codes)


# --- min_interval_ms: never call a function earlier than it declares ---

_INTERVAL_TESTS = (
    "test_l2_numeric_bounds_enforced",
    "test_l2_non_finite_double_is_invalid_argument[nan]",
    "test_l2_expired_deadline_exceeded",
    "test_l2_malformed_deadline_is_invalid_argument",
)


@pytest.mark.parametrize("test_name", _INTERVAL_TESTS)
def test_selftest_l2_interval_within_cap_is_waited_out(dev_provider, tmp_path, test_name) -> None:
    # A provider that enforces a 300 ms interval: every call must have waited the
    # whole interval, or it is refused for rate and the test would not pass.
    out = _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_INTERVAL_MS": "300"})
    assert out == "passed"


@pytest.mark.parametrize("test_name", _INTERVAL_TESTS)
@pytest.mark.parametrize("interval_ms", ["2500", "5000"])
def test_selftest_l2_interval_above_cap_skips_not_fails(dev_provider, tmp_path, test_name, interval_ms) -> None:
    # An interval above the 2 s wait cap, enforced by a correct provider: the
    # function is skipped, not called early and failed as a bounds/deadline failure.
    out = _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_INTERVAL_MS": interval_ms})
    assert out == "skipped"


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_l2_numeric_bounds_enforced", "bounds_unenforced"),
        ("test_l2_non_finite_double_is_invalid_argument[nan]", "non_finite_accepted"),
    ],
)
def test_selftest_l2_interval_wait_does_not_hide_a_violation(dev_provider, tmp_path, test_name, bad_mode) -> None:
    # Waiting the interval must not make the tests lax: with an enforced 300 ms
    # interval, a provider that skips its bounds check is still rejected.
    out = _harness_outcome(dev_provider, tmp_path, bad_mode, test_name, level=2, env={"MINI_INTERVAL_MS": "300"})
    assert out == "failed"


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_l2_numeric_bounds_enforced", "bounds_unenforced"),
        ("test_l2_non_finite_double_is_invalid_argument[nan]", "non_finite_accepted"),
        ("test_l2_expired_deadline_exceeded", "expired_deadline_ignored"),
        ("test_l2_malformed_deadline_is_invalid_argument", "malformed_deadline_ignored"),
    ],
)
def test_selftest_l2_interval_above_cap_still_catches_a_violation(dev_provider, tmp_path, test_name, bad_mode) -> None:
    # The one call such a function gets carries the bad value, so accepting it is
    # still caught. A skip here would let a real violation through the gate.
    out = _harness_outcome(dev_provider, tmp_path, bad_mode, test_name, level=2, env={"MINI_INTERVAL_MS": "5000"})
    assert out == "failed"


@pytest.mark.parametrize("test_name", _INTERVAL_TESTS)
def test_selftest_l2_long_interval_function_beside_a_good_one(dev_provider, tmp_path, test_name) -> None:
    # Another function being fully checked must neither hide a violation in the
    # long-interval one nor hide that it was only called once.
    out = _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_FIRST": "long_lax"})
    assert out == "failed"
    out, printed = _harness_run(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_FIRST": "long_good"})
    assert out == "passed"
    assert "not fully checked" in printed and "long_good (5000 ms)" in printed


@pytest.mark.parametrize("test_name", _INTERVAL_TESTS)
def test_selftest_l2_skip_names_the_long_interval_function(dev_provider, tmp_path, test_name) -> None:
    out, printed = _harness_run(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_INTERVAL_MS": "2500"})
    assert out == "skipped"
    assert "set_x (2500 ms)" in printed


# --- deadline tests: which function they judge, and in what order ---


@pytest.mark.parametrize("test_name", _DEADLINE_TESTS)
@pytest.mark.parametrize("first", ["start", "cold"])
def test_selftest_l2_deadline_survives_a_function_whose_first_call_differs(
    dev_provider, tmp_path, test_name, first
) -> None:
    # start() is OK once and then refused whatever the deadline says: calling it
    # without a deadline first would make the harness cause the failure it reports.
    # cold() is refused once and then right: its first answer is not about the
    # deadline that happened to be on the call.
    out = _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2, env={"MINI_FIRST": first})
    assert out == "passed"


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_l2_expired_deadline_exceeded", "expired_deadline_ignored"),
        ("test_l2_malformed_deadline_is_invalid_argument", "malformed_deadline_ignored"),
    ],
)
def test_selftest_l2_deadline_goes_past_a_function_that_always_refuses(
    dev_provider, tmp_path, test_name, bad_mode
) -> None:
    # A function that refuses with or without a deadline proves nothing, so the
    # next one is judged: passing when it is right, failing when it is not.
    env = {"MINI_FIRST": "refuses"}
    assert _harness_outcome(dev_provider, tmp_path, "good", test_name, level=2, env=env) == "passed"
    assert _harness_outcome(dev_provider, tmp_path, bad_mode, test_name, level=2, env=env) == "failed"


# --- capability will: a scripted observe-regime provider ---
#
# A conformant stage-1 [cap: will] provider (semantics.md §13): it advertises
# supports_will, accepts SetWill in the observe regime with no calls, refuses
# REGIME_ENFORCE, and runs the silence timer. The timer is checked when a request
# arrives rather than by a thread; the loss it finds is the same one.
# MINI_MODE selects one misbehavior.

_WILL_SRC = r'''import os, struct, sys, time
import protocol_pb2 as p
mode = os.environ.get("MINI_MODE", "good")
def read_exact(n):
    b = b""
    while len(b) < n:
        c = sys.stdin.buffer.read(n - len(b))
        if not c:
            sys.exit(0)
        b += c
    return b
out = sys.stdout.buffer
regime, generation, timeout_ms, will = p.REGIME_LEGACY, 0, 0, None
mark = None             # monotonic time the silence timer counts from
pending = None          # an observe-regime loss not yet reported
episodes = 0
def check_silence(now):
    global mark, pending, episodes
    if regime != p.REGIME_OBSERVE or not timeout_ms or mark is None or pending is not None:
        return
    if now - mark > timeout_ms / 1000.0:
        episodes = 1 if mode == "episode_stuck" else episodes + 1
        pending = p.EpisodeReport(
            episode=episodes - (mode == "episode_from_0"), generation=generation, revision=1,
            cause=p.EpisodeReport.CAUSE_HEARTBEAT_SILENCE,
            disposition=p.EpisodeReport.DISPOSITION_CANCELLED)
        pending.started_at.GetCurrentTime()
        if mode == "report_twice":
            return
        mark = None     # one loss per silence; the next heartbeat restarts the timer
while True:
    req = p.Request(); req.ParseFromString(read_exact(struct.unpack("<I", read_exact(4))[0]))
    resp = p.Response(); resp.request_id = req.request_id
    def status(name, message=""):
        resp.status.code = p.Status.Code.Value(name); resp.status.message = message
    status("CODE_OK")
    now = time.monotonic()
    check_silence(now)
    kind = req.WhichOneof("payload")
    if kind == "hello":
        resp.hello.protocol_version = "v1"; resp.hello.provider_name = "mini"
        md = resp.hello.metadata
        md["transport"] = "stdio+uint32_le"; md["max_frame_bytes"] = "1048576"
        md["supports_wait_ready"] = "false"
        if mode != "no_supports_will":
            md["supports_will"] = "true"
    elif kind == "get_health":
        resp.get_health.provider.state = p.ProviderHealth.STATE_OK
        if mode == "other_requests_count":
            mark = now
    elif kind == "set_will":
        w = req.set_will
        content = (w.heartbeat_timeout_ms, w.regime, tuple(c.SerializeToString() for c in w.calls))
        refusal = None
        not_sent = w.regime in (p.REGIME_UNSPECIFIED, p.REGIME_LEGACY)
        if (mode == "accept_unspecified_regime" and w.regime == p.REGIME_UNSPECIFIED) or \
                (mode == "accept_legacy_regime" and w.regime == p.REGIME_LEGACY) or \
                (mode == "accept_lower_regime" and w.regime < regime):
            pass
        elif not_sent:
            refusal = "regime is not sent"
        elif w.calls and mode != "accept_calls":
            refusal = "calls are not supported"
        elif w.regime == p.REGIME_ENFORCE and mode != "accept_enforce":
            refusal = "the enforce regime is not implemented"
        elif w.regime < regime and mode != "accept_lower_regime":
            refusal = "regime below the session's"
        elif w.generation < generation and mode != "accept_lower_generation":
            refusal = "generation below the last"
        elif will is not None and w.generation == generation and content != will \
                and mode != "accept_changed_will":
            refusal = "the last generation with a different will"
        repeat = will is not None and w.generation == generation and content == will
        if mode == "refuse_observe" or (mode == "refuse_repeat" and repeat):
            refusal = "refused"
        if mode == "apply_then_refuse" and refusal:
            generation = w.generation
        if refusal:
            status("CODE_INVALID_ARGUMENT", refusal)
        else:
            if mode == "new_generation_keeps_timer":
                if will is None:
                    mark = now
            elif not repeat or mode == "repeat_restarts_timer":
                mark = now
            regime, generation, timeout_ms, will = w.regime, w.generation, w.heartbeat_timeout_ms, content
            resp.set_will.SetInParent()
    elif kind == "heartbeat":
        hb = resp.heartbeat
        hb.state = p.SESSION_STATE_ARMED if mode == "wrong_state" and regime == p.REGIME_OBSERVE \
            else p.SESSION_STATE_LEGACY
        hb.regime = regime; hb.generation = generation
        if mode == "legacy_generation_nonzero" and regime == p.REGIME_LEGACY:
            hb.generation = 1
        if pending is not None and mode != "no_report":
            hb.report.CopyFrom(pending)
        if mode != "report_twice":
            pending = None
        mark = now
    else:
        status("CODE_UNIMPLEMENTED")
    data = resp.SerializeToString()
    out.write(struct.pack("<I", len(data)) + data); out.flush()
'''


@pytest.fixture(scope="session")
def will_provider(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("will") / "will_provider.py"
    path.write_text(f"#!{sys.executable}\n{_WILL_SRC}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IRWXU)
    return str(path)


_WILL_TESTS = (
    "test_will_hello_advertises_supports_will",
    "test_will_heartbeat_in_legacy",
    "test_will_set_will_observe_accepted",
    "test_will_heartbeat_in_observe",
    "test_will_set_will_repeat_accepted",
    "test_will_set_will_lower_generation_refused",
    "test_will_set_will_same_generation_different_will_refused",
    "test_will_set_will_lower_regime_refused",
    "test_will_set_will_regime_not_sent_refused[REGIME_UNSPECIFIED]",
    "test_will_set_will_regime_not_sent_refused[REGIME_LEGACY]",
    "test_will_set_will_observe_with_calls_refused",
    "test_will_set_will_enforce_refused_in_stage_1",
    "test_will_observe_silence_reported_once",
    "test_will_observe_second_silence_is_episode_2",
    "test_will_repeat_set_will_does_not_restart_silence",
    "test_will_new_generation_restarts_silence",
)


@pytest.mark.parametrize("test_name", _WILL_TESTS)
def test_selftest_will_conformant_provider_passes(will_provider, tmp_path, test_name) -> None:
    outcome = _harness_outcome(will_provider, tmp_path, "good", test_name, capabilities=("will",))
    assert outcome == "passed", f"{test_name} must pass a conformant observe-regime provider; got {outcome}"


@pytest.mark.parametrize("test_name", _WILL_TESTS)
def test_selftest_will_skipped_without_the_capability(will_provider, tmp_path, test_name) -> None:
    # Gated on the manifest, not on Hello: a manifest without the capability
    # skips the tests even for a provider that advertises supports_will.
    assert _harness_outcome(will_provider, tmp_path, "good", test_name) == "skipped"


@pytest.mark.parametrize(
    "test_name,bad_mode",
    [
        ("test_will_hello_advertises_supports_will", "no_supports_will"),
        ("test_will_heartbeat_in_legacy", "legacy_generation_nonzero"),
        ("test_will_heartbeat_in_observe", "wrong_state"),
        ("test_will_set_will_lower_generation_refused", "accept_lower_generation"),
        ("test_will_set_will_lower_generation_refused", "apply_then_refuse"),
        ("test_will_set_will_same_generation_different_will_refused", "accept_changed_will"),
        ("test_will_set_will_lower_regime_refused", "accept_lower_regime"),
        ("test_will_set_will_regime_not_sent_refused[REGIME_UNSPECIFIED]", "accept_unspecified_regime"),
        ("test_will_set_will_regime_not_sent_refused[REGIME_LEGACY]", "accept_legacy_regime"),
        ("test_will_set_will_observe_with_calls_refused", "accept_calls"),
        ("test_will_set_will_enforce_refused_in_stage_1", "accept_enforce"),
        ("test_will_observe_silence_reported_once", "no_report"),
        ("test_will_observe_silence_reported_once", "report_twice"),
        ("test_will_observe_silence_reported_once", "other_requests_count"),
        ("test_will_observe_silence_reported_once", "episode_from_0"),
        ("test_will_observe_second_silence_is_episode_2", "episode_stuck"),
        ("test_will_repeat_set_will_does_not_restart_silence", "repeat_restarts_timer"),
        ("test_will_new_generation_restarts_silence", "new_generation_keeps_timer"),
        ("test_will_set_will_observe_accepted", "refuse_observe"),
        ("test_will_set_will_repeat_accepted", "refuse_repeat"),
    ],
)
def test_selftest_will_violation_fails(will_provider, tmp_path, test_name, bad_mode) -> None:
    outcome = _harness_outcome(will_provider, tmp_path, bad_mode, test_name, capabilities=("will",))
    assert outcome == "failed", f"{test_name} must FAIL a provider in mode {bad_mode}; got {outcome}"


@pytest.mark.parametrize(
    "marker",
    [pytest.mark.capability(), pytest.mark.capability("wil"), pytest.mark.capability("will", "x"),
     pytest.mark.capability(name="will")],
)
def test_selftest_capability_marker_misuse_is_a_collection_error(marker) -> None:
    from .plugin import capability_name

    with pytest.raises(pytest.UsageError):
        capability_name("t", marker.mark)
    assert capability_name("t", pytest.mark.capability("will").mark) == "will"
