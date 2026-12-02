"""Tests for the sole hook-output serializer and writer."""

from __future__ import annotations

import dataclasses
import io
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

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


class TestSerializationProperties:
    """Property tests for the blocking-document invariant."""

    @given(st.text())
    def test_any_reason_round_trips_in_key_order(self, reason: str) -> None:
        """Every reason serializes to the same ordered two-key document."""
        document = output_mod.serialize_blocking_decision(
            BlockingDecision(reason=reason)
        )

        payload = json.loads(document)
        assert payload == {"decision": "block", "reason": reason}, (
            f"expected the decision and reason but got {payload!r}"
        )
        assert list(payload) == ["decision", "reason"], (
            f"expected the key order to hold but got {list(payload)!r}"
        )

    @given(st.text())
    def test_any_reason_emits_one_newline_terminated_document(
        self, reason: str
    ) -> None:
        """Every reason reaches a supplied stream as exactly one line."""
        stream = io.StringIO()

        rc = output_mod.emit_blocking_decision(
            BlockingDecision(reason=reason), stream=stream
        )

        document = stream.getvalue()
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert document.endswith("\n"), f"expected a trailing newline: {document!r}"
        assert len(document.splitlines()) == 1, (
            f"expected one document line but got {document!r}"
        )
        assert json.loads(document) == {
            "decision": "block",
            "reason": reason,
        }, f"unexpected document contents: {document!r}"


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


class TestNonBlockingEmitters:
    """Tests for the system-message and operator-notice streams."""

    def test_system_message_uses_the_system_message_key(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A short-circuit message becomes one systemMessage document."""
        rc = output_mod.emit_system_message("checks paused")

        out = capsys.readouterr().out
        assert rc == 0, f"expected return 0 but got {rc!r}"
        assert out.endswith("\n"), f"expected a trailing newline: {out!r}"
        assert json.loads(out) == {"systemMessage": "checks paused"}, (
            f"unexpected system message: {out!r}"
        )

    def test_operator_notice_writes_only_to_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An operator notice never contaminates the hook's stdout contract."""
        output_mod.emit_operator_notice("quality gates skipped")

        captured = capsys.readouterr()
        assert captured.out == "", f"expected no stdout but got {captured.out!r}"
        assert captured.err == "quality gates skipped\n", (
            f"expected the notice on stderr but got {captured.err!r}"
        )


class TestForwardStdout:
    """The breaker forwards captured output through the adapter."""

    def test_captured_text_is_written_verbatim(self) -> None:
        """Forwarding does not re-encode or add framing."""
        stream = io.StringIO()
        text_to_forward = '{"decision": "block", "reason": "captured"}\n'

        output_mod.forward_stdout(text_to_forward, stream=stream)

        assert stream.getvalue() == text_to_forward, (
            f"expected verbatim forwarding but got {stream.getvalue()!r}"
        )
