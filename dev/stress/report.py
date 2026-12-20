"""The stress run's findings in words: the baseline (each stage's wait at each
load, p50 / p95 / max), the stages that wait most at each load, and, given a
"before", a change's gate (`gate`): the full screen's loop held to a fixed
limit, every other stage to the worst of the befores, a stage past only when
past in every after, too few samples not judged, and a load where the change
ran more turns a second listed apart.

    python -m dev.stress.report RESULTS [RESULTS ...] [--before RESULTS ...]
prints the baseline of RESULTS, or, given befores, the gate's verdict on the
afters (RESULTS, one or more runs of the changed code). Befores and afters
run in the same sitting on the same machine: its load and its /tmp move the
tails (7.5.2's look through /tmp); two of each are the usual.
"""

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from dev.stress.probes import STAGE_NAMES  # noqa: E402

# The pipeline's parts in their order, by a stage's first word
GROUPS = (
    ("drawing", "The app's drawing (the full screen, headless)"),
    ("outside", "The socket, from outside (a fixed cadence)"),
    ("socket", "The socket"),
    ("watchers", "The watchers"),
    ("admission", "Admission"),
    ("dispatch", "Dispatch"),
    ("locks", "The locks"),
    ("database", "The database"),
    ("logs", "The logs"),
    ("request", "Building a request"),
    ("model", "Model calls"),
    ("tools", "Tools"),
    ("sandbox", "The sandbox"),
    ("subagents", "Subagents"),
    ("hooks", "The other hooks"),
    ("python", "Python's one thread"),
    ("message", "A message, as its session saw it"),
)
# Stages whose time is mostly what the run asked for, or a pace ZERO keeps on
# purpose: the model server's pacing, a wait for a subagent, a turn's sum,
# and a watch's drafts at most every 0.1 s
# (server.py's DRAFT_EVERY_SECONDS). They are in the baseline, not in "waits
# most".
SCENARIO = {
    "watchers: an event's wait to go out",
    "model: a call, whole", "model: the first chunk", "tools: wait",
    "tools: start_subagent", "tools: bash",
    "message: a turn, whole (sent to its end)", "message: a plain turn, whole",
    "message: a subagent turn, whole",
    "message: the first word's wait (sent to the first reply)",
    "hooks: approve", "hooks: step_end", "hooks: before_tool",
}
# Parts whose time holds others' (a message's wait holds admission's, which
# holds the locks'): "what a message sees". The rest are where it comes from.
HOLDERS = ("message", "admission", "socket", "dispatch", "subagents", "outside",
           "tools")
# A comparison's slack, past the worst of the befores: two runs of the same
# code differ by a median of 3-21% at p95 a stage, more where samples are few
SLACK_SHARE = 0.25
SLACK_SECONDS = 0.001
# What a person sees, the full screen's drawing loop (a stage's name starts
# so), is held to a fixed limit, not to the before: its tail swings more
# between two runs of the same code than the slack (13 to 21 ms at one
# session in nine runs, 7.5.2), so one frame at 60 Hz is inside its noise;
# two frames is one frame dropped
SCREEN_LOOP = "drawing: the loop's wait"
SCREEN_LIMIT_SECONDS = 2 / 60
# Below this sample count, the verdict lists the stage without judging its p95.
MIN_SAMPLES = 20


def group_of(stage):
    return stage.split(":", 1)[0]


def is_count(stage):
    return stage.endswith("(count)")


def cell(found, stage):
    if found is None:
        return "–"
    if is_count(stage):
        return f"{found['p50']:.0f} / {found['p95']:.0f} / {found['max']:.0f}"
    return " / ".join(milliseconds(found[k]) for k in ("p50", "p95", "max"))


def milliseconds(seconds):
    ms = seconds * 1000
    if ms >= 100:
        return f"{ms:,.0f}"
    if ms >= 1:
        return f"{ms:.1f}"
    return f"{ms:.2f}"


def ordered_stages(levels):
    seen = []
    for level in levels:
        for stage in level.get("stages", {}):
            if stage not in seen:
                seen.append(stage)
    order = {name: i for i, name in enumerate(STAGE_NAMES)}
    groups = {name: i for i, (name, _) in enumerate(GROUPS)}
    return sorted(seen, key=lambda s: (groups.get(group_of(s), len(groups)),
                                       order.get(s, len(order)), s))


def waits_most(level, holders, count=5):
    """The pipeline's stages with the longest p95 at a load (the scenario's
    own waits and the counts left out): those whose time holds others'
    (`holders` True), or those it comes from."""
    stages = [(found["p95"], stage) for stage, found in level["stages"].items()
              if stage not in SCENARIO and not is_count(stage)
              and (group_of(stage) in HOLDERS) == holders]
    return [stage for _, stage in sorted(stages, reverse=True)[:count]]


