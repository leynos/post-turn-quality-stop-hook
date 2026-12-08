"""Exercise build-driver selection against a controlled environment.

The selection probes run with a sentinel ``PATH`` and a captured
environment/home, so every decision is independent of the host the suite
happens to run on.
"""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import dataclasses
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import driver as driver_mod
from post_turn_quality_stop_hook import process as process_mod
from post_turn_quality_stop_hook import state as state_mod
from post_turn_quality_stop_hook.errors import HookError

#: The PATH the controlled probe searches. The fake ``which`` answers only for
#: this path, so a probe that discards the enriched PATH cannot borrow an
#: answer from the host.
CONTROLLED_PATH = "/controlled/bin"

#: Environment snapshot and home the controlled selection supplies. They are
#: deliberately unlike the live process so a probe that drops either argument
#: is observable rather than accidentally equivalent.
CAPTURED_ENVIRON = {"PATH": "/captured/bin", "HOME": "/captured/home"}
CAPTURED_HOME = Path("/captured/home")

#: Executable names the controlled scenarios configure. They do not exist on
#: any host, so only the fake lookup can report them available.
NETSUKE_BIN = "t-netsuke"
MAKE_BIN = "t-make"

#: The driver facts for each supported explicit request.
_DRIVER_FACTS = {
    "make": ("Makefile", MAKE_BIN),
    "netsuke": ("Netsukefile", NETSUKE_BIN),
}


class _ExecutableProbe:
    """A platform-independent ``_which_in`` replacement that records searches.

    Patching ``_which_in`` rather than ``shutil.which`` keeps the controlled
    scenarios meaningful on Windows, where the lookup walks ``PATHEXT`` itself
    instead of calling ``shutil.which``.

    Parameters
    ----------
    available
        Executable names the controlled PATH contains.

    Attributes
    ----------
    calls
        Every ``(name, path, environ)`` triple the production code searched.
    environment_calls
        Every ``(environ, home)`` pair handed to the environment builder.

    """

    def __init__(self, available: cabc.Iterable[str]) -> None:
        """Remember the available names and start empty search logs."""
        self._available = frozenset(available)
        self.calls: list[tuple[str, str, cabc.Mapping[str, str]]] = []
        self.environment_calls: list[tuple[cabc.Mapping[str, str], Path | None]] = []

    def __call__(
        self,
        executable: str,
        path: str,
        environ: cabc.Mapping[str, str],
    ) -> str | None:
        """Record one lookup and answer from the controlled PATH."""
        self.calls.append((executable, path, environ))
        if path != CONTROLLED_PATH or executable not in self._available:
            return None
        return f"{CONTROLLED_PATH}/{executable}"


#: The factory the controlled-probe fixture returns.
_ProbeFactory = cabc.Callable[..., contextlib.AbstractContextManager[_ExecutableProbe]]


@pytest.fixture
def controlled_probe() -> _ProbeFactory:
    """Return a factory that pins executable lookup to a sentinel PATH."""

    @contextlib.contextmanager
    def open_probe(
        available: cabc.Iterable[str] = (),
    ) -> cabc.Generator[_ExecutableProbe]:
        """Pin the probe for one controlled selection scenario."""
        probe = _ExecutableProbe(available)

        def fixed_environment(
            *_args: object,
            environ: cabc.Mapping[str, str],
            home: Path | None = None,
            **_kwargs: object,
        ) -> dict[str, str]:
            """Record the environment inputs and return the sentinel PATH."""
            probe.environment_calls.append((environ, home))
            return {"PATH": CONTROLLED_PATH}

        with (
            mock.patch.object(process_mod, "_subprocess_env", fixed_environment),
            mock.patch.object(process_mod, "_which_in", probe),
        ):
            yield probe

    return open_probe


def _options(
    *,
    build_driver: str = "auto",
    netsuke_bin: str = NETSUKE_BIN,
    make_bin: str = MAKE_BIN,
) -> state_mod.StopCheckOptions:
    """Return the runtime options a driver-selection test uses."""
    return state_mod.StopCheckOptions(
        always_fetch=False,
        max_out=12000,
        build_driver=build_driver,
        netsuke_bin=netsuke_bin,
        make_bin=make_bin,
        environ=CAPTURED_ENVIRON,
        environment_home=CAPTURED_HOME,
    )


