"""How a host reaches a project's overwatch daemon: where its data directory and socket are, how to start it and how
to ask it about an event. A command hook loads this module alone, and it imports only quick parts of the standard
library, so a hook answers about as fast as Python starts. engine/check.js does the same for JavaScript hosts.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import socket
import sys
import time

# How long a client waits for a daemon it started to answer, and how often it tries the socket meanwhile.
START_SECONDS = 10.0
TICK_SECONDS = 0.2
GIT_TIMEOUT = 5
# A Unix socket's address holds about a hundred bytes on macOS.
SOCKET_BYTES = 104
OTHERS_WRITE = 0o002
DAEMON = os.path.join(os.path.dirname(os.path.realpath(__file__)), "daemon.py")
# Each release sets the version here, beside the engine, for every host that installs it.
PACKAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "package.json")


class ConfigurationError(Exception):
    """The project, its .overwatch.json or the hook event cannot be used; the message says what to change."""


def is_private(path: str | os.PathLike[str]) -> bool:
    """Whether the existing file or directory at path is the current user's alone to change: owned by them, and not
    writable by its group or anyone else."""
    status, user = os.stat(path), os.getuid()
    private = status.st_uid == user and not status.st_mode & 0o022
    assert status.st_uid >= 0 and user >= 0, f"{path} has owner id {status.st_uid} and the user id {user}; read them with stat and getuid"
    assert not private or status.st_uid == user, f"{path} owned by {status.st_uid} was called private for user {user}; compare the owner first"
    return private


def is_closed_to_other_users(path: str | os.PathLike[str]) -> bool:
    """Whether the existing file at path is owned by the current user and not writable by other users; its group may
    write it."""
    status, user = os.stat(path), os.getuid()
    closed = status.st_uid == user and not status.st_mode & OTHERS_WRITE
    assert status.st_uid >= 0 and user >= 0, f"{path} has owner id {status.st_uid} and the user id {user}; read them with stat and getuid"
    assert not closed or not status.st_mode & OTHERS_WRITE, f"{path} with mode {oct(status.st_mode)} was called closed; test the others' write bit"
    return closed


def data_root(given: str | None) -> str:
    """The directory overwatch keeps session state and daemon sockets in, resolved and made when missing: given, the
    PLUGIN_DATA the agent host passes the hook, else ~/.cache/overwatch. A directory another user owns or can write is
    refused, so no one else can plant a socket or read the state, and a relative one, so state never lands relative
    to wherever the hook was started."""
    if given and not os.path.isabs(given):
        raise ConfigurationError(f"PLUGIN_DATA is {given!r}, not an absolute path; set it to the plugin's data directory")
    chosen = given or os.path.join(os.path.expanduser("~"), ".cache", "overwatch")
    os.makedirs(chosen, mode=0o700, exist_ok=True)
    root = os.path.realpath(chosen)
    if not is_private(root):
        raise ConfigurationError(f"data directory {root} is owned or writable by another user; set PLUGIN_DATA to a directory only you can write")
    assert os.path.isabs(root) and os.path.isdir(root), f"data root {root} is not an absolute directory"
    assert root == os.path.realpath(root), f"data root {root} still holds a link or a parent step; resolve it"
    return root


def repository_root(cwd: str | os.PathLike[str]) -> str | None:
    """The root of the git repository holding cwd, with its links resolved, as git names it; None outside one."""
    # Loaded here, not with the module, since a hook never asks git: it guesses with enclosing_repository instead.
    import subprocess
    assert os.path.isabs(cwd), f"repository_root was given {cwd!r}; pass the event's absolute directory"
    try:
        result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, timeout=GIT_TIMEOUT, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    root = os.path.realpath(result.stdout.strip())
    assert os.path.isabs(root), f"repository root {root} is relative; resolve it"
    return root


def enclosing_repository(cwd: str) -> str | None:
    """The nearest directory holding cwd, cwd included, with a .git entry: where git finds the repository's root, for
    a worktree or a submodule as well, in all but unusual setups, without the time it takes to ask git. The daemon
    asks git itself, and refuses an event this placed in the wrong project, saying why. None outside any repository."""
    assert os.path.isabs(cwd) and cwd == os.path.realpath(cwd), f"enclosing_repository was given {cwd}; resolve it first"
    directory = cwd
    while not os.path.lexists(os.path.join(directory, ".git")):
        if os.path.dirname(directory) == directory:
            return None
        directory = os.path.dirname(directory)
    assert cwd == directory or cwd.startswith(directory.rstrip(os.sep) + os.sep), f"{directory} does not hold {cwd}"
    return directory


def socket_path(project: str | os.PathLike[str], root: str | os.PathLike[str]) -> str:
    """Where the daemon for project listens: in root, named by the first 20 hex digits of the SHA-256 of the
    project's path, as engine/check.js names it, so neither shapes the path."""
    project, root = os.fspath(project), os.fspath(root)
    assert os.path.isabs(project) and os.path.isabs(root), f"project {project} or data directory {root} is relative; resolve both"
    digest = hashlib.sha256(os.fsencode(project)).hexdigest()[:20]
    path = os.path.join(root, f"daemon-{digest}.sock")
    assert len(os.fsencode(path)) < SOCKET_BYTES, f"daemon socket {path} is too long for a Unix socket address; use a shorter data directory"
    return path


