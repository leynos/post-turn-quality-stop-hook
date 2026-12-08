"""Exercise the Makefile line and word parsing helpers directly."""

from __future__ import annotations

import pytest

from post_turn_quality_stop_hook import driver as driver_mod


class TestMakefileHelpers:
    """Direct tests for the Makefile line and word parsing helpers."""

    def test_a_trailing_continuation_is_emitted(self) -> None:
        """A final continued line is kept even without a terminating line."""
        result = driver_mod._logical_makefile_lines("tail \\")

        assert result == ["tail  "], f"expected the continued line but got {result!r}"

    def test_a_continuation_joins_the_indented_following_line(self) -> None:
        """The continuation strips the following line's indentation."""
        result = driver_mod._logical_makefile_lines("first \\\n   second")

        assert result == ["first  second"], (
            f"expected the joined logical line but got {result!r}"
        )

    def test_an_even_trailing_backslash_count_is_literal(self) -> None:
        """Two trailing backslashes are literal, so the line does not continue."""
        result = driver_mod._logical_makefile_lines("even \\\\\nnext")

        assert result == ["even \\\\", "next"], (
            f"expected two literal lines but got {result!r}"
        )

    def test_recipe_and_comment_lines_declare_no_targets(self) -> None:
        """Tabs mark recipes and hashes mark comments, so neither names targets."""
        recipe_targets = driver_mod._make_rule_target_names("\tfoo: bar")
        comment_targets = driver_mod._make_rule_target_names("# docs: build")

        assert recipe_targets == set(), (
            f"expected no recipe targets but got {recipe_targets!r}"
        )
        assert comment_targets == set(), (
            f"expected no comment targets but got {comment_targets!r}"
        )

    def test_an_indented_rule_line_keeps_its_target_words(self) -> None:
        """Indentation before a rule does not change its target words."""
        result = driver_mod._make_rule_target_names("  lint check-fmt: build")

        assert result == {"lint", "check-fmt"}, (
            f"expected both targets but got {result!r}"
        )

    def test_an_uppercase_target_survives_the_separator_scan(self) -> None:
        """A target name containing X is not mistaken for a comment or assignment."""
        line = "Xtarget: dep"

        result = driver_mod._make_rule_separator_index(line)

        assert result == line.index(":"), f"expected the rule colon but got {result!r}"

    def test_a_leading_assignment_operator_stops_the_scan(self) -> None:
        """A line beginning with an assignment operator has no rule colon."""
        result = driver_mod._make_rule_separator_index("= value: x")

        assert result is None, f"expected no separator but got {result!r}"

    @pytest.mark.parametrize(
        "assignment",
        ["VAR := value", "VAR ::= value"],
        ids=["simple", "immediate"],
    )
    def test_an_assignment_is_not_a_rule_separator(self, assignment: str) -> None:
        """Both assignment spellings contain a colon but declare no target."""
        targets = driver_mod._make_rule_target_names(assignment)

        assert targets == set(), (
            f"expected no targets for {assignment!r} but got {targets!r}"
        )

    @pytest.mark.parametrize(
        ("line", "index", "expected"),
        [
            ("$(x)", 0, True),
            ("${x}", 0, True),
            ("$", 0, False),
            ("$x", 0, False),
            ("$X(", 0, False),
            ("a(b", 0, False),
            ("x$(", 1, True),
            ("$(x", 0, True),
            ("$(", 0, True),
        ],
        ids=[
            "parenthesised",
            "braced",
            "bare-dollar",
            "dollar-letter",
            "dollar-uppercase",
            "non-dollar-open",
            "qualified-dollar",
            "unclosed-reference",
            "reference-at-end",
        ],
    )
    def test_reference_detection_requires_a_dollar_and_an_opener(
        self, line: str, index: int, *, expected: bool
    ) -> None:
        """Only ``$(`` and ``${`` begin a make reference."""
        detected = driver_mod._starts_make_reference(line, index)

        assert detected is expected, (
            f"expected {expected!r} at {index} in {line!r} but got {detected!r}"
        )

    def test_escaped_whitespace_stays_inside_one_target(self) -> None:
        """An escaped space does not split the target word."""
        result = driver_mod._split_make_target_words("target\\ with\\ spaces")

        assert result == {"target with spaces"}, (
            f"expected one escaped target but got {result!r}"
        )

    def test_a_leading_space_is_not_part_of_a_target(self) -> None:
        """A leading separator splits before any word, leaving no empty target."""
        targets = driver_mod._split_make_target_words(" leading")

        assert targets == {"leading"}, f"expected no empty target but got {targets!r}"

    def test_a_trailing_escape_is_kept_in_the_target(self) -> None:
        """A final backslash is literal because it escapes no character."""
        result = driver_mod._split_make_target_words("trailing\\")

        assert result == {"trailing\\"}, (
            f"expected the literal backslash but got {result!r}"
        )
