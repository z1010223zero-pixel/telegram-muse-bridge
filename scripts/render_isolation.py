"""Render a non-root dual-channel deployment into a NEW staging directory only."""
import argparse
import json
from pathlib import Path
import re

from setup import render_tg_systemd_unit, render_wechat_systemd_unit

USERS = {"telegram": "tg-muse", "wechat": "wechat-muse"}
WORKER = "/opt/telegram-muse-bridge/gadget-gateway/profile_transport.py"


def render(accounts):
    units = {}
    profiles = {}
    grants = {}
    for item in accounts:
        unit = item["unit"]
        channels = set(item["channels"])
        if not channels or not channels <= USERS.keys() or not re.fullmatch(
            r"musegadget@[a-zA-Z0-9_-]+\.service", unit
        ):
            raise ValueError("invalid SDK unit or channel")
        for channel in channels:
            grants.setdefault(USERS[channel], set()).add(unit)
        if "profile" not in item:
            continue
        name, digest = item["profile"], item["sha256"]
        if (not re.fullmatch("muse-wake-[a-z0-9-]{1,21}", name)
                or not re.fullmatch("[a-f0-9]{64}", digest) or name in profiles):
            raise ValueError("invalid or duplicate profile")
        profiles[name] = channels
        owner = USERS[sorted(channels)[0]]
        group = "muse-bridge" if len(channels) == 2 else owner
        units[name + ".socket"] = f"""[Unit]
Description=Isolated profile endpoint {name}
[Socket]
ListenStream=/run/muse-profiles/{name}.sock
DirectoryMode=0755
SocketUser={owner}
SocketGroup={group}
SocketMode=0660
Accept=yes
MaxConnections=8
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
"""
        units[name + "@.service"] = f"""[Unit]
Description=Isolated profile worker {name}
[Service]
User={name}
Group={name}
WorkingDirectory=/var/lib/{name}
Environment=HOME=/var/lib/{name}
ExecStart=/opt/muse-web-wake/venv/bin/python -I {WORKER} serve {digest}
StandardInput=socket
StandardOutput=null
StandardError=null
UMask=0077
NoNewPrivileges=true
CapabilityBoundingSet=
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/{name}
ProtectHome=true
ProtectKernelModules=true
ProtectControlGroups=true
RuntimeMaxSec=660
TimeoutStopSec=5
KillMode=control-group
"""
    tg = render_tg_systemd_unit(shared_group="", dual_channel=False)
    tg = tg.replace("UMask=0077", """User=tg-muse
Group=muse-voice
SupplementaryGroups=muse-bridge
RuntimeDirectory=tg-muse-gateway
RuntimeDirectoryMode=0750
UMask=0007
NoNewPrivileges=true
CapabilityBoundingSet=
ProtectHome=true
PrivateTmp=true
Environment=PYTHONDONTWRITEBYTECODE=1""")
    for channel, filename, body in (
        ("telegram", "tg-muse-gateway.service", tg),
        ("wechat", "wechat-muse-bridge.service", render_wechat_systemd_unit()),
    ):
        sockets = " ".join(n + ".socket" for n, allowed in profiles.items() if channel in allowed)
        if sockets:
            body = body.replace("[Unit]", f"[Unit]\nWants={sockets}\nAfter={sockets}")
            if channel == "wechat":
                body = re.sub(
                    r"(?m)^(ReadWritePaths=.*)$",
                    lambda m: (
                        m.group(1)
                        if "/run/muse-profiles" in m.group(1).split()
                        else m.group(1) + " /run/muse-profiles"
                    ),
                    body,
                    count=1,
                )
        units[filename] = body.replace("[Service]", "[Service]\nEnvironment=MUSE_PROFILE_TRANSPORT=socket")
    rules = []
    for user, names in sorted(grants.items()):
        rules.append(f'    if (subject.user === "{user}" && {json.dumps(sorted(names))}.indexOf(unit) >= 0) return polkit.Result.YES;')
    units["60-muse-sdk.rules"] = """polkit.addRule(function(action, subject) {
    if (action.id !== "org.freedesktop.systemd1.manage-units") return;
    var unit = action.lookup("unit"), verb = action.lookup("verb");
    if (verb !== "start" && verb !== "stop") return;
""" + "\n".join(rules) + "\n});\n"
    return units


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("bindings", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    files = render(json.loads(args.bindings.read_text()))
    args.output.mkdir(mode=0o700)
    for filename, content in files.items():
        (args.output / filename).write_text(content)
