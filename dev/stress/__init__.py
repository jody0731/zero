"""The stress run: ZERO's real server under many sessions at once, every stage
of its pipeline timed; run before a change as its "before", and after it.

run.py drives it: for each load (1, 10, 50, 100, 200 sessions by default) a
throwaway home, the model server (model_server.py: the scripted model over
HTTP, a reply chosen from the conversation it is sent, paced), the probed
server (probed_server.py: the real server with probes.py's timers put in from
outside, so nothing ZERO ships changes), the full screen headless
(screen_probe.py), and the sessions themselves, each a closed loop of turns
through the real client. report.py writes the baseline and compares a run with
it. Nothing here ships (dev/), and nothing here costs: no model is paid.
"""
