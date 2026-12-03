"""Test lichess-bot's signal handling."""
import signal

import pytest

from lib import lichess_bot
from lib.lichess import stop


@pytest.fixture(autouse=True)
def reset_stop():
    """Leave the shared stop flags as they were."""
    saved = stop.terminated, stop.force_quit
    stop.terminated = stop.force_quit = False
    yield
    stop.terminated, stop.force_quit = saved


def test_sigusr1_stops_after_the_game_like_ctrl_c() -> None:
    """SIGUSR1 must not kill lichess-bot mid-game: it stops after the game, and a second one quits now."""
    assert signal.getsignal(signal.SIGUSR1) is lichess_bot.signal_handler
    lichess_bot.signal_handler(signal.SIGUSR1, None)
    assert (stop.terminated, stop.force_quit) == (True, False)
    lichess_bot.signal_handler(signal.SIGUSR1, None)
    assert stop.force_quit


def test_sigusr2_is_passed_to_the_launcher(monkeypatch) -> None:
    """SIGUSR2 asks the bot.py launcher to restart; without the launcher it is ignored."""
    assert signal.getsignal(signal.SIGUSR2) is lichess_bot.restart_signal_handler
    sent = []
    monkeypatch.setattr(lichess_bot.os, "kill", lambda pid, signum: sent.append((pid, signum)))
    monkeypatch.setattr(lichess_bot.os, "getppid", lambda: 4321)

    monkeypatch.delenv("LICHESS_BOT_ID", raising=False)
    lichess_bot.restart_signal_handler(signal.SIGUSR2, None)
    monkeypatch.setenv("LICHESS_BOT_ID", "enyo_v2")
    lichess_bot.restart_signal_handler(signal.SIGUSR2, None)

    assert sent == [(4321, signal.SIGUSR2)]
    assert not stop.terminated
