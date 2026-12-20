"""The full screen's requests thread (apps/tui/requests.py): in order, off
the drawing thread, with a cap on what waits."""

import threading
import time

from apps.tui.requests import Requests


def test_requests_run_in_order_and_hand_their_answers_back():
    handed = []
    requests = Requests(lambda work, *args: handed.append((work, args)))
    for number in range(5):
        requests.submit(lambda number=number: number, then=lambda n: n)
    assert requests.wait_answered(5)
    assert [args for _, args in handed] == [(n,) for n in range(5)]
    requests.stop()


def test_a_failed_request_goes_to_its_failed():
    handed = []
    requests = Requests(lambda work, *args: handed.append(work(*args)))

    def broken():
        raise OSError("no server")

    requests.submit(broken, then=lambda _: "then", failed=lambda e: str(e))
    assert requests.wait_answered(5)
    assert handed == ["no server"]
    requests.stop()


def test_past_the_cap_a_request_is_refused_at_once_not_queued():
    gate = threading.Event()
    refused = []
    requests = Requests(lambda work, *args: work(*args), waiting_max=2)
    # One runs, held; two wait; the fourth has no room
    requests.submit(lambda: gate.wait(10))
    # Taken by its thread, which runs side by side with this one
    deadline = time.monotonic() + 5
    while requests.waiting.qsize() and time.monotonic() < deadline:
        time.sleep(0.01)
    for _ in range(2):
        requests.submit(lambda: gate.wait(10))
    requests.submit(lambda: None, failed=refused.append)
    assert len(refused) == 1 and isinstance(refused[0], TimeoutError)
    assert "2 requests wait" in str(refused[0])
    gate.set()
    assert requests.wait_answered(5)
    requests.stop()


def test_a_full_lane_drains_and_exits_on_shutdown():
    started = threading.Event()
    release = threading.Event()
    requests = Requests(lambda callback, result: callback(result), waiting_max=1)
    replies = []

    def read():
        started.set()
        return release.wait(5)

    try:
        requests.submit(read, then=replies.append, lane="lookup")
        assert started.wait(5)
        requests.submit(lambda: 2, then=replies.append, lane="lookup")
        requests.stop()
    finally:
        release.set()
    assert requests.wait_answered(5)
    for worker in requests.threads.values():
        worker.join(2)
        assert not worker.is_alive()
    assert replies == [True, 2]
