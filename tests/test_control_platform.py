"""The experimental control store must not activate on unsupported hosts."""

import sys

import pytest

from strata_memory.control import lifecycle


def test_unsupported_platform_refuses_control_activation(tmp_path, monkeypatch):
    if sys.platform == "darwin":
        monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(lifecycle.ControlStorageError, match="^CAPABILITY_UNAVAILABLE$"):
        lifecycle.require_local(tmp_path)
    assert not list(tmp_path.iterdir())