def _assert_probe_used_controlled_path(
    probe: _ExecutableProbe, configured: cabc.Iterable[str]
) -> None:
    """Assert every lookup searched the controlled PATH for a configured tool."""
    names = set(configured)
    for name, path, environ in probe.calls:
        assert name in names, f"unexpected executable probe {name!r}"
        assert path == CONTROLLED_PATH, (
            f"the probe for {name!r} searched {path!r}, not the supplied PATH"
        )
        assert environ == CAPTURED_ENVIRON, (
            f"the lookup for {name!r} used {environ!r}, not the supplied environment"
        )
    for environment, home in probe.environment_calls:
        assert environment == CAPTURED_ENVIRON, (
            f"the probe used {environment!r}, not the supplied environment"
        )
        assert home == CAPTURED_HOME, (
            f"the probe used home {home!r}, not the supplied home"
        )


@dataclasses.dataclass(slots=True, frozen=True)
class _SelectionCase:
    """One automatic-selection scenario and the exact outcome it must produce."""

    files: tuple[str, ...]
    directories: tuple[str, ...]
    available: tuple[str, ...]
    expected: driver_mod.BuildDriver | HookError | None


#: Automatic selection decides from two manifest presences and two executable
#: availabilities. Each case states all four inputs, so a mutation to any
#: branch or conjunction changes at least one expected outcome.
_AUTO_SELECTION_CASES = (
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=driver_mod.BuildDriver(
                "netsuke",
                NETSUKE_BIN,
                "Netsukefile",
                "selected automatically from the Netsukefile",
            ),
        ),
        id="both-manifests-prefer-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(NETSUKE_BIN,),
            expected=driver_mod.BuildDriver(
                "netsuke",
                NETSUKE_BIN,
                "Netsukefile",
                "selected automatically from the Netsukefile",
            ),
        ),
        id="netsukefile-only-with-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Makefile",),
            directories=(),
            available=(MAKE_BIN,),
            expected=driver_mod.BuildDriver(
                "make",
                MAKE_BIN,
                "Makefile",
                "selected automatically from the Makefile",
            ),
        ),
        id="makefile-only-with-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Makefile",),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                "No supported build driver available. Add a Netsukefile with "
                "netsuke on PATH, or add a Makefile with make on PATH.",
            ),
        ),
        id="makefile-only-without-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                f"Cannot use netsuke: {NETSUKE_BIN} not found",
            ),
        ),
        id="netsukefile-only-without-netsuke",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile",),
            directories=(),
            available=(MAKE_BIN,),
            expected=HookError(
                "select_build_driver",
                f"Cannot use netsuke: {NETSUKE_BIN} not found",
            ),
        ),
        id="netsukefile-only-without-netsuke-but-with-make",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(MAKE_BIN,),
            expected=driver_mod.BuildDriver(
                "make",
                MAKE_BIN,
                "Makefile",
                "selected automatically from the Makefile",
            ),
        ),
        id="both-manifests-netsuke-missing-make-fallback",
    ),
    pytest.param(
        _SelectionCase(
            files=("Netsukefile", "Makefile"),
            directories=(),
            available=(),
            expected=HookError(
                "select_build_driver",
                "No supported build driver available. Add a Netsukefile with "
                "netsuke on PATH, or add a Makefile with make on PATH.",
            ),
        ),
        id="both-manifests-without-either-tool",
    ),
    pytest.param(
        _SelectionCase(
            files=(),
            directories=(),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=None,
        ),
        id="no-manifests",
    ),
    pytest.param(
        _SelectionCase(
            files=(),
            directories=("Netsukefile", "Makefile"),
            available=(NETSUKE_BIN, MAKE_BIN),
            expected=None,
        ),
        id="manifest-named-directories",
    ),
)


