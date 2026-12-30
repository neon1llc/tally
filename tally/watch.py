"""tally/watch.py - Refresh the record when a log changes, so a row shows within seconds of its step ending."""
import os
import time

from .store import HOME

POLL = 5  # seconds between looks at the logs
QUEUE_EVERY = 60  # rows queued by cloud workers leave no local log, so look for them on a timer
RECENT_EVERY = 60  # GitHub runs of repositories that changed lately: a handful of API calls
FULL_EVERY = 900  # every repository, job outcomes and session costs: over a hundred calls
CHILD_LIMIT = 1800
LONGEST_GAP = 30  # a refresh that took a quarter of an hour once held back the next ones for an hour


def newest(sources) -> float:
    """The latest change time across the logs; 0 when there are none."""
    latest = 0.0
    for _, path in sources:
        try:
            latest = max(latest, os.path.getmtime(path))
        except OSError:
            pass
    return latest


def watch(refresh, start_slow, home=HOME, sleep=time.sleep, clock=time.monotonic, rounds=None, quiet=lambda: float("inf")) -> int:
    """The loop the background service runs. `refresh` is quick and runs here; `start_slow(recent)` starts GitHub and the other slow
    work in its own process, so a row never waits for it. A refresh that takes long waits longer before the next.
    `quiet` gives the seconds since the full pass last got on: only one that stopped getting on is killed."""
    from .cli import log_sources

    seen, last, gap = None, None, 0.0
    slow = {False: [FULL_EVERY, None, None], True: [RECENT_EVERY, None, None]}  # recent or not: how often, last start, process
    while rounds is None or rounds > 0:
        now = clock()
        for recent, work in slow.items():  # each on its own timer: a long full pass must not hold back the latest runs
            every, started, child = work
            if child is not None and child.poll() is None:
                if now - started > CHILD_LIMIT and (recent or quiet() > CHILD_LIMIT):
                    child.kill()  # stuck: the next look starts a new one
            elif started is None or now - started >= every:
                work[1:] = now, start_slow(recent)
        latest = newest(log_sources(home))
        if (latest != seen or now - last >= QUEUE_EVERY) and (last is None or now - last >= gap):
            try:
                refresh()
            except Exception as error:  # already recorded for the health check; keep watching
                print(f"watch: {type(error).__name__}: {error}", flush=True)
            done = clock()
            seen, last, gap = latest, done, min(LONGEST_GAP, max(POLL, 4 * (done - now)))
        sleep(POLL)
        rounds = None if rounds is None else rounds - 1
    return 0
