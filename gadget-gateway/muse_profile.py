"""On-demand Muse browser session. No cookie export or browser debugging port."""
import asyncio
import hashlib
import os
from pathlib import Path
import signal
import sys

from muse_web_wake import TemporaryFailure, WakeError, wake_loop


class ProfileFailure(Exception):
    pass


# Only the state and VM identifier needed for binding leave the page.
FETCH = """async payload => {
    const headers = {"x-app-id":"hatch-web", "accept":"application/json"};
    const options = {headers, credentials:"same-origin", redirect:"manual",
                     cache:"no-store", signal:AbortSignal.timeout(8000)};
    if (payload) {
        headers["content-type"] = "application/json";
        options.method = "POST";
        options.body = JSON.stringify(payload);
    }
    const response = await fetch(payload ? "/api/hatch/vm/wake" : "/api/session?vm_state=live", options);
    if (!response.ok || payload) return {status:response.status};
    const s = await response.json();
    return {status:response.status, vm_id:s.vm_id ?? s.vmId, vm_state:s.vm_state};
}"""


async def run_session(page, expected, check_only):
    last_state = None

    async def request(payload=None):
        nonlocal last_state
        if page.url != "https://muse.ai/robots.txt":
            raise ProfileFailure(14)
        result = await page.evaluate(FETCH, payload)
        status = result["status"]
        if status in (0, 401):
            raise ProfileFailure(10)
        if status == 403:
            raise ProfileFailure(17)
        if status == 429:
            raise ProfileFailure(18)
        if status in (502, 503, 504):
            raise TemporaryFailure
        if not 200 <= status < 300:
            raise ProfileFailure(14)
        if payload is not None:
            print("WAKE_ACCEPTED", flush=True)
            return {}
        vm = result.get("vm_id")
        if not isinstance(vm, str) or not vm:
            raise ProfileFailure(16)
        if hashlib.sha256(vm.encode()).hexdigest() != expected:
            raise ProfileFailure(11)
        state = result.get("vm_state")
        if not isinstance(state, str) or not state.strip():
            raise ProfileFailure(16)
        state = state.upper()
        if last_state is None:
            print("MATCHED", flush=True)
        if state != last_state:
            print(state if state in {"OFF","STOPPED","SUSPENDED","UNKNOWN","RUNNING","READY","LIVE","DISABLED"} else "OTHER", flush=True)
            last_state = state
        return result

    if check_only:
        await request()
    else:
        await wake_loop("profile", request)


async def main(mode, expected):
    import fcntl
    from playwright.async_api import async_playwright

    home = Path.home()
    if os.getuid() == 0 or home.stat().st_mode & 0o077:
        return 14
    os.umask(0o077)
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    with (home / ".session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 13
        async with async_playwright() as playwright:
            ctx = await playwright.chromium.launch_persistent_context(
                home / "profile", channel="chrome", chromium_sandbox=True,
                headless=True, service_workers="block", timeout=15000,
            )
            try:
                page = ctx.pages[0]
                response = await page.goto("https://muse.ai/robots.txt", timeout=15000)
                if not response or not response.ok:
                    return 14
                await asyncio.wait_for(run_session(page, expected, mode == "check"), 60)
                return 0
            finally:
                await ctx.close()


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3 or sys.argv[1] not in {"check", "wake"}:
            sys.exit(14)
        sys.exit(asyncio.run(main(*sys.argv[1:])))
    except ProfileFailure as exc:
        sys.exit(exc.args[0])
    except WakeError as exc:
        sys.exit(12 if str(exc) == "disabled" else 16)
    except asyncio.TimeoutError:
        sys.exit(15)
    except (Exception, asyncio.CancelledError):
        sys.exit(14)
