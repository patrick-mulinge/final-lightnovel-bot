"""S4 challenge path: cfsolve first, then the crawler's own Chrome window.

LNCRAWL_S4=1 makes lncrawl.services.scraper wrap its solver with this module.
The window the user sees over noVNC is that same Chrome, not a second browser.
A clearance is only returned with the User-Agent that produced it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from typing import Any, Callable, Optional

_lock = threading.Lock()
_job: dict[str, Any] = {}
_notifier: Optional[Callable[..., None]] = None
_cfsolve_tried: dict[str, float] = {}
_wrapped_ids: set[int] = set()


def set_notifier(fn: Callable[..., None]) -> None:
    global _notifier
    _notifier = fn


def set_job(chat_id, user_id, task_id=None, url: str = "") -> None:
    with _lock:
        _job.clear()
        _job.update(
            chat_id=chat_id,
            user_id=user_id,
            task_id=task_id,
            url=url or "",
        )


def clear_job() -> None:
    with _lock:
        _job.clear()


def _notify(text: str) -> None:
    print(f"[S4] {text}")
    fn = _notifier
    with _lock:
        job = dict(_job)
    if not fn or not job.get("chat_id"):
        return
    try:
        fn(job["chat_id"], text, job.get("user_id"))
    except Exception as exc:
        print(f"[S4] notify failed: {exc}")


def _env_flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _origin(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or url).lower()
    except Exception:
        return url


class _RemoteLink:
    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.url: Optional[str] = None

    def start(self) -> Optional[str]:
        novnc = int(os.environ.get("NOVNC_PORT", "6081") or "6081")
        if not _port_open(novnc):
            print(f"[S4] noVNC is not listening on 127.0.0.1:{novnc}")
            return None
        cloudflared = shutil.which(os.environ.get("CLOUDFLARED_BIN", "cloudflared"))
        if not cloudflared:
            print("[S4] cloudflared not found")
            return None
        self.proc = subprocess.Popen(
            [cloudflared, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{novnc}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        found: list[str] = []

        def reader() -> None:
            try:
                assert self.proc and self.proc.stdout
                for line in self.proc.stdout:
                    match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                    if match:
                        found.append(match.group(0))
                        return
            except Exception:
                return

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + 30
        while time.time() < deadline and not found:
            if self.proc.poll() is not None:
                break
            time.sleep(0.2)
        if not found:
            self.stop()
            print("[S4] cloudflared did not return a URL")
            return None
        self.url = f"{found[0]}/vnc.html?autoconnect=true&resize=scale&reconnect=true"
        return self.url

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _profile_user_agent(profile_name: str) -> str:
    try:
        from importlib.resources import files

        raw = (files("cfsolve") / "profiles" / f"{profile_name}.json").read_text(encoding="utf-8")
        data = json.loads(raw)
        return str(data.get("transport", {}).get("headers", {}).get("User-Agent") or "")
    except Exception as exc:
        print(f"[S4] cfsolve user-agent lookup failed: {exc}")
        return ""


def _try_cfsolve(url: str):
    if not _env_flag("CFSOLVE_FIRST", "1"):
        return None
    origin = _origin(url)
    now = time.time()
    if now - _cfsolve_tried.get(origin, 0) < 600:
        return None
    _cfsolve_tried[origin] = now
    try:
        from cfsolve import Browser, Profile
        from scraper.browser import SolveResult
    except Exception as exc:
        print(f"[S4] cfsolve unavailable: {exc}")
        return None

    profile_name = os.environ.get("CFSOLVE_PROFILE", "CHROME_149_LINUX")
    profile = getattr(Profile, profile_name, None)
    if profile is None:
        print(f"[S4] unknown cfsolve profile {profile_name}")
        return None
    timeout = float(os.environ.get("CFSOLVE_TIMEOUT", "45") or "45")
    user_agent = _profile_user_agent(getattr(profile, "value", profile_name.lower().replace("_", "-")))

    async def _run():
        browser = Browser.impersonate(profile)
        return await browser.solve(url)

    print(f"[S4] cfsolve trying {url}")
    try:
        outcome = asyncio.run(asyncio.wait_for(_run(), timeout))
    except Exception as exc:
        print(f"[S4] cfsolve failed: {type(exc).__name__}: {exc}")
        return None

    cookies: dict[str, str] = {}
    expires = 0.0
    clearance = getattr(outcome, "clearance", None)
    if clearance is not None and hasattr(clearance, "cookie_dict"):
        cookies = {str(k): str(v) for k, v in clearance.cookie_dict().items()}
        expires = float(getattr(clearance, "expires_at", 0) or 0)
    if not cookies and getattr(outcome, "is_token", False) and getattr(outcome, "token", None):
        print("[S4] cfsolve returned a turnstile token, not a clearance cookie; using Chrome")
        return None
    if "cf_clearance" not in cookies and "__cf_bm" not in cookies:
        print("[S4] cfsolve returned no clearance cookie")
        return None
    if not user_agent:
        print("[S4] cfsolve clearance has no User-Agent; refusing to replay it")
        return None
    if expires <= 0:
        expires = time.time() + 900
    print(f"[S4] cfsolve cleared {origin}")
    return SolveResult(cookies=cookies, user_agent=user_agent, expires_at=expires)


def wrap(solver):
    """Return the same solver with cfsolve-first and a remote window hook."""
    if solver is None or id(solver) in _wrapped_ids:
        return solver
    _wrapped_ids.add(id(solver))
    orig_attempt = solver._attempt

    def solve(url, *, proxy=None, profile_dir=None, timeout=60.0):
        hit = _try_cfsolve(url)
        if hit is not None:
            return hit
        interactive = bool(getattr(solver, "interactive", False))
        mode = getattr(solver, "mode", "headless")
        from scraper.browser import browser_slot

        with browser_slot(getattr(solver, "engine", "chromium")), solver._lock:
            if mode == "headless" or not interactive:
                return orig_attempt(url, proxy, profile_dir, headless=True, timeout=timeout, show=False)
            if mode == "headed":
                return _headed(url, proxy, profile_dir, timeout=timeout)
            try:
                hidden = orig_attempt(
                    url, proxy, profile_dir, headless=True, timeout=60.0, show=False
                )
                if hidden.cleared:
                    return hidden
            except Exception as exc:
                print(f"[S4] headless attempt failed: {type(exc).__name__}: {exc}")
            return _headed(url, proxy, profile_dir, timeout=300.0)

    def _headed(url, proxy, profile_dir, *, timeout: float):
        link = _RemoteLink()
        opened = link.start()
        if opened:
            _notify(
                "Cloudflare check needed.\n\n"
                f"Open this link and complete the check. It closes when the page clears "
                f"or after {int(timeout)} seconds.\n\n{opened}"
            )
        else:
            _notify(
                "Cloudflare check needed, but the remote link did not start. "
                "The browser is still trying on the server."
            )
        try:
            return orig_attempt(
                url, proxy, profile_dir, headless=False, timeout=timeout, show=True
            )
        finally:
            link.stop()

    solver.solve = solve
    return solver
