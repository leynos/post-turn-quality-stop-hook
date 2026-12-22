"""Exercise CLI entry point: env parsing, main(), cwd resolution."""

from __future__ import annotations

import contextlib
import datetime as dt
import inspect
import io
import json
import operator
import os
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from decision_log_support import _finish_record, _read_records
from hook_support import _chdir_with_package_stub
from hypothesis import given, settings
from hypothesis import strategies as st

from post_turn_quality_stop_hook import disk_probe as probe_mod
from post_turn_quality_stop_hook import hook
from post_turn_quality_stop_hook import preparation_git as preparation_git_mod
from post_turn_quality_stop_hook.config import DEFAULT_MIN_FREE_MB, Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.repository_git import GitRepositoryOperations
from post_turn_quality_stop_hook.state import StopCheckOptions

pytestmark = pytest.mark.usefixtures("isolated_xdg_state")

# Default output cap from the hook's environment parsing, and the smaller cap
# used to prove that an override is read from the supplied mapping.
DEFAULT_MAX_OUT = 12000
OVERRIDDEN_MAX_OUT = 500
# Threshold used to prove that the free-space floor is read from the mapping.
OVERRIDDEN_MIN_FREE_MB = 250
#: Exit code the stubbed pipeline returns to prove ``main`` forwards it.
PIPELINE_EXIT_CODE = 17

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _JumpingClock:
    """Clock that reads ``start`` once and ``start + elapsed`` thereafter.

    Modelling one jump keeps the recorded duration exact however many times
    the log samples the clock in between, which a per-call step would not.
    """

    def __init__(self, *, start: float, elapsed: float) -> None:
        """Store the first reading and the reading every later call returns."""
        self._start = start
        self._after = start + elapsed
        self._readings = 0

    def wall(self) -> dt.datetime:
        """Return a fixed wall-clock reading."""
        return dt.datetime(2026, 11, 6, tzinfo=dt.UTC)

    def monotonic(self) -> float:
        """Return the start once, then the advanced reading."""
        self._readings += 1
        return self._start if self._readings == 1 else self._after

    def sleep(self, seconds: float) -> None:
        """Record no wait, so a retry loop cannot spin on this clock."""
        del seconds


# ---------------------------------------------------------------------------
# parse_bool_env
# ---------------------------------------------------------------------------


class TestParseBoolEnv:
    """Tests for parse_bool_env()."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("", False),
            ("0", False),
            ("1", True),
            ("true", True),
            ("yes", True),
            ("false", False),
        ],
    )
    def test_parse_bool_env(self, value: str, expected: bool) -> None:
        """Check parse_bool_env maps each sample string to the expected boolean."""
        assert hook.parse_bool_env(value) is expected


# ---------------------------------------------------------------------------
# parse_max_output

# ---------------------------------------------------------------------------


class TestParseMaxOutput:
    """Tests for parse_max_output()."""

    def test_valid_integer(self) -> None:
        """Check a valid integer string is parsed to its value."""
        result = hook.parse_max_output("5000")
        expected = 5000
        assert result == expected, f"expected {expected} but got {result!r}"

    def test_zero(self) -> None:
        """Check zero is accepted as a valid output limit."""
        result = hook.parse_max_output("0")
        assert result == 0, f"expected 0 but got {result!r}"

    def test_negative_input_returns_default(self) -> None:
        """Check a negative limit falls back to the supplied default."""
        default = 123
        result = hook.parse_max_output("-100", default=default)
        assert result == default, (
            f"expected default {default} for negative input but got {result!r}"
        )

    def test_non_integer_returns_default(self) -> None:
        """Check a non-integer limit falls back to the supplied default."""
        result = hook.parse_max_output("abc", default=999)
        expected = 999
        assert result == expected, f"expected default {expected} but got {result!r}"

    def test_empty_string_returns_default(self) -> None:
        """Check an empty limit falls back to the supplied default."""
        result = hook.parse_max_output("", default=42)
        expected = 42
        assert result == expected, f"expected default {expected} but got {result!r}"

    @pytest.mark.parametrize(
        "value",
        ["not-a-number", "-1", "", None],
        ids=["non-integer", "negative", "empty", "none"],
    )
    def test_the_implicit_default_is_the_documented_limit(self, value: object) -> None:
        """A caller that supplies no default gets the documented 12000 cap.

        The parameter default is the only thing that decides the cap for an
        unparsable value, so the call deliberately omits the argument.
        ``None`` is included because the parser catches ``TypeError`` as well
        as ``ValueError``.
        """
        result = hook.parse_max_output(typ.cast("str", value))

        assert result == DEFAULT_MAX_OUT, (
            f"expected the implicit default {DEFAULT_MAX_OUT} but got {result!r}"
        )


@given(st.text(alphabet="abcdefghijklmnopqrstuvwxyz +-._", max_size=20))
@settings(max_examples=50, deadline=None)
def test_unparsable_output_limits_use_the_documented_default(value: str) -> None:
    """Text with no digits can never parse as a non-negative integer."""
    assert hook.parse_max_output(value) == DEFAULT_MAX_OUT, (
        f"expected the default for {value!r}"
    )


@given(st.integers(min_value=0, max_value=10**9))
@settings(max_examples=50, deadline=None)
def test_non_negative_output_limits_round_trip(value: int) -> None:
    """A non-negative integer string parses back to the same value."""
    assert hook.parse_max_output(str(value)) == value, f"expected {value} to round-trip"


# ---------------------------------------------------------------------------
# parse_hook_input

# ---------------------------------------------------------------------------


class TestParseHookInput:
    """Tests for parse_hook_input()."""

    def test_empty_stdin(self) -> None:
        """Check empty stdin yields an empty mapping."""
        with mock.patch("sys.stdin", io.StringIO("")):
            result = hook.parse_hook_input()
        assert result == {}, f"expected empty dict but got {result!r}"

    def test_valid_json(self) -> None:
        """Check JSON on stdin is parsed into a mapping."""
        with mock.patch("sys.stdin", io.StringIO('{"cwd": "/some/project"}')):
            result = hook.parse_hook_input()
        expected = {"cwd": "/some/project"}
        assert result == expected, f"expected {expected} but got {result!r}"

    def test_invalid_json_returns_empty(self) -> None:
        """Check malformed JSON on stdin yields an empty mapping."""
        with mock.patch("sys.stdin", io.StringIO("not json")):
            result = hook.parse_hook_input()
        assert result == {}, f"expected empty dict for invalid json but got {result!r}"

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (
                {"project_dir": "/some/project"},
                {"project_dir": "/some/project"},
            ),
            (
                {"cwd": "/some/cwd", "project_dir": "/some/project"},
                {"cwd": "/some/cwd", "project_dir": "/some/project"},
            ),
            (
                {
                    "cwd": "/c",
                    "project_dir": "/p",
                    "session_id": "session-1",
                    "transcript_path": "/logs/transcript.jsonl",
                    "hook_event_name": "Stop",
                    "stop_hook_active": True,
                },
                {
                    "cwd": "/c",
                    "project_dir": "/p",
                    "session_id": "session-1",
                    "transcript_path": "/logs/transcript.jsonl",
                    "hook_event_name": "Stop",
                    "stop_hook_active": True,
                },
            ),
        ],
        ids=["project-dir-only", "cwd-and-project-dir", "every-documented-field"],
    )
    def test_documented_fields_are_copied(
        self, payload: dict[str, object], expected: dict[str, object]
    ) -> None:
        """Each documented hook-input field is read under its exact key."""
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            result = hook.parse_hook_input()

        assert result == expected, f"expected {expected!r} but got {result!r}"

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (
                {
                    "cwd": 123,
                    "project_dir": None,
                    "session_id": ["session-1"],
                    "transcript_path": {"path": "/logs"},
                    "hook_event_name": False,
                    "stop_hook_active": "yes",
                    "unknown": "ignored",
                },
                {},
            ),
            (
                {
                    "cwd": "/c",
                    "project_dir": 7,
                    "session_id": "session-1",
                    "hook_event_name": None,
                    "stop_hook_active": False,
                },
                {"cwd": "/c", "session_id": "session-1", "stop_hook_active": False},
            ),
        ],
        ids=["all-values-of-the-wrong-type", "only-string-and-boolean-values"],
    )
    def test_values_of_the_wrong_type_are_dropped(
        self, payload: dict[str, object], expected: dict[str, object]
    ) -> None:
        """Non-string values and unknown keys never reach the typed input."""
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            result = hook.parse_hook_input()

        assert result == expected, f"expected {expected!r} but got {result!r}"


# ---------------------------------------------------------------------------
# resolve_start_cwd

# ---------------------------------------------------------------------------


class TestResolveStartCwd:
    """Tests for resolve_start_cwd()."""

    def test_cwd_from_hook_input(self, tmp_path: Path) -> None:
        """Check the cwd in the hook input is used as the start directory."""
        result = hook.resolve_start_cwd(
            hook.HookInput(cwd=str(tmp_path / "project")), tmp_path / "fallback"
        )
        assert result == tmp_path / "project", (
            f"expected {tmp_path / 'project'} but got {result!r}"
        )

    def test_payload_project_dir_wins_over_fallback(self, tmp_path: Path) -> None:
        """Check project_dir in the payload is used before the caller fallback."""
        result = hook.resolve_start_cwd(
            hook.HookInput(project_dir=str(tmp_path / "project-dir")),
            tmp_path / "fallback",
        )
        assert result == tmp_path / "project-dir", (
            f"expected {tmp_path / 'project-dir'} but got {result!r}"
        )

    def test_falls_back_to_the_supplied_directory(self, tmp_path: Path) -> None:
        """Check the caller's fallback is used when the payload names nothing."""
        result = hook.resolve_start_cwd(hook.HookInput(), tmp_path / "fallback")
        assert result == tmp_path / "fallback", (
            f"expected {tmp_path / 'fallback'} but got {result!r}"
        )

    def test_empty_cwd_falls_back_to_project_dir(self, tmp_path: Path) -> None:
        """Check an empty hook cwd defers to project_dir over the fallback."""
        result = hook.resolve_start_cwd(
            hook.HookInput(cwd="", project_dir=str(tmp_path / "project-dir")),
            tmp_path / "fallback",
        )
        assert result == tmp_path / "project-dir", (
            f"expected {tmp_path / 'project-dir'} but got {result!r}"
        )


