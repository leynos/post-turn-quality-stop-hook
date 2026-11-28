"""Exercise CLI entry point: env parsing, main(), cwd resolution."""

from __future__ import annotations

import io
from pathlib import Path
from unittest import mock

import pytest

from post_turn_quality_stop_hook import disk_probe as probe_mod
from post_turn_quality_stop_hook import hook
from post_turn_quality_stop_hook import pipeline as pipeline_mod
from post_turn_quality_stop_hook.config import DEFAULT_MIN_FREE_MB, Config
from post_turn_quality_stop_hook.errors import HookError
from post_turn_quality_stop_hook.state import StopCheckOptions

# Default output cap from the hook's environment parsing, and the smaller cap
# used to prove that an override is read from the supplied mapping.
DEFAULT_MAX_OUT = 12000
OVERRIDDEN_MAX_OUT = 500
# Threshold used to prove that the free-space floor is read from the mapping.
OVERRIDDEN_MIN_FREE_MB = 250

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _chdir_with_package_stub(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Change directory to ``target``, creating a stand-in package dir.

    mutmut's trampoline resolves the configured ``source_paths`` relative
    to the current working directory with ``strict=True``, so mutation
    runs crash in any test that changes directory to a location without a
    ``post_turn_quality_stop_hook`` entry. The empty stand-in directory
    keeps that resolution valid without affecting the behaviour under
    test.
    """
    (target / "post_turn_quality_stop_hook").mkdir(exist_ok=True)
    monkeypatch.chdir(target)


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


# ---------------------------------------------------------------------------
# resolve_start_cwd

# ---------------------------------------------------------------------------


class TestResolveStartCwd:
    """Tests for resolve_start_cwd()."""

    def test_cwd_from_hook_input(self, tmp_path: Path) -> None:
        """Check the cwd in the hook input is used as the start directory."""
        result = hook.resolve_start_cwd(hook.HookInput(cwd=str(tmp_path / "project")))
        assert result == tmp_path / "project", (
            f"expected {tmp_path / 'project'} but got {result!r}"
        )

    def test_claude_project_dir_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check CLAUDE_PROJECT_DIR is used when the hook input has no cwd."""
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "claude-project"))
        result = hook.resolve_start_cwd(hook.HookInput())
        assert result == tmp_path / "claude-project", (
            f"expected {tmp_path / 'claude-project'} but got {result!r}"
        )

    def test_falls_back_to_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check the process working directory is used when nothing else is set."""
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        _chdir_with_package_stub(monkeypatch, tmp_path)
        result = hook.resolve_start_cwd(hook.HookInput())
        assert result == tmp_path, f"expected {tmp_path} but got {result!r}"

    def test_empty_cwd_falls_back_to_project_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check an empty hook cwd defers to project_dir over the environment."""
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "env-project"))
        result = hook.resolve_start_cwd(
            hook.HookInput(cwd="", project_dir=str(tmp_path / "project-dir"))
        )
        assert result == tmp_path / "project-dir", (
            f"expected {tmp_path / 'project-dir'} but got {result!r}"
        )


# ---------------------------------------------------------------------------
# parse_env legacy compush env

# ---------------------------------------------------------------------------


class TestParseEnvLegacyCompush:
    """Tests that the legacy compush env no longer drives options."""

    def test_compush_env_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Check POST_TURN_COMPUSH no longer enables the compush option."""
        monkeypatch.setenv("POST_TURN_COMPUSH", "1")
        _base, options = hook.parse_env()
        assert options.compush is False

    def test_compush_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Check the compush option stays disabled when POST_TURN_COMPUSH is unset."""
        monkeypatch.delenv("POST_TURN_COMPUSH", raising=False)
        _base, options = hook.parse_env()
        assert options.compush is False


