#!/usr/bin/env python3

import os
import select
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path


SECRETS_DIR = Path("/run/secrets")

# When the launcher runs with --no-net, the container has a private, empty
# network namespace. The only path out is a Unix socket bound in from the host,
# relayed onto the container's own loopback so that an unmodified
# `baseURL: http://127.0.0.1:<port>/v1` keeps working.
LLM_SOCKET = Path(os.environ.get("OPENCODE_LLM_SOCKET", "/run/llm/llm.sock"))
LLM_PORT = os.environ.get("OPENCODE_LLM_PORT", "11434")

DEFAULT_SCREEN = "1024x768x24"
XVFB_STARTUP_TIMEOUT = 10.0

def env_var_name(secret_name: str) -> str:
    return secret_name.upper().replace("-", "_").replace(".", "_")


def load_secrets(secrets_dir: Path = SECRETS_DIR, environ: dict[str, str] | None = None) -> None:
    if not secrets_dir.is_dir():
        return

    environ = os.environ if environ is None else environ
    seen: dict[str, str] = {}  # normalized env var -> original filename
    for entry in secrets_dir.iterdir():
        if not entry.is_file():
            continue

        name = env_var_name(entry.name)
        if name in seen:
            raise RuntimeError(f"secret name collision: {seen[name]} and {entry.name} -> {name}")

        seen[name] = entry.name
        value = entry.read_text(encoding="utf-8").rstrip("\r\n")
        environ[name] = value

def _spawn_checked(
    argv: list[str],
    description: str,
    popen,
    sleep: Callable[[float], None],
    settle: float = 2.0,
):
    """Start a background process and fail loudly if it exits during startup."""
    with tempfile.TemporaryFile() as stderr:
        try:
            process = popen(argv, stdout=subprocess.DEVNULL, stderr=stderr)
        except OSError as error:
            raise RuntimeError(f"failed to start {description}") from error

        deadline = time.monotonic() + settle
        exit_code: int | None = None
        while exit_code is None and time.monotonic() < deadline:
            exit_code = process.poll()
            if exit_code is None:
                sleep(0.05)

        if exit_code is not None:
            stderr.seek(0)
            detail = stderr.read().decode("utf-8", "replace").strip()
            raise RuntimeError(
                f"{description} exited (code {exit_code}) before OpenCode started: {detail}"
            )

        return process

#def start_xvfb(popen=subprocess.Popen, sleep: Callable[[float], None] = time.sleep) -> None:
#    with tempfile.TemporaryFile() as stderr:
#        try:
#            process = popen(
#                ["Xvfb", ":99", "-screen", "0", "1024x768x24"],
#                stdout=subprocess.DEVNULL,
#                stderr=stderr,
#            )
#        except OSError as error:
#            raise RuntimeError("failed to start Xvfb on display :99") from error
#
#        deadline = time.monotonic() + 2.0
#        exit_code: int | None = None
#        while exit_code is None and time.monotonic() < deadline:
#            exit_code = process.poll()
#           if exit_code is None:
#                sleep(0.05)
#
#        if exit_code is not None:
#            stderr.seek(0)
#            detail = stderr.read().decode("utf-8", "replace").strip()
#            raise RuntimeError(
#                f"Xvfb exited (code {exit_code}) before OpenCode started: {detail}"
#            )

# --------------------------------------------------------------------------
# Xvfb
#
# An X server binds BOTH /tmp/.X11-unix/XN and the abstract socket
# @/tmp/.X11-unix/XN. Abstract sockets are scoped to the NETWORK namespace,
# not the filesystem -- so two containers that share the host netns collide on
# a hardcoded :99 even though each has its own private /tmp. Letting Xvfb pick
# the number with -displayfd fixes that: it binds atomically and retries the
# next number itself, with no check-then-bind race between containers.
# --------------------------------------------------------------------------


def _display_number(value: str) -> str:
    """':99.0' -> '99'; '' -> ''."""
    return value.strip().lstrip(":").split(".")[0]