class TestFallbackStartDir:
    """Tests for the edge's start-directory resolution.

    The working directory is part of the process snapshot the composition edge
    reads once, so these tests inject a snapshot and never patch ``Path.cwd``:
    the start directory is a pure function of the snapshot's fields.
    """

    @staticmethod
    def _snapshot(
        environ: dict[str, str] | None = None, *, cwd: Path | None
    ) -> hook.ProcessSnapshot:
        """Return a snapshot with the supplied environment and directory."""
        return hook.ProcessSnapshot(
            environ=environ or {}, home=hook.Path("/home/test"), cwd=cwd
        )

    def test_configured_project_dir_wins(self, tmp_path: Path) -> None:
        """Check CLAUDE_PROJECT_DIR is used before the snapshot's directory."""
        result = hook._fallback_start_dir(
            self._snapshot(
                {"CLAUDE_PROJECT_DIR": str(tmp_path / "claude-project")},
                cwd=tmp_path,
            )
        )
        assert result == tmp_path / "claude-project", (
            f"expected the configured directory but got {result!r}"
        )

    def test_the_snapshot_directory_is_used_when_unconfigured(
        self, tmp_path: Path
    ) -> None:
        """Check the snapshot's working directory is used when nothing is set."""
        result = hook._fallback_start_dir(self._snapshot(cwd=tmp_path))

        assert result == tmp_path, (
            f"expected the snapshot's directory but got {result!r}"
        )

    def test_the_working_directory_is_not_read_when_configured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check Path.cwd is never evaluated when CLAUDE_PROJECT_DIR is set.

        The configured project directory is authoritative, so the function
        takes it from the snapshot without consulting a process global. This
        makes ``Path.cwd`` fail to prove the ordering directly.
        """

        def _fail_cwd() -> Path:
            """Fail if the working directory is read."""
            message = "Path.cwd must not be read when CLAUDE_PROJECT_DIR is set"
            raise AssertionError(message)

        monkeypatch.setattr(hook.Path, "cwd", staticmethod(_fail_cwd))

        result = hook._fallback_start_dir(
            self._snapshot(
                {"CLAUDE_PROJECT_DIR": str(tmp_path / "claude-project")},
                cwd=tmp_path,
            )
        )

        assert result == tmp_path / "claude-project", (
            f"expected the configured directory but got {result!r}"
        )

    def test_a_relative_project_dir_is_anchored_to_the_snapshot(
        self, tmp_path: Path
    ) -> None:
        """A relative CLAUDE_PROJECT_DIR resolves against the captured cwd.

        ``Path.resolve`` would anchor it to the live working directory. The
        snapshot records the directory the process had at startup, so the
        same configured string must resolve there and nowhere else.

        The captured directory comes from ``tmp_path`` rather than a literal
        ``/a``: on Windows that literal is rooted but has no drive, while the
        resolved result always has one, so the comparison would fail even
        when the anchoring was correct.
        """
        captured = tmp_path / "a"
        captured.mkdir()

        result = hook._fallback_start_dir(
            self._snapshot({"CLAUDE_PROJECT_DIR": "checkout"}, cwd=captured)
        )

        assert result == captured / "checkout", (
            f"expected the snapshot-anchored directory but got {result!r}"
        )

    def test_a_moved_working_directory_does_not_move_the_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cwd changed after the snapshot cannot change the resolved fallback."""
        captured = tmp_path / "a"
        captured.mkdir()
        (captured / "checkout").mkdir()
        elsewhere = tmp_path / "b"
        elsewhere.mkdir()
        (elsewhere / "checkout").mkdir()
        snapshot = self._snapshot({"CLAUDE_PROJECT_DIR": "checkout"}, cwd=captured)

        resolved = hook._fallback_start_dir(snapshot)
        # Simulate the embedding process changing directory while stdin waits.
        # The stub keeps mutmut's trampoline able to resolve the package from
        # the new directory, so a mutation run reaches the assertion.
        _chdir_with_package_stub(monkeypatch, elsewhere)
        again = hook._fallback_start_dir(snapshot)

        assert resolved == captured / "checkout", (
            f"expected the captured directory but got {resolved!r}"
        )
        assert again == resolved, (
            "a later read of the same snapshot must resolve the same directory,"
            f" got {again!r}"
        )

    def test_a_removed_working_directory_falls_back_to_empty(self) -> None:
        """Check an unreadable snapshot directory yields the empty path."""
        assert hook._fallback_start_dir(self._snapshot(cwd=None)) == hook.Path(), (
            "a removed working directory must not abort a payload-free run"
        )


# ---------------------------------------------------------------------------
# parse_env legacy compush env

# ---------------------------------------------------------------------------


