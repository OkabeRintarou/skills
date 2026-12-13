#!/usr/bin/env python3
"""Open an HTML view locally, or serve it for an SSH user (via a tunnel, or directly with SHOW_ME_BIND)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import fcntl
import getpass
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

LOOPBACK = "127.0.0.1"
CONTROL_PATH = "/.show-me-server"
CONTROL_HEADER = "X-Show-Me-Token"
STATE_FILE = "server.json"
SCRIPT = Path(__file__).resolve()


class CliError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def view_dir(*, create: bool = True) -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    directory = Path(os.environ.get("SHOW_ME_DIR") or cache / "show-me").expanduser().resolve()
    if create:
        try:
            directory.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            pass
        else:
            directory.chmod(0o700)
    if directory.exists():
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError(2, f"Use a private view directory you own (mode 0700): {directory}")
    return directory


def is_html_name(name: str) -> bool:
    return (
        not name.startswith(".") and ".." not in name and "/" not in name and "\\" not in name
        and name.lower().endswith((".html", ".htm"))
        and not any(unicodedata.category(char) in ("Cc", "Cs") for char in name)
    )


def open_regular(path: str | Path, *, dir_fd: int | None = None):
    """Open a regular file without following a final symlink, even after a rename."""
    if not stat.S_ISREG(os.stat(path, follow_symlinks=False, dir_fd=dir_fd).st_mode):
        raise OSError("expected a regular, non-symlink file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("expected a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def replace_file(path: Path):
    """Stage writes next to the destination so readers see a complete file."""
    fd, temp_path = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            yield output
        os.replace(temp_path, path)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def prepare_view(source: Path, directory: Path) -> Path:
    if not is_html_name(source.name):
        raise CliError(2, f"Expected a visible .html or .htm basename: {source.name!r}")
    target = directory / source.name
    with open_regular(source) as content:
        # Compare canonical paths, but never accept a symlink as the destination.
        if not target.is_symlink() and source.resolve() == target.resolve():
            return target
        with replace_file(target) as output:
            shutil.copyfileobj(content, output)
    return target


def try_browser(path: Path) -> bool:
    if "SSH_CONNECTION" in os.environ or "SSH_TTY" in os.environ:
        return False
    if sys.platform == "darwin":
        opener = "open"
    elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        opener = "xdg-open"
    else:
        return False
    try:
        subprocess.run(
            [opener, str(path)], check=True, timeout=3, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


@dataclasses.dataclass(frozen=True)
class ServerState:
    pid: int
    port: int
    url_token: str
    control_token: str
    dir: str
    host: str = LOOPBACK

    def write(self, directory: Path) -> None:
        with replace_file(directory / STATE_FILE) as output:
            output.write(json.dumps(dataclasses.asdict(self)).encode("utf-8"))

    @classmethod
    def read(cls, directory: Path) -> ServerState | None:
        try:
            with open_regular(directory / STATE_FILE) as source:
                state = cls(**json.loads(source.read(8192)))
            if (
                state.dir == str(directory) and type(state.pid) is int and 1 < state.pid < 2**31
                and type(state.port) is int and 1 <= state.port <= 65535
                and all(re.fullmatch(r"[A-Za-z0-9_-]+", token) for token in (state.url_token, state.control_token))
                and is_ip(state.host)
            ):
                return state
        except (OSError, ValueError, TypeError):
            pass  # A missing, partial, or invalid file cannot establish ownership.
        return None


def is_ip(value: object) -> bool:
    try:
        ipaddress.ip_address(value)  # type: ignore[arg-type]
    except ValueError:
        return False
    return True


def setting(name: str, default: str) -> str:
    """Environment first, then `KEY=VALUE` lines in $XDG_CONFIG_HOME/show-me/config, so the value
    still applies when the agent was launched without the user's shell profile."""
    if name in os.environ:
        return os.environ[name]
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "show-me" / "config"
    try:
        lines = config.read_text().splitlines()
    except OSError:
        return default
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().removeprefix("export ").strip() == name:
            return value.strip().strip("\"'")
    return default


