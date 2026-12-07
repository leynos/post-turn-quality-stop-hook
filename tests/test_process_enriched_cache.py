"""Exercise the cached PATH enrichment."""

from __future__ import annotations

import os
import typing as typ

import pytest

from post_turn_quality_stop_hook import process as process_mod

if typ.TYPE_CHECKING:
    from pathlib import Path


class TestEnrichedPathCache:
    """The PATH enrichment is memoized on the inputs it depends on."""

    def test_repeated_calls_reuse_one_computation(self, tmp_path: Path) -> None:
        """The same PATH and home are enriched once, however often they are asked.

        Every subprocess the hook starts asks for this answer, so repeating the
        filesystem probes is the regression this cache exists to remove.
        """
        process_mod._cached_enriched_path.cache_clear()

        first = process_mod._enriched_path("/usr/bin", str(tmp_path))
        second = process_mod._enriched_path("/usr/bin", str(tmp_path))

        assert first == second
        info = process_mod._cached_enriched_path.cache_info()
        assert info.misses == 1, f"expected one computation, got {info!r}"
        assert info.hits == 1, f"expected the second call to hit, got {info!r}"

    def test_a_relative_home_is_probed_in_each_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative home names different directories under different cwds."""
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        (second / "home" / ".local" / "bin").mkdir(parents=True)
        # mutmut's stats trampoline resolves its source paths against the live
        # working directory, so each directory this test switches to needs a
        # stand-in package entry.
        (first / "post_turn_quality_stop_hook").mkdir()
        (second / "post_turn_quality_stop_hook").mkdir()

        monkeypatch.chdir(first)
        without_tool = process_mod._subprocess_env(
            environ={"HOME": "home", "PATH": "/usr/bin"}
        )
        monkeypatch.chdir(second)
        with_tool = process_mod._subprocess_env(
            environ={"HOME": "home", "PATH": "/usr/bin"}
        )

        tool = "home" + os.sep + ".local" + os.sep + "bin"
        assert tool not in without_tool["PATH"].split(os.pathsep), (
            "the first working directory has no tool directory"
        )
        assert tool in with_tool["PATH"].split(os.pathsep), (
            "a relative home must be probed in the new working directory"
        )

    def test_a_changed_input_is_computed_again(self, tmp_path: Path) -> None:
        """A different PATH or home must not reuse another environment's answer."""
        process_mod._cached_enriched_path.cache_clear()

        process_mod._enriched_path("/usr/bin", str(tmp_path))
        process_mod._enriched_path("/opt/bin", str(tmp_path))
        process_mod._enriched_path("/usr/bin", str(tmp_path / "other"))

        info = process_mod._cached_enriched_path.cache_info()
        expected_misses = 3
        assert info.misses == expected_misses, (
            f"each distinct input must compute once, got {info!r}"
        )

    def test_returned_environments_are_independent_copies(self, tmp_path: Path) -> None:
        """Caching the PATH string must not share the mutable environment dict.

        ``_subprocess_env`` returns a dictionary each caller may pop from or
        extend. Returning a cached dictionary would make one command's
        environment edits visible to the next.
        """
        environ = {"HOME": str(tmp_path), "PATH": "/usr/bin"}

        first = process_mod._subprocess_env(environ=environ)
        first["PATH"] = "/mutated"
        first["EXTRA"] = "1"

        second = process_mod._subprocess_env(environ=environ)

        assert second["PATH"] == process_mod._enriched_path(
            "/usr/bin", str(tmp_path)
        ), f"the cached PATH must be reintroduced, got {second['PATH']!r}"
        assert "EXTRA" not in second, (
            f"one caller's addition must not reach another, got {second!r}"
        )
        assert "EXTRA" not in environ, "the source mapping must stay untouched"
