"""S4 challenge path: cfsolve first, then the crawler's own Chrome window.

LNCRAWL_S4=1 makes lncrawl.services.scraper wrap its solver with this module.
The window the user sees over noVNC is that same Chrome, not a second browser.
A clearance is only returned with the User-Agent that produced it.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import secrets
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
_headless_ok: dict[str, float] = {}
_headed_at: dict[str, float] = {}
_rejected: dict[str, float] = {}      # origin -> when a replayed clearance was refused
_resolved_at: dict[str, float] = {}   # origin -> last forced re-solve (rate limit)


def set_notifier(fn: Callable[..., None]) -> None:
    global _notifier
    _notifier = fn


_poster: Optional[Callable[..., Any]] = None
_retirer: Optional[Callable[..., Any]] = None


def set_messaging(post: Callable[..., Any], retire: Callable[..., Any]) -> None:
    """post(chat_id, text) -> message or None.
    retire(chat_id, message_id, text, delay) edits the message and deletes it after *delay* seconds."""
    global _poster, _retirer
    _poster, _retirer = post, retire


def _mins(seconds: float) -> str:
    m = max(1, round(float(seconds) / 60))
    return f"{m} minute{'s' if m != 1 else ''}"


def _help_chat() -> str:
    """Group that is asked to help with a check. Empty = off ('off' or unset)."""
    value = (os.environ.get("SOLVE_HELP_CHAT") or "").strip()
    return "" if value.lower() in ("", "off", "none", "no", "0") else value


def _site_name() -> str:
    with _lock:
        url = _job.get("url") or ""
    return urllib.parse.urlsplit(url).hostname or "a novel site"


def _post_help(link: str, timeout: float = 300.0) -> Optional[Any]:
    chat, post = _help_chat(), _poster
    if not chat or not post:
        return None
    try:
        return post(
            chat,
            f"🛡 Help needed: a Cloudflare check is blocking a download from {_site_name()}.\n\n"
            "If you have a minute: open the link, wait for the page to load and tick the box if one "
            "appears. The window closes by itself. Please don't type anything or open other sites.\n\n"
            f"{link}\n\n"
            f"The link is live for {_mins(timeout)} and stops as soon as the check is done. "
            "If nobody solves it in that time, the download will most likely fail. "
            "If the box doesn't show, try it on a computer.",
        )
    except Exception as exc:
        print(f"[S4] could not post to {chat}: {exc}")
        return None


def _retire(msg: Any, text: str, delay: int = 120) -> None:
    """Replace a link message with a short note (the link is dead anyway) and delete it later."""
    retire = _retirer
    if not msg or not retire:
        return
    try:
        retire(msg.chat.id, msg.message_id, text, delay)
    except Exception as exc:
        print(f"[S4] could not tidy a message: {exc}")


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


def _notify(text: str) -> Optional[Any]:
    print(f"[S4] {text}")
    fn = _notifier
    with _lock:
        job = dict(_job)
    if not fn or not job.get("chat_id"):
        return None
    try:
        return fn(job["chat_id"], text, job.get("user_id"))
    except Exception as exc:
        print(f"[S4] notify failed: {exc}")
        return None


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


class _Tunnel:
    """One quick tunnel that outlives bot restarts.

    cloudflared is started detached and its URL is saved in data/tunnel.json.
    On every call we reuse it if the process is alive AND the URL answers; if
    not, we start a new one. Quick tunnels have no expiry but no uptime
    guarantee either, hence the health check. HTTP 429 means the VPS IP is
    rate-limited, so we back off instead of hammering.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.blocked_until = 0.0

    @staticmethod
    def _state_path() -> str:
        return os.path.join(os.path.dirname(_token_file()), "tunnel.json")

    def _load(self) -> dict:
        try:
            with open(self._state_path(), encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}

    @staticmethod
    def _pid_is_cloudflared(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                return b"cloudflared" in fh.read()
        except Exception:
            return False

    @staticmethod
    def _answers(url: str) -> bool:
        import urllib.error
        import urllib.request

        try:
            with urllib.request.urlopen(url.rstrip("/") + "/vnc.html", timeout=10) as resp:
                return resp.status < 500
        except urllib.error.HTTPError as exc:
            return exc.code < 500          # 530 / 1033 = tunnel gone
        except Exception:
            return False

    def _kill(self, pid: int) -> None:
        try:
            os.kill(pid, 15)
        except Exception:
            pass

    def ensure(self) -> Optional[str]:
        with self.lock:
            state = self._load()
            pid, url = int(state.get("pid") or 0), state.get("url")
            novnc = int(os.environ.get("NOVNC_PORT", "6081") or "6081")
            if pid and url and state.get("port") == novnc and self._pid_is_cloudflared(pid):
                if self._answers(url):
                    return url
                print(f"[S4] tunnel {url} stopped answering, replacing it")
                self._kill(pid)
            if time.time() < self.blocked_until:
                print(f"[S4] tunnel rate-limited, next try in {int(self.blocked_until - time.time())}s")
                return None
            cloudflared = shutil.which(os.environ.get("CLOUDFLARED_BIN", "cloudflared"))
            if not cloudflared:
                print("[S4] cloudflared not found")
                return None
            log_path = os.path.join(os.path.expanduser("~"), "cloudflared-s4.log")
            wait = float(os.environ.get("TUNNEL_WAIT", "45") or "45")
            try:
                offset = os.path.getsize(log_path)
            except OSError:
                offset = 0
            with open(log_path, "ab") as logfh:
                logfh.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
                logfh.flush()
                offset = logfh.tell()
                proc = subprocess.Popen(
                    [cloudflared, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{novnc}"],
                    stdout=logfh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,   # survives a bot restart
                )
            deadline = time.time() + wait
            found = ""
            text = ""
            while time.time() < deadline:
                try:
                    with open(log_path, "rb") as fh:
                        fh.seek(offset)
                        text = fh.read().decode("utf-8", "replace")
                except OSError:
                    text = ""
                match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", text)
                if match:
                    found = match.group(0)
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
            if found:
                time.sleep(2)
                os.makedirs(os.path.dirname(self._state_path()), exist_ok=True)
                with open(self._state_path(), "w", encoding="utf-8") as fh:
                    json.dump({"pid": proc.pid, "url": found, "port": novnc}, fh)
                print(f"[S4] tunnel up: {found}")
                return found
            limited = "429" in text
            self._kill(proc.pid)
            if limited:
                self.blocked_until = time.time() + 180
            print(f"[S4] tunnel failed ({'HTTP 429 rate limit, waiting 3 min' if limited else 'no URL'}). Last output:")
            for line in (text.strip().splitlines()[-6:] or ["(no output)"]):
                print(f"[S4]   {line[:200]}")
            return None


_tunnel = _Tunnel()
_TOKEN_FILE_LOCK = threading.Lock()
_WINDOW_WAIT = float(os.environ.get("S4_WINDOW_WAIT", "900") or "900")   # max seconds a task waits for its turn


def _token_file() -> str:
    return os.environ.get("SOLVE_TOKEN_FILE") or os.path.join(os.getcwd(), "data", "solve-tokens.txt")


def _write_tokens(tokens: dict[str, str]) -> None:
    path = _token_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for tok, target in tokens.items():
            fh.write(f"{tok}: {target}\n")
    os.replace(tmp, path)


_active_tokens: dict[str, str] = {}


class _RemoteLink:
    """A single-use link: random token in the URL, valid only while this solve runs."""

    def __init__(self) -> None:
        self.token: Optional[str] = None
        self.url: Optional[str] = None

    def start(self) -> Optional[str]:
        novnc = int(os.environ.get("NOVNC_PORT", "6081") or "6081")
        vnc = int(os.environ.get("VNC_PORT", "5902") or "5902")
        if not _port_open(novnc):
            print(f"[S4] noVNC is not listening on 127.0.0.1:{novnc}")
            return None
        base = _tunnel.ensure()
        if not base:
            return None
        self.token = secrets.token_urlsafe(18)
        with _TOKEN_FILE_LOCK:
            _active_tokens[self.token] = f"127.0.0.1:{vnc}"
            _write_tokens(_active_tokens)
        self.url = (
            f"{base}/vnc.html?autoconnect=true&resize=scale&reconnect=true"
            f"&path=websockify%3Ftoken%3D{self.token}"
        )
        return self.url

    def stop(self) -> None:
        tok, self.token = self.token, None
        if not tok:
            return
        with _TOKEN_FILE_LOCK:
            _active_tokens.pop(tok, None)
            try:
                _write_tokens(_active_tokens)
            except Exception as exc:
                print(f"[S4] could not revoke solve token: {exc}")


class _WindowLock:
    """One visible Cloudflare window per VPS, across every bot process (slot) on it.

    All slots share one display and one noVNC link, so two windows at once would stack and
    the person solving could not tell them apart. flock is released by the OS when a process
    dies, so a crashed slot never blocks the others. Each slot still gets its own solve, its
    own link and its own time limit once it holds the lock.
    """

    def __init__(self) -> None:
        self.fh = None

    @staticmethod
    def _path() -> str:
        return os.environ.get("SOLVE_LOCK_FILE") or os.path.join(
            os.path.dirname(_token_file()), "solve-window.lock"
        )

    def acquire(self, max_wait: float, on_wait: Optional[Callable[[], None]] = None) -> bool:
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a+")
        deadline = time.time() + max_wait
        announced = False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fh = fh
                return True
            except OSError:
                pass
            if time.time() >= deadline:
                fh.close()
                return False
            if not announced and on_wait is not None:
                announced = True
                try:
                    on_wait()
                except Exception as exc:
                    print(f"[S4] wait notice failed: {exc}")
            time.sleep(1.0)

    def release(self) -> None:
        fh, self.fh = self.fh, None
        if fh is not None:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()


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


# ---------------------------------------------------------------------------
# Chrome launch guard.
#
# "the browser exited immediately (status 21 / 0)" means Chrome refused to start
# because another Chrome process (or a stale lock file) already owns the profile:
# 21 = profile in use, 0 = the command line was handed to the running instance
# and the new process exited. stop-s4.sh only stopped main.py, so Chrome children
# survived restarts and kept the profile. Solves run one at a time under
# solver._lock, so any Chrome holding our profile at launch time is an orphan.
# ---------------------------------------------------------------------------
_launch_failed: dict[str, float] = {}      # origin -> when a window failed to start
_LAUNCH_COOLDOWN = 90.0


def _is_launch_failure(exc: BaseException) -> bool:
    return "exited immediately" in str(exc)


def _profile_roots(profile_dir) -> list[str]:
    roots = []
    if profile_dir:
        roots.append(str(profile_dir))
    roots.append(os.path.join(os.getcwd(), "data"))
    lp = os.environ.get("LNCRAWL_DATA_PATH")
    if lp:
        roots.append(lp)
    out = []
    for r in roots:
        try:
            out.append(os.path.realpath(r))
        except Exception:
            pass
    return out


def _chrome_procs(roots: list[str]) -> list[tuple[int, str]]:
    """Chrome processes whose --user-data-dir lies inside one of *roots* (never other apps' Chrome)."""
    found = []
    me = os.getpid()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        if int(pid) == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                args = fh.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if not args or not re.search(r"(chrome|chromium)", os.path.basename(args[0]), re.I):
            continue
        udd = next((a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir=")), "")
        if not udd:
            continue
        try:
            real = os.path.realpath(udd)
        except Exception:
            continue
        if any(real == r or real.startswith(r + os.sep) for r in roots):
            found.append((int(pid), udd))
    return found


def _free_profile(profile_dir, *, quiet: bool = True) -> None:
    """Kill orphan Chrome processes that hold our profile and remove stale Singleton* locks."""
    roots = _profile_roots(profile_dir)
    procs = _chrome_procs(roots)
    if procs:
        print(f"[S4] stopping {len(procs)} leftover Chrome process(es) that hold the profile")
        for pid, _ in procs:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        time.sleep(1.0)
    if _chrome_procs(roots):
        return                              # something is still alive: do not touch its locks
    for root in roots:
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count(os.sep) - base_depth >= 4:
                dirnames[:] = []
            for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                full = os.path.join(dirpath, name)
                if os.path.lexists(full):
                    try:
                        os.unlink(full)
                        print(f"[S4] removed stale {full}")
                    except OSError as exc:
                        print(f"[S4] could not remove {full}: {exc}")


def _diagnose_launch(profile_dir, exc: BaseException) -> None:
    """One log block that shows WHY Chrome would not start."""
    print(f"[S4] diag: Chrome launch failed: {exc}")
    print(f"[S4] diag: DISPLAY={os.environ.get('DISPLAY')!r} profile_dir={profile_dir!r} cwd={os.getcwd()}")
    for root in _profile_roots(profile_dir):
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count(os.sep) - root.rstrip(os.sep).count(os.sep) >= 4:
                dirnames[:] = []
            full = os.path.join(dirpath, "SingletonLock")
            if os.path.lexists(full):
                try:
                    print(f"[S4] diag: {full} -> {os.readlink(full)}  (this host: {socket.gethostname()})")
                except OSError:
                    pass
    for pid, udd in _chrome_procs(_profile_roots(profile_dir))[:6]:
        print(f"[S4] diag: Chrome pid {pid} holds {udd}")


def _launch_error(message: str) -> Exception:
    try:
        from scraper.wire import ProtocolError

        return ProtocolError(message)
    except Exception:
        return RuntimeError(message)


def wrap(solver):
    """Return the same solver with cfsolve-first and a remote window hook."""
    if solver is None or id(solver) in _wrapped_ids:
        return solver
    _wrapped_ids.add(id(solver))
    raw_attempt = solver._attempt

    def orig_attempt(url, proxy, profile_dir, **kw):
        """solver._attempt, but frees the profile first and retries once if Chrome exits at launch."""
        _free_profile(profile_dir)
        try:
            return raw_attempt(url, proxy, profile_dir, **kw)
        except Exception as exc:
            if not _is_launch_failure(exc):
                raise
            _diagnose_launch(profile_dir, exc)
            _free_profile(profile_dir)
            time.sleep(1.0)
            return raw_attempt(url, proxy, profile_dir, **kw)

    def solve(url, *, proxy=None, profile_dir=None, timeout=60.0):
        origin = _origin(url)
        hit = _try_cfsolve(url)
        if hit is not None:
            return hit
        interactive = bool(getattr(solver, "interactive", False))
        mode = getattr(solver, "mode", "headless")
        now = time.time()
        # The scraper calls solve() again when a clearance we returned was
        # rejected on replay ("re-solving on the current identity"). Treat a
        # second call for the same site within 3 minutes as proof that the
        # headless result did not hold, and go straight to the visible window.
        repeat = now - _headless_ok.get(origin, 0) < 180
        # A replay the site refused is the same proof, even when the second solve
        # arrives minutes later (see patch_clearance_tier).
        if now - _rejected.get(origin, 0) < 900:
            repeat = True
        recently_headed = now - _headed_at.get(origin, 0) < 600
        print(f"[S4] solve {origin} mode={mode} interactive={interactive} repeat={repeat}")
        from scraper.browser import browser_slot

        with browser_slot(getattr(solver, "engine", "chromium")), solver._lock:
            if mode == "headless" or not interactive:
                if mode != "headless":
                    print("[S4] no display, so no window can open. Check DISPLAY and Xvfb.")
                return orig_attempt(url, proxy, profile_dir, headless=True, timeout=timeout, show=False)
            if mode == "headed":
                return _headed(url, proxy, profile_dir, timeout=timeout)
            if repeat and not recently_headed:
                print(f"[S4] headless clearance for {origin} was rejected on replay; opening the window")
                _headed_at[origin] = time.time()
                return _headed(url, proxy, profile_dir, timeout=300.0)
            try:
                hidden = orig_attempt(
                    url, proxy, profile_dir, headless=True, timeout=60.0, show=False
                )
                print(f"[S4] headless Chrome cleared={getattr(hidden, 'cleared', None)} for {origin}")
                if hidden.cleared:
                    _headless_ok[origin] = time.time()
                    return hidden
            except Exception as exc:
                print(f"[S4] headless attempt failed: {type(exc).__name__}: {exc}")
            _headed_at[origin] = time.time()
            return _headed(url, proxy, profile_dir, timeout=300.0)

    def _headed(url, proxy, profile_dir, *, timeout: float):
        origin = _origin(url)
        since = time.time() - _launch_failed.get(origin, 0)
        if since < _LAUNCH_COOLDOWN:
            # Chrome just failed to start; do not post another link for every chapter.
            raise _launch_error(
                f"Chrome could not start a window {int(since)}s ago; not opening another link yet"
            )
        window = _WindowLock()
        if not window.acquire(
            _WINDOW_WAIT,
            lambda: _notify(
                "⏳ Another download on this server is showing its Cloudflare check right now. "
                "Yours is next. You will get your own link as soon as it is free."
            ),
        ):
            raise RuntimeError(
                f"Waited {_mins(_WINDOW_WAIT)} for a free Cloudflare window and none became free"
            )
        try:
            return _headed_locked(url, proxy, profile_dir, origin=origin, timeout=timeout)
        finally:
            window.release()

    def _headed_locked(url, proxy, profile_dir, *, origin: str, timeout: float):
        link = _RemoteLink()
        opened = link.start()
        dm = group = None
        if opened:
            dm = _notify(
                "Cloudflare check needed.\n\n"
                "Open this link and complete the check. "
                f"The link is live for {_mins(timeout)}. If it isn't solved in that time, "
                f"your download will most likely fail.\n\n{opened}"
            )
            group = _post_help(opened, timeout)
        else:
            _notify(
                "Cloudflare check needed, but the remote link did not start. "
                "The browser is still trying on the server."
            )
        result = None
        launch_failed = False
        try:
            result = orig_attempt(
                url, proxy, profile_dir, headless=False, timeout=timeout, show=True
            )
            return result
        except Exception as exc:
            launch_failed = _is_launch_failure(exc)
            if launch_failed:
                _launch_failed[origin] = time.time()
            raise
        finally:
            link.stop()
            if getattr(result, "cleared", False):
                _retire(dm, "✅ Cloudflare check done. Your download is continuing.")
                _retire(group, "✅ Check done. Thanks to everyone who helped!")
            elif launch_failed:
                _retire(dm, "⚠️ The browser on the server could not start, so there was no check to solve. "
                            "This is a server problem, not something you did. Retrying shortly.")
                _retire(group, "⚠️ Sorry, that check could not open. No need to try the link.")
            else:
                _retire(dm, "⌛ The Cloudflare check ended without being cleared.")
                _retire(group, "⌛ That check ended. Thanks for trying!")

    solver.solve = solve
    return solver


# ---------------------------------------------------------------------------
# Planner fix: do not promote a layer to "Bot Management" while a stronger tier
# that also reaches it exists. The upstream rule relabels L12/L13/L9... as L14
# after 3 failures at the cheap `direct` tier, and L14 is reached only by a paid
# provider, so the browser tier is never tried even though it covers the original
# layer. Failures at `direct` say nothing about the browser. Retry workers only.
# Set S4_PLANNER_PATCH=0 to turn it off.
# ---------------------------------------------------------------------------
_planner_patched = False


def patch_planner() -> None:
    global _planner_patched
    if _planner_patched or os.environ.get("S4_PLANNER_PATCH", "1") == "0":
        return
    try:
        from scraper import planner as _pl

        original = _pl.Planner._promote

        def _promote(self, diagnosis, context, current):
            layer = diagnosis.layer
            if layer is not None:
                for cap in self.ladder(context.exit_reach):
                    if cap.cost > current.cost and cap.covers(layer):
                        return None
            return original(self, diagnosis, context, current)

        _pl.Planner._promote = _promote
        _planner_patched = True
        print("[S4] planner patched: the browser tier is tried before a site is written off as Bot Management")
    except Exception as exc:
        print(f"[S4] planner patch not applied: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Clearance fix: a refused clearance must lead to a fresh solve.
#
# ClearanceTier solves once, stores the clearance (in its own `_held` map and in
# the scraper's per-site memory) and replays it. When the site refuses the replay
# (403 / challenge page again) the planner answers "re-solving on the current
# identity", but nothing drops the stored clearance, so the next attempt replays
# the very same cookies and the solver is never called again. wrap() therefore
# never sees a second call and never opens the visible window; the task just
# burns its attempts and fails.
#
# This wraps ClearanceTier.send: if a clearance was sent and refused, drop it
# everywhere, remember the refusal (wrap() then goes straight to the window), and
# send once more inside the same attempt. At most once per site per 10 minutes.
# Set S4_CLEARANCE_PATCH=0 to turn it off.
# ---------------------------------------------------------------------------
_clearance_patched = False


def _looks_refused(response: Any) -> bool:
    try:
        if getattr(response, "status_code", 0) in (403, 503):
            return True
        headers = getattr(response, "headers", None) or {}
        return bool(headers.get("cf-mitigated"))
    except Exception:
        return False


def patch_clearance_tier() -> None:
    global _clearance_patched
    if _clearance_patched or os.environ.get("S4_CLEARANCE_PATCH", "1") == "0":
        return
    try:
        from scraper.tiers.clearance import ClearanceTier
        from scraper.utils.url_tools import extract_base

        original_send = ClearanceTier.send

        def send(self, call):
            response = original_send(self, call)
            if call.clearance is None or not getattr(self.solver, "interactive", False):
                return response
            if not _looks_refused(response):
                return response
            origin = extract_base(call.url)
            now = time.time()
            if now - _resolved_at.get(origin, 0) < 600:
                return response
            _resolved_at[origin] = now
            _rejected[origin] = now
            print(f"[S4] {origin} refused the saved clearance (HTTP {response.status_code}); dropping it and solving again")
            with self._lock:
                self._held.pop(origin, None)
            if self._store is not None:
                try:
                    self._store(origin, None)
                except Exception as exc:
                    print(f"[S4] could not clear the stored clearance: {type(exc).__name__}: {exc}")
            call.clearance = None
            try:
                response.close()
            except Exception:
                pass
            return original_send(self, call)

        ClearanceTier.send = send
        _clearance_patched = True
        print("[S4] clearance tier patched: a refused clearance now triggers a fresh solve (visible window)")
    except Exception as exc:
        print(f"[S4] clearance patch not applied: {type(exc).__name__}: {exc}")


patch_planner()
patch_clearance_tier()