def markdown(results):
    levels = results["levels"]
    loads = [level["load"] for level in levels]
    label = f" ({results['label']})" if results.get("label") else ""
    lines = [
        f"# The stress run{label}",
        "",
        f"Started {results['started']}; Python {results['python']}, the GIL "
        f"{'on' if results['gil'] else 'off'}, {results['cores']} cores; the model "
        f"server's first chunk after {results['first_chunk_seconds']} s, then a "
        f"chunk every {results['chunk_gap_seconds']} s. Each cell: p50 / p95 / max, "
        "in milliseconds (a count where the stage counts).",
        "",
        "## Checks",
        "",
        "| Load | Window (s) | Turns each | Answered right | Turns a second | "
        "Server traceback | Outside probe failed | Left over | Stopped early |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for level in levels:
        checks = level.get("checks", {})
        lines.append(
            f"| {level['load']} | {level.get('seconds', 0):.0f} | "
            f"{level.get('turns_each', '–')} | "
            f"{checks.get('turns_answered_right')}/{checks.get('turns_planned')} | "
            f"{checks.get('turns_sent', 0) / max(level.get('seconds') or 1, 1):.1f} | "
            f"{'yes' if checks.get('server_traceback') else 'no'} | "
            f"{checks.get('outside_probe_failures')} | "
            f"{level.get('left_over') or 'nothing'} | "
            f"{checks.get('strained') or ('no' if checks.get('whole') else 'cut')} |")
    lines += ["", "## The stages that wait most at each load", "",
              "The pipeline's stages by p95, the scenario's own waits (the model "
              "server's pacing, a wait for a subagent, whole turns) and the "
              "watchers' draft pace left out. What a message sees holds the "
              "time of where it comes from.", ""]
    for holders, title in ((True, "What a message sees"),
                           (False, "Where it comes from")):
        lines += [f"**{title}**", ""]
        for level in levels:
            named = ", ".join(
                f"{stage} ({milliseconds(level['stages'][stage]['p95'])} ms)"
                for stage in waits_most(level, holders))
            lines.append(f"- **{level['load']}**: {named}")
        lines.append("")
    lines += ["", "## CPU and memory (the server's process)", "",
              "| Load | CPU % of a core, p50 / p95 / max | Its commands' CPU %, p50 / "
              "max | Threads, max | RSS MiB, max | Probes' own MiB |",
              "|---|---|---|---|---|---|"]
    for level in levels:
        res = level.get("resources", {})

        def three(name, keys=("p50", "p95", "max")):
            found = res.get(name)
            if not found:
                return "–"
            return " / ".join(f"{found[k]:.0f}" for k in keys)

        probe = (level.get("probe_bytes") or 0) / 2**20
        lines.append(f"| {level['load']} | {three('cpu_percent')} | "
                     f"{three('commands_cpu_percent', ('p50', 'max'))} | "
                     f"{three('threads', ('max',))} | {three('rss_mib', ('max',))} | "
                     f"{probe:.1f} |")
    held = [s for s in ordered_stages(levels) if s.endswith(", hold")]
    lines += ["", "## The locks, held (their holds' sum, a share of the window)", "",
              "A lock held near all of the window is a part that runs one at a "
              "time: a ceiling on the turns a second.", "",
              "| Lock | " + " | ".join(str(n) for n in loads) + " |",
              "|---|" + "---|" * len(loads)]
    for stage in held:
        cells = []
        for level in levels:
            found = level["stages"].get(stage)
            seconds = level.get("seconds") or 0
            cells.append(f"{100 * found['total'] / seconds:.0f}%" if found and seconds
                         else "–")
        name = stage.split(": ", 1)[1].removesuffix(", hold")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    stages = ordered_stages(levels)
    for group, title in GROUPS:
        mine = [s for s in stages if group_of(s) == group]
        if not mine:
            continue
        lines += ["", f"## {title}", "",
                  "| Stage | " + " | ".join(str(n) for n in loads) + " |",
                  "|---|" + "---|" * len(loads)]
        for stage in mine:
            cells = [cell(level["stages"].get(stage), stage) for level in levels]
            lines.append(f"| {stage.split(': ', 1)[1]} | " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)


def turns_a_second(level):
    """The turns a load's sessions sent a second, or None if not recorded."""
    seconds = level.get("seconds")
    sent = level.get("checks", {}).get("turns_sent")
    return sent / seconds if seconds and sent is not None else None


def gate(befores, afters, share=SLACK_SHARE, seconds=SLACK_SECONDS):
    """The gate's verdict on `afters` (runs of the changed code) against
    `befores` (runs of the code before it), as lists of what each part found:
    "screen": [(load, stage, [each after's p95])] the full screen's loop
    past SCREEN_LIMIT_SECONDS in every after; "past": [(load, stage, the
    befores' worst p95, [each after's p95])] another stage past that worst,
    beyond the slack, in every after; "busier": the same at a load where every
    after ran more turns a second than every before, beyond the slack (a
    closed loop's tail at more work on the same CPUs, as 7.5.2's): listed, not
    failing; "few": [(load, stage)] fewer than MIN_SAMPLES in a run. The gate
    is met when "screen" and "past" are empty."""
    worst, fewest, busiest = {}, {}, {}
    for before in befores:
        for level in before["levels"]:
            load = level["load"]
            rate = turns_a_second(level)
            if rate is not None:
                busiest[load] = max(busiest.get(load, 0.0), rate)
            for stage, was in level["stages"].items():
                key = (load, stage)
                worst[key] = max(worst.get(key, 0.0), was["p95"])
                fewest[key] = min(fewest.get(key, was["count"]), was["count"])
    nows, rates = {}, {}
    for after in afters:
        for level in after["levels"]:
            rates.setdefault(level["load"], []).append(turns_a_second(level))
            for stage, now in level["stages"].items():
                nows.setdefault((level["load"], stage), []).append(now)
    found = {"screen": [], "past": [], "busier": [], "few": []}
    for (load, stage), now in nows.items():
        if is_count(stage):
            continue
        p95s = [n["p95"] for n in now]
        if min(n["count"] for n in now) < MIN_SAMPLES:
            found["few"].append((load, stage))
        elif stage.startswith(SCREEN_LOOP):
            if len(now) == len(afters) and min(p95s) > SCREEN_LIMIT_SECONDS:
                found["screen"].append((load, stage, p95s))
        elif (load, stage) not in worst:
            continue
        elif fewest[(load, stage)] < MIN_SAMPLES:
            found["few"].append((load, stage))
        else:
            limit = worst[(load, stage)] * (1 + share) + seconds
            if len(now) < len(afters) or min(p95s) <= limit:
                continue
            busier = load in busiest and all(
                rate is not None and rate > busiest[load] * (1 + share)
                for rate in rates[load])
            part = "busier" if busier else "past"
            found[part].append((load, stage, worst[(load, stage)], p95s))
    for part in found.values():
        part.sort()
    return found


def verdict_lines(found, befores, afters):
    """The gate's verdict in words: its rule, then each part's stage-loads."""
    def each(p95s):
        return " / ".join(milliseconds(p) for p in p95s)

    lines = [
        f"The gate ({befores} before(s), {afters} after(s)): the full screen's "
        f"loop at most {milliseconds(SCREEN_LIMIT_SECONDS)} ms at p95; every "
        f"other stage at or under the worst before by "
        f"{SLACK_SHARE:.0%} and {milliseconds(SLACK_SECONDS)} ms, past only when "
        f"past in every after; a stage under {MIN_SAMPLES} samples not judged."]
    if found["screen"] or found["past"]:
        lines.append("")
    for load, stage, p95s in found["screen"]:
        lines.append(f"{load:>4}  {stage}: p95 {each(p95s)} ms, past "
                     f"{milliseconds(SCREEN_LIMIT_SECONDS)}")
    for load, stage, was, p95s in found["past"]:
        lines.append(f"{load:>4}  {stage}: p95 {milliseconds(was)} -> "
                     f"{each(p95s)} ms")
    if found["busier"]:
        lines += ["", "Past the before at a load where the afters ran more turns "
                  "a second (not failing):"]
        for load, stage, was, p95s in found["busier"]:
            lines.append(f"{load:>4}  {stage}: p95 {milliseconds(was)} -> "
                         f"{each(p95s)} ms")
    if found["few"]:
        lines += ["", f"Not judged, under {MIN_SAMPLES} samples: "
                  f"{len(found['few'])} stage-load(s)"]
    failing = len(found["screen"]) + len(found["past"])
    lines += ["", f"{failing} stage-load(s) past the gate" if failing
              else "The gate is met"]
    return lines


def compare(befores, afters, share=SLACK_SHARE, seconds=SLACK_SECONDS):
    """Evaluate `afters` against `befores`: (verdict_text, passed, found)."""
    found = gate(befores, afters, share=share, seconds=seconds)
    passed = not (found["screen"] or found["past"])
    text = "\n".join(verdict_lines(found, len(befores), len(afters)))
    return text, passed, found


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dev.stress.report")
    parser.add_argument("results", nargs="+", help="a run's results; given "
                        "befores, the afters, one or more runs of the change")
    parser.add_argument("--before", nargs="+", help="results of the code before "
                        "the change, one or more runs")
    args = parser.parse_args(argv)
    afters = [json.loads(Path(p).read_text()) for p in args.results]
    if not args.before:
        for after in afters:
            print(markdown(after))
        return 0
    befores = [json.loads(Path(p).read_text()) for p in args.before]
    text, passed, _ = compare(befores, afters)
    print(text)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
