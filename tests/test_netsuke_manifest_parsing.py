"""Exercise the streaming Netsuke manifest parser directly."""

from __future__ import annotations

from post_turn_quality_stop_hook import driver as driver_mod


def _parse_manifest(text: str) -> set[str]:
    """Parse a manifest delivered in one call."""
    parser = driver_mod._NetsukeManifestParser()
    parser.feed(text)
    parser.finish()
    return parser.targets


class TestNetsukeManifestParsing:
    """Direct tests for the line-oriented Netsuke manifest parser."""

    def test_only_unindented_build_edges_contribute_targets(self) -> None:
        """Headers, indented edges and near-miss prefixes declare no targets."""
        manifest = "\n".join([
            "ninja_required_version = 1.11",
            "  build indented: phony",
            "builder: phony",
            "buildx: phony",
            "build",
            "build first: phony",
        ])

        targets = _parse_manifest(manifest)

        assert targets == {"first"}, (
            f"expected only the exact build edge but got {targets!r}"
        )

    def test_special_outputs_are_skipped_without_stopping_the_parse(self) -> None:
        """``$`` and ``|`` outputs are filtered while later edges stay visible."""
        manifest = "\n".join([
            "build first after-dollar: phony",
            "build $dollar after-pipe |pipe second: phony",
            "build last: phony",
        ])

        targets = _parse_manifest(manifest)

        assert targets == {
            "first",
            "after-dollar",
            "after-pipe",
            "second",
            "last",
        }, f"expected later edges to survive the filter but got {targets!r}"

    def test_an_overlong_output_token_is_discarded(self) -> None:
        """A token past the retention limit is dropped, not truncated and kept."""
        oversize = "x" * (driver_mod._NETSUKE_TARGET_LIMIT + 1)

        targets = _parse_manifest(f"build {oversize} lint: phony")

        assert targets == {"lint"}, (
            f"expected the overlong token to be dropped but got {len(targets)} targets"
        )
