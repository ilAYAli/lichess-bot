"""The main module that controls lichess-bot."""
import argparse
import chess
import chess.pgn
from chess.variant import find_variant
from lib import engine_wrapper, model, lichess, matchmaking
import json
import logging
import logging.handlers
import multiprocessing
import multiprocessing.managers
import signal
import time
import threading
import datetime
import backoff
import os
import io
import copy
import math
import sys
import yaml
import itertools
import glob
import platform
import importlib.metadata
import contextlib
from lib.blocklist import OnlineBlocklist
from lib.config import load_config, Configuration, log_config
from lib.conversation import Conversation, ChatLine
from lib.timer import Timer, seconds, msec, hours, to_seconds
from lib.lichess import stop
from lib.lichess_types import (UserProfileType, EventType, GameType, GameEventType, CONTROL_QUEUE_TYPE,
                               CORRESPONDENCE_QUEUE_TYPE, LOGGING_QUEUE_TYPE, PGN_QUEUE_TYPE, ActiveGames)
from requests.exceptions import (ChunkedEncodingError, ConnectionError as RequestsConnectionError, HTTPError, ReadTimeout,
                                 RequestException)
from rich import box
from rich.logging import RichHandler
from rich.panel import Panel
from rich.text import Text
from collections import defaultdict
from collections.abc import Generator, Iterator, MutableSequence
from http.client import RemoteDisconnected
from queue import Empty
from multiprocessing.pool import Pool
from collections import Counter
from typing import Any, TypedDict, cast, TypeAlias, NotRequired
from types import FrameType
MULTIPROCESSING_LIST_TYPE: TypeAlias = MutableSequence[model.Challenge]
POOL_TYPE: TypeAlias = Pool


class PlayGameArgsType(TypedDict):
    """Type hint for `play_game_args`."""

    li: lichess.Lichess
    control_queue: CONTROL_QUEUE_TYPE
    user_profile: UserProfileType
    config: Configuration
    challenge_queue: MULTIPROCESSING_LIST_TYPE
    correspondence_queue: CORRESPONDENCE_QUEUE_TYPE
    logging_queue: LOGGING_QUEUE_TYPE
    pgn_queue: PGN_QUEUE_TYPE
    game_id: NotRequired[str]


class VersioningType(TypedDict):
    """Type hint for the versioning information from lib/versioning.yml."""

    lichess_bot_version: str
    minimum_python_version: str
    deprecated_python_version: str
    deprecation_date: datetime.date


logger = logging.getLogger(__name__)

try:
    # Launcher add-ons (notifications, eval bar, ...); bot.py puts them on PYTHONPATH.
    import addons as launcher_addons
except ImportError:
    launcher_addons = None


def addon_hook(name: str, *, background: bool = False, **kwargs: Any) -> None:
    """Run a launcher add-on hook; add-on errors are logged and never affect play."""
    if launcher_addons is not None:
        launcher_addons.dispatch(name, background=background, **kwargs)


with open(os.path.join(os.path.dirname(__file__), "versioning.yml")) as version_file:
    versioning_info: VersioningType = yaml.safe_load(version_file)

__version__ = versioning_info["lichess_bot_version"]


def should_restart() -> bool:
    """Decide whether to restart lichess-bot when exiting main program."""
    return stop.restart


def disable_restart() -> None:
    """Disable restarting lichess-bot when errors occur. Used during testing."""
    stop.restart = False


def signal_name(signum: int) -> str:
    """The signal's name, such as SIGINT."""
    try:
        return signal.Signals(signum).name
    except ValueError:
        return str(signum)


def signal_handler(signal: int, frame: FrameType | None) -> None:  # noqa: ARG001
    """Terminate lichess-bot."""
    if not stop.terminated:
        logger.debug(f"Received {signal_name(signal)}. Terminating client.")
        stop.terminated = True
    elif not stop.force_quit:
        # Log only once: a held Ctrl-C repeats, and logging from a handler that interrupted a log write fails.
        logger.debug(f"Received second {signal_name(signal)}. Quitting now.")
        stop.force_quit = True


def restart_signal_handler(signum: int, frame: FrameType | None) -> None:  # noqa: ARG001
    """Pass a restart request (SIGUSR2) on to the bot.py launcher, which restarts lichess-bot after the game."""
    if os.environ.get("LICHESS_BOT_ID"):  # Set by bot.py for the lichess-bot it launches.
        os.kill(os.getppid(), signal.SIGUSR2)


# SIGUSR1 stops after the current game like Ctrl-C, and SIGUSR2 asks bot.py to restart, whichever process gets
# them: unhandled, either signal would kill lichess-bot at once, losing the game in progress on time.
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGUSR1, signal_handler)
signal.signal(signal.SIGUSR2, restart_signal_handler)

PARENT_WATCH_SECONDS = 1.0


def exit_with_parent() -> None:
    """
    Terminate this helper process soon after the process that started it goes away.

    Helpers are started with the spawn method, so they outlive a parent that dies hard
    (SIGKILL, a crash, a closed terminal). An orphaned control stream once kept the bot's
    event stream open on lichess.org next to a fresh instance's. Call at the start of every
    helper process, or pass as a Pool/Manager initializer.
    """
    parent_pid = os.getppid()

    def watch() -> None:
        while True:
            time.sleep(PARENT_WATCH_SECONDS)
            if os.getppid() != parent_pid:  # Re-parented: the parent is gone.
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
                os._exit(1)

    threading.Thread(target=watch, name="exit-with-parent", daemon=True).start()


def upgrade_account(li: lichess.Lichess) -> bool:
    """Upgrade the account to a BOT account."""
    try:
        li.upgrade_to_bot_account()
    except HTTPError:
        logger.exception("Failed to upgrade to Bot Account.")
        return False

    logger.info("Successfully upgraded to Bot Account!")
    return True


CONTROL_STREAM_MAX_BACKOFF_SECONDS = 60.0
CONTROL_STREAM_KEEPALIVE_SECONDS = 20.0


def control_stream_rate_limit(exc: Exception, li: lichess.Lichess) -> float | None:
    """Seconds until the event stream may be opened again, if lichess.org rate-limited it."""
    if isinstance(exc, lichess.RateLimitedError):
        return to_seconds(exc.timeout)
    if isinstance(exc, HTTPError) and exc.response is not None and exc.response.status_code == 429:
        time_left = getattr(li, "rate_limit_time_left", None)
        return to_seconds(time_left(lichess.ENDPOINTS["stream_event"])) if time_left else 60.0
    return None


def wait_to_reconnect(control_queue: CONTROL_QUEUE_TYPE, delay: float, keep_alive: bool) -> None:
    """
    Sleep before reopening the event stream, staying responsive to termination.

    With keep_alive, feed the silence watchdog while we deliberately wait out a rate limit:
    restarting lichess-bot would only reopen the stream early and extend the limit.
    """
    deadline = time.monotonic() + delay
    next_ping = time.monotonic() + CONTROL_STREAM_KEEPALIVE_SECONDS
    while not stop.terminated and (left := deadline - time.monotonic()) > 0:
        time.sleep(min(left, 1.0))
        if keep_alive and time.monotonic() >= next_ping:
            control_queue.put_nowait({"type": "ping"})
            next_ping += CONTROL_STREAM_KEEPALIVE_SECONDS


def watch_control_stream(control_queue: CONTROL_QUEUE_TYPE, li: lichess.Lichess) -> None:
    """Put the events in a queue."""
    exit_with_parent()
    failures = 0
    while not stop.terminated:
        try:
            with li.get_event_stream() as response:
                failures = 0
                lines = response.iter_lines()
                for line in lines:
                    if line:
                        event = json.loads(line.decode("utf-8"))
                        control_queue.put_nowait(event)
                    else:
                        control_queue.put_nowait({"type": "ping"})
        except Exception as exc:
            rate_limit = control_stream_rate_limit(exc, li)
            if rate_limit is not None:
                delay = max(1.0, rate_limit)
                logger.warning(f"lichess.org is rate-limiting the event stream; reconnecting in {delay:.0f}s.")
                wait_to_reconnect(control_queue, delay, keep_alive=True)
                continue
            failures += 1
            delay = min(CONTROL_STREAM_MAX_BACKOFF_SECONDS, 2.0 ** (failures - 1))
            logger.warning(f"Event stream error ({type(exc).__name__}: {exc}); reconnecting in {delay:.0f}s.")
            logger.debug("Event stream error traceback", exc_info=True)
            wait_to_reconnect(control_queue, delay, keep_alive=False)

    control_queue.put_nowait({"type": "terminated"})


def do_correspondence_ping(control_queue: CONTROL_QUEUE_TYPE, period: datetime.timedelta) -> None:
    """
    Tell the engine to check the correspondence games.

    :param control_queue: Queue to put events in.
    :param period: How many seconds to wait before sending a correspondence ping.
    """
    exit_with_parent()
    while not stop.terminated:
        time.sleep(to_seconds(period))
        control_queue.put_nowait({"type": "correspondence_ping"})