def bind_host() -> str:
    """Resolve SHOW_ME_BIND: `loopback` (default, needs an SSH tunnel), `ssh` (the address of the
    current SSH connection, so the user's browser can open the URL directly), or a literal IP."""
    value = setting("SHOW_ME_BIND", "loopback").strip() or "loopback"
    if value == "loopback":
        return LOOPBACK
    if value == "ssh":
        fields = os.environ.get("SSH_CONNECTION", "").split()
        if len(fields) == 4 and is_ip(fields[2].split("%", 1)[0]):
            return fields[2].split("%", 1)[0]
        raise CliError(2, "SHOW_ME_BIND=ssh needs $SSH_CONNECTION; set SHOW_ME_BIND to this host's IP instead.")
    if is_ip(value) and not ipaddress.ip_address(value).is_unspecified:
        return value
    raise CliError(2, "SHOW_ME_BIND must be loopback, ssh, or a specific IP address (not 0.0.0.0 or ::).")


def url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def probe(state: ServerState, timeout: float = 1) -> bool:
    with contextlib.closing(http.client.HTTPConnection(state.host, state.port, timeout=timeout)) as conn:
        try:
            conn.request("GET", CONTROL_PATH, headers={CONTROL_HEADER: state.control_token})
            with conn.getresponse() as response:
                return response.status == 200 and json.loads(response.read(8192)) == {"dir": state.dir}
        except (OSError, ValueError, http.client.HTTPException):
            return False


class ViewHandler(BaseHTTPRequestHandler):
    server: ViewServer

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        self.server.last_activity = time.monotonic()
        return True

    def log_message(self, fmt: str, *args) -> None:
        # The default request log includes the secret URL path.
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        if code == 501:  # Unsupported HTTP methods have no route either.
            super().send_error(404)
        else:
            super().send_error(code, message, explain)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def do_GET(self) -> None:
        self.respond(head=False)

    def do_HEAD(self) -> None:
        self.respond(head=True)

    def respond(self, *, head: bool) -> None:
        state = self.server.state
        # BaseHTTPRequestHandler rewrites a leading //; route using the raw target.
        target = self.requestline.split()[1]
        if target == CONTROL_PATH and not head:
            supplied = self.headers.get(CONTROL_HEADER, "").encode("latin-1")
            if hmac.compare_digest(supplied, state.control_token.encode("ascii")):
                body = json.dumps({"dir": state.dir}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        prefix = f"/{state.url_token}/"
        content = None
        if target.startswith(prefix) and "?" not in target and "#" not in target:
            try:
                name = unquote(target[len(prefix):], errors="strict")
                if is_html_name(name):
                    content = open_regular(name, dir_fd=self.server.directory_fd)
            except (OSError, UnicodeError):
                pass
        if content is None:
            self.send_error(404)
            return
        with content, contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(os.fstat(content.fileno()).st_size))
            self.end_headers()
            if not head:
                shutil.copyfileobj(content, self.wfile)


class ViewServer(ThreadingHTTPServer):
    allow_reuse_address = True
    allow_reuse_port = False
    state: ServerState

    def __init__(self, host: str, port: int, directory_fd: int):
        self.directory_fd = directory_fd
        self.last_activity = time.monotonic()
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), ViewHandler)

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(2)
        return conn, address


def serve(directory: Path, host: str, port: int, idle_seconds: float) -> int:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            server = ViewServer(host, port, fd)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return 3
            raise
        with server:
            server.state = ServerState(os.getpid(), port, secrets.token_urlsafe(24), secrets.token_urlsafe(32), str(directory), host)
            server.state.write(directory)
            while (remaining := server.last_activity + idle_seconds - time.monotonic()) > 0:
                server.timeout = remaining
                server.handle_request()
    finally:
        os.close(fd)
    return 0


@contextlib.contextmanager
def state_lock(directory: Path):
    # Serialize starts/stops for the same directory, even when the port changes.
    fd = os.open(directory / ".server.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def ensure_server(directory: Path, port: int, idle_seconds: float, host: str = LOOPBACK) -> ServerState:
    with state_lock(directory):
        previous = ServerState.read(directory)
        if previous and probe(previous):
            if (previous.host, previous.port) == (host, port):
                return previous
            raise CliError(3, f"This directory is served on {url_host(previous.host)}:{previous.port}; "
                              "run --stop before changing SHOW_ME_BIND or SHOW_ME_PORT.")

        log_path = directory / "server.log"
        with replace_file(log_path):
            pass
        with log_path.open("ab") as log:
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--serve", str(directory), host, str(port), str(idle_seconds)],
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
            )
        deadline = time.monotonic() + 5
        ready = False
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                status = proc.poll()
                if status == 3:
                    state = ServerState.read(directory)
                    if state and (state.host, state.port) == (host, port) and probe(state, min(1, remaining)):
                        return state
                    raise CliError(3, f"Port {port} is already in use; choose another SHOW_ME_PORT.")
                if status is not None:
                    break
                state = ServerState.read(directory)
                if state and state.pid == proc.pid and (state.host, state.port) == (host, port) and probe(state, min(1, remaining)):
                    ready = True
                    return state
                time.sleep(min(0.05, remaining))
        finally:
            if not ready and proc.poll() is None:
                proc.kill()
                proc.wait()
        raise CliError(4, f"Server did not start; see {log_path}")


