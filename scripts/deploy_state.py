"""Record the on-disk deployment after preflight, independently of service restarts."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


def revision(repo):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()

    try:
        if Path(git("rev-parse", "--show-toplevel")).resolve() != repo.resolve():
            return "unknown"
        head = git("rev-parse", "--verify", "HEAD")
        return head + ("-dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def publish(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        try:
            out.write(text + "\n")
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def record(repo, target):
    gateway = target / "gadget-gateway"
    if gateway.is_symlink() or not gateway.is_dir():
        raise ValueError("expected a real gateway directory")

    hashes = {}
    for folder in ("gadget-gateway", "wechat-bridge"):
        root = target / folder
        if root.is_symlink():
            raise ValueError("unexpected symlink: " + folder)
        for module in sorted(root.glob("*.py")):
            if not stat.S_ISREG(module.lstat().st_mode):
                raise ValueError("unexpected module type: " + module.name)
            hashes[str(module.relative_to(target))] = hashlib.sha256(module.read_bytes()).hexdigest()
    rev = revision(repo)
    manifest = {"revision": rev, "module_sha256": hashes}
    publish(target / "DEPLOYMENT.json", json.dumps(manifest, indent=2))
    publish(target / "VERSION", rev)
    print("[deploy] On-disk revision:", rev)


if __name__ == "__main__":
    record(Path(sys.argv[1]), Path(sys.argv[2]))