def write_pgn_records(pgn_queue: PGN_QUEUE_TYPE,
                      config: Configuration,
                      username: str,
                      logging_queue: LOGGING_QUEUE_TYPE | None = None) -> None:
    """Write PGN records to files as games finish."""
    exit_with_parent()
    if logging_queue is not None:
        thread_logging_configurer(logging_queue)
    while True:
        try:
            event = pgn_queue.get()
        except InterruptedError:
            continue

        try:
            if event is None:
                return
            save_pgn_record(event, config, username)
        except Exception:
            logger.exception("Could not process completed game record")
        finally:
            pgn_queue.task_done()


class PanelRichHandler(RichHandler):
    """
    A console handler that draws records logged with ``extra={"panel": {...}}`` as a full-width panel.

    The panel is plain data, so it survives the logging queue from the game processes:
    ``lines`` (list of str), and optionally ``title``, ``border_style`` and ``spans``
    ((start, end, style) offsets into the newline-joined lines). File handlers log the message as usual.
    """

    def emit(self, record: logging.LogRecord) -> None:
        """Draw a panel record, or log the record normally."""
        panel = getattr(record, "panel", None)
        if not isinstance(panel, dict):
            super().emit(record)
            return
        try:
            text = Text("\n".join(panel["lines"]))
            for start, end, style in panel.get("spans", ()):
                text.stylize(style, start, end)
            title = panel.get("title")
            self.console.print()
            self.console.print(Panel(text, title=Text(title, style="bold reverse") if title else None,
                                     title_align="left", border_style=panel.get("border_style", "bold cyan"),
                                     box=box.HEAVY, padding=(0, 2)))
            self.console.print()
        except Exception:
            self.handleError(record)


def logging_configurer(level: int, filename: str | None, disable_auto_logs: bool) -> None:
    """
    Configure the logger.

    :param level: The logging level. Either `logging.INFO` or `logging.DEBUG`.
    :param filename: The filename to write the logs to. If it is `None` then the logs aren't written to a file.
    :param disable_auto_logs: Whether to disable automatic logging.
    """
    class UnicodeSafeFormatter(logging.Formatter):
        """Escape lone surrogates before sending log text to output handlers."""

        def format(self, record: logging.LogRecord) -> str:
            formatted = super().format(record)
            return formatted.encode("utf-8", errors="backslashreplace").decode("utf-8")

    console_handler = PanelRichHandler()
    console_formatter = UnicodeSafeFormatter("%(message)s")
    console_handler.setFormatter(console_formatter)
    console_handler.setLevel(level)
    all_handlers: list[logging.Handler] = [console_handler]

    if filename:
        file_handler = logging.FileHandler(filename, delay=True, encoding="utf-8")
        FORMAT = "%(asctime)s %(name)s (%(filename)s:%(lineno)d) %(levelname)s %(message)s"
        file_formatter = UnicodeSafeFormatter(FORMAT)
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(level)
        all_handlers.append(file_handler)

    if not disable_auto_logs:
        os.makedirs(auto_log_directory, exist_ok=True)

        # Set up automatic logging.
        auto_log_filename = os.path.join(auto_log_directory, "lichess-bot.log")
        auto_file_handler = logging.handlers.TimedRotatingFileHandler(auto_log_filename,
                                                                      delay=True,
                                                                      encoding="utf-8",
                                                                      when="midnight",
                                                                      backupCount=7)
        auto_file_handler.setLevel(logging.DEBUG)

        FORMAT = "%(asctime)s %(name)s (%(filename)s:%(lineno)d) %(levelname)s %(message)s"
        file_formatter = UnicodeSafeFormatter(FORMAT)
        auto_file_handler.setFormatter(file_formatter)
        all_handlers.append(auto_file_handler)

    logging.basicConfig(level=logging.DEBUG,
                        handlers=all_handlers,
                        force=True)


def logging_listener_proc(queue: LOGGING_QUEUE_TYPE, level: int, log_filename: str | None,
                          disable_auto_logging: bool) -> None:
    """
    Handle events from the logging queue.

    This allows the logs from inside a thread to be printed.
    They are added to the queue, so they are printed outside the thread.
    """
    exit_with_parent()
    logging_configurer(level, log_filename, disable_auto_logging)
    logger = logging.getLogger()
    while True:
        task: logging.LogRecord | None = None
        try:
            task = queue.get(block=False)
        except Empty:
            time.sleep(0.1)
        except InterruptedError:
            pass
        except Exception:  # noqa: S110
            pass

        if task is None:
            continue

        logger.handle(task)
        queue.task_done()


def thread_logging_configurer(queue: LOGGING_QUEUE_TYPE) -> None:
    """Configure the game logger."""
    h = logging.handlers.QueueHandler(queue)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(h)
    root.setLevel(logging.DEBUG)


def start(li: lichess.Lichess, user_profile: UserProfileType, config: Configuration, logging_level: int,
          log_filename: str | None, disable_auto_logging: bool, one_game: bool = False,
          direct_challenge: str | None = None) -> None:
    """
    Start lichess-bot.

    :param li: Provides communication with lichess.org.
    :param user_profile: Information on our bot.
    :param config: The config that the bot will use.
    :param logging_level: The logging level. Either `logging.INFO` or `logging.DEBUG`.
    :param log_filename: The filename to write the logs to. If it is `None` then the logs aren't written to a file.
    :param disable_auto_logging: Whether to disable automatic logging.
    :param one_game: Whether the bot should play only one game. Only used in `test_bot/test_bot.py` to test lichess-bot.
    :param direct_challenge: A username to challenge once after the event stream is connected.
    """
    logger.info(f"You're now connected to {config.url} and awaiting challenges.")
    manager = multiprocessing.managers.SyncManager()
    manager.start(exit_with_parent)
    challenge_queue: MULTIPROCESSING_LIST_TYPE = manager.list()
    control_queue: CONTROL_QUEUE_TYPE = manager.Queue()
    control_stream = multiprocessing.Process(target=watch_control_stream, args=(control_queue, li))
    control_stream.start()
    correspondence_pinger = multiprocessing.Process(target=do_correspondence_ping,
                                                    args=(control_queue,
                                                          seconds(config.correspondence.checkin_period)))
    correspondence_pinger.start()
    correspondence_queue: CORRESPONDENCE_QUEUE_TYPE = manager.Queue()

    logging_queue = manager.Queue()
    logging_listener = multiprocessing.Process(target=logging_listener_proc,
                                               args=(logging_queue,
                                                     logging_level,
                                                     log_filename,
                                                     disable_auto_logging))
    logging_listener.start()

    pgn_queue = manager.Queue()
    pgn_listener = multiprocessing.Process(target=write_pgn_records,
                                           args=(pgn_queue,
                                                 config,
                                                 user_profile["username"],
                                                 logging_queue))
    pgn_listener.start()

    thread_logging_configurer(logging_queue)

    try:
        lichess_bot_main(li,
                         user_profile,
                         config,
                         challenge_queue,
                         control_queue,
                         correspondence_queue,
                         logging_queue,
                         pgn_queue,
                         one_game,
                         direct_challenge)
    finally:
        control_stream.terminate()
        control_stream.join()
        correspondence_pinger.terminate()
        correspondence_pinger.join()
        with contextlib.suppress(Exception):
            pgn_queue.put_nowait(None)
        pgn_listener.join(timeout=10)
        if pgn_listener.is_alive():
            pgn_listener.terminate()
            pgn_listener.join()
        time.sleep(1.0)  # Allow final messages in logging_queue to be handled.
        logging_configurer(logging_level, log_filename, disable_auto_logging)
        logging_listener.terminate()
        logging_listener.join()


def log_proc_count(change: str, active_games: ActiveGames) -> None:
    """
    Log the number of active games and their IDs.

    :param change: Either "Freed", "Used", or "Queued".
    :param active_games: A dict mapping active game IDs to opponent names.
    """
    symbol = "+++" if change == "Freed" else "---"
    game_ids = active_games.game_ids()
    logger.info(f"{symbol} Process {change}. Count: {len(game_ids)}. IDs: {game_ids or None}")


