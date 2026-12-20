"""Direct status display and fallback to full launch when no matching server answers."""

import json
import sys


def render(report, *, as_json=False):
    if as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(report["terminal"], end="")
    return 0


def passive(root):
    from client.transport import passive_status
    as_json = "--json" in sys.argv
    reply = passive_status(root, terminal=not as_json)
    if reply is None:
        return False
    render(reply, as_json=as_json)
    return True
