"""Provider conformance profile: the **schema** + a loader for a manifest the
provider supplies at run time.

A profile declares a provider's expected identity and its **known divergences** —
checks it is expected to fail today because of a tracked gap. Divergences apply
as **strict** ``xfail``s (a fixed gap fails as XPASS until its waiver is removed)
and cover only **Anolis executable-profile** expectations (CLI, runtime-read
diagnostics), NOT ADPP wire behavior the spec permits, core protocol, or
transport — those are rejected at collection (see plugin.py).

This module ships **no** implementer-specific data. Each provider owns its own
manifest in its own repo and passes it via ``--provider-profile``, so the
protocol package never re-releases for a provider-specific exception.

Manifest format (TOML)::

    provider_name = "anolis-provider-<name>"    # required; asserted against Hello
    has_mock_devices = true                     # optional, default true
    conformance_level = 1                       # optional, default 1 (>=1)
    capabilities = ["will"]                     # optional, default []; see SUPPORTED_CAPABILITIES

    [waivers]                                   # optional; test base-name -> reason
    test_cli_version_flag = "no --version (<owner>/<repo>#<issue-number>)"

    [deadline_probe]                            # optional (L2); see ADPP-CONFORMANCE.md
    device = "heater0"                          # a device the config yields
    function = "set_power"                      # a function whose call changes...
    signal = "power"                            # ...this signal, and nothing else does
    args = { power = 1.0 }                      # required; values that change the signal
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised only on 3.10
    import tomli as tomllib

# The highest conformance level this harness actually implements + gates. A
# manifest may not declare a level above this — doing so would silently run a
# lower bar and report a misleading pass. Raise this only in the release that
# ships the level's complete gating tests + selector.
SUPPORTED_CONFORMANCE_LEVEL = 2

# The capabilities this harness has tests for (semantics.md "[cap: <name>]"). A
# manifest may not declare one it does not know: a typo would otherwise skip the
# capability's tests and report a misleading pass.
SUPPORTED_CAPABILITIES = frozenset({"will"})


@dataclass(frozen=True)
class DeadlineProbe:
    """A function whose call changes a signal the harness can read, so it can
    check that a call with an expired deadline never ran (semantics.md §8.4)."""

    device: str
    function: str
    signal: str
    # arg name -> a TOML scalar, typed by the function's spec at call time
    args: dict[str, bool | int | float | str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderProfile:
    expected_provider_name: str
    has_mock_devices: bool = True  # config yields at least one describable device
    # The cumulative conformance level the provider targets (>=1; see
    # docs/semantics.md "Conformance levels"). The harness applies requirements up
    # to this level. Default 1 keeps existing manifests valid.
    conformance_level: int = 1
    # Optional capabilities the provider implements, at any level (semantics.md
    # "[cap: <name>]"). A test marked capability(name) runs only when listed here.
    capabilities: frozenset[str] = frozenset()
    # test-function base name -> reason (applied as a strict xfail)
    known_xfails: dict[str, str] = field(default_factory=dict)
    deadline_probe: DeadlineProbe | None = None

    def xfail_reason(self, test_name: str) -> str | None:
        return self.known_xfails.get(test_name)


@lru_cache(maxsize=None)
def load_profile(path: Path) -> ProviderProfile:
    """Build a :class:`ProviderProfile` from a provider-supplied TOML manifest.

    Validation failures raise ``SystemExit`` with an actionable message (the
    manifest is provider-authored input, not an internal invariant).
    """
    try:
        data = tomllib.loads(Path(path).read_text())
    except OSError as exc:
        raise SystemExit(f"--provider-profile {path}: cannot read ({exc})") from None
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"--provider-profile {path}: invalid TOML ({exc})") from None

    unknown_keys = set(data) - {
        "provider_name",
        "has_mock_devices",
        "conformance_level",
        "capabilities",
        "waivers",
        "deadline_probe",
    }
    if unknown_keys:
        raise SystemExit(
            f"--provider-profile {path}: unknown key(s) {sorted(unknown_keys)} "
            f"(allowed: provider_name, has_mock_devices, conformance_level, capabilities, waivers, "
            f"deadline_probe). Check for a typo."
        )

    provider_name = data.get("provider_name")
    if not isinstance(provider_name, str) or not provider_name:
        raise SystemExit(
            f"--provider-profile {path}: missing required string key 'provider_name'"
        )

    has_mock_devices = data.get("has_mock_devices", True)
    if not isinstance(has_mock_devices, bool):
        raise SystemExit(
            f"--provider-profile {path}: 'has_mock_devices' must be a boolean"
        )

    conformance_level = data.get("conformance_level", 1)
    # bool is a subclass of int — reject it explicitly so `true` isn't read as 1.
    if isinstance(conformance_level, bool) or not isinstance(conformance_level, int) or conformance_level < 1:
        raise SystemExit(
            f"--provider-profile {path}: 'conformance_level' must be an integer >= 1"
        )
    if conformance_level > SUPPORTED_CONFORMANCE_LEVEL:
        raise SystemExit(
            f"--provider-profile {path}: conformance_level {conformance_level} is not "
            f"implemented by this harness (max {SUPPORTED_CONFORMANCE_LEVEL}). Declaring it "
            f"would run a lower bar and report a misleading pass — pin a harness release that "
            f"gates level {conformance_level}."
        )

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        raise SystemExit(
            f"--provider-profile {path}: 'capabilities' must be a list of strings"
        )
    unknown_caps = set(capabilities) - SUPPORTED_CAPABILITIES
    if unknown_caps:
        raise SystemExit(
            f"--provider-profile {path}: capabilities {sorted(unknown_caps)} are not known to "
            f"this harness (known: {sorted(SUPPORTED_CAPABILITIES)}). Check for a typo, or pin a "
            f"harness release that tests them."
        )

    waivers = data.get("waivers", {})
    if not isinstance(waivers, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in waivers.items()
    ):
        raise SystemExit(
            f"--provider-profile {path}: '[waivers]' must map test names to reason strings"
        )

    return ProviderProfile(
        expected_provider_name=provider_name,
        has_mock_devices=has_mock_devices,
        conformance_level=conformance_level,
        capabilities=frozenset(capabilities),
        known_xfails=dict(waivers),
        deadline_probe=_load_deadline_probe(path, data.get("deadline_probe")),
    )


def _load_deadline_probe(path: Path, raw: object) -> DeadlineProbe | None:
    if raw is None:
        return None
    where = f"--provider-profile {path}: '[deadline_probe]'"
    if not isinstance(raw, dict):
        raise SystemExit(f"{where} must be a table")
    unknown = set(raw) - {"device", "function", "signal", "args"}
    if unknown:
        raise SystemExit(f"{where} has unknown key(s) {sorted(unknown)} (allowed: device, function, signal, args)")
    names = {}
    for key in ("device", "function", "signal"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            raise SystemExit(f"{where} needs a non-empty string '{key}'")
        names[key] = value
    # Required: synthesized values are the arguments' minimums or zeros, which
    # usually leave the signal where it starts, and the probe then fails.
    args = raw.get("args")
    if not isinstance(args, dict) or not args or not all(
        isinstance(k, str) and isinstance(v, (bool, int, float, str)) for k, v in args.items()
    ):
        raise SystemExit(f"{where} needs 'args', mapping argument names to scalars that change the signal")
    return DeadlineProbe(**names, args=dict(args))