def lichess_bot_main(li: lichess.Lichess,
                     user_profile: UserProfileType,
                     config: Configuration,
                     challenge_queue: MULTIPROCESSING_LIST_TYPE,
                     control_queue: CONTROL_QUEUE_TYPE,
                     correspondence_queue: CORRESPONDENCE_QUEUE_TYPE,
                     logging_queue: LOGGING_QUEUE_TYPE,
                     pgn_queue: PGN_QUEUE_TYPE,
                     one_game: bool,
                     direct_challenge: str | None) -> None:
    """
    Handle all the games and challenges.

    :param li: Provides communication with lichess.org.
    :param user_profile: Information on our bot.
    :param config: The config that the bot will use.
    :param challenge_queue: The queue containing the challenges.
    :param control_queue: The queue containing all the events.
    :param correspondence_queue: The queue containing the correspondence games.
    :param logging_queue: The logging queue. Used by `logging_listener_proc`.
    :param pgn_queue: The queue containing the PGN games.
    :param one_game: Whether the bot should play only one game. Only used in `test_bot/test_bot.py` to test lichess-bot.
    :param direct_challenge: A username to challenge once after the event stream is connected.
    """
    max_games = config.challenge.concurrency
    reserved_for_humans = min(config.challenge.games_reserved_for_humans, max_games)
    max_bot_games = max_games - reserved_for_humans

    one_game_stopping = False
    direct_challenge_sent = False
    direct_challenge_id = ""
    direct_challenge_timer = Timer(seconds(25))

    all_games = li.get_ongoing_games() or []
    prune_takeback_records(all_games)
    startup_correspondence_games = [game["gameId"]
                                    for game in all_games
                                    if game["speed"] == "correspondence"]
    active_games = ActiveGames(all_games, startup_correspondence_games)
    low_time_games: list[GameType] = []

    last_check_online_time = Timer(hours(1))
    matchmaker = matchmaking.Matchmaking(li, config, user_profile)
    matchmaker.show_earliest_challenge_time()
    if direct_challenge:
        logger.info(f"Will send one direct challenge to {direct_challenge}.")

    play_game_args = PlayGameArgsType(li=li, control_queue=control_queue, user_profile=user_profile,
                                      config=config, challenge_queue=challenge_queue,
                                      correspondence_queue=correspondence_queue, logging_queue=logging_queue,
                                      pgn_queue=pgn_queue)

    recent_bot_challenges: defaultdict[str, list[Timer]] = defaultdict(list)

    online_block_list = OnlineBlocklist(config.challenge.online_block_list)

    if config.quit_after_all_games_finish:
        logger.info("When quitting, lichess-bot will first wait for all running games to finish.")
        logger.info("Press Ctrl-C twice to quit immediately.")

    with multiprocessing.pool.Pool(max_games + 1, initializer=exit_with_parent) as pool:
        while not (stop.terminated or stop.restart or (one_game_stopping and not active_games)):
            event = next_event(control_queue)
            if not event:
                continue

            if event["type"] == "terminated":
                stop.restart = True
                control_queue.task_done()
                break

            if event["type"] == "local_game_done":
                active_games.remove_game(event["game"]["id"])
                matchmaker.game_done()
                log_proc_count("Freed", active_games)
                if one_game:
                    one_game_stopping = True
            elif event["type"] == "challenge":
                if direct_challenge:
                    chlng = model.Challenge(event["challenge"], user_profile)
                    if not chlng.from_self:
                        logger.info(f"Decline {chlng} while waiting for direct challenge.")
                        li.decline_challenge(chlng.id, reason="later")
                else:
                    handle_challenge(event,
                                     li,
                                     challenge_queue,
                                     config.challenge,
                                     user_profile,
                                     recent_bot_challenges,
                                     online_block_list)
            elif event["type"] == "challengeDeclined":
                matchmaker.declined_challenge(event, active_games)
                if direct_challenge_id and event["challenge"]["id"] == direct_challenge_id:
                    logger.info(f"Direct challenge id {direct_challenge_id} was declined.")
                    one_game_stopping = True
            elif event["type"] == "challengeCanceled":
                active_games.remove_game(event["challenge"]["id"])
                log_proc_count("Freed", active_games)
                if direct_challenge_id and event["challenge"]["id"] == direct_challenge_id:
                    logger.info(f"Direct challenge id {direct_challenge_id} was canceled.")
                    one_game_stopping = True
            elif event["type"] == "gameStart":
                matchmaker.accepted_challenge(event, active_games)
                addon_hook("game_start", background=True, event=event)
                start_game(event,
                           pool,
                           play_game_args,
                           config,
                           startup_correspondence_games,
                           correspondence_queue,
                           active_games,
                           low_time_games)

            start_low_time_games(low_time_games, active_games, max_games, pool, play_game_args)
            check_in_on_correspondence_games(pool,
                                             event,
                                             correspondence_queue,
                                             challenge_queue,
                                             play_game_args,
                                             active_games,
                                             max_games)
            if not one_game_stopping:
                if direct_challenge:
                    if not direct_challenge_sent:
                        if not active_games:
                            direct_challenge_id = matchmaker.challenge_username(direct_challenge)
                            direct_challenge_sent = True
                            direct_challenge_timer.reset()
                            if not direct_challenge_id:
                                one_game_stopping = True
                    elif direct_challenge_id and not active_games and direct_challenge_timer.is_expired():
                        li.cancel(direct_challenge_id)
                        logger.info(f"Direct challenge id {direct_challenge_id} timed out.")
                        one_game_stopping = True
                else:
                    accept_challenges(li, challenge_queue, active_games, max_games, max_bot_games)
                    matchmaker.challenge(active_games, challenge_queue, max_bot_games)
            check_online_status(li, user_profile, last_check_online_time)

            control_queue.task_done()

        close_pool(pool, active_games, config)


def close_pool(pool: POOL_TYPE, active_games: ActiveGames, config: Configuration) -> None:
    """Shut down pool after possibly waiting on games to finish depending on the configuration."""
    if config.quit_after_all_games_finish:
        if active_games:
            logger.info("Waiting for games to finish before quitting.")
        pool.close()
        pool.join()


EVENT_STREAM_SILENCE_LIMIT = seconds(60)


def next_event(control_queue: CONTROL_QUEUE_TYPE) -> EventType:
    """Get the next event from the control queue."""
    try:
        event = control_queue.get(timeout=to_seconds(EVENT_STREAM_SILENCE_LIMIT))
        if event is None:
            return {}
    except Empty:
        logger.error("No events or pings from the lichess event stream in the last "
                     f"{to_seconds(EVENT_STREAM_SILENCE_LIMIT):.0f} seconds. Restarting lichess-bot.")
        stop.restart = True
        return {}
    except InterruptedError:
        return {}

    if "type" not in event:
        logger.warning("Unable to handle response from lichess.org:")
        logger.warning(event)
        control_queue.task_done()
        return {}

    if event.get("type") != "ping":
        logger.debug(f"Event: {event}")

    return event


correspondence_games_to_start = 0


def check_in_on_correspondence_games(pool: POOL_TYPE,
                                     event: EventType,
                                     correspondence_queue: CORRESPONDENCE_QUEUE_TYPE,
                                     challenge_queue: MULTIPROCESSING_LIST_TYPE,
                                     play_game_args: PlayGameArgsType,
                                     active_games: ActiveGames,
                                     max_games: int) -> None:
    """Start correspondence games."""
    global correspondence_games_to_start

    if event["type"] == "correspondence_ping":
        correspondence_games_to_start = correspondence_queue.qsize()
    elif event["type"] != "local_game_done":
        return

    if challenge_queue:
        return

    while len(active_games) < max_games and correspondence_games_to_start > 0:
        game_id, opponent_name = correspondence_queue.get_nowait()
        correspondence_games_to_start -= 1
        correspondence_queue.task_done()
        start_game_thread(active_games, game_id, opponent_name, play_game_args, pool)


def start_low_time_games(low_time_games: list[GameType], active_games: ActiveGames, max_games: int,
                         pool: POOL_TYPE, play_game_args: PlayGameArgsType) -> None:
    """Start the games based on how much time we have left."""
    low_time_games.sort(key=lambda g: g.get("secondsLeft", math.inf))
    while low_time_games and len(active_games) < max_games:
        low_time_game = low_time_games.pop(0)
        game_id = low_time_game["id"]
        opponent_name = low_time_game.get("opponent", {}).get("username", "")
        start_game_thread(active_games, game_id, opponent_name, play_game_args, pool)


def accept_challenges(li: lichess.Lichess, challenge_queue: MULTIPROCESSING_LIST_TYPE,
                      active_games: ActiveGames, max_games: int, max_bot_games: int) -> None:
    """Accept a challenge."""
    while len(active_games) < max_games and challenge_queue:
        chlng = challenge_queue[0]
        if chlng.from_self:
            challenge_queue.pop(0)
            continue

        # Reserve slots for humans: don't accept a bot challenge if doing so
        # would exceed the bot-game limit, but keep looking for human ones.
        if chlng.challenger.is_bot and model.Player.count_bot_games(active_games) >= max_bot_games:
            break

        challenge_queue.pop(0)
        try:
            logger.info(f"Accept {chlng}")
            li.accept_challenge(chlng.id)
            active_games.add_queued_game(chlng.id, chlng.challenger.name)
            log_proc_count("Queued", active_games)
        except (HTTPError, ReadTimeout) as exception:
            if isinstance(exception, HTTPError) and exception.response is not None and exception.response.status_code == 404:
                logger.info(f"Skip missing {chlng}")


