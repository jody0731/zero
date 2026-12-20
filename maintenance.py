"""Detached entry running on the verified target engine.

This is the only process that needs both the offline home converter and
the protocol client. The running server and all UI processes stay separate.
"""

from pathlib import Path
import subprocess
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from apps.http_door import launcher as web
from client import launcher
from installation import coordinator, install_folder
from paths import Paths


class Services:
    def __init__(self, locations):
        self.paths = locations

    def hello(self):
        result = launcher.hello(self.paths)
        if result and (result["development"] or "updates" not in result["features"]):
            raise install_folder.Busy("Stop the other ZERO server before updating this installation.")
        return result

    def quiesce(self, server):
        result = launcher.shutdown(self.paths, protocol=server["protocol"], reason="restart")
        if not result.get("stopping"):
            busy = result.get("busy_with")
            detail = launcher.busy_text(busy) if busy else "another request is in progress"
            raise install_folder.Busy(f"Update paused because {detail}. Finish the work and retry.")

    def recover(self):
        import home_update
        return home_update.recover(self.paths.home, home_update.destinations(self.paths.home))

    def update(self):
        import home_update
        return home_update.update_locked(self.paths.home)

    def verify(self):
        import home_update
        home_update.verify(self.paths.home)

    def restart(self, version, restart_web):
        store = install_folder.installed()
        if store and store.release(version) != install_folder.release_folder():
            # Rollback must speak the previous engine's own protocol and features.
            engine = store.newest(self.paths.home, version=version, verify_payload=True)
            subprocess.run([*coordinator.maintenance_command(engine), "restart",
                            "web" if restart_web else "cli"],
                           check=True, timeout=2 * coordinator.START_SECONDS)
            return
        hello = launcher.ensure_server(self.paths)
        if hello["version"] != version or hello["development"] or "updates" not in hello["features"]:
            raise install_folder.InstallError("The restarted server is running a different engine.")
        # A command-only installation keeps HTTP on demand until its first use.
        if restart_web:
            web.ensure_door(self.paths, seconds=coordinator.START_SECONDS)


def main(mode, operation_id):
    locations = Paths().for_server()
    if mode == "restart":
        return Services(locations).restart(install_folder.release_folder().name, operation_id == "web")
    coordinator.run(install_folder.installed(), locations, Services(locations), operation_id,
                    recovering=mode == "recover")


if __name__ == "__main__":
    main(*sys.argv[1:])
