"""ZERO's server: the one process that runs every live session.

`zero` starts it as the transient unit zero-server (client/launcher.py), or `zero
server` runs it in the terminal; both come here, so the client's command never
loads the server's code (the layer check). It serves until idle for the
configured minutes, reading the user's config.toml again whenever it changes.
The evals' server is dev/evalkit/eval_host.py, so a ZERO
shipped without dev/ has none.
"""

import argparse
import os
import signal
import sys
from contextlib import ExitStack
from pathlib import Path


def run_with_subreaper(command, log_file=None):
    """Own server admission until the child and its adopted commands exit."""
    import operating_system
    from operating_system import home_lock
    from operating_system import process_identity
    from paths import Paths

    if not operating_system.services.needs_supervisor:
        raise ValueError("This host starts servers directly.")
    process_identity.enable_subreaper()
    os.environ.pop(home_lock.LOCK_FD_ENV, None)
    paths = Paths()
    try:
        lease = home_lock.acquire_server_lock(paths)
    except home_lock.HomeLockBusy as error:
        print(error, file=sys.stderr)
        return 1

    from operating_system import services

    return services.supervise(paths, lease, command, log_file)


def subreaper_main(argv):
    parser = argparse.ArgumentParser(prog="zero server --subreaper")
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("A server command is required.")
    return run_with_subreaper(command, args.log_file)


if __name__ == "__main__":
    # Run as a script: ZERO's folder in place of this one, whose names
    # (sessions, jobs) would hide ZERO's own
    folder = str(Path(__file__).resolve().parents[1])
    # With -I (ZERO's own Pythons), which leaves this one out, before
    # the rest
    if sys.flags.safe_path:
        sys.path.insert(0, folder)
    else:
        sys.path[0] = folder
    from installation.install_folder import hold_engine
    hold_engine()
    if sys.argv[1:2] == ["--check-home"] and len(sys.argv) == 3:
        from paths import check_home

        try:
            check_home(Path(sys.argv[2]))
        except (ValueError, OSError) as error:
            sys.exit(str(error))
        sys.exit(0)
    if sys.argv[1:2] == ["--subreaper"]:
        sys.exit(subreaper_main(sys.argv[2:]))
else:
    # Library callers construct Config before passing it to build_runtime.
    # Only the standalone server owns that ordering and can defer discovery.
    import assembly

from operating_system import process_identity
import operating_system
import settings
from paths import Paths
from server.runtime import Runtime
from server.server import AlreadyRunning, Server, take_lock


def build_runtime(
    paths,
    make_session=None,
    config=None,
    limits=None,
    *,
    model=None,
    mode=None,
    default_model=None,
    prepared_home=None,
    **service_options,
):
    """ZERO's runtime, put together as the server runs it: the assembly's
    sessions, modes and services. `make_session`: in place of the assembly's
    (tests, the evals); `limits` over the config's for the assembly's.
    `service_options` go to `assembly.services`."""
    import assembly

    # Establish capabilities before any admission takes a session lock.
    operating_system.probe()
    paths = paths.for_server()
    config = config or (lambda: settings.DEFAULTS)
    if make_session is None:
        make_session = assembly.server_session_maker(paths, config, limits)
    services = assembly.services(config, **service_options)
    return Runtime(
        paths,
        make_session,
        assembly.mode_rows(),
        services=services,
        config=config,
        model=model,
        mode=mode,
        default_model=default_model,
        networks=assembly.network_rows(),
        prepared_home=prepared_home,
    )


def run(paths, model=None, log_file=None, chdir_state=False):
    """Start the runtime only after this process owns server admission."""
    paths = paths.for_server()
    supervised = operating_system.services.needs_supervisor
    if supervised and not os.environ.get(process_identity.UNIT_ENV):
        process_identity.enable_subreaper()
    with ExitStack() as held:
        lease = held.enter_context(take_lock(paths))
        role = None
        if supervised:
            role = held.enter_context(process_identity.bind_role(paths.home, "server"))
        prepared_home = paths.make()
        if chdir_state:
            os.chdir(paths.state)
        if log_file is not None:
            from operating_system import logs
            held.enter_context(logs.redirect(log_file))
        # Component imports and native capability trials are independent.
        # Both must finish before any recovery, admission or listener.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="host-check") as pool:
            profile = pool.submit(operating_system.probe)
            import assembly
            config = settings.Config()
            profile.result()
        runtime = build_runtime(paths, config=config, model=model, prepared_home=prepared_home)
        Server(runtime, paths, lock=lease, role=role).serve()


def parser():
    parser = argparse.ArgumentParser(prog="zero server")
    parser.add_argument("--model", help="new sessions' default model")
    parser.add_argument("--log-file", type=Path, help="rotate server output here")
    return parser


def main(argv=None):
    args = parser().parse_args(argv)
    chdir_state = args.log_file is not None or bool(os.environ.get(process_identity.UNIT_ENV))
    try:
        run(Paths(), args.model, log_file=args.log_file, chdir_state=chdir_state)
    except AlreadyRunning as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
