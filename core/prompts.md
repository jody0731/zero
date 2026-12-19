# System

## effort_reset
Thinking effort reset from {effort} to Default for {model}.

# Notices

## reply_schema
<notice from="agent">
Your final reply for this turn is a single JSON value matching this schema.
{schema}
</notice>

## reply_repair
<notice from="agent">
The previous reply failed validation ({problem}). One correction is available. Your final reply is a single JSON value matching this schema.
{schema}
</notice>

## effort_selection
<notice from="environment">
{text}
</notice>

## fallback
<notice from="environment">
{main} failed ({error}). You are continuing this turn on {fallback}.
</notice>

## main_again
<notice from="environment">
You are running on {main} again.
</notice>

## switch
<notice from="environment">
{actor} changed these session settings.
{changes}
</notice>

## agent_event
<notice from="agent">
{text}
</notice>

## subagent_event
<notice from="subagent">
{text}
</notice>

## job_event
<notice from="job">
{text}
</notice>

## cut_off
<notice from="environment">
Your last reply hit the output limit and was cut off.
</notice>

## interrupted
<notice from="environment">
The user interrupted this turn.
</notice>

## empty
<notice from="environment">
Your last reply was empty.
</notice>

## timed_out
<notice from="environment">
This turn reached its timeout.
</notice>

## restarted
<notice from="environment">
This turn was cut off {ago} ago when the session stopped. The session has just restarted. Nothing has come from the user since.{extra}
</notice>

## rewound
<notice from="environment">
The user rewound this conversation. Continue from here. Files, memory and running work retain their current state.{effects}
</notice>

## blocked
<notice from="environment">
Blocked on approval (returned to caller).
</notice>