class TestBuildDriverSelection:
    """Tests for build-driver selection."""

    @pytest.mark.parametrize("case", _AUTO_SELECTION_CASES)
    def test_automatic_selection_returns_the_exact_outcome(
        self,
        tmp_path: Path,
        case: _SelectionCase,
        controlled_probe: _ProbeFactory,
    ) -> None:
        """Automatic selection maps the four facts to one exact outcome."""
        for name in case.files:
            (tmp_path / name).write_text("", encoding="utf-8")
        for name in case.directories:
            (tmp_path / name).mkdir()

        with controlled_probe(case.available) as probe:
            result = driver_mod.select_build_driver(tmp_path, _options())

        assert result == case.expected, f"expected {case.expected!r} but got {result!r}"
        _assert_probe_used_controlled_path(probe, (NETSUKE_BIN, MAKE_BIN))

    @pytest.mark.parametrize("requested", ["make", "netsuke"])
    def test_an_explicit_request_returns_its_configured_driver(
        self,
        tmp_path: Path,
        requested: str,
        controlled_probe: _ProbeFactory,
    ) -> None:
        """An explicit request wins over the automatic preference."""
        for manifest in ("Makefile", "Netsukefile"):
            (tmp_path / manifest).write_text("", encoding="utf-8")
        manifest, executable = _DRIVER_FACTS[requested]

        with controlled_probe((NETSUKE_BIN, MAKE_BIN)) as probe:
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == driver_mod.BuildDriver(
            requested, executable, manifest, "selected by configuration"
        ), f"expected the explicit {requested} driver but got {result!r}"
        _assert_probe_used_controlled_path(probe, (NETSUKE_BIN, MAKE_BIN))

    @pytest.mark.parametrize(
        ("requested", "expected_name"),
        [(" MAKE ", "make"), (" Netsuke ", "netsuke")],
        ids=["make", "netsuke"],
    )
    def test_a_padded_request_is_normalized_before_use(
        self,
        tmp_path: Path,
        requested: str,
        expected_name: str,
        controlled_probe: _ProbeFactory,
    ) -> None:
        """A request differing only in padding selects the same driver."""
        manifest, executable = _DRIVER_FACTS[expected_name]
        (tmp_path / manifest).write_text("", encoding="utf-8")

        with controlled_probe((executable,)):
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == driver_mod.BuildDriver(
            expected_name, executable, manifest, "selected by configuration"
        ), f"expected the normalized {expected_name} driver but got {result!r}"

    @pytest.mark.parametrize(
        ("requested", "expected_message"),
        [
            ("make", "Cannot use make: Makefile is missing"),
            ("netsuke", "Cannot use netsuke: Netsukefile is missing"),
        ],
    )
    def test_a_missing_manifest_is_reported_before_a_missing_executable(
        self,
        tmp_path: Path,
        requested: str,
        expected_message: str,
        controlled_probe: _ProbeFactory,
    ) -> None:
        """The manifest check precedes the executable check for a forced driver."""
        with controlled_probe():
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == HookError("select_build_driver", expected_message), (
            f"expected {expected_message!r} but got {result!r}"
        )

    @pytest.mark.parametrize(
        ("requested", "expected_message"),
        [
            ("make", f"Cannot use make: {MAKE_BIN} not found"),
            ("netsuke", f"Cannot use netsuke: {NETSUKE_BIN} not found"),
        ],
    )
    def test_an_explicit_request_reports_a_missing_executable(
        self,
        tmp_path: Path,
        requested: str,
        expected_message: str,
        controlled_probe: _ProbeFactory,
    ) -> None:
        """A present manifest with a missing tool explains the configured name."""
        manifest, _executable = _DRIVER_FACTS[requested]
        (tmp_path / manifest).write_text("", encoding="utf-8")

        with controlled_probe():
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=requested)
            )

        assert result == HookError("select_build_driver", expected_message), (
            f"expected {expected_message!r} but got {result!r}"
        )

    def test_an_explicit_make_request_does_not_fall_back_to_netsuke(
        self, tmp_path: Path, controlled_probe: _ProbeFactory
    ) -> None:
        """A forced make request fails on its own manifest, not another's."""
        (tmp_path / "Netsukefile").write_text("", encoding="utf-8")

        with controlled_probe((NETSUKE_BIN, MAKE_BIN)):
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver="make")
            )

        assert result == HookError(
            "select_build_driver", "Cannot use make: Makefile is missing"
        ), f"expected the make manifest failure but got {result!r}"

    def test_an_explicit_netsuke_request_does_not_fall_back_to_make(
        self, tmp_path: Path, controlled_probe: _ProbeFactory
    ) -> None:
        """A forced netsuke request fails on its own manifest, not another's."""
        (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")

        with controlled_probe((NETSUKE_BIN, MAKE_BIN)):
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver="netsuke")
            )

        assert result == HookError(
            "select_build_driver", "Cannot use netsuke: Netsukefile is missing"
        ), f"expected the netsuke manifest failure but got {result!r}"

    def test_an_unsupported_request_is_rejected_before_any_probe(
        self, tmp_path: Path, controlled_probe: _ProbeFactory
    ) -> None:
        """The unsupported-driver message keeps the request's original text."""
        with controlled_probe() as probe:
            result = driver_mod.select_build_driver(
                tmp_path, _options(build_driver=" Bogus ")
            )

        assert result == HookError(
            "select_build_driver",
            "Unsupported build driver ' Bogus '. Use auto, make, netsuke.",
        ), f"expected the unsupported-driver message but got {result!r}"
        assert probe.calls == [], (
            "an unsupported request must be rejected before probing executables"
        )
