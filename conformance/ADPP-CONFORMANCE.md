# ADPP provider conformance harness

A binary-level acceptance harness that drives an Anolis provider **executable**
through the ADPP wire lifecycle and checks its behavior. It is the verifier for
cross-provider convergence work and the acceptance test for providers built on
`anolis-provider-sdk`.

> **This document is not normative.** The normative sources are
> `docs/semantics.md` (core ADPP), `docs/profiles/framed-stdio-v1.md` (the stdio
> transport binding), and `docs/profiles/anolis-executable-profile-v1.md` (Anolis
> executable conventions — an organizational profile, not ADPP). Each test suite
> cites its source. Where a normative document permits a choice, the harness
> accepts every permitted behavior; if a check here ever conflicts with its
> source, the source wins and the check is the bug.

**Status:** The harness ships the generic test suites + hermetic
verifier self-tests. It ships **no implementer-specific data** — providers pull
this pinned artifact and supply their own `--provider-profile`. Per-provider CI
lanes run in each provider repo, and an org-level cross-version compatibility
matrix runs in `anolishq/.github` (see *Provider-side concerns* below).

**Platform:** Linux/POSIX only for now (the client uses `select` on pipes).
Windows support is a tracked follow-up; don't present it as cross-platform yet.

## Running it

```bash
# No PyPI package: install the release wheel by URL. This pin is not covered by the
# CI pin check; keep it on the same version as the README.md install pins.
# Or, from a checkout with tags fetched, after generating gen/python and its
# package shims as in .github/workflows/ci.yml: pip install ".[conformance]"
pip install "anolis-protocol[conformance] @ https://github.com/anolishq/anolis-protocol/releases/download/v1.10.0/anolis_protocol-1.10.0-py3-none-any.whl"
# --provider-config is the mock-mode config for CI (no real i2c);
# --provider-profile is the provider-owned manifest (identity + waivers).
anolis-adpp-conformance \
  --provider-bin ./build/.../anolis-provider-X \
  --provider-config config/conformance.yaml \
  --provider-profile config/conformance.toml
```

`--provider-profile` points at a manifest **owned by the provider repo** — the
harness ships no knowledge of any specific provider. See *Waiver policy* below
for its format.

There are two explicit modes, and **a misconfigured run never reports green**:

- **provider mode** — all three `--provider-*` args are required; a partial set
  or a bare invocation is a usage error (nonzero exit), so a broken provider-CI
  command can't masquerade as conformant.
- **self-test mode** — `anolis-adpp-conformance --self-test` runs only the
  hermetic verifier self-tests (no provider args allowed).

The console script loads the plugin explicitly. The plugin defaults to the gating
set (`-m "not experimental"`) when no `-m` is given, so the console script and
direct `pytest -p anolis_conformance.plugin` use gate the same tests; CI asserts
that both collect the same set. The plugin is **not** a global `pytest11` entry
point, so installing the wheel never affects unrelated pytest runs.

## Three separate contracts

The harness tests three distinct contracts (kept in separate modules so they are
not conflated):

1. **ADPP core protocol** (`test_adpp_core.py`) — messages, status codes,
   `request_id` correlation, capabilities, and read/call **semantics** per
   `semantics.md`. Examples of deferring to the spec:
   - Unknown signal id → the provider must pick **one consistent** behavior:
     fail `NOT_FOUND` **or** return partial results omitting it (§7.4). The
     harness accepts either.
   - Both `function_id` and `function_name` given → the provider **MUST prefer
     `function_id`** (§6.2). The harness does **not** require rejecting a
     conflict.
   - Unsupported version → `FAILED_PRECONDITION` **or** `UNIMPLEMENTED` (§3).

   Also here, because they apply at every level: `GetHealth` returns `CODE_OK`
   with a `ProviderHealth` whose `state` is defined and not `STATE_UNSPECIFIED`,
   and its device entries name listed devices (§9.1); and when Hello advertises
   `conformance_level`, it matches the manifest (*Conformance levels*).
2. **ADPP framed-stdio profile** (`test_framed_stdio.py`) — `uint32_le` framing,
   the 1 MiB cap, fragmentation/coalescing, and **controlled** handling of a
   malformed stream: a well-formed framed error response, or a clean documented
   exit (codes 0/2/3). A crash (process killed by a signal → negative return
   code), a hang, or an over-cap/malformed response is a **failure**.
3. **Anolis provider executable profile** (`test_executable_profile.py`) — CLI
   surface (`--version`; `--check-config` accepts the given config and rejects an
   unparseable one with exit `1`; `--config-schema` and `--check-host`, which skip
   when the verb is not implemented but fail when it crashes), the WaitReady
   diagnostics the runtime
   reads (`init_time_ms`), capability conventions (snake_case `signal_id`s,
   per-type `function_id`s from 1), and process lifecycle. **These are Anolis
   conventions, not ADPP requirements** — a binary can be ADPP-conformant and
   still diverge here.

