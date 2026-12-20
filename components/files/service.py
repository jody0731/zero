"""Workspace folders for a person's picker, without reading file contents.

Not a looking message: ZERO's own commands cannot use this user-facing
operation to list folders outside their sandbox.
"""

from components.files import folders
from components.files.seen import written_there
from server.services import Refused, Service


class FilesService(Service):
    name = "files"

    def fork_effects(self, sid, left):
        return written_there(left)

    def messages(self):
        return {"workspace/list": self.list_message}

    def list_message(self, request):
        given = request.get("path")
        after = request.get("after", "")
        if given is not None and not isinstance(given, str):
            raise Refused("path must be an absolute folder path")
        if not isinstance(after, str):
            raise Refused("after must be a folder name")
        try:
            return folders.page(given, after)
        except (OSError, RuntimeError, ValueError) as error:
            raise Refused(f"This folder cannot be opened: {error}") from error
