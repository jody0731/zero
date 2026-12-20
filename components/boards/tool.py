"""Board operations in an agent's own scope."""

from typing import Literal

from components.boards.prompts import PROMPTS
from core.tools import tool


@tool(PROMPTS, injected=("session_boards", "idempotency_key"),
      ready=lambda context: context.get("session_boards") is not None,
      traits=("changing",), read_only=lambda args: args.get("action") == "read")
def board(action: Literal["open", "post", "read"], board_id: str = None, name: str = "main",
          members: list = None, message: str = None, since_seq: int = 0, limit: int = 100,
          session_boards=None, idempotency_key=None):
    return session_boards.call(
        action, board_id=board_id, name=name, members=members, message=message,
        since_seq=since_seq, limit=limit, key=idempotency_key,
    )


TOOLS = (board,)