def engine_version() -> str:
    """This engine's version, as the package.json beside it gives it."""
    with open(PACKAGE, encoding="utf-8") as file:
        version = json.load(file).get("version")
    assert isinstance(version, str), f"{PACKAGE} gives the version {version!r}; give it as text such as 0.4.22"
    assert version_of(version), f"{PACKAGE} gives the version {version!r}; give its numbers, such as 0.4.22"
    return version


def version_of(text: str | None) -> tuple[int, ...]:
    """The numbers of a version such as 0.4.22, in order, to compare; none for None, the missing version of a daemon
    too old to give one, or for text that is not a version, so either sorts before every version."""
    assert text is None or "\n" not in text, f"version {text!r} spans lines; a release names its version on one"
    parts = text.split(".") if text is not None else []
    numbers = tuple(int(part) for part in parts) if parts and all(part.isdecimal() for part in parts) else ()
    assert len(numbers) in (0, len(parts)) and all(number >= 0 for number in numbers), f"version {text!r} gave numbers {numbers}"
    return numbers


def is_outdated(reply: dict[str, object]) -> bool:
    """Whether the daemon that sent reply runs an older engine than this one, as one left running by an earlier
    release of a host's plugin does. A newer one is kept, so two installs of different releases never take turns."""
    assert isinstance(reply, dict), f"is_outdated was given {reply!r}; pass a daemon's reply"
    given = reply.get("version")
    outdated = version_of(given if isinstance(given, str) else None) < version_of(engine_version())
    assert not outdated or reply.get("version") != engine_version(), f"a daemon of this engine's version {engine_version()} was called outdated"
    return outdated


def try_exclusive(descriptor: int) -> bool:
    """Takes an exclusive flock on the open descriptor without waiting, and whether it got it. The lock lasts until the
    descriptor closes, which the process's exit does too, so a process that holds it for life never releases it."""
    assert descriptor >= 0, f"lock descriptor {descriptor} is not an open one; pass what os.open returned"
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    assert os.fstat(descriptor) is not None, f"lock descriptor {descriptor} closed while it was locked"
    return True


def terminated(pid: int) -> bool:
    """Sends process pid SIGTERM, and whether it was still there to receive it."""
    assert pid > 0, f"terminated was given process {pid}; pass the id a daemon's lock names"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    assert pid != os.getpid(), f"the daemon's lock names this very process, {pid}; a client never holds it"
    return True


def retire(project: str | os.PathLike[str], root: str | os.PathLike[str]) -> None:
    """Stops project's daemon, as SIGTERM stops it after its watchers, and waits until its process has let go of its
    lock, so the next ask starts a daemon of this engine's."""
    path = socket_path(project, root)
    lock = path.removesuffix(".sock") + ".lock"
    assert lock.endswith(".lock") and lock.startswith(os.fspath(root)), f"the daemon's lock for {project} is {lock}; keep it beside its socket in {root}"
    descriptor = os.open(lock, os.O_RDWR)
    try:
        holder = os.read(descriptor, 32).decode().strip()
        assert holder == "" or holder.isdecimal(), f"{lock} names {holder!r}, not the process id a daemon writes there"
        signalled = holder.isdecimal() and terminated(int(holder))
        for _ in range(int(START_SECONDS / TICK_SECONDS) + 1):
            if try_exclusive(descriptor):
                # No daemon runs while this holds the lock, so a socket one left behind answers no one.
                if os.path.exists(path):
                    os.unlink(path)
                assert not os.path.exists(path), f"{path} outlived the daemon that listened on it"
                return
            time.sleep(TICK_SECONDS)
    finally:
        os.close(descriptor)
    raise ConfigurationError(f"the older overwatch daemon in {lock}, process {holder or 'unnamed'}, still held its lock {START_SECONDS:.0f}s after "
                             f"{'SIGTERM' if signalled else 'it was found'}; stop it to let this release's daemon start")


