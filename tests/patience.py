"""The one real-time limit a test may give anything.

A busy CI runner stops a whole test process for seconds at a time. A test that
gives a healthy thread, request or child process 5 seconds fails there now and
then, on somebody else's pull request, for no reason anyone can find.

So a test waits for the thing itself (an event, a reply, a line of output), and
says how long to wait only so that a real hang ends the test:

    assert done.wait(HANG), "the worker never answered"

HANG costs nothing when the test passes and is never tuned. To show that
something does NOT happen, or happens after a while, do not wait: give the code
a clock of its own and move it (tests/lifecycle_clock.py, ManualClock).
tests/test_no_real_time.py refuses new short limits and sleeps.
"""

HANG = 120.0