def check_online_status(li: lichess.Lichess, user_profile: UserProfileType, last_check_online_time: Timer) -> None:
    """Check if lichess.org thinks the bot is online or not. If it isn't, we restart it."""
    if last_check_online_time.is_expired():
        try:
            if not li.is_online(user_profile["id"]):
                logger.info("Will restart lichess-bot")
                stop.restart = True
            last_check_online_time.reset()
        except (HTTPError, ReadTimeout):
            pass


def sort_challenges(challenge_queue: MULTIPROCESSING_LIST_TYPE, challenge_config: Configuration) -> None:
    """
    Sort the challenges.

    They can be sorted either by rating (the best challenger is accepted first),
    or by time (the first challenger is accepted first). The bot can also
    prioritize playing against humans or bots.
    """
    challenge_list = list(challenge_queue)
    if challenge_config.sort_by == "best":
        challenge_list.sort(key=lambda challenger: challenger.score(), reverse=True)
    if challenge_config.preference != "none":
        challenge_list.sort(key=lambda challenger: challenger.challenger.is_bot, reverse=challenge_config.preference == "bot")
    challenge_queue[:] = challenge_list


def game_is_active(li: lichess.Lichess, game_id: str) -> bool:
    """Determine if a game is still being played."""
    active_games = li.get_ongoing_games()
    if active_games is None:
        return True
    return game_id in (ongoing_game["gameId"] for ongoing_game in active_games)


def is_rejected_move_submission(game: model.Game, exception: BaseException) -> bool:
    """Return whether Lichess rejected a move POST for this game."""
    if not isinstance(exception, HTTPError) or exception.response is None:
        return False
    if exception.response.status_code >= 500:
        return False

    url = getattr(exception.response, "url", "") or ""
    return f"/api/bot/game/{game.id}/move/" in url


def refresh_game_state_from_stream(li: lichess.Lichess, game: model.Game) -> bool:
    """Refresh a game state snapshot without reopening the game worker."""
    try:
        with li.get_game_stream(game.id) as response:
            initial_state = json.loads(next(response.iter_lines(chunk_size=1)).decode("utf-8"))
            state = initial_state.get("state")
            if isinstance(state, dict):
                game.state = state
                return True
    except (HTTPError, ReadTimeout, RemoteDisconnected, ChunkedEncodingError, RequestsConnectionError,
            StopIteration, json.JSONDecodeError):
        logger.warning(f"Could not refresh state for {game.url()} after rejected move.", exc_info=True)
    return False


def start_game_thread(active_games: ActiveGames, game_id: str, opponent_name: str,
                      play_game_args: PlayGameArgsType, pool: POOL_TYPE) -> None:
    """Start a game thread, unless the game already has one (e.g., a repeated `gameStart` after a reconnect)."""
    if active_games.has_active_process(game_id):
        logger.info(f"Game {game_id} is already being played. Not starting it again.")
        return
    active_games.add_active_game(game_id, opponent_name)
    log_proc_count("Used", active_games)
    play_game_args["game_id"] = game_id

    def game_error_handler(error: BaseException) -> None:
        logger.error("Game ended due to error:", exc_info=error)
        control_queue = play_game_args["control_queue"]
        pgn_queue = play_game_args["pgn_queue"]
        li = play_game_args["li"]
        config = play_game_args["config"]
        complete = not game_is_active(li, game_id)
        pgn = li.get_game_pgn(game_id) if config.save_pgn else ""
        pgn_queue.put_nowait({"game": {"id": game_id,
                                       "pgn": pgn,
                                       "complete": complete}})
        control_queue.put_nowait({"type": "local_game_done", "game": {"id": game_id}})

    pool.apply_async(play_game,
                     kwds=play_game_args,
                     error_callback=game_error_handler)


def start_game(event: EventType,
               pool: POOL_TYPE,
               play_game_args: PlayGameArgsType,
               config: Configuration,
               startup_correspondence_games: list[str],
               correspondence_queue: CORRESPONDENCE_QUEUE_TYPE,
               active_games: ActiveGames,
               low_time_games: list[GameType]) -> None:
    """
    Start a game.

    :param event: The gameStart event.
    :param pool: The thread pool that the game is added to, so they can be run asynchronously.
    :param play_game_args: The args passed to `play_game`.
    :param config: The config the bot will use.
    :param startup_correspondence_games: A list of correspondence games that have to be started.
    :param correspondence_queue: The queue that correspondence games are added to, to be started.
    :param active_games: A set of all the games that aren't correspondence games.
    :param low_time_games: A list of games, in which we don't have much time remaining.
    :param games_in_progress: The games that have a running `play_game` process.
    """
    game_id = event["game"]["id"]
    opponent_name = event["game"].get("opponent", {}).get("username", "")
    if game_id in startup_correspondence_games:
        if enough_time_to_queue(event, config):
            logger.info(f"--- Enqueue {config.url + game_id}")
            correspondence_queue.put_nowait((game_id, opponent_name))
        else:
            logger.info(f"--- Will start {config.url + game_id} as soon as possible")
            low_time_games.append(event["game"])
        startup_correspondence_games.remove(game_id)
    else:
        start_game_thread(active_games, game_id, opponent_name, play_game_args, pool)


def enough_time_to_queue(event: EventType, config: Configuration) -> bool:
    """Check whether the correspondence must be started now or if it can wait."""
    corr_cfg = config.correspondence
    minimum_time = (corr_cfg.checkin_period + corr_cfg.move_time) * 10
    game = event["game"]
    return not game["isMyTurn"] or game.get("secondsLeft", math.inf) > minimum_time


def handle_challenge(event: EventType, li: lichess.Lichess, challenge_queue: MULTIPROCESSING_LIST_TYPE,
                     challenge_config: Configuration, user_profile: UserProfileType,
                     recent_bot_challenges: defaultdict[str, list[Timer]], online_block_list: OnlineBlocklist) -> None:
    """Handle incoming challenges. It either accepts, declines, or queues them to accept later."""
    chlng = model.Challenge(event["challenge"], user_profile)
    if chlng.from_self:
        return

    active_games = li.get_ongoing_games() or []
    opponent_engagements = Counter(game["opponent"]["username"] for game in active_games)
    opponent_engagements.update(challenge.challenger.name for challenge in challenge_queue)

    online_block_list.refresh()

    is_supported, decline_reason = chlng.is_supported(challenge_config,
                                                      recent_bot_challenges,
                                                      opponent_engagements,
                                                      online_block_list,
                                                      user_profile)
    if is_supported:
        challenge_queue.append(chlng)
        sort_challenges(challenge_queue, challenge_config)
        time_window = challenge_config.recent_bot_challenge_age
        if time_window is not None:
            recent_bot_challenges[chlng.challenger.name].append(Timer(seconds(time_window)))
    else:
        li.decline_challenge(chlng.id, reason=decline_reason)


@backoff.on_exception(backoff.expo, BaseException, max_time=600, giveup=lichess.is_final,  # type: ignore[arg-type]
                      on_backoff=lichess.backoff_handler)