def matching_process(state: ServerState) -> bool | None:
    if not Path("/proc/self/cmdline").exists():
        return None
    try:
        args = Path(f"/proc/{state.pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    serve_args = [b"--serve", os.fsencode(state.dir), state.host.encode("ascii"), str(state.port).encode("ascii")]
    if state.host == LOOPBACK and len(args) == 7:
        serve_args.pop(2)  # servers started before SHOW_ME_BIND existed had no host argument
    return len(args) == len(serve_args) + 4 and (
        Path(os.fsdecode(args[1])).name == SCRIPT.name and args[2:2 + len(serve_args)] == serve_args
    )


def stop_server(directory: Path) -> None:
    if not directory.exists():
        return
    with state_lock(directory):
        state = ServerState.read(directory)
        if state is None:
            return
        authenticated = probe(state)
        matches = matching_process(state)
        if matches is False or not (authenticated or matches):
            return
        try:
            os.kill(state.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 1
        while (remaining := deadline - time.monotonic()) > 0 and probe(state, remaining):
            time.sleep(0.02)
        (directory / STATE_FILE).unlink(missing_ok=True)
        print(f"Stopped the show-me server on port {state.port}.")


def print_server_view(state: ServerState, name: str) -> None:
    print(f"http://{url_host(state.host)}:{state.port}/{state.url_token}/{quote(name, safe='')}")
    if state.host != LOOPBACK:
        print("Open this URL directly in your browser. Anyone on your network with this link can view it.")
        return
    connection = os.environ.get("SSH_CONNECTION", "").split()
    user = getpass.getuser()
    ssh_port = ""
    if len(connection) == 4 and re.fullmatch(r"[0-9]{1,5}", connection[3]):
        host = connection[2].split("%", 1)[0]
        destination = shlex.quote(f"{user}@{host}")
        if int(connection[3]) != 22:
            ssh_port = f" -p {int(connection[3])}"
    else:
        destination = f"{shlex.quote(user)}@<ssh-host>"
    print("Run on your local machine, then open the URL:")
    print(f"  ssh -N -L {state.port}:{LOOPBACK}:{state.port}{ssh_port} {destination}")
    if not ssh_port and destination.endswith("@<ssh-host>"):
        print("Replace <ssh-host> with the SSH host or an alias from ~/.ssh/config.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, prog="show-me-open")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--dir", action="store_true", help="create and print the private view directory")
    action.add_argument("--stop", action="store_true", help="stop this view directory's server")
    action.add_argument("file", nargs="?", type=Path, metavar="FILE.html")
    parser.add_argument("--no-browser", action="store_true", help="serve the view even in a local GUI session")
    args = parser.parse_args(argv)
    if args.no_browser and args.file is None:
        parser.error("--no-browser requires FILE.html")
    try:
        directory = view_dir(create=not args.stop)
        if args.dir:
            print(directory)
        elif args.stop:
            stop_server(directory)
        else:
            target = prepare_view(args.file, directory)
            if not args.no_browser and try_browser(target):
                print(f"Opened {target} in the local browser.")
            else:
                try:
                    port = int(setting("SHOW_ME_PORT", "8765"))
                    idle = float(setting("SHOW_ME_IDLE_SEC", "14400"))
                    if not (1 <= port <= 65535 and math.isfinite(idle) and idle > 0):
                        raise ValueError
                except ValueError:
                    raise CliError(2, "Set SHOW_ME_PORT to a port from 1 to 65535 and SHOW_ME_IDLE_SEC to positive seconds.") from None
                try:
                    state = ensure_server(directory, port, idle, bind_host())
                except OSError as exc:
                    raise CliError(4, f"Could not start the server: {exc}") from exc
                print_server_view(state, target.name)
    except (CliError, OSError, RuntimeError) as exc:
        print(f"show-me-open: {exc}", file=sys.stderr)
        return exc.status if isinstance(exc, CliError) else 2
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] == "--serve":
        sys.exit(serve(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), float(sys.argv[5])))
    sys.exit(main())