Concurrency note: `semantics.md` allows concurrent processing and out-of-order
responses (correlate by `request_id`). The runtime's one-in-flight serialization
is a runtime profile, **not** an ADPP restriction — the harness does not require it.

## Verifier self-tests

`test_selftest.py` drives the harness against deliberately-faulty fake providers
and asserts the harness **rejects** each. These are hermetic (no external binary)
and are what make the verifier trustworthy. They cover:

- **transport faults** — hang, signal-crash, over-cap response, byte-drip,
  mid-frame close, wrong `request_id`, missing status;
- **the real malformed-input validator** (`checks.assert_controlled_malformed`,
  the same code the framed-stdio suite runs) against a provider that answers
  garbage with `CODE_OK`, with `CODE_UNSPECIFIED`, or with a response-then-crash
  — each must be rejected, while a framed *error* response is accepted;
- **the profile loader** — valid manifests, defaults, and every rejection path
  (missing/invalid fields, unknown keys, unknown capabilities, malformed TOML);
- **the `GetHealth` validator** (`checks.assert_get_health`) against every bad
  response shape;
- **end to end** — the console script run in provider mode against a small
  scripted provider, once conformant and once with one misbehavior switched on,
  requiring `PASSED` and then `FAILED` (not `SKIPPED`): `GetHealth` without
  `ProviderHealth`, a crash on `--config-schema` or `--check-host`, a Hello level
  that disagrees with an L1 manifest, and `--check-config` accepting any config;
- **capability `will`** — every `test_will.py` test against a scripted
  observe-regime provider: `PASSED` when the manifest lists `will`, `SKIPPED`
  when it does not, and `FAILED` with one misbehavior switched on per test.

The CI also asserts at the command level that a misconfigured invocation (no
mode, partial provider args, or a waiver targeting a non-executable-profile test)
exits **nonzero** — the verifier must never report green having tested nothing.

## Waiver (`xfail`) policy

A provider's identity and tracked gaps live in a **provider-owned manifest** —
this repo ships only the schema + loader, never a provider's data. Pass it with
`--provider-profile conformance.toml`:

```toml
provider_name = "anolis-provider-<name>"    # required; asserted against Hello
has_mock_devices = true                     # optional, default true
conformance_level = 1                       # optional, default 1; see Conformance levels
capabilities = ["will"]                     # optional, default []; see Capabilities

[waivers]                                   # test base-name -> reason (issue link)
test_cli_version_flag = "no --version (<owner>/<repo>#<issue-number>)"

[deadline_probe]                            # optional, L2; see below
device = "heater0"
function = "set_power"
signal = "power"
args = { power = 1.0 }
```

Waivers apply as **strict** `xfail`s and may target **only executable-profile**
tests (those carry the `executable_profile` marker). A waiver key naming any
other test — a core, framed-stdio, or verifier test — is rejected at collection,
so a waiver can never mask a real protocol/transport failure. Strict means a
fixed divergence fails as `XPASS` until its waiver is removed, rather than
silently preserving stale conformance debt. Because the manifest lives in the
provider repo, the protocol package never re-releases for a provider-specific
exception. Each waiver reason should carry an issue link (and ideally an
owner/expiry).

## Conformance levels

Tests are tagged by conformance level (see `docs/semantics.md` *Conformance
levels*). The harness runs requirements **up to** the level the provider declares
in its `conformance.toml` (`conformance_level`, default 1):

- **L1** (default): core ADPP, the framed-stdio profile, and executable-profile
  conventions.
- **L2** (`test_l2.py`, opt-in): pre-Hello → `FAILED_PRECONDITION` (every request
  kind); bounds → `OUT_OF_RANGE` (inclusive; all numeric types) and non-finite →
  `INVALID_ARGUMENT`; deadlines; OK-read value `timestamp`/`quality`.
  (Hello↔manifest level agreement applies at every level, so it runs at L1.)

**An expired deadline never invokes the function** (§8.4) is checked only for a
provider whose manifest names a `[deadline_probe]`: a function on a mock device
whose call changes a signal that nothing else changes, and the arguments to call
it with, which are required (each typed by the function's spec; other required
arguments are synthesized). The test reads the signal, calls the function with an expired
deadline, and requires `CODE_DEADLINE_EXCEEDED` and an unchanged signal; it then
calls it without a deadline and requires the signal to change, so a probe that
cannot observe its call fails rather than passing. Choose arguments that change
the signal from its starting value: synthesized values are minimums or zeros,
which usually do not. Without a probe the test skips, and a
provider that runs the function before answering `CODE_DEADLINE_EXCEEDED` still
passes the status-code test.