def play_game(li: lichess.Lichess,
              game_id: str,
              control_queue: CONTROL_QUEUE_TYPE,
              user_profile: UserProfileType,
              config: Configuration,
              challenge_queue: MULTIPROCESSING_LIST_TYPE,
              correspondence_queue: CORRESPONDENCE_QUEUE_TYPE,
              logging_queue: LOGGING_QUEUE_TYPE,
              pgn_queue: PGN_QUEUE_TYPE) -> None:
    """
    Play a game.

    :param li: Provides communication with lichess.org.
    :param game_id: The id of the game.
    :param control_queue: The control queue that contains events (adds `local_game_done` to the queue).
    :param user_profile: Information on our bot.
    :param config: The config that the bot will use.
    :param challenge_queue: The queue containing the challenges.
    :param correspondence_queue: The queue containing the correspondence games.
    :param logging_queue: The logging queue. Used by `logging_listener_proc`.
    :param pgn_queue: The queue containing the PGN games.
    """
    thread_logging_configurer(logging_queue)
    logger = logging.getLogger(__name__)

    with contextlib.ExitStack() as game_streams:
        lines = game_streams.enter_context(contextlib.closing(game_stream_lines(li, game_id)))

        # Initial response of stream will be the full game info. Store it.
        initial_state = json.loads(next(lines).decode("utf-8"))
        logger.debug(f"Initial state: {initial_state}")
        abort_time = seconds(config.abort_time)
        game = model.Game(initial_state, user_profile["username"], li.baseUrl, abort_time)

        game_log_path = get_game_log_path(config, game)
        with engine_wrapper.create_engine(config, game) as engine:
            if game_log_path:
                preserve_existing_game_log(game_log_path)
                os.makedirs(os.path.dirname(game_log_path), exist_ok=True)
                engine.configure({"logfile": game_log_path}, game)
                addon_hook("game_log_opened", path=game_log_path, game=game, config=config)
            engine.get_opponent_info(game)
            logger.debug(f"The engine for game {game_id} has pid={engine.get_pid()}")
            conversation = Conversation(game, engine, li, __version__, challenge_queue)

            logger.info(f"+++ {game}")
            addon_hook("game_started", game=game)

            is_correspondence = game.speed == "correspondence"
            correspondence_cfg = config.correspondence
            correspondence_move_time = seconds(correspondence_cfg.move_time)
            correspondence_disconnect_time = seconds(correspondence_cfg.disconnect_time)

            engine_cfg = config.engine
            ponder_cfg = correspondence_cfg if is_correspondence else engine_cfg
            can_ponder = ponder_cfg.uci_ponder or ponder_cfg.ponder
            move_overhead = msec(config.move_overhead)
            delay = msec(config.rate_limiting_delay)

            takebacks_accepted = read_takeback_record(game)
            max_takebacks_accepted = config.max_takebacks_accepted

            keyword_map: defaultdict[str, str] = defaultdict(str, me=game.me.name, opponent=game.opponent.name)
            keyword_map["build_info"] = get_engine_build_info(engine.engine_build_info())
            build_greeting = f"I am {keyword_map['build_info']}"
            hello = get_greeting("hello", config.greeting, keyword_map)
            keyword_map["engine_info"] = "{engine_info}"
            hello_stockfish = get_greeting("hello_stockfish", config.greeting, keyword_map)
            hello_stockfish_spectators = get_greeting("hello_stockfish_spectators", config.greeting, keyword_map)
            hello_other_engine = get_greeting("hello_other_engine", config.greeting, keyword_map)
            hello_no_engine_report = get_greeting("hello_no_engine_report", config.greeting, keyword_map)
            hello_stockfish_bio = get_greeting("hello_stockfish_bio", config.greeting, keyword_map)
            genuine_engines = {name.casefold() for name in config.greeting.genuine_engines}
            hello_genuine_engine = (get_greeting("hello_genuine_engine", config.greeting, keyword_map)
                                    if game.opponent.name.casefold() in genuine_engines else "")
            keyword_map.pop("engine_info")
            conversation.not_stockfish_reply = get_greeting("not_stockfish", config.greeting, keyword_map)
            goodbye = get_greeting("goodbye", config.greeting, keyword_map)
            hello_spectators = get_greeting("hello_spectators", config.greeting, keyword_map)
            goodbye_spectators = get_greeting("goodbye_spectators", config.greeting, keyword_map)

            disconnect_time = correspondence_disconnect_time if not game.state.get("moves") else seconds(0)
            prior_game = None
            board = setup_board(game)
            game_stream: Iterator[bytes] = itertools.chain([json.dumps(game.state).encode("utf-8")], lines)
            quit_after_all_games_finish = config.quit_after_all_games_finish
            stay_in_game = True
            reopen_delay = seconds(0)
            last_reopen = Timer()
            say_hello(conversation, hello, hello_spectators, board, hello_stockfish,
                      hello_stockfish_spectators, build_greeting, hello_other_engine=hello_other_engine,
                      hello_stockfish_bio=hello_stockfish_bio,
                      hello_no_engine_report=hello_no_engine_report, hello_genuine_engine=hello_genuine_engine)
            while stay_in_game and (not stop.terminated or quit_after_all_games_finish) and not stop.force_quit:
                move_attempted = False
                try:
                    upd = next_update(game_stream)
                    u_type = upd["type"] if upd else "ping"
                    if u_type == "chatLine":
                        conversation.react(ChatLine(upd))
                    elif u_type == "gameState":
                        game.state = upd
                        board = setup_board(game)
                        takeback_field = game.state.get("btakeback") if game.is_white else game.state.get("wtakeback")

                        if not is_game_over(game) and is_engine_move(game, prior_game, board):
                            disconnect_time = correspondence_disconnect_time
                            setup_timer = Timer()
                            print_move_number(board)
                            move_attempted = True
                            move_result = engine.play_move(board,
                                                            game,
                                                            li,
                                                            setup_timer,
                                                            move_overhead,
                                                            can_ponder,
                                                            is_correspondence,
                                                            correspondence_move_time,
                                                            engine_cfg,
                                                            fake_think_time(config, board, game))
                            addon_hook("move_evaluated", game=game, board=board, result=move_result,
                                       conversation=conversation)
                            time.sleep(to_seconds(delay))
                        elif is_game_over(game):
                            tell_user_game_result(game, board)
                            engine.send_game_result(game, board)
                            conversation.send_message("player", goodbye)
                            conversation.send_message("spectator", goodbye_spectators)
                        elif (takeback_field
                                and not bot_to_move(game, board)
                                and li.accept_takeback(game.id, takebacks_accepted < max_takebacks_accepted)):
                            takebacks_accepted += 1
                            record_takeback(game, takebacks_accepted)
                            engine.discard_last_move_commentary()

                        wbtime = upd[engine_wrapper.wbtime(board)]
                        wbinc = upd[engine_wrapper.wbinc(board)]
                        terminate_time = msec(wbtime) + msec(wbinc) + seconds(60)
                        game.ping(abort_time, terminate_time, disconnect_time)
                        prior_game = copy.deepcopy(game)
                    elif u_type == "ping" and should_exit_game(board, game, prior_game, li, is_correspondence):
                        stay_in_game = False
                except (HTTPError, ReadTimeout, RemoteDisconnected, ChunkedEncodingError, RequestsConnectionError,
                        lichess.RateLimitedError, StopIteration) as e:
                    if is_rejected_move_submission(game, e):
                        status_code = (e.response.status_code
                                       if isinstance(e, HTTPError) and e.response is not None
                                       else "unknown")
                        logger.warning(f"Move for {game.url()} was rejected by Lichess ({status_code}); "
                                       "refreshing game state.")
                        if refresh_game_state_from_stream(li, game):
                            board = setup_board(game)
                            if is_game_over(game):
                                tell_user_game_result(game, board)
                                engine.send_game_result(game, board)
                                conversation.send_message("player", goodbye)
                                conversation.send_message("spectator", goodbye_spectators)
                                stay_in_game = False
                                continue
                        raise GameStreamReconnect(game.id) from e

                    if should_reopen_game_stream(li, game, e):
                        reopen_delay = game_stream_reopen_delay(reopen_delay, last_reopen)
                        time.sleep(to_seconds(reopen_delay))
                        last_reopen.reset()
                        lines.close()
                        lines = game_streams.enter_context(contextlib.closing(reconnect_game_stream(li, game.id)))
                        game_stream = lines
                        prior_game = None
                    else:
                        stay_in_game = not isinstance(e, StopIteration) and move_attempted
                if stay_in_game and not is_game_over(game):
                    conversation.check_bio_fallback()

            pgn_record = game_record_for_outputs(li, config, game, board, engine)
            if is_game_over(game):
                addon_hook("game_finished", game=game, pgn=pgn_record)
        final_game_log_path = move_game_log_to_result_directory(game_log_path, game)
        if final_game_log_path:
            addon_hook("game_log_closed", path=final_game_log_path, game=game, config=config)
        final_queue_entries(control_queue, correspondence_queue, game, is_correspondence, pgn_record, pgn_queue)
        delete_takeback_record(game)


def should_reopen_game_stream(li: lichess.Lichess, game: model.Game, error: Exception) -> bool:
    """
    Decide whether to reopen the stream of a game after an error, waiting out a rate limit first.

    The stream is reopened whenever the game is still active. The new stream starts with the current game state,
    so play resumes after a dropped stream, and a move that failed to send is played again.

    A game whose stream has already sent the final game state is never reopened, even if lichess still lists it
    as ongoing: that list can lag behind the end of a game, e.g., after an opponent ran out of time.
    """
    if is_game_over(game):
        return False
    if isinstance(error, lichess.RateLimitedError):
        logger.warning(f"{error} Waiting before reconnecting to {game.url()}.")
        time.sleep(to_seconds(error.timeout))
    if not game_is_active(li, game.id):
        return False
    reason = "Game stream ended" if isinstance(error, StopIteration) else f"{type(error).__name__} ({error})"
    logger.warning(f"{reason} for {game.url()} but the game is still active. Reconnecting.")
    return True


GAME_STREAM_STABLE_TIME = seconds(60)
MAX_GAME_STREAM_REOPEN_DELAY = seconds(30)


def game_stream_reopen_delay(previous_delay: datetime.timedelta, last_reopen: Timer) -> datetime.timedelta:
    """
    Get how long to wait before reopening a game stream.

    The first reopen, and one after the stream has stayed open for a while, happen at once. A stream that fails
    again soon after it was reopened waits twice as long as before, up to a limit, so lichess.org is not flooded.

    :param last_reopen: Reset at every reopen. A new `Timer()` is already expired, so the first reopen happens at once
        and gives the timer the duration a reopened stream must stay open to count as stable.
    """
    if last_reopen.is_expired():
        last_reopen.duration = GAME_STREAM_STABLE_TIME
        return seconds(0)
    return min(max(previous_delay * 2, seconds(1)), MAX_GAME_STREAM_REOPEN_DELAY)


