import pytest

from ssh_hub_manager.backends import (
    DirectTerminalAttachRestorer,
    TerminalRestoreMode,
)


@pytest.mark.parametrize(
    "mode",
    (TerminalRestoreMode.NATIVE, TerminalRestoreMode.UNSUPPORTED),
)
def test_direct_restorer_invokes_live_attach_exactly_once(mode):
    calls = []

    def live_attach(stdout):
        calls.append(("attach", stdout))
        return 17

    restorer = DirectTerminalAttachRestorer(mode)

    assert restorer.mode is mode
    assert restorer.gate_launch("n2830-default", ["ssh", "user@host"]) == [
        "ssh", "user@host"
    ]
    assert restorer.prepare("n2830-default") is None
    assert restorer.attach("n2830-default", live_attach) == 17
    assert calls == [("attach", None)]


def test_direct_restorer_rejects_raw_replay_mode():
    with pytest.raises(ValueError, match="replay-capable adapter"):
        DirectTerminalAttachRestorer(TerminalRestoreMode.RAW_REPLAY)


def test_direct_restorer_rejects_untyped_mode():
    with pytest.raises(TypeError, match="TerminalRestoreMode"):
        DirectTerminalAttachRestorer("native")