**L2 behavior the harness does NOT exercise generically** — verify manually or
with a provider-specific fixture; the suite does not claim these:

- a deadline expiring *during* synchronous execution (needs a deterministic slow
  function), and, beyond the expired-deadline probe, that a rejected call
  produced *no side effects*;
- on a provider whose mock backend returns `UNAVAILABLE`, the bounds / non-finite
  / deadline tests skip — they need an `OK` call to isolate argument validation
  or the deadline (for the deadline tests, the same call with no deadline). A
  Hello or WaitReady that is not `OK` is a handshake failure, not a skip.
- a function whose `FunctionPolicy.min_interval_ms` is above 2 s. The tests wait
  out a function's declared interval between calls to it, never less, but cap the
  wait at 2 s to keep CI bounded. Such a function gets one call per test, with the
  bad value or the bad deadline. Accepting it (`OK`) fails the test. Any other
  answer proves nothing without a second call, so a wrong error code, a refused
  value at the bound itself, or a second bound goes unchecked. The report names
  each function it treated this way: in the skip message when the whole test
  skips, in a warning when it passes on other functions.
- every function: the non-finite and deadline tests stop at the first function
  that proves something, so functions listed after it are not called. The bounds
  test goes through them all.
- the freshness-hint check needs an error on every one of three hinted reads while
  the hint-free reads between them succeed. A provider that serves cached values
  but answers a hinted read only from the bus fails it whenever the bus is down:
  under §7.3 the cached value is the best available one.

## Capabilities

A capability is an optional contract a provider takes on at any conformance
level (`docs/semantics.md`, clauses tagged `[cap: <name>]`). A provider declares
the capabilities it implements in its manifest:

```toml
capabilities = ["will"]
```

A test marked `capability(name)` runs only for a provider whose manifest lists
`name`, and is reported skipped otherwise. A manifest that lists a capability
this harness does not know is rejected, so a typo cannot skip a capability's
tests and pass. A `capability` marker in the harness itself that names no
capability, an unknown one or more than one, or uses keyword arguments, is a
collection error. The harness knows one
capability:

- **`will`** (`test_will.py`, provisional, semantics.md §13): the observe regime
  of the controller-loss capability. Hello advertises `supports_will="true"`;
  Heartbeat before any SetWill reports `SESSION_STATE_LEGACY`, `REGIME_LEGACY`
  and generation 0; SetWill(`REGIME_OBSERVE`, no calls) is accepted, and so is a
  repeat with the same generation; a lower generation, the same generation with a
  different will, a lower regime, `REGIME_UNSPECIFIED` or `REGIME_LEGACY` from
  Legacy, an observe SetWill with calls, and `REGIME_ENFORCE` (the stage-1
  clauses) are refused `CODE_INVALID_ARGUMENT` and leave the session unchanged; Heartbeat in
  the observe regime reports `SESSION_STATE_LEGACY`, `REGIME_OBSERVE` and the
  generation; after 3 s of silence on a 1 s `heartbeat_timeout_ms`, with
  GetHealth requests in between, the next heartbeat's reply carries one
  `EpisodeReport` with episode 1, `CAUSE_HEARTBEAT_SILENCE`,
  `DISPOSITION_CANCELLED` and no outcomes, and the reply after it carries none;
  a second silence after that gives one report with episode 2, then none; a
  repeated SetWill does not restart the silence timer (a 2 s timeout, two waits
  of 1.2 s), and a SetWill that begins a new generation does (a 2 s timeout:
  no report 1.2 s after the new generation, one after 3 s more).
  `HeartbeatResponse.stop_revision` and `held` are not checked: stage 1 does
  not define them in these regimes.

  Not exercised: the buffered-frames rule of the silence timer (it needs a
  provider that stalls on purpose), `heartbeat_timeout_ms` 0, and the enforce
  regime. The stage-1 refusal tests (`REGIME_ENFORCE`, an observe SetWill with
  calls) may change when a later stage
  specifies the enforce regime.

## Provider-side concerns (#25)

Each provider's `provider.conformance` CI lane (pulling this pinned wheel), its
`conformance.toml`/mock config, and version-pin alignment are tracked in the
respective provider repos. An org-level cross-version compatibility matrix
(released protocol × released provider, non-gating) runs in `anolishq/.github`.
(ADPP is currently implemented by `anolis-provider-sim`, `-ezo`, and `-bread`.)

The readiness diagnostics key set and the capability id/name conventions are now
settled in `docs/profiles/anolis-executable-profile-v1.md` and asserted here
(`test_signal_ids_snake_case`, `test_function_ids_per_type_from_one`).