class TestParseEnvLegacyCompush:
    """Tests that the legacy compush env no longer drives options."""

    def test_compush_env_ignored(self) -> None:
        """Check POST_TURN_COMPUSH no longer enables the compush option."""
        _base, options = hook.parse_env(environ={"POST_TURN_COMPUSH": "1"})
        assert options.compush is False

    def test_compush_unset(self) -> None:
        """Check the compush option stays disabled when POST_TURN_COMPUSH is unset."""
        _base, options = hook.parse_env(environ={})
        assert options.compush is False


class TestParseEnvBuildDriver:
    """Tests for build-driver environment parsing."""

    def test_build_driver_defaults_to_auto(self) -> None:
        """Check the build driver defaults to auto when its variable is unset."""
        _base, options = hook.parse_env(environ={})
        assert options.build_driver == "auto"

    def test_build_driver_overrides(self) -> None:
        """Check the build driver and tool binary paths come from the environment."""
        _base, options = hook.parse_env(
            environ={
                "POST_TURN_BUILD_DRIVER": "netsuke",
                "POST_TURN_NETSUKE_BIN": "/opt/bin/netsuke",
                "POST_TURN_MAKE_BIN": "/opt/bin/make",
            }
        )
        assert options.build_driver == "netsuke"
        assert options.netsuke_bin == "/opt/bin/netsuke"
        assert options.make_bin == "/opt/bin/make"

    def test_config_defaults_when_not_passed(self) -> None:
        """Check parse_env uses a default Config when none is passed."""
        _base, options = hook.parse_env(environ={})
        assert options.config == Config()

    def test_config_can_be_passed(self) -> None:
        """Check parse_env keeps a Config passed by the caller."""
        config = Config(gate_pr_rebase=False)
        _base, options = hook.parse_env(config, environ={})
        assert options.config == config


