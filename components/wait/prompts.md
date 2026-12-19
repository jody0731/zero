# Tools

## wait
Hold this turn until an event or deadline. There are no model calls while the turn is held. An arriving message is read at the next step. An explicit turn timeout continues to run.

- `until` (string, optional): message waits for your inbox by default. With agent_ids, any_settled and all_settled include agents waiting for answers. quiet means every target is idle with an empty inbox. any_event catches progress and returns current receipts including run boards, even at the deadline.
- `agent_ids` (array, optional): Observe agents and Python runs you started, or explicit contacts. Sharing a board or exchanging messages doesn't grant access to a peer's progress.
- `wait_seconds` (number, optional): Observer deadline in seconds, 50 by default. Zero checks immediately.
- `board_id` (string, optional): Watch for posts on a shared board with board_id and since_seq alone. Omit agent_ids for a peer's board posts or direct replies.
- `since_seq` (integer, optional): Last board sequence read. With one any_event target and no board_id, pass the receipt seq to include progress since that snapshot.
- `mentions` (array, optional): Handles to match on the board. @all reaches every handle.

```json
{"parameters":{"until":{"enum":["any_settled","all_settled","quiet","any_event","message"]},"agent_ids":{"items":{"type":"string"}},"wait_seconds":{"minimum":0,"maximum":3600},"since_seq":{"minimum":0},"mentions":{"items":{"type":"string"}}}}
```