class TestParseEnvBuildDriver:
    """Tests for build-driver environment parsing."""

    def test_build_driver_defaults_to_auto(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check the build driver defaults to auto when its variable is unset."""
        monkeypatch.delenv("POST_TURN_BUILD_DRIVER", raising=False)
        _base, options = hook.parse_env()
        assert options.build_driver == "auto"

    def test_build_driver_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Check the build driver and tool binary paths come from the environment."""
        monkeypatch.setenv("POST_TURN_BUILD_DRIVER", "netsuke")
        monkeypatch.setenv("POST_TURN_NETSUKE_BIN", "/opt/bin/netsuke")
        monkeypatch.setenv("POST_TURN_MAKE_BIN", "/opt/bin/make")
        _base, options = hook.parse_env()
        assert options.build_driver == "netsuke"
        assert options.netsuke_bin == "/opt/bin/netsuke"
        assert options.make_bin == "/opt/bin/make"

    def test_config_defaults_when_not_passed(self) -> None:
        """Check parse_env uses a default Config when none is passed."""
        _base, options = hook.parse_env()
        assert options.config == Config()

    def test_config_can_be_passed(self) -> None:
        """Check parse_env keeps a Config passed by the caller."""
        config = Config(gate_pr_rebase=False)
        _base, options = hook.parse_env(config)
        assert options.config == config


class TestParseEnvInjection:
    """Tests for the injectable environment mapping."""

    @pytest.mark.parametrize("pass_none", [False, True], ids=["omitted", "none"])
    def test_absent_mapping_reads_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch, pass_none: bool
    ) -> None:
        """Omitting ``environ`` or passing ``None`` reads ``os.environ``."""
        monkeypatch.setenv("POST_TURN_BASE_REF", "origin/trunk")
        base_ref, _options = (
            hook.parse_env(environ=None) if pass_none else hook.parse_env()
        )
        assert base_ref == "origin/trunk", f"expected origin/trunk but got {base_ref!r}"

    def test_empty_mapping_uses_defaults(self) -> None:
        """An isolated empty mapping never observes the process environment."""
        base_ref, options = hook.parse_env(environ={})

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
        assert options.temp_dirs == (), (
            f"expected no temporary candidates for an isolated mapping but got "
            f"{options.temp_dirs!r}"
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

    def test_invalid_argument_returns_config_error(self) -> None:
        """Check an unknown argument yields a ConfigError rather than raising."""
        result = hook.parse_cli_args(["--unknown"])
        assert not isinstance(result, hook.CliOptions)
        assert "Invalid command line" in str(result)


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
            mock.patch.object(
                pipeline_mod,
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
            mock.patch.object(
                pipeline_mod, "repo_root", return_value=(None, "not a repo")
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
        run.
        """
        _chdir_with_package_stub(monkeypatch, tmp_path)
        with (
            mock.patch("sys.argv", ["post-turn-quality-stop-hook", "--unknown"]),
            mock.patch("sys.stdin", io.StringIO("")),
            mock.patch.object(hook, "run_stop_checks") as mock_run,
        ):
            rc = hook.main()

        payload = capsys.readouterr().out
        assert rc == 0
        assert "Invalid command line" in payload
        mock_run.assert_not_called()

    def test_main_calls_parse_env_with_config_positionally(
        self, tmp_path: Path
    ) -> None:
        """Check main passes the loaded config as parse_env's first argument."""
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
        parse_env.assert_called_once_with(config)
        run_stop_checks.assert_called_once_with(
            tmp_path, "origin/main", options, mock.ANY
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

        collect_git_facts = mock.Mock()
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=repo),
            mock.patch.object(hook, "repo_root", return_value=(repo, None)),
            mock.patch.object(probe_mod.shutil, "disk_usage", disk_usage),
            mock.patch.object(
                pipeline_mod, "_is_executable_available", return_value=True
            ),
            mock.patch.object(pipeline_mod, "repo_root", return_value=(repo, None)),
            mock.patch.object(pipeline_mod, "collect_git_facts", collect_git_facts),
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
        collect_git_facts.assert_not_called()


class TestMainFailureLimit:
    """main() wraps the stop checks in the consecutive-failure breaker."""

    @staticmethod
    def _block(*_args: object) -> int:
        """Emit a blocking decision as run_stop_checks would."""
        print('{"decision": "block", "reason": "broken"}')
        return 0

    def test_configured_limit_short_circuits_main(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The configured limit trips the breaker for the start directory."""
        config = Config(max_consecutive_failures=1)
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=config),
            mock.patch.object(
                hook, "run_stop_checks", side_effect=self._block
            ) as run_stop_checks,
        ):
            first = hook.main()
            first_out = capsys.readouterr().out
            second = hook.main()
            second_out = capsys.readouterr().out

        assert (first, second) == (0, 0)
        assert '"block"' in first_out
        assert "systemMessage" in second_out
        assert '"block"' not in second_out
        run_stop_checks.assert_called_once()

    def test_config_errors_count_towards_the_default_limit(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unloadable config cannot trap the agent in an endless loop."""
        error = hook.ConfigError("bad config")
        outputs: list[str] = []
        with (
            mock.patch.object(hook, "parse_cli_args", return_value=hook.CliOptions()),
            mock.patch.object(hook, "parse_hook_input", return_value=hook.HookInput()),
            mock.patch.object(hook, "resolve_start_cwd", return_value=tmp_path),
            mock.patch.object(hook, "load_runtime_config", return_value=error),
        ):
            for _ in range(Config().max_consecutive_failures + 1):
                hook.main()
                outputs.append(capsys.readouterr().out)

        assert all("bad config" in out for out in outputs[:-1])
        assert "systemMessage" in outputs[-1]