class TestParseEnvInjection:
    """Tests for the injectable environment mapping."""

    def test_the_environment_mapping_is_required(self) -> None:
        """Check callers must supply the snapshot rather than fall back.

        The composition edge reads the process environment once and passes it
        here, so no default may silently read ``os.environ`` again.
        """
        parameter = inspect.signature(hook.parse_env).parameters["environ"]

        assert parameter.default is inspect.Parameter.empty, (
            "parse_env must require its environment snapshot"
        )

    def test_the_supplied_snapshot_is_read(self) -> None:
        """Check the supplied mapping supplies the base ref."""
        base_ref, _options = hook.parse_env(
            environ={"POST_TURN_BASE_REF": "origin/trunk"}
        )

        assert base_ref == "origin/trunk", f"expected origin/trunk but got {base_ref!r}"

    def test_empty_mapping_uses_defaults(self) -> None:
        """An isolated empty mapping never observes the process environment."""
        snapshot: dict[str, str] = {}
        base_ref, options = hook.parse_env(environ=snapshot)

        assert base_ref == "origin/main", f"expected origin/main but got {base_ref!r}"
        assert options.always_fetch is False, (
            f"expected always_fetch False but got {options.always_fetch!r}"
        )
        assert options.max_out == DEFAULT_MAX_OUT, (
            f"expected max_out {DEFAULT_MAX_OUT} but got {options.max_out!r}"
        )
        assert options.build_driver == "auto", (
            f"expected build_driver 'auto' but got {options.build_driver!r}"
        )
        assert options.netsuke_bin == "netsuke", (
            f"expected netsuke_bin 'netsuke' but got {options.netsuke_bin!r}"
        )
        assert options.make_bin == "make", (
            f"expected make_bin 'make' but got {options.make_bin!r}"
        )
        assert options.min_free_mb == DEFAULT_MIN_FREE_MB, (
            f"expected min_free_mb {DEFAULT_MIN_FREE_MB} but got "
            f"{options.min_free_mb!r}"
        )
        assert options.build_temp_dir is None, (
            f"expected no TMPDIR build directory but got {options.build_temp_dir!r}"
        )
        assert options.temp_dirs == (), (
            f"expected no temporary candidates for an isolated mapping but got "
            f"{options.temp_dirs!r}"
        )
        assert options.environ is snapshot, (
            "the options must keep the exact mapping the caller supplied"
        )

    @pytest.mark.parametrize(
        ("variable", "value", "read", "expected"),
        [
            (
                "POST_TURN_BASE_REF",
                "upstream/release",
                operator.itemgetter(0),
                "upstream/release",
            ),
            (
                "POST_TURN_ALWAYS_FETCH",
                "true",
                lambda parsed: parsed[1].always_fetch,
                True,
            ),
            (
                "POST_TURN_MAX_OUTPUT_CHARS",
                "321",
                lambda parsed: parsed[1].max_out,
                321,
            ),
            (
                "POST_TURN_BUILD_DRIVER",
                "make",
                lambda parsed: parsed[1].build_driver,
                "make",
            ),
            (
                "POST_TURN_NETSUKE_BIN",
                "/opt/bin/netsuke",
                lambda parsed: parsed[1].netsuke_bin,
                "/opt/bin/netsuke",
            ),
            (
                "POST_TURN_MAKE_BIN",
                "/opt/bin/make",
                lambda parsed: parsed[1].make_bin,
                "/opt/bin/make",
            ),
            (
                "POST_TURN_MIN_FREE_MB",
                "77",
                lambda parsed: parsed[1].min_free_mb,
                77,
            ),
            (
                "TMPDIR",
                "/scratch",
                lambda parsed: parsed[1].build_temp_dir,
                Path("/scratch"),
            ),
        ],
        ids=[
            "base-ref",
            "always-fetch",
            "max-output-chars",
            "build-driver",
            "netsuke-bin",
            "make-bin",
            "min-free-mb",
            "tmpdir",
        ],
    )
    def test_each_documented_variable_overrides_its_setting(
        self,
        variable: str,
        value: str,
        read: typ.Callable[[tuple[str, StopCheckOptions]], object],
        expected: object,
    ) -> None:
        """Every knob is read from the environment under its documented name."""
        parsed = hook.parse_env(environ={variable: value})

        assert read(parsed) == expected, (
            f"expected {expected!r} from {variable} but got {read(parsed)!r}"
        )

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("0", 0),
            ("1", 1),
            (" 250 ", OVERRIDDEN_MIN_FREE_MB),
            ("-5", DEFAULT_MIN_FREE_MB),
            ("abc", DEFAULT_MIN_FREE_MB),
            ("", DEFAULT_MIN_FREE_MB),
        ],
    )
    def test_free_space_threshold_accepts_zero_and_falls_back_on_invalid_input(
        self, value: str, expected: int
    ) -> None:
        """Zero disables the probe; negative and malformed floors use the default."""
        _base, options = hook.parse_env(environ={"POST_TURN_MIN_FREE_MB": value})

        assert options.min_free_mb == expected, (
            f"expected min_free_mb {expected} for {value!r} "
            f"but got {options.min_free_mb!r}"
        )

    def test_partial_mapping_only_overrides_named_values(self) -> None:
        """Unnamed settings keep their defaults in a partial mapping."""
        base_ref, options = hook.parse_env(
            environ={"POST_TURN_BASE_REF": "origin/trunk"}
        )

        assert base_ref == "origin/trunk", f"expected origin/trunk but got {base_ref!r}"
        assert options.max_out == DEFAULT_MAX_OUT, (
            f"expected max_out {DEFAULT_MAX_OUT} but got {options.max_out!r}"
        )
        assert options.build_driver == "auto", (
            f"expected build_driver 'auto' but got {options.build_driver!r}"
        )

    def test_all_eight_overrides_are_read_from_the_mapping(self) -> None:
        """Every documented environment knob comes from the supplied mapping."""
        base_ref, options = hook.parse_env(
            environ={
                "POST_TURN_BASE_REF": "origin/trunk",
                "POST_TURN_ALWAYS_FETCH": "yes",
                "POST_TURN_MAX_OUTPUT_CHARS": "500",
                "POST_TURN_BUILD_DRIVER": "netsuke",
                "POST_TURN_NETSUKE_BIN": "/opt/bin/netsuke",
                "POST_TURN_MAKE_BIN": "/opt/bin/make",
                "POST_TURN_MIN_FREE_MB": "250",
                "CLAUDE_CODE_TMPDIR": "/claude/tmp",
            }
        )

        assert base_ref == "origin/trunk", f"expected origin/trunk but got {base_ref!r}"
        assert options.always_fetch is True, (
            f"expected always_fetch True but got {options.always_fetch!r}"
        )
        assert options.max_out == OVERRIDDEN_MAX_OUT, (
            f"expected max_out {OVERRIDDEN_MAX_OUT} but got {options.max_out!r}"
        )
        assert options.build_driver == "netsuke", (
            f"expected build_driver 'netsuke' but got {options.build_driver!r}"
        )
        assert options.netsuke_bin == "/opt/bin/netsuke", (
            f"expected netsuke_bin '/opt/bin/netsuke' but got {options.netsuke_bin!r}"
        )
        assert options.make_bin == "/opt/bin/make", (
            f"expected make_bin '/opt/bin/make' but got {options.make_bin!r}"
        )
        assert options.min_free_mb == OVERRIDDEN_MIN_FREE_MB, (
            f"expected min_free_mb {OVERRIDDEN_MIN_FREE_MB} "
            f"but got {options.min_free_mb!r}"
        )
        assert options.temp_dirs == (Path("/claude/tmp"),), (
            f"expected the Claude Code temporary directory but got "
            f"{options.temp_dirs!r}"
        )

    def test_missing_and_empty_values_remain_distinct(self) -> None:
        """An absent key falls back to its default; an empty key does not."""
        missing_base, missing_options = hook.parse_env(environ={})
        empty_base, empty_options = hook.parse_env(
            environ={
                "POST_TURN_BASE_REF": "",
                "POST_TURN_BUILD_DRIVER": "",
                "POST_TURN_MAX_OUTPUT_CHARS": "",
            }
        )

        assert missing_base == "origin/main", (
            f"expected missing base 'origin/main' but got {missing_base!r}"
        )
        assert empty_base == "", f"expected empty base but got {empty_base!r}"
        assert missing_options.build_driver == "auto", (
            f"expected missing driver 'auto' but got {missing_options.build_driver!r}"
        )
        assert empty_options.build_driver == "", (
            f"expected empty driver but got {empty_options.build_driver!r}"
        )
        assert missing_options.max_out == DEFAULT_MAX_OUT, (
            f"expected missing max_out {DEFAULT_MAX_OUT} "
            f"but got {missing_options.max_out!r}"
        )
        assert empty_options.max_out == DEFAULT_MAX_OUT, (
            f"expected empty max_out {DEFAULT_MAX_OUT} "
            f"but got {empty_options.max_out!r}"
        )

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (" TRUE ", True),
            ("Yes", True),
            (" 1 ", True),
            ("maybe", False),
            ("", False),
        ],
    )
    def test_truthy_tokens_ignore_case_and_surrounding_space(
        self, value: str, expected: bool
    ) -> None:
        """Truthy tokens are matched case-insensitively after trimming."""
        _base, options = hook.parse_env(environ={"POST_TURN_ALWAYS_FETCH": value})
        assert options.always_fetch is expected, (
            f"expected always_fetch {expected!r} for {value!r} "
            f"but got {options.always_fetch!r}"
        )

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("0", 0),
            ("-5", DEFAULT_MAX_OUT),
            ("abc", DEFAULT_MAX_OUT),
            ("", DEFAULT_MAX_OUT),
        ],
    )
    def test_output_limits_accept_zero_and_fall_back_on_invalid_input(
        self, value: str, expected: int
    ) -> None:
        """Zero is valid; negative and malformed limits use the default."""
        _base, options = hook.parse_env(environ={"POST_TURN_MAX_OUTPUT_CHARS": value})
        assert options.max_out == expected, (
            f"expected max_out {expected} for {value!r} but got {options.max_out!r}"
        )

    def test_build_temp_dir_preserves_significant_spaces(self) -> None:
        """The build's TMPDIR value is kept byte for byte."""
        _base, options = hook.parse_env(environ={"TMPDIR": "scratch "})

        assert options.build_temp_dir == Path("scratch "), (
            f"expected the trailing space to survive but got {options.build_temp_dir!r}"
        )
        assert Path("scratch ") in options.temp_dirs, (
            f"expected the directory list to keep the value but got "
            f"{options.temp_dirs!r}"
        )

    def test_zero_threshold_does_not_resolve_temporary_directories(self) -> None:
        """A disabled pre-check performs no temporary-directory probing."""
        with mock.patch.object(hook, "resolve_temp_dirs") as resolve:
            _base, options = hook.parse_env(environ={"POST_TURN_MIN_FREE_MB": "0"})

        resolve.assert_not_called()
        assert options.temp_dirs == (), (
            f"expected no temporary candidates but got {options.temp_dirs!r}"
        )

    def test_a_one_mebibyte_threshold_still_resolves_temporary_directories(
        self,
    ) -> None:
        """Only zero disables the probe; the smallest positive floor keeps it.

        A ``> 1`` comparison would treat a one-mebibyte floor as disabled,
        silently skipping the volume check the caller asked for.
        """
        _base, options = hook.parse_env(
            environ={
                "POST_TURN_MIN_FREE_MB": "1",
                "CLAUDE_CODE_TMPDIR": "/claude/tmp",
            }
        )

        assert options.min_free_mb == 1, (
            f"expected the one-mebibyte floor but got {options.min_free_mb!r}"
        )
        assert options.temp_dirs == (Path("/claude/tmp"),), (
            f"expected the temporary candidates but got {options.temp_dirs!r}"
        )

    def test_config_can_be_passed_positionally_or_by_keyword(self) -> None:
        """Both supported config call forms retain the supplied Config."""
        config = Config(gate_pr_rebase=False)

        _base, positional = hook.parse_env(config, environ={})
        _base, keyword = hook.parse_env(config=config, environ={})

        assert positional.config == config, (
            f"expected positional config {config!r} but got {positional.config!r}"
        )
        assert keyword.config == config, (
            f"expected keyword config {config!r} but got {keyword.config!r}"
        )


