"""Re-resolve an interrupted handle only when the adapter guarantees no input."""

from __future__ import annotations

import json

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import (
    ElementNotFoundError,
    InterruptedInputError,
    TargetChangedBeforeInput,
)
from test_web_platform import FakeConnection, _adapter, _config


class Interrupted(FakeConnection):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.lookups = 0
        self.inputs = 0
        self.reads = 0

    def snapshot(self):
        self.reads += 1
        raw = super().snapshot()
        if self.lookups:
            if self.mode == "missing":
                raw = raw.replace("submit", "different").replace("Continue", "Cancel")
            if self.mode == "lost":
                raise RuntimeError("no response to evidence read")
            raw = raw.replace("Web fixture", "Current frame")
        return raw

    def click_element(self, element, x, y):
        self.lookups += 1
        if self.mode in {"unconfirmed", "lost"}:
            self.inputs += 1
            raise InterruptedInputError("delivery unknown")
        if self.lookups == 1 or self.mode == "repeated":
            raise TargetChangedBeforeInput("lookup interrupted")
        self.inputs += 1
        return x, y


@pytest.mark.parametrize("mode", ["recovered", "repeated", "missing", "unconfirmed", "lost"])
def test_interrupted_target_never_repeats_input(tmp_path, mode):
    connection = Interrupted(mode)
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    try:
        first = engine.analyze(source="hierarchy", with_image=False)
        handle = first.elements[-1].handle
        assert handle and handle.startswith("el:")
        if mode == "recovered":
            assert engine.tap(handle, with_image=False).ok
            assert (connection.lookups, connection.inputs) == (2, 1)
        elif mode == "missing":
            with pytest.raises(ElementNotFoundError):
                engine.tap(handle)
            assert (connection.lookups, connection.inputs) == (1, 0)
        else:
            with pytest.raises(InterruptedInputError) as failure:
                engine.tap(handle, with_image=False)
            error = failure.value.to_dict()["error"]
            assert error["retry_safe"] is False
            if mode == "lost":
                assert error["message"] == "delivery unknown" and "observation" not in error
            else:
                assert error["observation_present"] is True
                assert "Current frame" in json.dumps(error["observation"])
            assert (connection.lookups, connection.inputs) == (
                (2, 0) if mode == "repeated" else (1, 1)
            )
    finally:
        engine.close()


def test_interrupted_selector_never_moves_to_a_new_match(tmp_path):
    connection = Interrupted("recovered")
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    try:
        with pytest.raises(TargetChangedBeforeInput) as failure:
            engine.tap(selector={"rid": "submit"}, observe=False)
        assert "observation" not in failure.value.to_dict()["error"]
        assert (connection.lookups, connection.inputs) == (1, 0)
    finally:
        engine.close()