def start(project: str | os.PathLike[str], root: str | os.PathLike[str]) -> None:
    """Starts a daemon for project in a session of its own, with this Python and environment, so it outlives the
    hook that started it, which does not wait for it."""
    assert os.path.isdir(project) and os.path.isdir(root), f"cannot start a daemon for {project} with data in {root}; both must be directories"
    argv = [sys.executable, DAEMON, "serve", os.fspath(project), "--data", os.fspath(root)]
    silenced = [(os.POSIX_SPAWN_OPEN, descriptor, os.devnull, os.O_RDWR, 0) for descriptor in (0, 1, 2)]
    pid = os.posix_spawn(sys.executable, argv, os.environ, file_actions=silenced, setsid=True)
    assert pid > 0, f"starting {argv} gave no process"


def ask(project: str | os.PathLike[str], root: str | os.PathLike[str], request: dict[str, object]) -> dict[str, object]:
    """Sends request to project's daemon, starting one when none answers, and returns its reply. A daemon of an older
    engine answers this request, which it may already have acted on, and is then stopped, so the next ask starts one
    of this engine's."""
    assert isinstance(request, dict) and "op" in request, f"request {request!r} names no op; ask for one"
    path = socket_path(project, root)
    started = False
    for _ in range(int(START_SECONDS / TICK_SECONDS) + 1):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(path)
                client.sendall(json.dumps(request).encode() + b"\n")
                reply = json.loads(client.makefile("rb").readline())
            assert isinstance(reply, dict), f"the daemon at {path} replied {reply!r}, not an object"
            if is_outdated(reply):
                retire(project, root)
            return reply
        except (FileNotFoundError, ConnectionRefusedError):
            if not started:
                start(project, root)
                started = True
            time.sleep(TICK_SECONDS)
    raise ConfigurationError(f"no overwatch daemon answered at {path} within {START_SECONDS:.0f}s; run {DAEMON} serve {project} to see why")


def answer(value: object, root: str) -> dict[str, object]:
    """The hook output for value, a host's hook event, as its project's daemon answers it, starting one when none
    runs; nothing for an event outside a git repository, which overwatch does not check. The daemon reads the event
    and says when it cannot."""
    assert os.path.isabs(root), f"answer was given data directory {root}; pass what data_root returned"
    if not isinstance(value, dict):
        raise ConfigurationError(f"the hook event is {type(value).__name__}, not an object; send the event as JSON")
    given = value.get("cwd") or os.getcwd()
    if not isinstance(given, str):
        raise ConfigurationError(f"the hook event's cwd is {given!r}; set it to the project's directory")
    cwd = os.path.realpath(given)
    project = enclosing_repository(cwd)
    if project is None:
        return {}
    reply = ask(project, root, {"op": "event", "event": {**value, "cwd": cwd}})
    if "error" in reply:
        raise ConfigurationError(f"the overwatch daemon for {project} refused the event: {reply['error']}")
    output = reply.get("output")
    if not isinstance(output, dict):
        raise ConfigurationError(f"the overwatch daemon for {project} answered {reply!r} with no hook output; restart it")
    assert "error" not in reply, f"the daemon for {project} gave both an error and hook output in {reply!r}"
    return output


def told(problem: Exception) -> dict[str, object]:
    """The system message a host shows the user for the problem that stopped overwatch: a mistake in the project, its
    .overwatch.json or the event as a ConfigurationError says, or else an unexpected error, also written to stderr,
    where the host logs it."""
    assert problem.__traceback__ is not None, f"told was given {problem!r}, which was never raised; pass the one that stopped the hook"
    if isinstance(problem, ConfigurationError):
        message = f"overwatch: {problem}"
    else:
        print(f"overwatch: unexpected {type(problem).__name__}: {problem}", file=sys.stderr)
        message = (f"overwatch: unexpected error: {problem}; report it at "
                   "https://github.com/benomahony/overwatch/issues with the hook event")
    assert message.startswith("overwatch: ") and str(problem) in message, f"the system message {message!r} lost the problem {problem}"
    return {"systemMessage": message}


def main() -> None:
    """Answers one hook event on stdin with one line of JSON on stdout. The event comes from the agent host that
    started this process, through the pipe it holds, so no one else can write it. Every problem is told to the host
    in that output, as a system message it shows the user."""
    assert os.path.isfile(DAEMON), f"no daemon at {DAEMON}; install the plugin with its engine directory"
    try:
        try:
            value = json.load(sys.stdin)
        except json.JSONDecodeError as error:
            raise ConfigurationError(f"could not read the hook event: {error}; send one JSON object on stdin") from error
        output = answer(value, data_root(os.environ.get("PLUGIN_DATA")))
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError) as problem:
        output = told(problem)
    line = json.dumps(output)
    assert line.startswith("{") and "\n" not in line, f"hook output {line[:40]} is not one line of JSON object"
    print(line)