class TestParseCliArgs:
    """Tests for command-line option parsing."""

    def test_defaults_to_no_config_override(self) -> None:
        """Check no --config flag leaves the config override unset."""
        options = hook.parse_cli_args([])
        assert isinstance(options, hook.CliOptions)
        assert options.config is None

    def test_config_override_path(self, tmp_path: Path) -> None:
        """Check --config stores the given path as the config override."""
        config_path = tmp_path / "config.toml"
        options = hook.parse_cli_args(["--config", str(config_path)])
        assert isinstance(options, hook.CliOptions)
        assert options.config == config_path

    @pytest.mark.parametrize(
        "argv",
        [["--unknown"], ["--config"]],
        ids=["unknown-option", "missing-option-value"],
    )
    def test_invalid_arguments_return_a_config_error_without_output(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bad command line is reported, not printed, and never exits.

        Cyclopts can print its own error and exit the process; the hook parses
        with both behaviours disabled so it can answer with a hook payload
        instead. Asserting the streams are empty is what pins those flags.
        """
        result = hook.parse_cli_args(argv)
        captured = capsys.readouterr()

        assert isinstance(result, hook.ConfigError), (
            f"expected a ConfigError but got {result!r}"
        )
        assert str(result).startswith("Invalid command line: "), (
            f"expected the stable error prefix but got {str(result)!r}"
        )
        assert captured.out == "", f"Cyclopts wrote to stdout: {captured.out!r}"
        assert captured.err == "", f"Cyclopts wrote to stderr: {captured.err!r}"


class TestBaseRefFromEnv:
    """Tests for the base-ref helper used by the decision log."""

    def test_defaults_to_origin_main(self) -> None:
        """An empty snapshot uses the documented default base ref."""
        assert hook._base_ref_from_env({}) == "origin/main"

    def test_reads_the_configured_ref(self) -> None:
        """The snapshot's value wins over the default."""
        base_ref = hook._base_ref_from_env({"POST_TURN_BASE_REF": "upstream/release"})

        assert base_ref == "upstream/release", (
            f"expected the configured ref but got {base_ref!r}"
        )


class TestLoadRuntimeConfig:
    """Tests for repository discovery and snapshot forwarding."""

    def test_it_discovers_the_repository_from_the_start_directory(
        self, tmp_path: Path
    ) -> None:
        """The start directory, not the process cwd, seeds discovery."""
        with mock.patch.object(
            hook,
            "repo_root",
            return_value=(None, HookError("repo_root", "not a git repository")),
        ) as repo_root:
            result = hook.load_runtime_config(tmp_path, environ={}, home=tmp_path)

        assert result == hook.CONFIG_NOT_LOADED, (
            f"expected the not-loaded marker but got {result!r}"
        )
        repo_root.assert_called_once_with(tmp_path)

    def test_it_forwards_the_captured_snapshot_to_the_loader(
        self, tmp_path: Path
    ) -> None:
        """The override and the startup snapshot reach load_config unchanged."""
        repository = tmp_path / "repo"
        override = tmp_path / "override.toml"
        environ = {"XDG_CONFIG_HOME": str(tmp_path / "captured")}
        home = tmp_path / "home"
        with (
            mock.patch.object(hook, "repo_root", return_value=(repository, None)),
            mock.patch.object(hook, "load_config", return_value=Config()) as load,
        ):
            result = hook.load_runtime_config(
                tmp_path, override=override, environ=environ, home=home
            )

        assert isinstance(result, Config), f"expected a Config but got {result!r}"
        load.assert_called_once_with(
            repository, override=override, environ=environ, home=home
        )


# ---------------------------------------------------------------------------
# run_stop_checks - compush integration

# ---------------------------------------------------------------------------


class TestMain:
    """End-to-end tests for main()."""

    def test_exits_zero_outside_repo(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """main() returns 0 with empty stdout when CWD is not a git repo."""
        _chdir_with_package_stub(monkeypatch, tmp_path)
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO("")),
            mock.patch("shutil.which", return_value="/usr/bin/git"),
            # ``load_runtime_config`` calls the ``repo_root`` that ``hook``
            # imported, and the pipeline reaches Git through the preparation
            # adapter, so both bindings are stubbed. Neither path may start a
            # real Git process for a directory that is not a repository.
            mock.patch.object(
                hook,
                "repo_root",
                return_value=(None, HookError("repo_root", "not a git repository")),
            ),
            mock.patch.object(
                preparation_git_mod.git,
                "repo_root",
                return_value=(None, HookError("repo_root", "not a git repository")),
            ),
        ):
            rc = hook.main()
        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert capsys.readouterr().out == "", "expected no output outside repo"

    def test_exits_zero_no_stdin(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """main() returns 0 with empty stdout when stdin is empty."""
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "nonexistent"))
        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO("")),
            mock.patch("shutil.which", return_value="/usr/bin/git"),
            # Both repository-root bindings are stubbed, as above: a typed
            # error keeps the missing-repository answer a decision rather than
            # a real Git probe.
            mock.patch.object(
                hook,
                "repo_root",
                return_value=(None, HookError("repo_root", "not a git repository")),
            ),
            mock.patch.object(
                preparation_git_mod.git,
                "repo_root",
                return_value=(None, HookError("repo_root", "not a git repository")),
            ),
        ):
            rc = hook.main()
        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert capsys.readouterr().out == "", "expected no output with no stdin"

    def test_loads_repo_local_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Check main loads the repo-local config into the stop-check options."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".post-turn-quality.toml").write_text("gate_pr_rebase = false\n")
        _chdir_with_package_stub(monkeypatch, repo)
        captured: dict[str, object] = {}

        def fake_run_stop_checks(
            start_cwd: Path,
            base_ref: str,
            options: object,
            upstream_source_for: object,
            **_kwargs: object,
        ) -> int:
            """Record the call arguments and report success."""
            captured["start_cwd"] = start_cwd
            captured["base_ref"] = base_ref
            captured["options"] = options
            captured["upstream_source_for"] = upstream_source_for
            return 0

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO("")),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == 0
        options = captured["options"]
        assert isinstance(options, StopCheckOptions)
        assert options.config.gate_pr_rebase is False

    def test_config_cli_override_wins_over_repo_local(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Check a --config override takes precedence over the repo-local config."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".post-turn-quality.toml").write_text("gate_pr_rebase = false\n")
        override = tmp_path / "override.toml"
        override.write_text("gate_pr_rebase = true\n")
        _chdir_with_package_stub(monkeypatch, repo)
        captured: dict[str, object] = {}

        def fake_run_stop_checks(
            start_cwd: Path,
            base_ref: str,
            options: object,
            upstream_source_for: object,
            **_kwargs: object,
        ) -> int:
            """Record the call arguments and report success."""
            captured["start_cwd"] = start_cwd
            captured["base_ref"] = base_ref
            captured["options"] = options
            captured["upstream_source_for"] = upstream_source_for
            return 0

        with (
            mock.patch(
                "sys.argv", ["post-turn-quality-stop-hook", "--config", str(override)]
            ),
            mock.patch("sys.stdin", io.StringIO("")),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == 0
        options = captured["options"]
        assert isinstance(options, StopCheckOptions)
        assert options.config.gate_pr_rebase is True

    def test_invalid_cli_blocks_with_zero_exit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Check an invalid CLI argument prints an error and exits zero.

        The output names the invalid command line, and the stop checks are not
        run. The block is still recorded through the decision-log run, so its
        ``finish`` record says ``block`` even though standard input is never
        read.
        """
        _chdir_with_package_stub(monkeypatch, tmp_path)
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        monkeypatch.delenv("POST_TURN_BASE_REF", raising=False)
        state_home = tmp_path / "xdg-state"
        stdin = mock.Mock(wraps=io.StringIO("{}"))
        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook", "--unknown"]),
            mock.patch("sys.stdin", stdin),
            # The breaker probes the state directory for safety, which asks
            # Git for the repository root. Disabling the store isolates the
            # early path's own claim: it performs no repository discovery.
            mock.patch.object(hook, "_breaker_store", return_value=None),
            mock.patch.object(hook, "repo_root") as repo_root,
            mock.patch.object(hook, "load_runtime_config") as load_config,
            mock.patch.object(hook, "run_stop_checks") as mock_run,
        ):
            rc = hook.main()

        captured = capsys.readouterr()
        lines = captured.out.splitlines()
        assert rc == 0
        assert len(lines) == 1, f"expected one JSON line but got {captured.out!r}"
        payload = json.loads(lines[0])
        assert set(payload) == {"decision", "reason"}, (
            f"the payload keys must be exactly decision and reason, got {payload!r}"
        )
        assert payload["decision"] == "block"
        assert payload["reason"].startswith("Invalid command line: "), (
            f"expected the stable error prefix but got {payload['reason']!r}"
        )
        assert captured.out == json.dumps(payload) + "\n", (
            f"expected one newline-terminated JSON document but got {captured.out!r}"
        )
        assert captured.err == "", (
            f"the invalid command line must not print usage errors: {captured.err!r}"
        )
        mock_run.assert_not_called()
        repo_root.assert_not_called()
        load_config.assert_not_called()
        assert not stdin.read.called, "the payload must not be read on this path"
        # The shared helper fails unless the run wrote exactly one finish
        # record, so a regression that appends both a block and an allow for
        # this run cannot pass this assertion.
        records = _read_records(state_home)
        finish = _finish_record(records)
        assert finish["decision"] == "block", (
            "the early block must still be recorded as a block decision"
        )
        assert finish["exit_code"] == 0
        assert finish["block_reason"] == "invalid command line or configuration"
        start = next(record for record in records if record["record_type"] == "start")
        assert start["start_dir"] == str(tmp_path), (
            f"expected the fallback start directory but got {start['start_dir']!r}"
        )
        assert start["base_ref"] == "origin/main", (
            f"expected the default base ref but got {start['base_ref']!r}"
        )

    def test_invalid_configuration_blocks_with_the_exact_payload(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A rejected configuration prints the blocking payload and exits zero.

        The message names the offending field exactly, nothing is written to
        standard error, and the pipeline is never entered.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".post-turn-quality.toml").write_text(
            'gate_quality_checks = "yes"\n', encoding="utf-8"
        )
        _chdir_with_package_stub(monkeypatch, repo)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO(json.dumps({"cwd": str(repo)}))),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            mock.patch.object(hook, "run_stop_checks") as run_stop_checks,
        ):
            rc = hook.main()

        captured = capsys.readouterr()
        lines = captured.out.splitlines()
        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert len(lines) == 1, f"expected one JSON line but got {captured.out!r}"
        payload = json.loads(lines[0])
        assert set(payload) == {"decision", "reason"}, (
            f"the payload keys must be exactly decision and reason, got {payload!r}"
        )
        assert payload["decision"] == "block"
        assert payload["reason"] == (
            "Invalid configuration value for gate_quality_checks"
        ), f"expected the exact field error but got {payload['reason']!r}"
        expected_output = (
            json.dumps({
                "decision": "block",
                "reason": "Invalid configuration value for gate_quality_checks",
            })
            + "\n"
        )
        assert captured.out == expected_output, (
            f"expected the fixed newline-terminated JSON document, got {captured.out!r}"
        )
        assert captured.err == "", (
            f"the configuration error must not print to stderr: {captured.err!r}"
        )
        run_stop_checks.assert_not_called()
        finish = _finish_record(_read_records(tmp_path / "xdg-state"))
        assert finish["decision"] == "block", (
            "the configuration error must still be recorded as a block"
        )
        assert finish["block_reason"] == "invalid command line or configuration", (
            f"expected the fixed log reason but got {finish['block_reason']!r}"
        )

    def test_main_threads_the_base_ref_and_returns_the_pipeline_code(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The populated environment supplies the base ref and the exit code.

        The pipeline's own return value must survive the breaker and the
        decision log; replacing it with a constant would hide a real failure.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        monkeypatch.setenv("POST_TURN_BASE_REF", "upstream/release")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        captured: dict[str, object] = {}

        def fake_run_stop_checks(
            start_cwd: Path,
            base_ref: str,
            options: object,
            upstream_source_for: object,
            **_kwargs: object,
        ) -> int:
            """Record the resolved arguments and report a failing gate."""
            captured["start_cwd"] = start_cwd
            captured["base_ref"] = base_ref
            captured["options"] = options
            captured["upstream_source_for"] = upstream_source_for
            return 17

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO(json.dumps({"cwd": str(repo)}))),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == PIPELINE_EXIT_CODE, (
            f"expected the pipeline's exit code but got {rc!r}"
        )
        assert captured["start_cwd"] == repo, (
            f"expected the payload cwd {repo!r} but got {captured['start_cwd']!r}"
        )
        assert captured["base_ref"] == "upstream/release", (
            f"expected upstream/release but got {captured['base_ref']!r}"
        )
        assert isinstance(captured["options"], StopCheckOptions), (
            f"expected StopCheckOptions but got {captured['options']!r}"
        )
        records = _read_records(tmp_path / "xdg-state")
        stages = [
            record["stage"]
            for record in records
            if record.get("event") == "stage_start"
        ]
        assert stages == ["input", "configuration"], (
            f"expected the documented stage names but got {stages!r}"
        )
        start = next(record for record in records if record["record_type"] == "start")
        assert start["start_dir"] == str(Path.cwd()), (
            "the log opens before the payload is read, so it must name the"
            f" snapshot's directory, not the payload's, got {start['start_dir']!r}"
        )
        assert start["base_ref"] == "upstream/release", (
            f"expected the configured base ref in the log but got {start['base_ref']!r}"
        )

    def test_the_supplied_clock_measures_the_start_and_the_finish(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An injected clock times both ends of the run.

        ``main`` reads its start timestamp from the supplied clock. The log
        must finish on that same clock: measuring the finish with the system
        clock instead would subtract the injected reading from an unrelated
        one, so the recorded duration would describe neither.
        """
        _chdir_with_package_stub(monkeypatch, tmp_path)
        clock = _JumpingClock(start=10.0, elapsed=2.0)

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook"]),
            mock.patch("sys.stdin", io.StringIO("{}")),
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "run_stop_checks", return_value=0),
            mock.patch.object(hook, "load_runtime_config", return_value=Config()),
        ):
            rc = hook.main(clock=clock)

        assert rc == 0
        finish = _finish_record(_read_records(tmp_path / "xdg-state"))
        expected_duration_ms = 2000
        assert finish["duration_ms"] == expected_duration_ms, (
            "the injected clock advances two seconds between the start and the"
            " finish, so the duration must be 2000 ms, got "
            f"{finish['duration_ms']!r}"
        )

    def test_the_early_cli_block_uses_the_supplied_clock(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The invalid-command-line path times its log entry on the same clock.

        The early path returns before the normal lifecycle, so a clock dropped
        from its log run would make the recorded duration describe the system
        clock instead of the injected reading.
        """
        _chdir_with_package_stub(monkeypatch, tmp_path)
        clock = _JumpingClock(start=10.0, elapsed=3.0)

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook", "--unknown"]),
            mock.patch("sys.stdin", io.StringIO("{}")),
            mock.patch.object(hook, "run_stop_checks"),
        ):
            rc = hook.main(clock=clock)

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        finish = _finish_record(_read_records(tmp_path / "xdg-state"))
        expected_duration_ms = 3000
        assert finish["duration_ms"] == expected_duration_ms, (
            "the injected clock advances three seconds between the start and"
            f" the finish, so the duration must be 3000 ms, got "
            f"{finish['duration_ms']!r}"
        )

    def test_invalid_cli_prints_before_the_log_run_is_opened(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The invalid-argument payload does not wait on the log's Git queries.

        Opening the decision-log run can ask Git whether the daily file is
        tracked or ignored. The payload must already be printed by then, so a
        slow or failing Git query cannot delay or replace it.
        """
        _chdir_with_package_stub(monkeypatch, tmp_path)
        printed_before_open: list[str] = []

        @contextlib.contextmanager
        def _recording_run(**_kwargs: object) -> typ.Generator[object]:
            """Record what had been printed when the log run opened."""

            class _Run:
                """No-op lifecycle for this assertion."""

                recorder = None

                def mark_block(self, _reason: str | None) -> None:
                    """Record nothing."""

                def set_correlation(self, _fields: object) -> None:
                    """Record no correlation fields."""

                def finish(self, _exit_code: int) -> None:
                    """Deliver no terminal record."""

            printed_before_open.append(capsys.readouterr().out)
            yield _Run()

        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook", "--unknown"]),
            mock.patch.object(hook, "decision_log_run", side_effect=_recording_run),
        ):
            rc = hook.main()

        assert rc == 0
        assert printed_before_open, "the decision-log run must still be opened"
        assert "Invalid command line" in printed_before_open[0], (
            "the block payload must be printed before the log run opens"
        )

    def test_main_calls_parse_env_with_config_positionally(
        self, tmp_path: Path
    ) -> None:
        """Check main passes the loaded config as parse_env's first argument.

        The environment is supplied as the keyword ``environ``, from the one
        snapshot ``main`` read, so a value the process changes mid-run cannot
        split a single invocation's settings in two.
        """
        config = Config(gate_pr_rebase=False)
        options = StopCheckOptions(always_fetch=False, max_out=12000, config=config)
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=config),
            mock.patch.object(
                hook,
                "parse_env",
                return_value=("origin/main", options),
            ) as parse_env,
            mock.patch.object(
                hook, "run_stop_checks", return_value=0
            ) as run_stop_checks,
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        args, kwargs = parse_env.call_args
        assert args == (config,), (
            f"expected the config first positionally but got {args!r}"
        )
        assert kwargs["environ"] == os.environ, (
            "expected the process environment snapshot as the environ keyword"
        )
        run_stop_checks.assert_called_once_with(
            tmp_path,
            "origin/main",
            mock.ANY,
            mock.ANY,
            branch_gate_ports_for=mock.ANY,
            preparation_for=mock.ANY,
            repository_facts_source=mock.ANY,
            repository_operations_for=hook.GitRepositoryOperations,
            invocation=mock.ANY,
            warn=hook.warn,
        )
        # The options handed on carry the captured home, so a quality launch
        # searches the tool directories of the home the invocation read.
        passed_options = run_stop_checks.call_args.args[2]
        assert passed_options.config is config, (
            "the parsed options must keep the loaded configuration"
        )
        assert passed_options.environment_home == Path.home(), (
            "the captured home must reach the quality pipeline, got "
            f"{passed_options.environment_home!r}"
        )

    def test_main_loads_configuration_from_the_invocation_snapshot(
        self, tmp_path: Path
    ) -> None:
        """Configuration discovery uses the environment ``main`` captured once.

        The hook waits for standard input before it loads configuration, so a
        process environment that changes in that window must not select a
        different XDG directory than the decision log used.
        """
        snapshot = hook.ProcessSnapshot(
            environ={"XDG_CONFIG_HOME": str(tmp_path / "captured")},
            home=tmp_path / "home",
            cwd=tmp_path,
        )
        options = StopCheckOptions(always_fetch=False, max_out=12000)
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook.ProcessSnapshot, "read", return_value=snapshot),
            mock.patch.object(
                hook, "load_runtime_config", return_value=Config()
            ) as load_config,
            mock.patch.object(hook, "parse_env", return_value=("origin/main", options)),
            mock.patch.object(hook, "run_stop_checks", return_value=0),
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        _, kwargs = load_config.call_args
        assert kwargs["environ"] == snapshot.environ, (
            "configuration discovery must read the snapshot's environment"
        )
        assert kwargs["home"] == snapshot.home, (
            "configuration discovery must read the snapshot's home"
        )
        assert kwargs["override"] is None, "no --config was supplied"

    def test_main_passes_the_git_repository_operations_factory(
        self, tmp_path: Path
    ) -> None:
        """Check main binds the production repository-operations factory."""
        config = Config(gate_pr_rebase=False)
        captured: dict[str, object] = {}

        def fake_run_stop_checks(
            _start_cwd: Path,
            _base_ref: str,
            _options: object,
            _upstream_source_for: object,
            **kwargs: object,
        ) -> int:
            """Record the keyword adapters main bound."""
            captured.update(kwargs)
            return 0

        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=config),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        factory = captured["repository_operations_for"]
        assert factory is GitRepositoryOperations, (
            "main must bind the Git repository-operations factory, but bound "
            f"{factory!r}"
        )
        operations = GitRepositoryOperations(tmp_path)
        assert operations.repo == tmp_path, (
            "the factory must produce operations bound to the resolved root,"
            f" but got {operations.repo!r}"
        )

    def test_main_resolves_the_fallback_from_the_snapshot(self, tmp_path: Path) -> None:
        """The payload-free start directory comes from the snapshot's working directory.

        ``main`` must not read ``Path.cwd`` a second time after the composition
        edge snapshotted it, so the fallback the payload-free run uses is the
        snapshot's own value.
        """
        snapshot_cwd = tmp_path / "snapshot-cwd"
        process = hook.ProcessSnapshot(environ={}, home=tmp_path, cwd=snapshot_cwd)
        captured: dict[str, object] = {}

        class _NullRun:
            """A no-op lifecycle for the duration of the assertion."""

            recorder = None

            def stage(self, _name: str) -> object:
                """Record no stage and do nothing."""
                return contextlib.nullcontext()

            def set_correlation(self, _fields: object) -> None:
                """Record no correlation fields."""

            def apply_config(self, _config: object) -> None:
                """Apply no configuration to the lifecycle."""

            def finish(self, _exit_code: int) -> None:
                """Deliver no terminal record."""

            def mark_block(self, _reason: str) -> None:
                """Mark no block decision."""

        def fake_run_stop_checks(
            start_cwd: Path,
            _base_ref: str,
            _options: object,
            _upstream_source_for: object,
            **_kwargs: object,
        ) -> int:
            """Record the start directory the pipeline received."""
            captured["start_cwd"] = start_cwd
            return 0

        with (
            mock.patch.object(hook.ProcessSnapshot, "read", return_value=process),
            mock.patch.object(
                hook,
                "decision_log_run",
                return_value=contextlib.nullcontext(_NullRun()),
            ),
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "load_runtime_config", return_value=Config()),
            mock.patch.object(
                hook,
                "parse_env",
                return_value=(
                    "origin/main",
                    StopCheckOptions(always_fetch=False, max_out=12000),
                ),
            ),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert captured["start_cwd"] == snapshot_cwd, (
            "the payload-free fallback must come from the snapshot,"
            f" but got {captured['start_cwd']!r}"
        )

    def test_main_reads_the_process_environment_once(self, tmp_path: Path) -> None:
        """Check main snapshots the environment once and shares it.

        The review of the decision-log branch asked that the base ref come from
        the same snapshot the rest of the invocation reads, so a value the
        process changes mid-run cannot split one run's settings in two. This
        replaces the process environment with one whose ``POST_TURN_BASE_REF``
        differs from the ambient value, and asserts both the base ref the log
        received and the mapping ``parse_env`` was given come from that one
        snapshot.
        """
        snapshot_environ = {"POST_TURN_BASE_REF": "origin/snapshot"}
        process = hook.ProcessSnapshot(
            environ=snapshot_environ, home=tmp_path, cwd=tmp_path
        )
        captured: dict[str, object] = {}

        class _NullRun:
            """A no-op lifecycle for the duration of the assertion."""

            recorder = None

            def stage(self, _name: str) -> object:
                """Record no stage and do nothing."""
                return contextlib.nullcontext()

            def set_correlation(self, _fields: object) -> None:
                """Record no correlation fields."""

            def apply_config(self, _config: object) -> None:
                """Apply no configuration to the lifecycle."""

            def finish(self, _exit_code: int) -> None:
                """Deliver no terminal record."""

            def mark_block(self, _reason: str) -> None:
                """Mark no block decision."""

        @contextlib.contextmanager
        def _capture_log_run(**kwargs: object) -> typ.Generator[_NullRun]:
            """Record the base ref the log lifecycle was given."""
            captured["base_ref"] = kwargs["base_ref"]
            captured["process"] = kwargs["process"]
            yield _NullRun()

        with (
            mock.patch.object(
                hook.ProcessSnapshot, "read", return_value=process
            ) as snapshot,
            mock.patch.object(hook, "decision_log_run", side_effect=_capture_log_run),
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=Config()),
            mock.patch.object(
                hook,
                "parse_env",
                return_value=(
                    "origin/snapshot",
                    StopCheckOptions(always_fetch=False, max_out=12000),
                ),
            ) as parse_env,
            mock.patch.object(hook, "run_stop_checks", return_value=0),
        ):
            hook.main()

        snapshot.assert_called_once_with()
        assert captured["base_ref"] == "origin/snapshot", (
            f"expected the snapshot's base ref but got {captured['base_ref']!r}"
        )
        assert captured["process"] is process, (
            "the one snapshot must be shared with the log lifecycle"
        )
        _args, kwargs = parse_env.call_args
        assert kwargs["environ"] is snapshot_environ, (
            "parse_env must read the snapshot, not the live process environment"
        )

    def test_main_passes_environment_derived_settings(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Check main forwards options derived from the process environment."""
        monkeypatch.setenv("POST_TURN_BASE_REF", "origin/trunk")
        monkeypatch.setenv("POST_TURN_ALWAYS_FETCH", "1")
        monkeypatch.setenv("POST_TURN_MAX_OUTPUT_CHARS", "500")
        monkeypatch.setenv("POST_TURN_BUILD_DRIVER", "netsuke")
        monkeypatch.setenv("POST_TURN_NETSUKE_BIN", "/opt/bin/netsuke")
        monkeypatch.setenv("POST_TURN_MAKE_BIN", "/opt/bin/make")
        config = Config(gate_pr_rebase=False)
        captured: dict[str, object] = {}

        def fake_run_stop_checks(
            start_cwd: Path,
            base_ref: str,
            options: object,
            upstream_source_for: object,
            **_kwargs: object,
        ) -> int:
            """Record the call arguments and report success."""
            captured["start_cwd"] = start_cwd
            captured["base_ref"] = base_ref
            captured["options"] = options
            return 0

        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=config),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=fake_run_stop_checks
            ),
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert captured["start_cwd"] == tmp_path, (
            f"expected start_cwd {tmp_path!r} but got {captured['start_cwd']!r}"
        )
        assert captured["base_ref"] == "origin/trunk", (
            f"expected origin/trunk but got {captured['base_ref']!r}"
        )
        options = captured["options"]
        assert isinstance(options, StopCheckOptions), (
            f"expected StopCheckOptions but got {options!r}"
        )
        assert options.always_fetch is True, (
            f"expected always_fetch True but got {options.always_fetch!r}"
        )
        assert options.max_out == OVERRIDDEN_MAX_OUT, (
            f"expected max_out {OVERRIDDEN_MAX_OUT} but got {options.max_out!r}"
        )
        assert options.build_driver == "netsuke", (
            f"expected build_driver 'netsuke' but got {options.build_driver!r}"
        )
        assert options.netsuke_bin == "/opt/bin/netsuke", (
            f"expected netsuke_bin '/opt/bin/netsuke' but got {options.netsuke_bin!r}"
        )
        assert options.make_bin == "/opt/bin/make", (
            f"expected make_bin '/opt/bin/make' but got {options.make_bin!r}"
        )
        assert options.config == config, (
            f"expected the loaded config but got {options.config!r}"
        )

    def test_low_temporary_space_allows_the_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A full temporary volume skips the gates and prints a notice."""
        repo = tmp_path / "repo"
        repo.mkdir()
        full_temp = tmp_path / "full-temp"
        full_temp.mkdir()
        # Set every knob the case depends on: an ambient POST_TURN_MIN_FREE_MB
        # of 0, or an ambient TMPDIR on another volume, would change the path.
        monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(full_temp))
        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.setenv("POST_TURN_MIN_FREE_MB", "100")

        def disk_usage(path: Path) -> object:
            """Report an empty volume for the temporary directory only."""
            free = 0 if path == full_temp else 1024**4
            return type("Usage", (), {"total": free, "used": 0, "free": free})()

        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=repo),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            # The pipeline reaches Git through the preparation adapter, so the
            # executable probe and the root query are the adapter's bindings
            # rather than module attributes on ``pipeline``.
            mock.patch.object(
                preparation_git_mod, "is_executable_available", return_value=True
            ),
            mock.patch.object(
                preparation_git_mod.git, "repo_root", return_value=(repo, None)
            ),
            mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),
        ):
            rc = hook.main()

        captured = capsys.readouterr()
        assert rc == 0, f"expected exit 0 but got {rc!r}"
        assert captured.out == "", "expected no blocking payload on stdout"
        assert "quality gates skipped" in captured.err, (
            f"expected the skip notice on stderr but got {captured.err!r}"
        )
        assert str(full_temp) in captured.err, (
            f"expected the filled volume in the notice but got {captured.err!r}"
        )