def game_stream_lines(li: lichess.Lichess, game_id: str) -> Generator[bytes, None, None]:
    """
    Yield the lines of a game stream.

    The stream is opened on the first `next()` and closed when the generator ends or is closed.
    """
    with li.get_game_stream(game_id) as response:
        yield from response.iter_lines()


def reconnect_game_stream(li: lichess.Lichess, game_id: str) -> Generator[bytes, None, None]:
    """
    Open a new stream for a game that is still being played, starting with the current game state.

    The stream is opened on the first `next()`, so connection errors reach the same handler as errors on the old stream.
    If the new stream ends at once, so does this one. Closing the generator closes the stream.
    """
    with contextlib.closing(game_stream_lines(li, game_id)) as lines:
        game_full = next(lines, None)
        if game_full is None:
            return
        yield json.dumps(json.loads(game_full.decode("utf-8"))["state"]).encode("utf-8")
        yield from lines


def read_takeback_record(game: model.Game) -> int:
    """Read the number of move takeback requests accepted in a game."""
    try:
        with open(takeback_record_file_name(game.id)) as takeback_file:
            return int(takeback_file.read())
    except Exception:
        return 0


def record_takeback(game: model.Game, accepted_count: int) -> None:
    """Record the number of move takeback requests accepted in a game."""
    with open(takeback_record_file_name(game.id), "w") as takeback_file:
        takeback_file.write(str(accepted_count))


def delete_takeback_record(game: model.Game) -> None:
    """Delete the takeback record from a game if it has finished."""
    if is_game_over(game):
        with contextlib.suppress(Exception):
            os.remove(takeback_record_file_name(game.id))


def prune_takeback_records(all_games: list[GameType]) -> None:
    """Delete takeback records from games that have ended."""
    active_game_ids = {game["gameId"] for game in all_games}
    takeback_file_template = takeback_record_file_name("*")
    prefix, suffix = takeback_file_template.split("*")
    for takeback_file_name in glob.glob(takeback_file_template):
        game_id = takeback_file_name.removeprefix(prefix).removesuffix(suffix)
        if game_id not in active_game_ids:
            with contextlib.suppress(Exception):
                os.remove(takeback_file_name)


def takeback_record_file_name(game_id: str) -> str:
    """Get the file name for recording the number of move takebacks accepted."""
    return os.path.join(auto_log_directory, f"takeback-count-{game_id}.txt")


def get_greeting(greeting: str, greeting_cfg: Configuration, keyword_map: defaultdict[str, str]) -> str:
    """Get the greeting to send to the chat."""
    greeting_text: str = greeting_cfg.lookup(greeting)
    return greeting_text.format_map(keyword_map)


def get_engine_build_info(engine_name: str) -> str:
    """Format the engine's UCI name for greetings, omitting its build date."""
    if " built " not in engine_name:
        return engine_name
    identity, details = engine_name.split(" built ", 1)
    net_marker = " using net: "
    if net_marker in details:
        net = details.split(net_marker, 1)[1].strip()
        if net:
            return f"{identity} using net: {net}"
    return identity


def say_hello(conversation: Conversation,
              hello: str,
              hello_spectators: str,
              board: chess.Board,
              hello_stockfish: str = "",
              hello_stockfish_spectators: str = "",
              build_greeting: str = "", *, hello_other_engine: str = "", hello_stockfish_bio: str = "",
              hello_no_engine_report: str = "", hello_genuine_engine: str = "") -> None:
    """Send the greetings to the chat rooms."""
    conversation.start_greeting(hello, hello_spectators, hello_stockfish,
                                hello_stockfish_spectators, build_greeting,
                                other_engine=hello_other_engine, stockfish_bio=hello_stockfish_bio,
                                no_engine_report=hello_no_engine_report, genuine_engine=hello_genuine_engine,
                                announce=len(board.move_stack) < 2)


def fake_think_time(config: Configuration, board: chess.Board, game: model.Game) -> datetime.timedelta:
    """Calculate how much time we should wait for fake_think_time."""
    sleep = seconds(0.0)

    if config.fake_think_time and len(board.move_stack) > 9:
        remaining = max(seconds(0), game.my_remaining_time() - msec(config.move_overhead))
        delay = remaining * 0.025
        accel = 0.99 ** (len(board.move_stack) - 10)
        sleep = delay * accel

    return sleep


def print_move_number(board: chess.Board) -> None:
    """Log the move number."""
    logger.info("")
    logger.info(f"move: {len(board.move_stack) // 2 + 1}")


def next_update(lines: Iterator[bytes]) -> GameEventType:
    """Get the next game state."""
    binary_chunk = next(lines)
    upd = cast(GameEventType, json.loads(binary_chunk.decode("utf-8"))) if binary_chunk else {}
    if upd:
        logger.debug(f"Game state: {upd}")
    return upd


def setup_board(game: model.Game) -> chess.Board:
    """Set up the board."""
    if game.variant_name.lower() == "chess960":
        board = chess.Board(game.initial_fen, chess960=True)
    elif game.variant_name == "From Position":
        fen = cast(str, game.initial_fen)
        board = chess.Board(fen, chess960=model.is_chess_960(fen))

    else:
        VariantBoard = find_variant(game.variant_name)
        board = VariantBoard()

    for move in game.state["moves"].split():
        try:
            board.push_uci(move)
        except ValueError:
            logger.exception(f"Ignoring illegal move {move} on board {board.fen()}")

    return board


def is_engine_move(game: model.Game, prior_game: model.Game | None, board: chess.Board) -> bool:
    """Check whether it is the engine's turn."""
    return game_changed(game, prior_game) and bot_to_move(game, board)


def bot_to_move(game: model.Game, board: chess.Board) -> bool:
    """
    Determine whether it is the bot's move on the given board.

    This only determines if the board state shows the bot is on move. It does not check if the board state has changed.
    Messages from lichess can contain repeat board states if another game aspect has changed (draw offer, takeback offer,
    etc.). Use is_engine_move() to determine if the engine should play a move.
    """
    return game.is_white == (board.turn == chess.WHITE)


def is_game_over(game: model.Game) -> bool:
    """Check whether the game is over."""
    status = game.state["status"]
    return status != "started"


def should_exit_game(board: chess.Board, game: model.Game, prior_game: model.Game | None, li: lichess.Lichess,
                     is_correspondence: bool) -> bool:
    """Whether we should exit a game."""
    if (is_correspondence
            and not is_engine_move(game, prior_game, board)
            and game.should_disconnect_now()):
        return True
    if game.should_abort_now():
        logger.info(f"Aborting {game.url()} by lack of activity")
        li.abort(game.id)
        return True
    if game.should_terminate_now():
        logger.info(f"Terminating {game.url()} by lack of activity")
        if game.is_abortable():
            li.abort(game.id)
        return True
    return False


def final_queue_entries(control_queue: CONTROL_QUEUE_TYPE, correspondence_queue: CORRESPONDENCE_QUEUE_TYPE,
                        game: model.Game, is_correspondence: bool, pgn_record: str, pgn_queue: PGN_QUEUE_TYPE) -> None:
    """
    Log the game that ended or we disconnected from, and sends a `local_game_done` for the game.

     If this is an unfinished correspondence game, put it in a queue to resume later.
    """
    if is_correspondence and not is_game_over(game):
        logger.info(f"--- Disconnecting from {game.url()}")
        correspondence_queue.put_nowait((game.id, game.opponent.name))
    else:
        logger.info(f"--- {game.url()} Game over")

    pgn_queue.put_nowait({"game": {"id": game.id,
                                   "pgn": pgn_record,
                                   "complete": is_game_over(game)}})
    control_queue.put_nowait({"type": "local_game_done", "game": {"id": game.id}})


def game_changed(current_game: model.Game, prior_game: model.Game | None) -> bool:
    """Check whether the current game state is different from the previous game state."""
    if prior_game is None:
        return True

    current_game_moves_str = current_game.state["moves"]
    prior_game_moves_str = prior_game.state["moves"]
    return current_game_moves_str != prior_game_moves_str


