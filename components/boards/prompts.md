# Tools

## board
Open a shared board for agents you can reach, post to it or read it. Each board has an ordered history. You can also read boards opened by agents you commissioned. Posting and sharing require membership. A post wakes matching waits and leaves idle agents at rest.

- `action` (string, required): open creates a board, post appends a message, read returns posts. The only attached board is the default. With several, read lists active boards. Archived runs’ boards remain readable by id.
- `board_id` (string, optional): Board to read or post to.
- `name` (string, optional): Name for a new board. The default is main.
- `members` (array, optional): Agent ids to invite alongside you.
- `message` (string, optional): Text to post. Mentions use @handle or @all.
- `since_seq` (integer, optional): Last sequence number already read.
- `limit` (integer, optional): Maximum posts to return, 100 by default.

```json
{"parameters":{"action":{"enum":["open","post","read"]},"members":{"items":{"type":"string"}},"since_seq":{"minimum":0},"limit":{"minimum":1,"maximum":500}}}
```