def _xvfb_failed(process, stderr, argv: list[str]) -> RuntimeError:
    stderr.seek(0)
    detail = stderr.read().decode("utf-8", "replace").strip()
    return RuntimeError(
        f"Xvfb exited (code {process.poll()}) before OpenCode started "
        f"[{' '.join(argv)}]: {detail}"
    )


def start_xvfb(popen=subprocess.Popen, sleep: Callable[[float], None] = time.sleep) -> str:
    """Start Xvfb and return the DISPLAY value it is serving.

    Set OPENCODE_DISPLAY=:N to pin a specific number; otherwise Xvfb chooses.
    OPENCODE_XVFB_SCREEN overrides the default geometry.
    """
    screen = os.environ.get("OPENCODE_XVFB_SCREEN", DEFAULT_SCREEN)
    forced = _display_number(os.environ.get("OPENCODE_DISPLAY", ""))

    if forced:
        return _start_xvfb_fixed(forced, screen, popen, sleep)
    return _start_xvfb_auto(screen, popen)


def _start_xvfb_fixed(number: str, screen: str, popen, sleep) -> str:
    argv = ["Xvfb", f":{number}", "-screen", "0", screen]
    with tempfile.TemporaryFile() as stderr:
        try:
            process = popen(argv, stdout=subprocess.DEVNULL, stderr=stderr)
        except OSError as error:
            raise RuntimeError(f"failed to start Xvfb on display :{number}") from error

        deadline = time.monotonic() + 2.0
        exit_code: int | None = None
        while exit_code is None and time.monotonic() < deadline:
            exit_code = process.poll()
            if exit_code is None:
                sleep(0.05)

        if exit_code is not None:
            raise _xvfb_failed(process, stderr, argv)

    return f":{number}"


def _start_xvfb_auto(screen: str, popen) -> str:
    # Deliberately no display number on the command line: given one, Xvfb
    # ignores -displayfd and dies on a bind collision instead of trying the
    # next free number. This is exactly the ":99 is taken" failure.
    read_fd, write_fd = os.pipe()
    argv = ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", screen]

    with tempfile.TemporaryFile() as stderr:
        try:
            process = popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                pass_fds=(write_fd,),
            )
        except OSError as error:
            os.close(read_fd)
            os.close(write_fd)
            raise RuntimeError("failed to start Xvfb (is it installed?)") from error

        # Drop the parent's copy of the write end, so a dead Xvfb closes the
        # pipe and the read below returns EOF instead of blocking forever.
        os.close(write_fd)
        try:
            ready, _, _ = select.select([read_fd], [], [], XVFB_STARTUP_TIMEOUT)
            chosen = os.read(read_fd, 64).decode("ascii", "replace").strip() if ready else ""
        finally:
            os.close(read_fd)

        if not chosen:
            if process.poll() is None:
                process.kill()
                raise RuntimeError(
                    f"Xvfb did not report a display within {XVFB_STARTUP_TIMEOUT}s"
                )
            raise _xvfb_failed(process, stderr, argv)

    return f":{chosen}"


def start_llm_relay(
    socket_path: Path = LLM_SOCKET,
    port: str = LLM_PORT,
    popen=subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
):
    """Relay container loopback -> bound Unix socket.

    No socket bound means the launcher was run without --no-net, so the host
    network is shared and no relay is needed. Absence is not an error.
    """
    if not socket_path.exists():
        return None

    if not socket_path.is_socket():
        raise RuntimeError(f"{socket_path} exists but is not a socket")

    return _spawn_checked(
        [
            "socat",
            f"TCP-LISTEN:{port},bind=127.0.0.1,fork,reuseaddr",
            f"UNIX-CONNECT:{socket_path}",
        ],
        f"socat relay 127.0.0.1:{port} -> {socket_path}",
        popen,
        sleep,
    )


def bootstrap(args: list[str], popen=subprocess.Popen, execvp=os.execvp) -> None:
    load_secrets()
    start_xvfb(popen)
    start_llm_relay(popen=popen)
    execvp("opencode", ["opencode", *args])


def main() -> None:
    bootstrap(sys.argv[1:])


if __name__ == "__main__":
    main()
