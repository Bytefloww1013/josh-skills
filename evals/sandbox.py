"""Kernel-enforced limits for agent runs and evaluator checks, from the standard library only.

Linux Landlock confines a process and every child it starts (hooks, Bash, tests the agent writes)
to the paths it is given, and allows outgoing TCP connections only to the port numbers it is given.
The runner allows the port of a local proxy that forwards only to the model's hosts, and points the
agent at that proxy. Landlock matches a TCP port on any host, and it does not limit UDP, so a
process that ignores the proxy settings can still reach another host on that port number or send
UDP. Landlock needs no root and no extra package; `abi()` returns 0 where it is absent.
"""
import ctypes
import os
import select
import socket
import socketserver
import sys
import threading
from pathlib import Path

_SYS_CREATE, _SYS_ADD_RULE, _SYS_RESTRICT = 444, 445, 446  # the same on every Linux architecture
_PR_SET_NO_NEW_PRIVS = 38
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH, _RULE_NET_PORT = 1, 2

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REFER, TRUNCATE, IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
_BIND_TCP, _CONNECT_TCP = 1 << 0, 1 << 1
_SCOPE_ALL = (1 << 0) | (1 << 1)  # abstract unix sockets and signals stay inside the sandbox

READ = EXECUTE | READ_FILE | READ_DIR
# Paths every confined process may read: the system's programs, libraries and configuration.
SYSTEM_READ = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/etc", "/proc", "/sys",
               "/run/systemd/resolve")
# Paths every confined process may write, where the host's file permissions allow it. /dev holds
# /dev/null and the terminals, and also /dev/shm, which other processes of the same user can read.
SYSTEM_WRITE = ("/dev",)
# The model connection: a confined process reaches these hosts through the proxy only.
MODEL_HOSTS = ("anthropic.com", "claude.ai", "claude.com")


class SandboxError(Exception):
    """The sandbox cannot be set up. Its message is fixed text."""


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64),
                ("scoped", ctypes.c_uint64)]


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _NetPort(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi():
    """The kernel's Landlock ABI version, or 0 when Landlock is unavailable."""
    if not sys.platform.startswith("linux"):
        return 0
    version = _libc().syscall(_SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(_CREATE_RULESET_VERSION))
    return max(version, 0)


def _fs_bits(version):
    bits = (1 << 13) - 1
    if version >= 2:
        bits |= REFER
    if version >= 3:
        bits |= TRUNCATE
    if version >= 5:
        bits |= IOCTL_DEV
    return bits


def restrict(read=(), write=(), tcp_ports=()):
    """Confine this process and its children: read (and run) `read`, change `write`, and open TCP
    connections only to `tcp_ports`. Call it in a child before exec (subprocess preexec_fn).

    Paths that do not exist are skipped. Raise SandboxError when Landlock cannot apply the rules.
    """
    version = abi()
    if version < 4:
        raise SandboxError("Landlock with network rules (ABI 4) is not available")
    libc = _libc()
    handled = _fs_bits(version)
    attr = _RulesetAttr(handled, _BIND_TCP | _CONNECT_TCP, _SCOPE_ALL if version >= 6 else 0)
    size = ctypes.sizeof(attr) if version >= 6 else 16
    ruleset = libc.syscall(_SYS_CREATE, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    if ruleset < 0:
        raise SandboxError("Landlock refused the ruleset")
    try:
        for paths, access in ((read, READ & handled), (write, handled)):
            for path in paths:
                _add_path(libc, ruleset, Path(path), access)
        for port in tcp_ports:
            rule = _NetPort(_CONNECT_TCP, int(port))
            if libc.syscall(_SYS_ADD_RULE, ruleset, _RULE_NET_PORT, ctypes.byref(rule), ctypes.c_uint32(0)):
                raise SandboxError("Landlock refused a network rule")
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
            raise SandboxError("cannot set no_new_privs")
        if libc.syscall(_SYS_RESTRICT, ruleset, ctypes.c_uint32(0)):
            raise SandboxError("Landlock refused to restrict the process")
    finally:
        os.close(ruleset)


def _add_path(libc, ruleset, path, access):
    try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        if not path.is_dir():
            access &= _FILE_ONLY
        rule = _PathBeneath(access, fd)
        if libc.syscall(_SYS_ADD_RULE, ruleset, _RULE_PATH_BENEATH, ctypes.byref(rule), ctypes.c_uint32(0)):
            raise SandboxError("Landlock refused a path rule")
    finally:
        os.close(fd)


def system_read():
    """System paths plus the running Python's own prefix, which may sit outside /usr."""
    return (*SYSTEM_READ, sys.base_prefix)


def confine(read=(), write=(), tcp_ports=()):
    """A preexec_fn for subprocess that applies `restrict` in the child."""
    read, write, tcp_ports = (*system_read(), *map(str, read)), (*SYSTEM_WRITE, *map(str, write)), tuple(tcp_ports)
    return lambda: restrict(read, write, tcp_ports)


# The proxy: the route to the model hosts for a process that uses the proxy settings

def host_allowed(host, allowed=MODEL_HOSTS):
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allowed)


class Proxy:
    """An HTTPS CONNECT proxy on 127.0.0.1 that forwards to allowed hosts on port 443 only.

    It records every host it refused in `denied`. Use it as a context manager.
    """

    def __init__(self, allowed=MODEL_HOSTS):
        self.allowed, self.denied = tuple(allowed), []
        proxy = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                proxy._handle(self)

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
        self.server.daemon_threads = True
        self.server.allow_reuse_address = True
        self.server.server_bind()
        self.server.server_activate()
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def _handle(self, handler):
        line = handler.rfile.readline(4096).decode("latin-1").split()
        while handler.rfile.readline(4096).strip():
            pass
        target = line[1] if len(line) == 3 and line[0] == "CONNECT" else ""
        host, _, port = target.rpartition(":")
        if not (host and port == "443" and host_allowed(host, self.allowed)):
            self.denied.append(host or "(not a CONNECT request)")
            handler.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, 443), timeout=30)
        except OSError:
            handler.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            return
        handler.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        handler.wfile.flush()
        _pipe(handler.connection, upstream)


def _pipe(a, b):
    with b:
        a.settimeout(None)
        b.settimeout(None)
        while True:
            ready, _, _ = select.select([a, b], [], [], 600)
            if not ready:
                return
            for src in ready:
                data = src.recv(65536)
                if not data:
                    return
                (b if src is a else a).sendall(data)
