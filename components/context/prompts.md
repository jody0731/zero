# System

## occasion_line
Your context is near its limit.

## occasion_refused
The model server refused the request because the context was too long.

## occasion_user
The user requested compaction.

## occasion_zero
You requested compaction.

## occasion_fresh
This conversation continues in a fresh context.

## fresh_context
Your new context starts from the handoff alone.

## latest_step
The latest step remains in context.

## latest_steps
The latest steps remain in context.

## answer_kept
The retained steps begin with your answer to the last request before them.

## candidates
Candidate skills currently loaded:
{lines}

## turn_usage
Usage over {steps} {unit}: {used}, including {reread} for rereads.

# Tools

## compact
Reduce context before your next step. A handoff summarizes earlier work and retains recent steps. Clearing outputs saves bulky older results to files in one pass and keeps the conversation verbatim. The log retains both. Automatic compaction runs near the context limit.

- `mode` (string, optional): handoff (default) or clear_outputs (zero model calls).

- `instructions` (string, optional): Additional information to preserve in the handoff.

```json
{"parameters":{"mode":{"enum":["handoff","clear_outputs"]}}}
```

# Notices

## handoff
<notice from="compaction">
{occasion} {replaced}{answered} Write a handoff for yourself using the headings below. The log retains the full conversation. Copy names, paths, numbers, commands and errors exactly. The session appends attachment and saved output references automatically.

## Current state & answer
Summarize requests and corrections in order, your answers, work completed, evidence and running jobs.

## Decisions & constraints
Record scope, preferences, decisions and reasons.

## Open questions
List unresolved issues and blockers.

## Active skills to keep
List one exact name per line for each skill you still need, or (none).{carry}

## Next steps
Describe work in progress and what comes next.{asked}

Write only the handoff.
</notice>

## context_size
<notice from="compaction">
Your context is {tokens} tokens. Reading it again costs {step} per step.{turn}
</notice>

## compacted
<notice from="compaction">
Compacted {when}: {what}{size}{asked}
</notice>

## handoff_header
<notice from="compaction">
Compacted {when}: the conversation before this point is replaced by this handoff, which you wrote. The session's log keeps all of it, and the outputs cleared from view are saved whole in the files named.
</notice>