def tell_user_game_result(game: model.Game, board: chess.Board) -> None:
    """Log the game result."""
    winner = game.state.get("winner")
    termination = game.state.get("status")

    winning_name = game.white.name if winner == "white" else game.black.name
    losing_name = game.white.name if winner == "black" else game.black.name

    if winner is not None:
        logger.info(f"{winning_name} won!")
    elif termination in [model.Termination.DRAW, model.Termination.STALEMATE, model.Termination.TIMEOUT]:
        logger.info("Game ended in a draw.")
    else:
        logger.info("Game adjourned.")

    simple_endings: dict[str, str] = {model.Termination.MATE: "Game won by checkmate.",
                                      model.Termination.RESIGN: f"{losing_name} resigned.",
                                      model.Termination.ABORT: "Game aborted."}

    if termination in simple_endings:
        logger.info(simple_endings[termination])
    elif termination == model.Termination.DRAW:
        draw_results = [(board.is_fifty_moves(), "Game drawn by 50-move rule."),
                        (board.is_repetition(), "Game drawn by threefold repetition."),
                        (board.is_insufficient_material(), "Game drawn from insufficient material."),
                        (board.is_stalemate(), "Game drawn by stalemate."),
                        (True, "Game drawn by agreement.")]
        messages = [draw_message for is_result, draw_message in draw_results if is_result]
        logger.info(messages[0])
    elif termination == model.Termination.TIMEOUT:
        if winner:
            logger.info(f"{losing_name} forfeited on time.")
        else:
            timeout_name = game.white.name if game.state.get("wtime") == 0 else game.black.name
            other_name = game.white.name if timeout_name == game.black.name else game.black.name
            logger.info(f"{timeout_name} ran out of time, but {other_name} did not have enough material to mate.")
    elif termination:
        logger.info(f"Game ended by {termination}")


def try_get_pgn_game_record(li: lichess.Lichess, config: Configuration, game: model.Game, board: chess.Board,
                            engine: engine_wrapper.EngineWrapper) -> str:
    """
    Call `print_pgn_game_record` to write the game to a PGN file and handle errors raised by it.

    :param li: Provides communication with lichess.org.
    :param config: The config that the bot will use.
    :param game: Contains information about the game (e.g. the players' names).
    :param board: The board. Contains the moves.
    :param engine: The engine. Contains information about the moves (e.g. eval, PV, depth).
    """
    try:
        return pgn_game_record(li, config, game, board, engine)
    except Exception:
        logger.exception("Error writing game record:")
        with contextlib.suppress(Exception):
            return li.get_game_pgn(game.id)
        return ""


def game_record_for_outputs(li: lichess.Lichess,
                            config: Configuration,
                            game: model.Game,
                            board: chess.Board,
                            engine: engine_wrapper.EngineWrapper) -> str:
    """Get a PGN when game-file saving is enabled."""
    if config.save_pgn:
        return try_get_pgn_game_record(li, config, game, board, engine)
    return ""


def pgn_game_record(li: lichess.Lichess, config: Configuration, game: model.Game, board: chess.Board,
                    engine: engine_wrapper.EngineWrapper) -> str:
    """
    Return the text of the game's PGN.

    :param li: Provides communication with lichess.org.
    :param config: The config that the bot will use.
    :param game: Contains information about the game (e.g. the players' names).
    :param board: The board. Contains the moves.
    :param engine: The engine. Contains information about the moves (e.g. eval, PV, depth).
    """
    if not config.pgn_directory:
        return ""

    lichess_game_record = chess.pgn.read_game(io.StringIO(li.get_game_pgn(game.id))) or chess.pgn.Game()
    try:
        # Recall previously written PGN file to retain engine evaluations.
        previous_game_path = get_game_file_path(config,
                                                game.id,
                                                game.white.name,
                                                game.black.name,
                                                game.me.name,
                                                is_game_over(game),
                                                force_single=True)
        with open(previous_game_path) as game_data:
            game_record = chess.pgn.read_game(game_data) or lichess_game_record
        game_record.headers.update(lichess_game_record.headers)
    except FileNotFoundError:
        game_record = lichess_game_record

    fill_missing_pgn_headers(game_record, game)

    current_node: chess.pgn.Game | chess.pgn.ChildNode = game_record.game()
    lichess_node: chess.pgn.Game | chess.pgn.ChildNode = lichess_game_record.game()
    for index, move in enumerate(board.move_stack):
        next_node = current_node.next()
        if next_node is None or next_node.move != move:
            current_node = current_node.add_main_variation(move)
        else:
            current_node = next_node

        next_lichess_node = lichess_node.next()
        if next_lichess_node:
            lichess_node = next_lichess_node
            current_node.set_clock(lichess_node.clock())
            if current_node.comment != lichess_node.comment:
                current_node.comment = f"{current_node.comment} {lichess_node.comment}".strip()

        commentary = engine.comment_for_board_index(index)
        pv_node = current_node.parent.add_line(commentary["pv"]) if "pv" in commentary else current_node
        pv_node.set_eval(commentary.get("score"), commentary.get("depth"))

    pgn_writer = chess.pgn.StringExporter()
    return game_record.accept(pgn_writer)


def get_game_file_path(config: Configuration,
                       game_id: str,
                       white_name: str,
                       black_name: str,
                       user_name: str,
                       game_is_over: bool,
                       *, force_single: bool = False) -> str:
    """Return the path of the file where the game record will be written."""
    def create_valid_path(s: str) -> str:
        illegal = '<>:"/\\|?*'
        valid = "".join(c for c in s if c not in illegal)
        return os.path.join(config.pgn_directory, "_".join(valid.split()))

    if config.pgn_file_grouping == "game" or not game_is_over or force_single:
        return create_valid_path(f"{white_name} vs {black_name} {game_id}.pgn")
    elif config.pgn_file_grouping == "opponent":
        opponent_name = white_name if user_name == black_name else black_name
        return create_valid_path(f"{user_name} games vs. {opponent_name}.pgn")
    else:  # config.pgn_file_grouping == "all"
        return create_valid_path(f"{user_name} games.pgn")


def get_game_log_path(config: Configuration, game: model.Game) -> str | None:
    if not config.pgn_directory:
        return None

    game_path = get_game_file_path(config, game.id, game.white.name, game.black.name, game.me.name,
                                   is_game_over(game), force_single=True)
    log_name = f"{os.path.splitext(os.path.basename(game_path))[0]}.log"
    return os.path.join(config.pgn_directory, active_game_log_directory, log_name)


def game_log_fragment_path(game_log_path: str) -> str:
    """Return an unused path for a preserved partial game log."""
    for index in itertools.count(1):
        fragment_path = f"{game_log_path}.part{index}"
        if not os.path.exists(fragment_path):
            return fragment_path
    raise RuntimeError("unreachable")


def game_log_fragment_paths(game_log_path: str) -> list[str]:
    """Return preserved partial game logs in replay order."""
    fragments = glob.glob(f"{game_log_path}.part*")
    return sorted(fragments, key=lambda path: int(path.rsplit(".part", 1)[1]))


def preserve_existing_game_log(game_log_path: str) -> None:
    """Keep an existing active log before a reconnect can reopen and truncate it."""
    if not os.path.exists(game_log_path):
        return

    if os.path.getsize(game_log_path) == 0:
        with contextlib.suppress(OSError):
            os.remove(game_log_path)
        return

    fragment_path = game_log_fragment_path(game_log_path)
    os.replace(game_log_path, fragment_path)
    logger.info(f"Preserved partial game log at {fragment_path}")


def merge_game_log_fragments(game_log_path: str) -> str | None:
    """Merge preserved partial active logs with the current active log."""
    fragments = game_log_fragment_paths(game_log_path)
    current_log_exists = os.path.exists(game_log_path)
    current_log_has_content = current_log_exists and os.path.getsize(game_log_path) > 0
    parts = [*fragments]
    if current_log_has_content:
        parts.append(game_log_path)

    if not parts:
        return game_log_path if current_log_exists else None

    merged_path = f"{game_log_path}.merged"
    with open(merged_path, "wb") as merged:
        for part in parts:
            with open(part, "rb") as source:
                while chunk := source.read(1024 * 1024):
                    merged.write(chunk)

    for part in fragments:
        with contextlib.suppress(OSError):
            os.remove(part)
    if current_log_exists:
        with contextlib.suppress(OSError):
            os.remove(game_log_path)

    os.replace(merged_path, game_log_path)
    return game_log_path


def game_result_directory(game: model.Game) -> str | None:
    """Return the result directory for a completed game from the bot's perspective."""
    result = game.result()
    if result == "1/2-1/2":
        return "draw"
    if result == "*":
        return None
    return "win" if (result == "1-0") == game.is_white else "loss"


def move_game_log_to_result_directory(game_log_path: str | None, game: model.Game) -> str | None:
    """Move a completed game log into logs/win, logs/draw, or logs/loss."""
    if not game_log_path:
        return None

    result_directory = game_result_directory(game)
    if result_directory is None:
        return None

    game_log_path = merge_game_log_fragments(game_log_path)
    if not game_log_path or not os.path.exists(game_log_path):
        return None
    if os.path.getsize(game_log_path) == 0:
        with contextlib.suppress(OSError):
            os.remove(game_log_path)
        logger.warning("Skipping empty game log; no engine search output was written.")
        return None

    source_directory = os.path.dirname(game_log_path)
    if os.path.basename(source_directory) == active_game_log_directory:
        log_directory = os.path.dirname(source_directory)
    else:
        log_directory = source_directory
    target_directory = os.path.join(log_directory, result_directory)
    target_path = os.path.join(target_directory, os.path.basename(game_log_path))
    os.makedirs(target_directory, exist_ok=True)
    os.replace(game_log_path, target_path)
    remove_empty_top_level_game_log_duplicate(log_directory, target_path)
    logger.info(f"Moved game log to {target_path}")
    return target_path


