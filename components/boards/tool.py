"""Board operations in an agent's own scope."""

from typing import Literal

from components.boards.prompts import PROMPTS
from core.tools import tool


def enabled(context):
    agents = context.get("session_subagents")
    return agents is not None and agents.can_start() and "session_boards" in context


def attached(context):
    boards = context.get("session_boards")
    return boards is not None and boards.attached()


@tool(PROMPTS, injected=("session_boards", "idempotency_key"), ready=enabled, traits=("changing",))
def board(action: Literal["open", "post", "read"], board_id: str = None, name: str = "main",
          members: list = None, message: str = None, since_seq: int = 0, limit: int = 100,
          session_boards=None, idempotency_key=None):
    return session_boards.call(
        action, board_id=board_id, name=name, members=members, message=message,
        since_seq=since_seq, limit=limit, key=idempotency_key,
    )


@tool(PROMPTS, injected=("session_boards", "idempotency_key"), ready=attached, traits=("changing",))
def board_post(message: str, board_id: str = None, session_boards=None, idempotency_key=None):
    return session_boards.call("post", attached=True, board_id=board_id, message=message, key=idempotency_key)


@tool(PROMPTS, injected=("session_boards",), ready=attached, traits=("changing", "side_by_side"))
def board_read(board_id: str = None, since_seq: int = 0, limit: int = 100, session_boards=None):
    return session_boards.call("read", attached=True, board_id=board_id, since_seq=since_seq, limit=limit)


TOOLS = (board, board_post, board_read)
