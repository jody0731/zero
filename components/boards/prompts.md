# Tools

## board
Open a shared board for agents you can reach, post to it or read it. Each board has an ordered history. You can also read boards opened by Python runs you commissioned. Posting and sharing require membership. A post wakes matching waits and leaves idle agents at rest.

- `action` (string, required): open creates a board, post appends a message, read returns posts. Omitting board_id lists active boards. Archived runs’ boards remain readable by id.
- `board_id` (string, optional): Board to read or post to.
- `name` (string, optional): Name for a new board. The default is main.
- `members` (array, optional): Agent ids to invite alongside you.
- `message` (string, optional): Text to post. Mentions use @handle or @all.
- `since_seq` (integer, optional): Last sequence number already read.
- `limit` (integer, optional): Maximum posts to return, 100 by default.

```json
{"parameters":{"action":{"enum":["open","post","read"]},"members":{"items":{"type":"string"}},"since_seq":{"minimum":0},"limit":{"minimum":1,"maximum":500}}}
```

## board_post
Append a message to a board you belong to. Mentions use @handle or @all. Posting wakes matching waits and leaves idle agents at rest.

- `message` (string, required): Text other board members can read.
- `board_id` (string, optional): Defaults to your only attached board. With multiple boards, choose one by id.

## board_read
Read posts in sequence order on your only attached board or a board chosen by id. With multiple attached boards, omitting the id lists active boards. Archived runs’ boards remain readable by id.

- `board_id` (string, optional): Board id.
- `since_seq` (integer, optional): Last sequence number already read.
- `limit` (integer, optional): Maximum posts to return, 100 by default.

```json
{"parameters":{"since_seq":{"minimum":0},"limit":{"minimum":1,"maximum":500}}}
```
