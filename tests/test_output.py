"""Tests for the sole hook-output serializer and writer."""

from __future__ import annotations

import dataclasses
import io
import json

import pytest

from post_turn_quality_stop_hook import output as output_mod
from post_turn_quality_stop_hook.state import BlockingDecision


class TestBlockingDecision:
    """Tests for the transport-free decision value."""

    def test_defaults_to_the_block_protocol_value(self) -> None:
        """The decision defaults to ``block``."""
        decision = BlockingDecision(reason="stop")

        assert decision.decision == "block", (
            f"expected the block protocol value but got {decision.decision!r}"
        )

    def test_is_immutable(self) -> None:
        """A decision cannot be changed after construction."""
        decision = BlockingDecision(reason="stop")

        field_name = "reason"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(decision, field_name, "changed")


class TestSerializeBlockingDecision:
    """Tests for the JSON shape."""

    def test_serializes_one_document_in_key_order(self) -> None:
        """The serialized payload has exactly decision then reason."""
        document = output_mod.serialize_blocking_decision(
            BlockingDecision(reason="stop now")
        )

        assert document == '{"decision": "block", "reason": "stop now"}', (
            f"expected the ordered two-key document but got {document!r}"
        )


class TestEmitBlockingDecision:
    """Tests for stdout selection, framing and the return value."""

    def test_emits_to_stdout_with_one_trailing_newline(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The default stream is ``sys.stdout`` and ends with one newline."""
        rc = output_mod.emit_blocking_decision(BlockingDecision(reason="stop now"))

        out = capsys.readouterr().out
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert out == '{"decision": "block", "reason": "stop now"}\n', (
            f"expected one JSON document and a newline but got {out!r}"
        )

    def test_the_reason_is_preserved_verbatim(self) -> None:
        """Serialization adds no prefix or escaping beyond JSON encoding."""
        reason = "first line\nsecond line"

        document = output_mod.serialize_blocking_decision(
            BlockingDecision(reason=reason)
        )

        assert json.loads(document)["reason"] == reason, (
            f"expected the reason verbatim but got {document!r}"
        )

    def test_writes_to_a_supplied_stream(self) -> None:
        """A caller can capture output without touching ``sys.stdout``."""
        stream = io.StringIO()

        rc = output_mod.emit_blocking_decision(
            BlockingDecision(reason="captured"), stream=stream
        )

        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert json.loads(stream.getvalue()) == {
            "decision": "block",
            "reason": "captured",
        }, f"unexpected stream contents: {stream.getvalue()!r}"
