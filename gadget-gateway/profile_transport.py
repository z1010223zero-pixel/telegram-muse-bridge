"""Non-root Web worker transport for systemd Accept=yes Unix sockets.

Only the profile worker has access to its private HOME. Pass the channel's
existing stdio pipes directly, including binary transfers and live watches.
"""
import array
import asyncio
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys

ACTIONS = {"wake", "list-approvals", "decide-approval", "capture-browser",
           "watch-browser", "fetch-workspace-file", "fetch-workspace-files"}
MAX_HEADER = 16384
ROOT = Path(__file__).resolve().parent


def isolated():
    return os.environ.get("MUSE_PROFILE_TRANSPORT") == "socket"


async def launch(user, args, *, interactive=False):
    if not re.fullmatch("muse-wake-[a-z0-9-]+", user):
        raise ValueError("invalid worker profile")
    return await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), "client", user, *args,
        stdin=asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True, umask=0o077,
    )


def request(sock, args):
    data = json.dumps(args).encode("ascii") + b"\n"
    if len(data) > MAX_HEADER:
        raise ValueError("oversized worker request")
    fds = array.array("i", [1, 0] if args[0] == "watch-browser" else [1])
    n = sock.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])
    sock.sendall(data[n:])
    result = sock.recv(1)
    return result[0] if result else 125


def serve(sock, binding):
    if os.geteuid() == 0 or not re.fullmatch("[0-9a-f]{64}", binding):
        raise ValueError("worker needs an unprivileged identity and pinned VM")
    sock.settimeout(5)
    fds = array.array("i")
    try:
        data, ancillary, flags, _ = sock.recvmsg(MAX_HEADER, socket.CMSG_SPACE(2 * fds.itemsize))
        for level, kind, payload in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                fds.frombytes(payload)
        if flags & socket.MSG_CTRUNC:
            raise ValueError("too many descriptors")
        while not data.endswith(b"\n"):
            part = sock.recv(MAX_HEADER - len(data))
            if not part:
                raise ValueError("incomplete worker request")
            data += part
        args = json.loads(data)
        if (not isinstance(args, list) or not 2 <= len(args) <= 32
                or not all(isinstance(x, str) and "\x00" not in x for x in args)
                or args[0] not in ACTIONS or args[1] != binding
                or (args[0] == "wake" and len(args) != 2)
                or len(fds) != (2 if args[0] == "watch-browser" else 1)
                or not all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in fds)):
            raise ValueError("invalid worker request")
        script = "muse_profile.py" if args[0] == "wake" else "muse_web_control.py"
        sdk = sorted(Path(os.environ.get("MUSEGADGET_VENV_LIB", "/opt/musegadget/venv/lib")).glob("python*/site-packages"))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [ROOT, *sdk])))
        with subprocess.Popen(
            [sys.executable, "-s", str(ROOT / script), *args], env=env,
            stdin=fds[1] if len(fds) == 2 else subprocess.DEVNULL, stdout=fds[0],
        ) as proc:
            # The service cgroup also covers browser children on disconnect.
            while proc.poll() is None:
                if select.select([sock], [], [], 0.2)[0]:
                    proc.kill()
                    return
            sock.sendall(bytes([proc.returncode if proc.returncode >= 0 else 125]))
    finally:
        for fd in fds:
            os.close(fd)


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        with socket.socket(fileno=0) as conn:
            serve(conn, sys.argv[2])
    elif sys.argv[1] == "client":
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect("/run/muse-profiles/" + sys.argv[2] + ".sock")
            raise SystemExit(request(conn, sys.argv[3:]))
    else:
        raise SystemExit(2)
