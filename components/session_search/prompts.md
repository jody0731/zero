# Tools

## search_sessions
Search active records in the session logs visible to you, running or done, this one included (after the others): user messages, notices, your replies (not your thinking), tool calls with their results as you saw them (not this tool's own), compaction handoffs, and pre-compaction records in this session's log. With query alone: matching sessions, best first, each with match count and best snippet. With query and session: matching records in that session. With session and around: whole records around that seq; with session alone: its first records. Matches every word by default (whole words, case and accents folded), falling back to any word when none hold all; supports OR, "phrases", and word*. Rewound records and ancestor turns after a fork's cutoff are omitted. Runs outside the sandbox.

- `query` (string, optional): Words to find.
- `session` (string, optional): A session's id, or its start: the session to search in, or to read near a record in.
- `around` (integer, optional): A record's number in that session (a result's #): the records near it, whole; a number past the last record reads the last ones.
- `count` (integer, optional): Maximum number of matches (default {match_count}) or records on each side of around (default {side_count}).