def remove_empty_top_level_game_log_duplicate(log_directory: str, target_path: str) -> None:
    """Remove a stale empty logs/foo.log when logs/win/foo.log now holds the completed log."""
    duplicate_path = os.path.join(log_directory, os.path.basename(target_path))
    if duplicate_path == target_path:
        return

    with contextlib.suppress(OSError):
        if os.path.isfile(duplicate_path) and os.path.getsize(duplicate_path) == 0:
            os.remove(duplicate_path)


def fill_missing_pgn_headers(game_record: chess.pgn.Game, game: model.Game) -> None:
    """
    Fill in any missing headers in the PGN record provided by lichess.org with information from `game`.

    :param game_record: A `chess.pgn.Game` object containing information about the game lichess.org's PGN file.
    :param game: Contains information about the game (e.g. the players' names), which is used to get the local headers.
    """
    local_headers = get_headers(game)
    for header, game_value in local_headers.items():
        record_value = game_record.headers.get(header)
        if not record_value or record_value.startswith("?") or (header == "Result" and record_value == "*"):
            game_record.headers[header] = str(game_value)


def get_headers(game: model.Game) -> dict[str, str | int]:
    """
    Create local headers to be written in the PGN file.

    :param game: Contains information about the game (e.g. the players' names).
    :return: The headers in a dict.
    """
    headers: dict[str, str | int] = {}
    headers["Event"] = game.pgn_event()
    headers["Site"] = game.short_url()
    headers["Date"] = game.game_start.strftime("%Y.%m.%d")
    headers["White"] = game.white.name or str(game.white)
    headers["Black"] = game.black.name or str(game.black)
    headers["Result"] = game.result()

    if game.black.rating:
        headers["BlackElo"] = game.black.rating
    if game.black.title:
        headers["BlackTitle"] = game.black.title

    if game.perf_name != "correspondence":
        headers["TimeControl"] = game.time_control()

    headers["UTCDate"] = headers["Date"]
    headers["UTCTime"] = game.game_start.strftime("%H:%M:%S")
    headers["Variant"] = game.variant_name

    if game.initial_fen and game.initial_fen != "startpos":
        headers["Setup"] = 1
        headers["FEN"] = game.initial_fen

    if game.white.rating:
        headers["WhiteElo"] = game.white.rating
    if game.white.title:
        headers["WhiteTitle"] = game.white.title

    return headers


def save_pgn_record(event: EventType, config: Configuration, user_name: str) -> None:
    """
    Write the game PGN record to a file.

    :param event: A local_game_done event from the control queue.
    :param config: The user's bot configuration.
    :param user_name: The bot's name.
    """
    if not config.save_pgn or not config.pgn_directory:
        return

    pgn = event["game"]["pgn"]
    pgn_headers = chess.pgn.read_headers(io.StringIO(pgn))
    if pgn_headers is None:
        return

    game_id = event["game"]["id"]
    white_name = pgn_headers["White"]
    black_name = pgn_headers["Black"]
    game_is_over = event["game"]["complete"]

    os.makedirs(config.pgn_directory, exist_ok=True)
    game_path = get_game_file_path(config, game_id, white_name, black_name, user_name, game_is_over)
    single_game_path = get_game_file_path(config, game_id, white_name, black_name, user_name, game_is_over, force_single=True)
    write_mode = "w" if game_path == single_game_path else "a"
    logger.debug(f"Writing PGN game record to: {game_path}")
    with open(game_path, write_mode) as game_file:
        game_file.write(pgn + "\n\n")

    if os.path.exists(single_game_path) and game_path != single_game_path:
        os.remove(single_game_path)


def intro() -> str:
    """Return the intro string."""
    return fr"""
    .   _/|
    .  // o\
    .  || ._)  lichess-bot {__version__} on {platform.system()} {platform.release()}
    .  //__\
    .  )___(   Play on Lichess with a bot
    """


auto_log_directory = "lichess_bot_auto_logs"
active_game_log_directory = ".active"


def log_python_and_libraries() -> None:
    """Log the installed libraries and the python version."""
    logger.debug(f"Python version: {'.'.join(map(str, sys.version_info))}")
    text = "Installed libraries:\n"
    distributions = importlib.metadata.distributions()
    for distribution in distributions:
        text += f"{distribution.metadata['Name']}=={distribution.version}\n"
    text += "\n"
    logger.debug(text)


def start_lichess_bot() -> None:
    """Parse arguments passed to lichess-bot.py and starts lichess-bot."""
    parser = argparse.ArgumentParser(description="Play on Lichess with a bot")
    parser.add_argument("-u", action="store_true", help="Upgrade your account to a bot account.")
    parser.add_argument("-v", action="store_true", help="Make output more verbose. Include all communication with lichess.")
    parser.add_argument("--config", help="Specify a configuration file (defaults to ./config.yml).")
    parser.add_argument("-l", "--logfile", help="Record all console output to a log file.", default=None)
    parser.add_argument("--disable_auto_logging", action="store_true", help="Disable automatic logging.")
    parser.add_argument("--one-game", action="store_true", help="Play exactly one completed game and then exit cleanly.")
    parser.add_argument("--challenge",
                        metavar="USERNAME",
                        help="Challenge one user once, then exit after that game or attempt.")
    args = parser.parse_args()

    logging_level = logging.DEBUG if args.v else logging.INFO
    logging_configurer(logging_level, args.logfile, args.disable_auto_logging)
    logger.info(intro(), extra={"highlighter": None})

    CONFIG = load_config(args.config or "./config.yml")
    if not args.disable_auto_logging:
        with open(os.path.join(auto_log_directory, "config.log"), "w") as config_log:
            log_config(CONFIG.config, config_log.write)
    logger.info("Checking engine configuration ...")
    with engine_wrapper.create_engine(CONFIG):
        pass
    logger.info("Engine configuration OK")

    max_retries = CONFIG.engine.online_moves.max_retries
    check_python_version()
    log_python_and_libraries()
    li = lichess.Lichess(CONFIG.token, CONFIG.url, __version__, logging_level, max_retries)

    user_profile = li.get_profile()
    username = user_profile["username"]
    is_bot = user_profile.get("title") == "BOT"
    logger.info(f"Welcome {username}!")

    if args.u and not is_bot:
        is_bot = upgrade_account(li)

    if is_bot:
        start(li,
              user_profile,
              CONFIG,
              logging_level,
              args.logfile,
              args.disable_auto_logging,
              args.one_game or bool(args.challenge),
              args.challenge)
    else:
        logger.error(f"{username} is not a bot account. Please upgrade it to a bot account!")
    logging.shutdown()


def check_python_version() -> None:
    """Raise a warning or an exception if the version isn't supported or is deprecated."""
    def version_numeric(version_str: str) -> list[int]:
        return [int(n) for n in version_str.split(".")]

    python_deprecated_version = version_numeric(versioning_info["deprecated_python_version"])
    python_good_version = version_numeric(versioning_info["minimum_python_version"])
    version_change_date = versioning_info["deprecation_date"]
    this_python_version = list(sys.version_info[0:2])

    def version_str(version: list[int]) -> str:
        return f"Python {'.'.join(str(n) for n in version)}"

    upgrade_request = (f"You are currently running {version_str(this_python_version)}. "
                       f"Please upgrade to {version_str(python_good_version)} or newer")
    out_of_date_error = RuntimeError("A newer version of Python is required "
                                     f"to run this version of lichess-bot. {upgrade_request}.")
    out_of_date_warning = ("A newer version of Python will be required "
                           f"on {version_change_date} to run lichess-bot. {upgrade_request} before then.")

    this_lichess_bot_version = version_numeric(__version__)
    lichess_bot_breaking_version = list(version_change_date.timetuple()[0:3])

    if this_python_version < python_deprecated_version:
        raise out_of_date_error

    if this_python_version == python_deprecated_version:
        if this_lichess_bot_version < lichess_bot_breaking_version:
            logger.warning(out_of_date_warning)
        else:
            raise out_of_date_error


def start_program() -> None:
    """Start lichess-bot and restart when needed."""
    multiprocessing.set_start_method("spawn")
    try:
        while should_restart():
            disable_restart()
            # Restart on network errors.
            try:
                start_lichess_bot()
            except RequestException:
                stop.restart = True
                logger.exception("Restarting lichess-bot due to a network error:")
            if stop.terminated or stop.force_quit:
                logger.info("Termination requested - stopping restart cycle")
                break
            time.sleep(10 if should_restart() else 0)
    except Exception:
        logger.exception("Quitting lichess-bot due to an error:")