class TestOutputAdapterEmission:
    """Both orchestration-level blocks go through the shared emitter.

    The payload shape is declared once in ``output``. These tests patch the
    adapter and prove the config-error and early CLI paths reach it rather
    than assembling JSON in ``hook``.
    """

    def test_the_config_error_uses_the_shared_emitter(self, tmp_path: Path) -> None:
        """A configuration failure is emitted through the output adapter."""
        error = hook.ConfigError("could not read the configuration")
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=error),
            mock.patch.object(hook, "emit_blocking_decision") as emit,
            mock.patch.object(hook, "run_stop_checks") as run_stop_checks,
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        emit.assert_called_once()
        decision = emit.call_args.args[0]
        assert decision.reason == str(error), (
            f"expected the configuration error but got {decision.reason!r}"
        )
        run_stop_checks.assert_not_called()

    def test_the_early_cli_block_uses_the_shared_emitter(self) -> None:
        """An invalid command line is emitted through the output adapter."""
        error = hook.ConfigError("Invalid command line: --unknown")

        class _NullRun:
            """A no-op lifecycle for the duration of the assertion."""

            def mark_block(self, _reason: str) -> None:
                """Record nothing."""

            def set_correlation(self, _fields: object) -> None:
                """Record no correlation fields."""

            def finish(self, _exit_code: int) -> None:
                """Deliver no terminal record."""

        with (
            mock.patch.object(hook, "parse_cli_args", return_value=error),
            mock.patch.object(hook, "emit_blocking_decision") as emit,
            mock.patch.object(
                hook,
                "decision_log_run",
                return_value=contextlib.nullcontext(_NullRun()),
            ),
        ):
            rc = hook.main()

        assert rc == 0, f"expected exit 0 but got {rc!r}"
        emit.assert_called_once()
        decision = emit.call_args.args[0]
        assert decision.reason == str(error), (
            f"expected the command-line error but got {decision.reason!r}"
        )
        assert emit.call_args.kwargs["flush"] is True
