#!/usr/bin/env python3
"""updown_alerts - "Up or Down?" at a glance, and a nudge when everything lines up.

Two things the owner asked for, on Kalshi's 15-minute crypto "Up or Down" markets. Both
only READ the market. Nothing here places an order, paper or real, and nothing here
writes to a trader's ledger or to the rule registry.

1. THE SIGNAL - `signal`. One command, one plain line per open 15-minute window: the
   model's fair chance of Up, Kalshi's price, what a contract really costs with the fee,
   and the call: UP, DOWN or WAIT. The call is the side that is CHEAP FOR ITS ODDS - not
   the likelier side. A 70% favourite at 75c is a bad buy; a 45% underdog at 35c is a
   good one. It is the same arithmetic the paper rules trade on (scripts/sleeve_paper.py
   updown_candidate, lib/updown_model.py), called, not copied.

2. THE ALERTS - `run`, a small watcher (the PolybotAlerts task). Once a minute it looks
   at the open windows and, when every condition of ONE fixed definition holds, sends a
   pop-up on the PC and, if set up, a push to the phone. It never trades.

THE DEFINITION IS FIXED IN CODE (ALERT_SPEC, ALERT_VERSION) and stamped on every alert.
Each alert is then scored against Kalshi's own result, so the alert log is an honest
forward test of one definition: `report` says how the alerts did, with the same exact
p-value the paper rules are judged by. Changing any term of the definition is a new
hypothesis: bump ALERT_VERSION, and `report` keeps the versions apart. An alert is the
model's best-looking setup. It is not a sure win, and until about a hundred of them have
settled the record proves nothing either way.

WHAT STOPS AN ALERT, AND HOW YOU HEAR ABOUT IT. The order book must be seen to hold the
whole 10-contract order at the ask, exactly as the paper trader's fill gate checks it.
That lookup needs Kalshi credentials. Without them the watcher can never alert - an
unfillable price is not a setup - and the heartbeat, `status` and the watchdog all say so
in plain words rather than leaving a silent watcher that looks healthy.

THE PHONE CHANNEL is ntfy (ntfy.sh): a push to a private topic name. The topic lives
only in .env (NTFY_TOPIC) and is a SECRET - anyone who knows it can read the alerts - so
it is never printed in a log, the heartbeat, a report or an error (masked to its first
four characters). An alert carries the market call only: never an account, a balance or
a key id.

  py scripts\\updown_alerts.py signal [--series KXBTC15M,KXETH15M] [--conf 0.875] [--margin 3]
  py scripts\\updown_alerts.py run            # the watcher (PolybotAlerts task)
  py scripts\\updown_alerts.py cycle          # one pass of the watcher
  py scripts\\updown_alerts.py status         # is it running, can it alert, what is on
  py scripts\\updown_alerts.py report         # how the alerts have done so far
  py scripts\\updown_alerts.py setup-phone [--new]
  py scripts\\updown_alerts.py test           # one TEST alert through every channel
  py scripts\\updown_alerts.py selftest
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import sleeve_paper as sp  # noqa: E402 - the trader's own functions, imported, never copied
from lib.winproc import NO_WINDOW  # noqa: E402

IS_WIN = sys.platform.startswith("win")
DATA = Path(os.environ.get("UPDOWN_ALERTS_DIR") or (ROOT / "data"))
ALERT_LOG = DATA / "updown_alerts.jsonl"              # the ONLY file the watcher appends to
HEARTBEAT = DATA / "updown_alerts_heartbeat.json"
ENV_PATH = ROOT / ".env"
LOCK_NAME = "updown_alerts"

DEFAULT_SERIES = ("KXBTC15M", "KXETH15M")
CONTRACTS = sp.NEW_RULE_CONTRACTS      # 10: the order size every sized paper rule uses
SIGNAL_CONF = 0.875                    # the indicator author's "around 0.85-0.9" for BTC/ETH
SIGNAL_MARGIN_PTS = 3.0                # ... and his "at least 3" points
CYCLE_S = 60
RUNNING_WITHIN_MIN = 3.0               # `status`: a heartbeat this fresh = the watcher is up

ALERT_VERSION = 1
ALERT_SPEC = {
    "v": ALERT_VERSION,
    "series": list(DEFAULT_SERIES),
    "mins_lo": 3.0,
    "mins_hi": 13.0,
    "conf": 0.875,
    "margin": 0.0,
    "min_edge": 0.08,
    "pattern": "agree",
    "contracts": CONTRACTS,
    "max_lag_s": sp.UPDOWN_MAX_LAG_S,
    "max_per_hour": 6,
}
"""The one definition of "all conditions aligned". Every term must hold at the same look:

  mins_lo..mins_hi   3 to 13 minutes left, both ends included. Above 13 the window has
                     barely opened and its book is still forming; below 3 there is no
                     time left to act on a phone alert, and it is where the indicator's
                     own "too close to call" rule begins (that rule is applied as well:
                     under 3 minutes and within 0.01% of the target is never a setup).
  conf               0.875: the model's shrink toward 50%, the middle of the author's
                     "around 0.85-0.9" for BTC and ETH. Not tuned here.
  margin, min_edge   The called side's edge must be at least 8 points, with NO margin
                     subtracted first. The arithmetic, in full:
                         cost = ask + (fee for a 10-contract order) / 10
                         edge = p_side - cost          (p_side = the model's chance)
                         alert only when edge >= 0.08
                     The paper rules ask for 3 points; an alert asks for 8 because it is
                     meant to be rare - "a big one", not every bet a rule would take.
  pattern            The candlestick signal must AGREE with the side: bullish for UP,
                     bearish for DOWN (pattern_signal dir == the side's direction). No
                     signal, or a mixed one, is not agreement.
  contracts          The order book must hold all 10 contracts AT the ask - the paper
                     trader's fill gate, the same depth function, the same probe one tick
                     inside the price. A price nobody can be filled at is not a setup; a
                     check that cannot be made (no credentials, a failed lookup) means no
                     alert, counted.
  max_lag_s          The model must be fresh (candles under 3 minutes old - inside
                     model_context) and the Coinbase price must be in hand within the
                     trader's own limit after the Kalshi quotes were asked for: a quote
                     that is merely older than the price looks exactly like a bargain.
  max_per_hour       At most 6 alerts an hour overall. Setups past that are logged as
                     suppressed and counted, not sent: a phone that buzzes every minute
                     gets muted, and then the one that mattered is missed too.

One alert per WINDOW, ever - the first side that lines up. A window that alerted UP never
alerts DOWN later: the paper trader takes one bet per (window, rule), an alert on each
side of one window is a bet against itself, and the exact test the record is judged by
assumes one bet a window. A restart re-reads the alert log and does not alert again. To
change ANY of this, bump ALERT_VERSION: the scored record is only an honest test while it
is the record of one definition."""

# why a market is not a setup, in the order the terms are checked
VERDICTS = ("window", "strike", "book", "too_close", "no_model", "no_edge", "edge",
            "pattern")
WAIT_WORDS = {
    "window": "under a minute left",
    "strike": "no target published for this window",
    "book": "no usable quote on Kalshi",
    "too_close": "too close to the target",
    "no_model": "the model has no answer",
    "no_edge": "no side pays enough",
}
SCORE_GIVE_UP_H = 24.0                 # an alert with no yes/no result this long after its close
SCORE_BACKOFF_S = (60, 120, 240, 480, 900, 1800, 3600)   # between result lookups
MIN_SETTLED_TO_SAY = 30                # below this `report` only says "collecting"
MIN_SETTLED_TO_JUDGE = sp.MIN_EVENTS_VERDICT

NTFY_DEFAULT_SERVER = "https://ntfy.sh"
NTFY_TOPIC_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")      # what ntfy accepts as a topic
NTFY_TIMEOUT_S = 10
NTFY_RETRY_PAUSE_S = 2.0               # before the ONE second try of a push that timed out
MASK_MIN_LEN = 8                       # a topic shorter than this is not shown at all
TOAST_TIMEOUT_S = 20
# Windows shows a toast only for an application it knows. PowerShell is one on every
# Windows 10/11 machine, so the pop-up is sent under its identity - nothing to install.
TOAST_APP_ID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
TOAST_OFF_EXIT = 3                     # toast_script: Windows has notifications turned off
TOAST_OFF_MARK = "POLYBOT-TOAST-OFF:"
FOOTER = "paper signal, not a sure win"


# ── small things ──────────────────────────────────────────────────────────────

def _say(msg: str) -> None:
    """Print one line. The scheduled task runs windowless through run_hidden.py, which
    turns everything printed into logs\\task_PolybotAlerts.log - so printing IS logging,
    and it must never be what stops a cycle."""
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        pass


def asset_of(series: str) -> str:
    """KXBTC15M -> BTC: the name a person reads, from the model's own product table."""
    product = sp._um().PRODUCTS.get(series) or ""
    return product.split("-")[0] or series


def _local(ts: float, fmt: str = "%H:%M") -> str:
    """Epoch seconds as the PC's local clock time - the owner reads his own clock."""
    try:
        return datetime.fromtimestamp(ts).strftime(fmt)
    except (OverflowError, OSError, ValueError):
        return "?"


def fee_pc(ask: float, n: int = CONTRACTS) -> float:
    """The fee PER CONTRACT of one n-contract order at `ask`. Kalshi rounds the fee up to
    the cent per ORDER, so this depends on the size - the trader's own function."""
    return sp.kalshi_fee(ask, n) / n


def fill_probe(ask: float, n: int = CONTRACTS) -> float:
    """The price the order book is asked about - the paper trader's fill gate, to the
    letter (sleeve_paper offer()). The depth function counts resting size up to one tick
    PAST the price it is given, a tolerance meant for 1-lots; a sized order must find all
    of its contracts AT the ask, so it is probed one tick inside."""
    return ask if n == sp.CONTRACTS else round(ask - 0.01, 4)


# ── the secret: the phone topic ───────────────────────────────────────────────

def mask(topic: str | None) -> str:
    """A topic as it may be shown: its first four characters. The topic is the only thing
    protecting the alerts - whoever knows it can subscribe - so it is never shown whole
    after the one time setup-phone prints it. A hand-typed topic under 8 characters shows
    nothing at all: four characters of "abcd" are the whole secret."""
    if not topic:
        return "(not set)"
    return f"{topic[:4]}***" if len(topic) >= MASK_MIN_LEN else "***"


def scrub(text, topic: str | None) -> str:
    """`text` with the topic removed. An error from the HTTP library quotes the address
    it could not reach - and the topic is the last part of that address."""
    out = str(text)
    if topic:
        out = out.replace(topic, mask(topic))
    return out


def read_env_file(path: Path) -> dict[str, str]:
    """KEY -> value from a .env file, read the way lib.envload reads it (comments and
    blank lines skipped, an `export ` prefix and surrounding quotes dropped). Read from
    the FILE each time, not from the process environment: the watcher runs for weeks,
    and a topic set up while it runs must work without a restart."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.lstrip("\ufeff").splitlines():     # Notepad's byte-order mark is not a name
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, v = line.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def server_problem(server: str) -> str | None:
    """Why an NTFY_SERVER value cannot be used, or None. Never quotes the value: it is
    refused exactly when it may hold something private.

    It must be https (the topic travels in the address; over plain http anyone on the path
    could read it), name a host, and carry NO user:password@ part - the HTTP library
    quotes the whole address in its errors, and those go to the task log."""
    from urllib.parse import urlsplit
    if not server.lower().startswith("https://"):
        return "NTFY_SERVER in .env must start with https://"
    if any(ch.isspace() for ch in server) or "@" in server:
        return ("NTFY_SERVER in .env must be a plain https://host address - no spaces and "
                "no user:password@ part (it would be written into the log)")
    try:
        parts = urlsplit(server)
        host = parts.hostname
    except ValueError:
        host, parts = None, None
    if not host or parts.query or parts.fragment:
        return "NTFY_SERVER in .env is not a usable https://host address"
    return None


def phone_config(env_path: Path | None = None) -> tuple[str | None, str | None, str | None]:
    """(url, topic, problem). url is None when the channel is off (no NTFY_TOPIC in .env)
    or unusable (`problem` says why, without the topic or the server). NTFY_SERVER may
    name another ntfy host (server_problem says what is accepted)."""
    env = read_env_file(env_path or ENV_PATH)
    topic = (env.get("NTFY_TOPIC") or "").strip()
    if not topic:
        return None, None, None
    if not NTFY_TOPIC_OK.match(topic):
        return None, topic, ("NTFY_TOPIC in .env has characters ntfy does not accept "
                             "(letters, digits, - and _ only) - run setup-phone --new")
    server = (env.get("NTFY_SERVER") or NTFY_DEFAULT_SERVER).strip().rstrip("/")
    problem = server_problem(server)
    if problem:
        return None, topic, problem
    return f"{server}/{topic}", topic, None


class PushRefused(Exception):
    """The ntfy server answered, and not with "done". Carries the HTTP status only - never
    the address (the topic is in it) and never a redirect's target."""

    def __init__(self, status: int):
        super().__init__(f"the server answered HTTP {status}"
                         + (" (a redirect - not followed)" if 300 <= status < 400 else ""))
        self.status = status


def _post(url, data=None, headers=None, timeout=NTFY_TIMEOUT_S):
    """One POST, never redirected. A redirect is refused, not followed: the library would
    re-send the message to wherever the answer points - plain http included, which is
    what "https only" exists to prevent - and would follow up to 30 of them, each with
    its own time limit, where the watcher's cycle has budgeted for one."""
    import requests
    r = requests.post(url, data=data, headers=headers, timeout=timeout,
                      allow_redirects=False)
    if not 200 <= r.status_code < 300:
        raise PushRefused(r.status_code)
    return r


def push_retryable(e: Exception) -> bool:
    """Whether a failed push is worth ONE more try: a timeout, "too many requests" (429)
    or a server-side error (5xx) - trouble that is often gone a moment later. Anything
    else (a refused topic, a redirect, no network at all) will fail the same way again."""
    status = getattr(e, "status", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return isinstance(e, TimeoutError) or "Timeout" in type(e).__name__


def send_phone(title: str, body: str, tags: str = "bell", post=None,
               env_path: Path | None = None, sleep=None) -> tuple[object, str | None]:
    """Push one message to the phone through ntfy -> (True | False | "off", why).

    "off" = no topic in .env: the channel is simply not set up. False = it is set up and
    the push failed; `why` is safe to log (the topic is scrubbed from it). Never raises.

    A push that fails in a passing way (push_retryable) is tried ONCE more after a short
    pause: the window is alerted once and never again, so without it one hiccup at ntfy
    loses that alert on the phone for good. Bounded: two tries of 10 s and the pause."""
    url, topic, problem = phone_config(env_path)
    if url is None:
        return ("off", None) if problem is None else (False, problem)
    why = None
    for attempt in (1, 2):
        try:
            (post or _post)(url, data=body.encode("utf-8"),
                            headers={"Title": title.encode("ascii", "replace").decode("ascii"),
                                     "Priority": "high", "Tags": tags},
                            timeout=NTFY_TIMEOUT_S)
            return True, None
        except Exception as e:  # noqa: BLE001 - a push that failed must not stop the watcher
            why = scrub(f"{type(e).__name__}: {e}", topic)[:160]
            if attempt == 2 or not push_retryable(e):
                break
            try:
                (sleep or time.sleep)(NTFY_RETRY_PAUSE_S)
            except Exception:  # noqa: BLE001
                pass
    return False, why + (" (tried twice)" if attempt == 2 else "")


# ── the PC pop-up ─────────────────────────────────────────────────────────────

def _b64(text: str) -> str:
    return base64.b64encode(str(text).encode("utf-8")).decode("ascii")


def toast_script(title: str, body: str) -> str:
    """The PowerShell text that shows one Windows toast, using only what Windows ships
    (the Windows.UI.Notifications WinRT API - no module to install).

    THE MESSAGE NEVER APPEARS IN THE SCRIPT AS TEXT. Title and body are carried as
    base64 and decoded by PowerShell into variables, then set as XML text NODES. Base64
    is letters, digits, + / and = only, so no quote, backtick, dollar sign or newline in
    a message can end the string it sits in or be read as code or markup. The messages
    are the bot's own, but a market name is somebody else's text.

    TWO WAYS IT SAYS "NOT SHOWN" (send_toast reads both):
      * Show() does not fail when Windows has notifications turned off - the pop-up is
        simply dropped. So the notifier's Setting is read first, and anything but Enabled
        ends the script with TOAST_OFF_EXIT and one marked line. A Setting that cannot be
        read is not taken as "off": the pop-up is still attempted.
      * every other failure is caught and written as ONE plain line. Left to itself,
        PowerShell under -EncodedCommand writes its errors as an XML dump."""
    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        f"$title = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{_b64(title)}'))",
        f"$body = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{_b64(body)}'))",
        "try {",
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null",
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] | Out-Null",
        "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02)",
        "$nodes = $xml.GetElementsByTagName('text')",
        "$nodes.Item(0).AppendChild($xml.CreateTextNode($title)) | Out-Null",
        "$nodes.Item(1).AppendChild($xml.CreateTextNode($body)) | Out-Null",
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)",
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        f"'{TOAST_APP_ID}')",
        "$setting = 'Enabled'",
        "try { $setting = [string]$notifier.Setting } catch { $setting = 'Enabled' }",
        f"if ($setting -ne 'Enabled') {{ [Console]::Error.WriteLine('{TOAST_OFF_MARK}' + "
        f"$setting); exit {TOAST_OFF_EXIT} }}",
        "$notifier.Show($toast)",
        "} catch { [Console]::Error.WriteLine([string]$_.Exception.Message); exit 1 }",
    ])


def toast_command(title: str, body: str) -> list[str]:
    """The argument LIST that runs toast_script: the whole script goes in as
    -EncodedCommand (base64 of UTF-16), so no part of it passes through a shell or a
    command-line parser as text."""
    encoded = base64.b64encode(toast_script(title, body).encode("utf-16-le")).decode("ascii")
    return ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
            "-EncodedCommand", encoded]


def _beep() -> None:
    """A short system sound with the pop-up. Guarded twice: winsound exists only on
    Windows, and a PC with no sound device must not lose the pop-up over it."""
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:  # noqa: BLE001
        pass


TOAST_OFF_WORDS = {
    "DisabledForApplication": "notifications are turned off for Windows PowerShell",
    "DisabledForUser": "notifications are turned off for this Windows user",
    "DisabledByGroupPolicy": "notifications are turned off by a policy on this PC",
    "DisabledByManifest": "Windows does not allow notifications from Windows PowerShell",
}


def toast_failure(returncode, stderr) -> str:
    """Why PowerShell did not show the pop-up, in one plain line, from its exit code and
    what it wrote. The XML header PowerShell puts before a serialized error is skipped -
    as a reason it says nothing."""
    lines = [ln.strip() for ln in str(stderr or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#< CLIXML")]
    off = next((ln for ln in lines if ln.startswith(TOAST_OFF_MARK)), None)
    if returncode == TOAST_OFF_EXIT or off is not None:
        setting = (off or "")[len(TOAST_OFF_MARK):].strip()
        return (TOAST_OFF_WORDS.get(setting, "Windows notifications are turned off"
                                    + (f" ({setting[:40]})" if setting else ""))
                + " - turn them on in Windows Settings > System > Notifications")
    return f"PowerShell exit {returncode}: {(lines[0] if lines else '?')[:120]}"


def send_toast(title: str, body: str, tags: str = "", run=None, windows: bool | None = None,
               beep=None) -> tuple[object, str | None]:
    """Show a pop-up on this PC -> (True | False | "off", why). "off" anywhere but
    Windows. PowerShell is started with NO_WINDOW (the watcher itself is windowless; a
    console program started from it would flash a window of its own) and a time limit, so
    a PowerShell that hangs costs one alert its pop-up, not the watcher its loop.

    True means Windows accepted the pop-up with notifications turned on - not that it was
    seen: "Do not disturb" / Focus assist hides it without telling anyone. What PowerShell
    wrote is decoded leniently (errors="replace"): a localized error in another code page
    must give its reason, not a decoding error in place of one."""
    if not (IS_WIN if windows is None else windows):
        return "off", None
    try:
        r = (run or subprocess.run)(toast_command(title, body), capture_output=True,
                                    encoding="utf-8", errors="replace",
                                    timeout=TOAST_TIMEOUT_S, creationflags=NO_WINDOW)
        if getattr(r, "returncode", 0) != 0:
            return False, toast_failure(r.returncode, getattr(r, "stderr", ""))
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    (beep or _beep)()
    return True, None


def default_channels() -> dict:
    """name -> fn(title, body, tags) -> (True | False | "off", why). Each channel is
    optional and independent: one failing, or being off, says nothing about the other."""
    return {"toast": send_toast, "phone": send_phone}


def channel_states(env_path: Path | None = None) -> dict:
    """Which channels are set up right now: {"toast": "on"|"off", "phone": "on"|"off"}.
    The phone is "on" when a usable topic is in .env - not whether the last push worked
    (the heartbeat counts failures separately)."""
    return {"toast": "on" if IS_WIN else "off",
            "phone": "on" if phone_config(env_path)[0] else "off"}


def notify(channels: dict, title: str, body: str, tags: str) -> tuple[dict, dict]:
    """Send through every channel -> ({name: True|False|"off"}, {name: why it failed}).
    A channel that raises has failed; it never takes the others, or the cycle, with it."""
    sent, errors = {}, {}
    for name, fn in channels.items():
        try:
            res = fn(title, body, tags)
            status, why = res if isinstance(res, tuple) else (res, None)
        except Exception as e:  # noqa: BLE001
            status, why = False, f"{type(e).__name__}: {str(e)[:120]}"
        if status is not True and status != "off":
            status = False
        sent[name] = status
        if status is False:
            errors[name] = why or "failed"
    return sent, errors


# ── pricing one window: the trader's functions, asked a different question ────

def pricing_rule(conf: float, margin: float, lo: float, hi: float) -> dict:
    """The rule-shaped dict sleeve_paper.updown_candidate takes. It is never registered
    and never traded - it only lets this script ask the trader's own pricing function
    "what would you say about this market?" so the two cannot drift apart."""
    return {"name": "UPDOWN_ALERTS", "kind": "updown", "enter_lo": float(lo),
            "enter_hi": float(hi), "conf": float(conf), "margin": float(margin),
            "min_fav": 0.0, "pattern": "none", "contracts": CONTRACTS}


def fair_up_of(m: dict, now_ts: float, ctx: dict, conf: float) -> float | None:
    """The model's chance of Up for one market, for display on a line that has no call.
    The same inputs and the same function updown_candidate uses."""
    um = sp._um()
    strike, tm = sp._f(m.get("floor_strike")), sp.mins_left(m, now_ts)
    if strike is None or strike <= 0 or tm is None:
        return None
    return um.fair_up(math.log(ctx["spot"] / strike), ctx["sigma"], tm, conf)


def price_market(m: dict, now_ts: float, ctx: dict, conf: float, margin: float,
                 lo: float = 1.0, hi: float = 1e9):
    """(verdict, setup | None) for one open market: what the trader's pricing says, with
    the numbers a person needs added.

    setup (verdict "ok") = the called side with ask, cost (ask + fee per contract at 10
    contracts), payout (1 / cost: what $1 staked returns if the side wins), p_side (the
    model's chance), and edge = p_side - cost with NO margin taken off - the margin only
    decides whether there is a call at all."""
    verdict, found = sp.updown_candidate(m, now_ts, pricing_rule(conf, margin, lo, hi), ctx)
    if found is None:
        return verdict, None
    cand, extra = found
    ask = cand["price"]
    cost = round(ask + fee_pc(ask), 6)
    return "ok", {
        "ticker": m.get("ticker"), "event": sp.event_of(m), "side": cand["side"],
        "call": "UP" if cand["side"] == "yes" else "DOWN", "ask": ask, "cost": cost,
        "payout": round(1.0 / cost, 4), "p_up": extra["p_up"], "p_side": extra["p_side"],
        "edge": round(extra["edge"] + margin, 6), "mins_left": extra["mins_left"],
        "spot": extra["spot"], "strike": extra["strike"], "sigma": extra["sigma"],
        "pat_dir": extra["pat_dir"], "pat_names": list(extra["pat_names"]),
        "close_time": m.get("close_time")}


def judge(m: dict, now_ts: float, ctx: dict, spec: dict = ALERT_SPEC):
    """(verdict, setup | None): does this market meet every term of the alert definition
    that can be read from the quote and the model? (The order book and the model's
    freshness are checked by the cycle, which owns the network.) Pure.

    The verdicts, in the order the terms are checked - the first that fails is named:
      window     not 3..13 minutes left
      strike, book, too_close, no_model, no_edge   as sleeve_paper.updown_candidate
      edge       a side beats its cost, but by less than 8 points
      pattern    the candlestick signal does not agree with the side
      ok         a setup."""
    verdict, setup = price_market(m, now_ts, ctx, spec["conf"], spec["margin"],
                                  spec["mins_lo"], spec["mins_hi"])
    if setup is None:
        return verdict, None
    if setup["edge"] < spec["min_edge"]:
        return "edge", None
    want = 1 if setup["side"] == "yes" else -1
    if spec["pattern"] == "agree" and setup["pat_dir"] != want:
        return "pattern", None
    return "ok", setup


def candle_words(pat_dir, names) -> str:
    word = {1: "bullish", -1: "bearish"}.get(pat_dir, "none")
    shown = ", ".join(str(n).replace("_", " ") for n in (names or []))
    return f"{word} ({shown})" if shown else word


def alert_text(series: str, setup: dict) -> tuple[str, str]:
    """(title, body) of one alert - short enough for a phone's lock screen:
        BTC UP - pay 0.42 (2.3x) - fair 54% - edge 9 pts - 9 min left
        paper signal, not a sure win
    The market call and nothing else: no account, no balance, no key id, ever."""
    name = asset_of(series)
    line = (f"{name} {setup['call']} - pay {setup['ask']:.2f} ({setup['payout']:.1f}x) - "
            f"fair {100 * setup['p_side']:.0f}% - edge {100 * setup['edge']:.0f} pts - "
            f"{setup['mins_left']:.0f} min left")
    return f"Polybot: {name} {setup['call']}", f"{line}\n{FOOTER}"


# ── A. the signal ─────────────────────────────────────────────────────────────

def _lagged_context(series: str, get, now_ts: float, cache, asked_at: float, clock,
                    max_lag_s: float):
    """(context, None) or (None, why): sleeve_paper.model_context plus the trader's lag
    check - a Coinbase price that arrives too long after the Kalshi quotes were asked for
    is not used, because an old quote next to a new price reads as a bargain."""
    ctx, why = sp.model_context(series, get, now_ts, cache)
    lag = clock() - asked_at
    if ctx is not None and lag > max_lag_s:
        return None, (f"the quotes were {lag:.1f} s old when the Coinbase price arrived "
                      f"(limit {max_lag_s:g} s)")
    if ctx is not None:
        ctx["lag_s"] = round(max(0.0, lag), 1)
    return ctx, why


def _warm(series: str, get, now_ts: float, cache) -> None:
    """Fill the candle cache BEFORE the quotes are asked for, the first time only. The
    first fill is four requests; made between the quotes and the price it would by itself
    break the lag limit on every cold start. Failures are the cache's to count - the
    model context that follows reports them."""
    product = sp._um().PRODUCTS.get(series)
    if product and not cache.bars(product):
        cache.update(product, get, now_ts)


def signal_line(series: str, m: dict, now_ts: float, ctx: dict | None, why: str | None,
                conf: float, margin: float) -> str:
    """One open window on one plain line."""
    tm = sp.mins_left(m, now_ts)
    ct = sp._ts(m.get("close_time"))
    strike = sp._f(m.get("floor_strike"))
    head = (f"{asset_of(series):<4} closes {_local(ct) if ct else '?'} "
            f"({tm:.1f} min left)  target "
            + (f"{strike:,.2f}" if strike else "?"))
    if ctx is None:
        return f"{head}  ->  WAIT (model unavailable: {why})"
    head += f"  now {ctx['spot']:,.2f}"
    candles = f"candles: {candle_words(ctx['pat_dir'], ctx['pat_names'])}"
    verdict, setup = price_market(m, now_ts, ctx, conf, margin)
    p_up = setup["p_up"] if setup else fair_up_of(m, now_ts, ctx, conf)
    if p_up is not None:
        head += f"  fair chance of Up {100 * p_up:.0f}%"
    if setup is None:
        return f"{head}  ->  WAIT ({WAIT_WORDS.get(verdict, verdict)})  {candles}"
    side = "Up" if setup["side"] == "yes" else "Down"
    if side == "Down":
        # the edge of a DOWN call is measured from Down's chance and Down's price: both
        # are named, so nobody has to subtract from the Up figure to follow the sum
        head += f" (Down {100 * setup['p_side']:.0f}%)"
    return (f"{head}  ->  {setup['call']:<4}  {side} costs {setup['ask']:.2f} on Kalshi, "
            f"all-in {setup['cost']:.3f} a contract (pays {setup['payout']:.2f}x), edge "
            f"{100 * setup['edge']:+.1f} pts  {candles}")


def signal(series_list, get=sp._get, conf: float = SIGNAL_CONF,
           margin: float = SIGNAL_MARGIN_PTS / 100.0, now_fn=time.time, clock=None,
           cache=None) -> tuple[list[str], bool]:
    """(lines, read_any) - the call for every open window of every series, right now.
    Reads only; writes nothing anywhere. read_any is False when not one series could be
    read from either venue (the command then exits 1 - there was nothing to show).

    Per series: warm the candles, read the wall clock, list the open markets (the
    trader's fetch_open), build the model context (the trader's model_context, with its
    lag limit). A venue that is down is said so on that series' line and the others
    still print: Kalshi down means no windows to list, Coinbase down means every window
    of that series reads WAIT with the reason."""
    um = sp._um()
    clock = clock or time.monotonic
    cache = cache if cache is not None else um.CandleCache()
    lines, read_any = [], False
    for series in series_list:
        if series not in um.PRODUCTS:
            lines.append(f"{series}: not a series the model can price (known: "
                         f"{', '.join(sorted(um.PRODUCTS))})")
            continue
        _warm(series, get, now_fn(), cache)
        now_ts, asked_at = now_fn(), clock()
        try:
            markets = sp.fetch_open(series, get=get)
        except Exception as e:  # noqa: BLE001
            lines.append(f"{asset_of(series):<4} could not read Kalshi's open markets "
                         f"({type(e).__name__}: {str(e)[:70]})")
            continue
        read_any = True
        ctx, why = _lagged_context(series, get, now_ts, cache, asked_at, clock,
                                   sp.UPDOWN_MAX_LAG_S)
        live = []
        for m in markets:
            tm = sp.mins_left(m, now_ts) if isinstance(m, dict) and m.get("ticker") else None
            if tm is not None and tm > 0:
                live.append((tm, str(m.get("ticker")), m))
        if not live:
            note = "" if ctx is not None else f" (and the model is unavailable: {why})"
            lines.append(f"{asset_of(series):<4} no open 15-minute window right now{note}")
            continue
        for _, _, m in sorted(live, key=lambda x: x[:2]):
            try:
                lines.append(signal_line(series, m, now_ts, ctx, why, conf, margin))
            except Exception as e:  # noqa: BLE001 - this market only
                lines.append(f"{asset_of(series):<4} {m.get('ticker')}: could not be read "
                             f"({type(e).__name__}: {str(e)[:60]})")
    return lines, read_any


SIGNAL_FOOTER = (
    "The call is the side that is CHEAP for its odds, not merely the likelier side: UP "
    "means Up costs less than the model thinks it is worth, even when Down is the "
    "favourite.",
    "This is the same calculation the paper rules trade on; it places nothing and is "
    "not a sure win.")


def cmd_signal(args: list[str], get=sp._get) -> int:
    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args and \
            args.index(name) + 1 < len(args) else default
    try:
        conf, margin_pts = float(opt("--conf", SIGNAL_CONF)), float(opt("--margin",
                                                                       SIGNAL_MARGIN_PTS))
    except ValueError as e:
        print(f"a number could not be read: {e}")
        return 1
    # points, not probabilities - the trader's own guard against the wrong unit
    if not 0 < conf <= 2 or not 0 <= margin_pts < 50 or 0 < margin_pts < 1:
        print("--conf must be above 0 (the author uses 0.85-0.95); --margin is in POINTS "
              "(3 = 3 points, not 0.03) and below 50.")
        return 1
    series = [x.strip().upper() for x in str(opt("--series", ",".join(DEFAULT_SERIES))
                                             ).split(",") if x.strip()]
    print(f"Up or Down - {_local(time.time(), '%Y-%m-%d %H:%M:%S')} (this PC's clock), "
          f"priced for {CONTRACTS} contracts, a side must beat its cost by more than "
          f"{margin_pts:g} pts")
    lines, read_any = signal(series, get=get, conf=conf, margin=margin_pts / 100.0)
    for line in lines:
        print(line)
    print()
    for line in SIGNAL_FOOTER:
        print(line)
    if not read_any:
        print("Nothing could be read from Kalshi just now - check the internet connection "
              "and try again.")
    return 0 if read_any else 1


# ── B. the watcher ────────────────────────────────────────────────────────────

def _depth_lookup():
    """The trader's own order-book lookup (None without usable credentials)."""
    return sp._default_depth_fn()


def _log_rows(path: Path, state: dict) -> list[dict]:
    """Every row of the alert log, re-reading only what was appended since the last
    cycle (lib.jsonl_io.Follower): the watcher looks once a minute for months."""
    from lib.jsonl_io import Follower
    fol = state.get("follower")
    if fol is None or fol.path != Path(path):
        fol = state["follower"] = Follower(path)
        state["rows"] = []
    restarted, lines = fol.poll()
    if restarted:
        state["rows"] = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            state["rows"].append(d)
    return state["rows"]


def _key(r: dict) -> str | None:
    """The window (event) of a log row - the unit an alert is sent for at most once,
    whichever side it called (see ALERT_SPEC: one alert per window)."""
    ev, side = r.get("event"), r.get("side")
    return str(ev) if ev and side in ("yes", "no") else None


def _same_row(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("t", "ts", "ticker", "side"))


def _record(c: SimpleNamespace, log_path: Path, state: dict, row: dict) -> None:
    """Append one row to the alert log - or, when the log cannot be written, keep the row
    as OWED (state["unlogged"]) and carry on. Never raises.

    The log is the record the alerts are judged by, and an alert has already reached the
    owner when its row is written: a row that is dropped because the file was busy (open
    in another program on Windows, a full disk) is an alert that is never scored and never
    counted against the hourly limit - the record would then be of "the definition, on
    the minutes the disk was writable". An owed row counts everywhere a logged one does
    and is written by the first cycle that can (_settle_unlogged)."""
    try:
        sp._append(log_path, [row])
    except Exception as e:  # noqa: BLE001 - owed, counted, retried every cycle
        state.setdefault("unlogged", []).append(row)
        c.log_errors += 1
        c.first_log_error = c.first_log_error or f"{type(e).__name__}: {str(e)[:100]}"


def _settle_unlogged(c: SimpleNamespace, log_path: Path, state: dict,
                     rows: list[dict]) -> list[dict]:
    """Write the owed rows, oldest first, in one append; -> the rows STILL owed.

    `rows` is the log as just read. An owed row found in it already (an append that
    failed after the bytes were out) is not owed any more - writing it again would count
    one alert twice. A failure here is counted like any other and tried again next
    cycle. What is owed lives in this process only: it is lost if the watcher is stopped
    before the log can be written again."""
    owed = [r for r in state.get("unlogged") or []
            if not any(_same_row(r, have) for have in rows[-200:])]
    if owed:
        try:
            sp._append(log_path, owed)
            rows.extend(owed)
            owed = []
        except Exception as e:  # noqa: BLE001
            c.log_errors += 1
            c.first_log_error = c.first_log_error or f"{type(e).__name__}: {str(e)[:100]}"
    state["unlogged"] = owed
    return owed


def alert_row(series: str, setup: dict, depth, sent: dict, now: datetime) -> dict:
    return {"t": "alert", "ts": sp._iso(now), "v": ALERT_VERSION, "series": series,
            "ticker": setup["ticker"], "event": setup["event"], "side": setup["side"],
            "call": setup["call"], "ask": setup["ask"], "cost": setup["cost"],
            "payout": setup["payout"], "p_side": setup["p_side"], "edge": setup["edge"],
            "mins_left": setup["mins_left"], "spot": setup["spot"],
            "strike": setup["strike"], "sigma": setup["sigma"],
            "pat_names": list(setup["pat_names"]), "depth": depth,
            "close_time": setup["close_time"], "sent": dict(sent)}


def outcome_row(alert: dict, result: str | None, now: datetime) -> dict:
    """The scored result of one alert: what ONE contract bought at the alerted ask and
    held to settlement made, after the real fee of a 10-contract order.
        won:   1 - ask - fee per contract        lost:  -(ask + fee per contract)
    result None = given up on (no yes/no from Kalshi 24 h after the close): recorded so
    it is asked about no more, counted, and left out of every average."""
    row = {"t": "outcome", "ts": sp._iso(now), "v": alert.get("v"),
           "ticker": alert.get("ticker"), "event": alert.get("event"),
           "side": alert.get("side"), "result": result, "won": None, "pnl_pc": None}
    if result in ("yes", "no"):
        ask = float(alert["ask"])
        won = result == alert.get("side")
        row.update(won=won, pnl_pc=round((1.0 - ask if won else -ask) - fee_pc(ask), 6))
    else:
        row["gave_up"] = True
    return row


def _closes_at(alert: dict) -> float | None:
    """When the alerted window closes: its close_time, else alert time + minutes left."""
    ct = sp._ts(alert.get("close_time"))
    if ct is not None:
        return ct
    ts, tm = sp._ts(alert.get("ts")), sp._f(alert.get("mins_left"))
    return None if ts is None or tm is None else ts + 60.0 * tm


def _score(c: SimpleNamespace, rows: list[dict], get, now: datetime, log_path: Path,
           state: dict) -> None:
    """Look up the result of every alert whose window has closed and that has no outcome
    row yet. No result yet (Kalshi takes a few minutes) = ask again later, with a growing
    pause so a market that never reports is not asked about every minute; after 24 h it
    is given up on, with a row that says so. A lookup that fails is counted and retried.
    `rows` holds the owed rows too (_record), so an alert whose row is not on disk yet is
    scored like any other and a result that is owed is not looked up twice."""
    now_ts = now.timestamp()
    done = {(r.get("ticker"), r.get("side")) for r in rows if r.get("t") == "outcome"}
    waits = state.setdefault("score_wait", {})        # (ticker, side) -> (tries, not before)
    for a in [r for r in rows if r.get("t") == "alert"]:
        key = (a.get("ticker"), a.get("side"))
        if key in done or not a.get("ticker") or _key(a) is None:
            continue
        ct = _closes_at(a)
        if ct is None or ct > now_ts:
            c.pending += 1
            continue
        tries, not_before = waits.get(key, (0, 0.0))
        if now_ts - ct > SCORE_GIVE_UP_H * 3600.0 and tries:
            row = outcome_row(a, None, now)
            c.gave_up += 1
        elif now_ts < not_before:
            c.pending += 1
            continue
        else:
            try:
                result = sp.fetch_market(str(a["ticker"]), get=get).get("result")
            except Exception as e:  # noqa: BLE001 - no answer: asked again later
                c.poll_errors += 1
                c.first_poll_error = c.first_poll_error or (
                    f"{a['ticker']}: {type(e).__name__}: {str(e)[:70]}")
                result = None
            if result not in ("yes", "no"):
                pause = SCORE_BACKOFF_S[min(tries, len(SCORE_BACKOFF_S) - 1)]
                waits[key] = (tries + 1, now_ts + pause)
                c.pending += 1
                continue
            row = outcome_row(a, result, now)
            c.scored += 1
        _record(c, log_path, state, row)
        rows.append(row)
        done.add(key)
        waits.pop(key, None)


def _watch(c: SimpleNamespace, get, now: datetime, log_path: Path, depth_fn, creds_fn,
           channels: dict, state: dict, series_list, spec: dict) -> None:
    """The work of one cycle. Everything it decides or counts goes into `c` as it
    happens, so run_cycle can write an honest heartbeat even when this raises."""
    um = sp._um()
    now_ts = now.timestamp()
    clock = state.get("clock") or time.monotonic
    # c.rows is ONE list, filled as the cycle goes: the log as read, the rows still owed
    # to it, then every row this cycle makes - what the heartbeat counts from
    rows = c.rows = list(_log_rows(log_path, state))
    rows.extend(_settle_unlogged(c, log_path, state, rows))
    alerted = {k for k in (_key(r) for r in rows if r.get("t") == "alert") if k}
    alerted |= state.setdefault("alerted", set())     # sent by this process, whatever
    hushed = {k for k in (_key(r) for r in rows if r.get("t") == "suppressed") if k}
    recent = [t for t in (sp._ts(r.get("ts")) for r in rows if r.get("t") == "alert")
              if t is not None and now_ts - t < 3600.0]

    # The fill gate, as the trader names it: "on" = a depth function to ask; "off" = no
    # Kalshi credentials configured at all; "down" = configured, but unusable right now.
    # The trader admits entries ungated when it is "off". An alert is never sent ungated.
    if depth_fn is None:
        depth_fn = _depth_lookup()
        if depth_fn is None:
            c.fill_gate = "down" if (creds_fn or sp.credentials_configured)() else "off"

    cache = state.get("cache")
    if cache is None:
        cache = state["cache"] = um.CandleCache()
    n = int(spec["contracts"])

    def in_range(markets, count: bool = True) -> list:
        """The listed markets with 3..13 minutes left by the cycle clock."""
        if count:
            c.markets += len(markets)
        out = []
        for m in markets:
            tm = sp.mins_left(m, now_ts) if isinstance(m, dict) and m.get("ticker") else None
            if tm is not None and spec["mins_lo"] <= tm <= spec["mins_hi"]:
                out.append(m)
        return out

    for series in series_list:
        product = um.PRODUCTS.get(series)
        if not product:
            c.series[series] = "not a series the model can price"
            continue
        try:
            asked_at = clock()
            live = in_range(sp.fetch_open(series, get=get))
            if live and not cache.bars(product):
                # A cold start with a window in range: fill the candles (four requests),
                # then read the quotes AGAIN - the first ones would be judged against a
                # price that arrives four requests later, and fail the lag limit.
                _warm(series, get, now_ts, cache)
                asked_at = clock()
                live = in_range(sp.fetch_open(series, get=get), count=False)
        except Exception as e:  # noqa: BLE001
            c.list_errors += 1
            c.series[series] = f"Kalshi list failed: {type(e).__name__}: {str(e)[:60]}"
            continue
        if not live:
            c.series[series] = "ok"
            continue                      # nothing in the window: Coinbase is not asked
        c.in_window += len(live)
        ctx, why = _lagged_context(series, get, now_ts, cache, asked_at, clock,
                                   spec["max_lag_s"])
        if ctx is None:
            c.model_errors += 1
            c.series[series] = f"model unavailable: {why}"
            continue
        c.series[series] = "ok"
        best: dict[str, dict] = {}        # event -> its best-priced setup (as the trader)
        for m in live:
            try:
                verdict, setup = judge(m, now_ts, ctx, spec)
            except Exception as e:  # noqa: BLE001 - this market only
                c.market_errors += 1
                c.first_market_error = c.first_market_error or (
                    f"{m.get('ticker')}: {type(e).__name__}: {str(e)[:70]}")
                continue
            c.blocked[verdict] = c.blocked.get(verdict, 0) + 1
            if setup is not None and (setup["event"] not in best
                                      or setup["edge"] > best[setup["event"]]["edge"]):
                best[setup["event"]] = setup
        for setup in best.values():
            key = str(setup["event"])     # the window: one alert, whichever side (_key)
            if key in alerted:
                c.already += 1
                continue
            c.setups += 1
            if c.fill_gate == "off":
                c.no_credentials += 1
                continue
            depth = None
            try:
                depth = (depth_fn(setup["ticker"], setup["side"], fill_probe(setup["ask"], n))
                         if c.fill_gate == "on" else None)
            except Exception:  # noqa: BLE001 - a lookup that raised: no check made
                depth = None
            if depth is None:
                c.depth_errors += 1
                continue
            if depth < n:
                c.no_depth += 1
                continue
            if len(recent) >= spec["max_per_hour"]:
                c.suppressed += 1
                if key not in hushed:     # logged once; sent later if a slot frees in time
                    row = {"t": "suppressed", "ts": sp._iso(now), "v": ALERT_VERSION,
                           "series": series, "ticker": setup["ticker"],
                           "event": setup["event"], "side": setup["side"],
                           "edge": setup["edge"], "why": "rate limit"}
                    _record(c, log_path, state, row)
                    rows.append(row)
                    hushed.add(key)
                continue
            title, body = alert_text(series, setup)
            sent, errors = notify(channels, title, body,
                                  "chart_with_upwards_trend" if setup["side"] == "yes"
                                  else "chart_with_downwards_trend")
            for name, why_failed in errors.items():
                c.send_fail[name] = c.send_fail.get(name, 0) + 1
                c.send_why.setdefault(name, why_failed)
            state["alerted"].add(key)     # before the append: a disk that cannot be
            alerted.add(key)              # written must not mean an alert every minute
            recent.append(now_ts)
            row = alert_row(series, setup, depth, sent, now)
            c.alerts.append(row)
            _record(c, log_path, state, row)      # owed, not lost, when the log is busy
            rows.append(row)
    _score(c, rows, get, now, log_path, state)


def cannot_alert(fill_gate: str, channels_on: dict) -> str | None:
    """Why no alert can reach the owner right now, in plain words - None when one can."""
    why = []
    if fill_gate == "off":
        why.append("no Kalshi credentials: the order book cannot be checked, so no alert "
                   "is ever sent (set KALSHI_API_KEY and KALSHI_PRIVATE_KEY_PATH in .env)")
    elif fill_gate == "down":
        why.append("Kalshi credentials are configured but cannot be used right now (key "
                   "file unreadable or signing failed): the order book cannot be checked")
    if channels_on and all(v != "on" for v in channels_on.values()):
        why.append("no channel is on (the pop-up needs Windows; the phone needs "
                   "setup-phone)")
    return "; ".join(why) or None


def _today_count(rows: list[dict], now_ts: float) -> int:
    """Alerts sent since midnight by this PC's clock."""
    day = _local(now_ts, "%Y-%m-%d")
    return sum(1 for r in rows if r.get("t") == "alert"
               and (sp._ts(r.get("ts")) is not None)
               and _local(sp._ts(r.get("ts")), "%Y-%m-%d") == day)


def run_cycle(get=sp._get, now: datetime | None = None, log_path: Path | None = None,
              heartbeat: Path | None = None, depth_fn=None, creds_fn=None,
              channels: dict | None = None, channels_on_fn=None, state: dict | None = None,
              series_list=None, spec: dict = ALERT_SPEC, say=_say) -> dict:
    """One pass of the watcher: look, alert what is aligned, score what has closed, write
    the heartbeat, return it.

    The heartbeat is written by EVERY cycle, also one that raises (`cycle_error` then
    holds the exception, scrubbed of the phone topic, and the cycle re-raises): a watcher
    that is alive but failing must never read as a watcher that is working. `state` is
    the dict the `run` loop keeps between cycles (candle cache, the log reader, result
    lookups on hold, the failure streak).

    depth_fn   fn(ticker, side, price) -> contracts resting there, or None when the
               lookup failed. None (the default) = the trader's own lookup; when there is
               none, creds_fn (default: sleeve_paper.credentials_configured) tells "no
               credentials" from "configured but unusable now". Either way: no alert.
    channels   name -> fn(title, body, tags); default_channels() when None."""
    t0 = time.time()
    now = now or sp._now()
    state = {} if state is None else state
    log_path = ALERT_LOG if log_path is None else log_path
    heartbeat = HEARTBEAT if heartbeat is None else heartbeat
    c = SimpleNamespace(rows=[], alerts=[], series={}, markets=0, in_window=0, setups=0,
                        already=0, blocked={}, fill_gate="on", no_credentials=0,
                        depth_errors=0, no_depth=0, suppressed=0, model_errors=0,
                        list_errors=0, market_errors=0, first_market_error=None,
                        scored=0, pending=0, gave_up=0, poll_errors=0,
                        first_poll_error=None, send_fail={}, send_why={},
                        log_errors=0, first_log_error=None)
    error: Exception | None = None
    topic = None
    try:
        topic = phone_config()[1]
        _watch(c, get, now, log_path, depth_fn, creds_fn,
               default_channels() if channels is None else channels, state,
               list(series_list or spec["series"]), spec)
    except Exception as e:  # noqa: BLE001 - reported in the heartbeat, then re-raised
        error = e
    try:
        on = (channels_on_fn or channel_states)()
    except Exception:  # noqa: BLE001
        on = {}
    state["failed_cycles"] = state.get("failed_cycles", 0) + 1 if error is not None else 0
    totals = state.setdefault("send_fail_total", {})
    for name, k in c.send_fail.items():
        totals[name] = totals.get(name, 0) + k
    summary = {
        "ts": sp._iso(now), "v": ALERT_VERSION,
        "cycle_error": (None if error is None
                        else scrub(f"{type(error).__name__}: {error}", topic)[:300]),
        "failed_cycles": state["failed_cycles"],
        "took_s": round(max(0.0, time.time() - t0), 2),
        "series": dict(sorted(c.series.items())),
        "markets": c.markets, "in_window": c.in_window, "blocked": dict(sorted(c.blocked.items())),
        "setups": c.setups, "alerts": len(c.alerts),
        # a cycle that died before it read the log knows nothing: carry the last count
        "alerts_today": (_today_count(c.rows, now.timestamp()) if c.rows or error is None
                         else (state.get("last") or {}).get("alerts_today", 0)),
        "suppressed": c.suppressed, "already": c.already,
        "fill_gate": c.fill_gate, "no_credentials": c.no_credentials,
        "depth_errors": c.depth_errors, "no_depth": c.no_depth,
        "model_errors": c.model_errors, "list_errors": c.list_errors,
        "market_errors": c.market_errors,
        "scored": c.scored, "pending": c.pending, "gave_up": c.gave_up,
        "poll_errors": c.poll_errors,
        # rows owed to the alert log (it could not be written): delivered, counted and
        # scored all the same, written by the first cycle that can - see _record
        "unlogged": len(state.get("unlogged") or []), "log_errors": c.log_errors,
        "log_error": (None if c.first_log_error is None
                      else scrub(c.first_log_error, topic)[:200]),
        "channels": on, "send_fail": dict(sorted(c.send_fail.items())),
        "send_fail_total": dict(sorted(totals.items())),
        "cannot_alert": cannot_alert(c.fill_gate, on),
    }
    # ONE line per kind of trouble per cycle - never one a market, never the topic
    for name, why in sorted(c.send_why.items()):
        say(f"[warn] {name} alert not sent ({c.send_fail[name]} this cycle): "
            f"{scrub(why, topic)}")
    owed = summary["unlogged"]
    if owed != state.get("unlogged_said", 0):            # said when it changes
        state["unlogged_said"] = owed
        say(f"[warn] the alert log could not be written ({summary['log_error']}): {owed} "
            f"row(s) are held in memory and written as soon as it can be - close any "
            f"program that has {Path(log_path).name} open" if owed else
            "the alert log is writable again: every held row has been written")
    if c.no_credentials or c.depth_errors:
        say(f"[warn] {c.no_credentials + c.depth_errors} setup(s) NOT alerted, the order "
            f"book could not be checked: "
            + ("no Kalshi credentials configured" if c.fill_gate == "off" else
               "credentials configured but unusable" if c.fill_gate == "down" else
               "the order-book lookup failed") + " - looked at again next cycle")
    bad = [f"{s}: {w}" for s, w in sorted(c.series.items()) if w != "ok"]
    if bad:
        say("[warn] " + "; ".join(bad)[:300])
    if c.poll_errors:
        say(f"[warn] {c.poll_errors} result lookup(s) failed - first {c.first_poll_error}")
    if c.market_errors:
        say(f"[warn] {c.market_errors} market(s) skipped - first {c.first_market_error}")
    state["last"] = summary
    if heartbeat is not None:
        sp._write_heartbeat(heartbeat, summary)
    if error is not None:
        raise error
    return summary


def cycle_line(s: dict) -> str:
    """One cycle on one line; every count that is not zero is named."""
    parts = [f"[{s['ts'][:19]}]", f"alerts={s['alerts']}", f"setups={s['setups']}",
             f"in_window={s['in_window']}", f"gate={s['fill_gate']}"]
    for k in ("suppressed", "no_credentials", "depth_errors", "no_depth", "model_errors",
              "list_errors", "market_errors", "scored", "gave_up", "poll_errors",
              "log_errors", "unlogged"):
        if s.get(k):
            parts.append(f"{k}={s[k]}")
    if s.get("send_fail"):
        parts.append("send_fail=" + ",".join(f"{k}:{v}" for k, v in s["send_fail"].items()))
    parts.append(f"took={s['took_s']:.1f}s")
    return " ".join(parts)


# ── report ────────────────────────────────────────────────────────────────────

def p_words(p: float) -> str:
    """A p-value as it is printed: never "0.000" - a chance is small, not zero."""
    return "<0.001" if p < 0.0005 else f"{p:.3f}"


def _quarter(a: dict) -> str:
    """The quarter-hour an alert belongs to: its window's close time (BTC's and ETH's
    windows close together), else the window itself."""
    ct = sp._ts(a.get("close_time"))
    return f"{ct:.0f}" if ct is not None else str(a.get("event"))


def report_lines(rows: list[dict]) -> list[str]:
    """How the alerts have done, per ALERT_VERSION - each version is its own definition
    and its own test, never pooled. Judged by sleeve_paper.forward_stats, the one scorer
    every forward ledger here uses: per contract, exact p-value.

    TWO THINGS KEEP THE P HONEST.
      * One alert a window is what the test assumes. The watcher sends one; a log that
        holds a second alert on a window all the same (an older log, two watchers) has
        only its FIRST judged, and the line says how many were left out.
      * BTC and ETH move together. An alert on each in the same quarter-hour is closer to
        one bet than two, and a test that counts them as two finds "edge" two to three
        times as often as it should when most alerts come in such pairs. So the pairs are
        counted, and a second p is given from one alert a quarter-hour (the first sent) -
        the one to go by."""
    alerts = [r for r in rows if r.get("t") == "alert" and r.get("ticker")]
    out = ["Up/Down alerts - the forward record of the alert definition", ""]
    if not alerts:
        return out + ["No alert has been sent yet.",
                      "`py scripts\\updown_alerts.py status` says whether the watcher is "
                      "running and able to alert."]
    outcome: dict[tuple, dict] = {}
    for r in rows:
        if r.get("t") == "outcome":
            outcome.setdefault((r.get("ticker"), r.get("side")), r)   # the first one counts
    quiet = sum(1 for r in rows if r.get("t") == "suppressed")
    for v in sorted({a.get("v") for a in alerts}, key=str):
        every = [a for a in alerts if a.get("v") == v]
        seen, mine = set(), []
        for a in every:                   # the log is in time order: the first of a window
            if a.get("event") not in seen:
                seen.add(a.get("event"))
                mine.append(a)
        again = len(every) - len(mine)
        unheard = sum(1 for a in mine if isinstance(a.get("sent"), dict)
                      and not any(x is True for x in a["sent"].values()))
        trades, gave_up = [], 0
        for a in mine:
            o = outcome.get((a.get("ticker"), a.get("side")))
            if o is None:
                continue
            if o.get("result") not in ("yes", "no") or o.get("pnl_pc") is None:
                gave_up += 1
                continue
            ask = float(a["ask"])
            trades.append({"event": a.get("event"), "won": bool(o.get("won")), "ask": ask,
                           "pnl": float(o["pnl_pc"]), "pnl_pc": float(o["pnl_pc"]),
                           "fee_pc": fee_pc(ask), "p_side": float(a.get("p_side") or 0.0),
                           "series": a.get("series"), "quarter": _quarter(a)})
        n = len(trades)
        note = "" if v == ALERT_VERSION else "  (an EARLIER definition - no longer sent)"
        out.append(f"Alert definition v{v}{note}")
        out.append(f"  alerts           {len(mine)}   setups that met the definition"
                   + (f" - {unheard} of them reached no channel (still scored)"
                      if unheard else ""))
        if again:
            out.append(f"  left out         {again} later alert(s) on a window that had "
                       f"already alerted - only the first of a window is judged")
        out.append(f"  settled          {n}"
                   + (f"   (+{gave_up} with no result from Kalshi after "
                      f"{SCORE_GIVE_UP_H:.0f} h, left out)" if gave_up else "")
                   + f"   waiting for a result: {len(mine) - n - gave_up}")
        if n < MIN_SETTLED_TO_SAY:
            out.append(f"  collecting - {n} of the {MIN_SETTLED_TO_SAY} settled alerts "
                       f"needed before any number here means anything")
            out.append("")
            continue
        st = sp.forward_stats(trades)
        wins = sum(1 for t in trades if t["won"])
        out.append(f"  win rate         {100 * wins / n:.0f}%  ({wins} of {n})")
        out.append(f"  model's chance   {100 * sum(t['p_side'] for t in trades) / n:.0f}%"
                   f"  on average - the win rate it promised")
        out.append(f"  price paid       {sum(t['ask'] for t in trades) / n:.2f} a contract "
                   f"on average, before the fee")
        net = sum(t["pnl_pc"] for t in trades)
        out.append(f"  net after fees   {net / n:+.3f} a contract on average "
                   f"({net:+.2f} over the {n})")
        # the word "exact" is printed only when forward_stats took its exact branch
        exact = all(sp._house_shaped(t) for t in trades)
        out.append(f"  {'p (exact)' if exact else 'p (approx.)':<17}{p_words(st['p'])}   "
                   f"the chance of a record this good by luck alone if the alerts had "
                   f"no edge - and each were a separate bet")
        by_quarter: dict[str, list[dict]] = {}
        for t in trades:
            by_quarter.setdefault(t["quarter"], []).append(t)
        paired = sum(len(g) for g in by_quarter.values()
                     if len({t["series"] for t in g}) > 1)
        if paired:
            firsts = [g[0] for g in by_quarter.values()]
            out.append(f"  same quarter-hour  {paired} of the {n} came together with an "
                       f"alert on the other coin - near enough one bet, counted as two "
                       f"above")
            out.append(f"  p, one a quarter-hour  {p_words(sp.forward_stats(firsts)['p'])}"
                       f"   the same test on the first alert of each quarter-hour "
                       f"({len(firsts)}) - GO BY THIS ONE: the p above is too small")
        out.append("")
    if quiet:
        out.append(f"{quiet} setup(s) were held back by the 6-an-hour limit (logged, not "
                   f"sent, not scored).")
        out.append("")
    out += [f"Read this honestly: until {MIN_SETTLED_TO_JUDGE} alerts have settled this "
            f"proves nothing - a handful of wins or losses is what luck looks like.",
            "An alert is the model's best-looking setup, not a sure win. BTC and ETH move "
            "together: when both alert in one quarter-hour they usually win or lose "
            "together, which makes the plain p too small - up to two or three times too "
            "many false \"it works\" when most alerts come in pairs. Where that happened "
            "the record says how often and gives the p to go by.",
            "This is a paper record. No real order is placed anywhere."]
    return out


def cmd_report(log_path: Path | None = None) -> int:
    for line in report_lines(sp._load_jsonl(ALERT_LOG if log_path is None else log_path)):
        print(line)
    return 0


# ── status ────────────────────────────────────────────────────────────────────

def status_lines(hb: dict | None, age_min: float | None,
                 channels_on: dict | None = None,
                 phone_problem: str | None = None) -> list[str]:
    """The last heartbeat in plain words: is the watcher running, when did it last look,
    how many alerts today, which channels are on - and, if it cannot alert, why."""
    if not hb or age_min is None:
        return ["The alert watcher has never run on this PC.",
                "Start it: powershell -ExecutionPolicy Bypass -File "
                "scripts\\windows\\install_autostart.ps1   (adds the PolybotAlerts task)",
                "or by hand, in a window you keep open: py scripts\\updown_alerts.py run"]
    ago = (f"{age_min * 60:.0f} seconds" if age_min < 2 else
           f"{age_min:.0f} minutes" if age_min < 120 else f"{age_min / 60:.1f} hours")
    running = age_min <= RUNNING_WITHIN_MIN
    out = [("RUNNING" if running else "NOT RUNNING") + f" - last look {ago} ago"
           + ("" if running else " (it looks once a minute; see "
              "logs\\task_PolybotAlerts.log, or re-run install_autostart.ps1)")]
    if hb.get("cycle_error"):
        out.append(f"The last look FAILED ({hb.get('failed_cycles', '?')} in a row): "
                   f"{hb['cycle_error']}")
    out.append(f"Alerts sent today: {hb.get('alerts_today', '?')}"
               + (f"   (held back by the hourly limit in the last look: "
                  f"{hb['suppressed']})" if hb.get("suppressed") else ""))
    on = channels_on if channels_on is not None else (hb.get("channels") or {})
    out.append("PC pop-up: " + ("ON" if on.get("toast") == "on" else "off (needs Windows)"))
    # a topic that is there but unusable is NOT "run setup-phone" - setup-phone would
    # only answer "already set up". The real reason is said instead.
    out.append("Phone:     " + ("ON" if on.get("phone") == "on" else
                                f"NOT WORKING - {phone_problem}" if phone_problem else
                                "off - set it up with: py scripts\\updown_alerts.py "
                                "setup-phone"))
    fails = hb.get("send_fail_total") or {}
    if any(fails.values()):
        out.append("Alerts that could not be delivered since the watcher started: "
                   + ", ".join(f"{k} {v}" for k, v in sorted(fails.items()) if v))
    if hb.get("unlogged"):
        out.append(f"{hb['unlogged']} row(s) could not be written to the alert log "
                   f"({hb.get('log_error') or 'reason unknown'}). They are held in memory "
                   f"and written as soon as the file can be - close any program that has "
                   f"updown_alerts.jsonl open, and do not stop the watcher before then.")
    why = cannot_alert(str(hb.get("fill_gate", "on")), on)
    if why:
        out.append(f"CANNOT ALERT: {why}")
    else:
        out.append("It can alert: the order book is being checked and a channel is on.")
    bad = [f"{s}: {w}" for s, w in sorted((hb.get("series") or {}).items()) if w != "ok"]
    if bad:
        out.append("Trouble in the last look - " + "; ".join(bad))
    if hb.get("depth_errors"):
        out.append(f"{hb['depth_errors']} setup(s) in the last look were not alerted: the "
                   f"order-book lookup failed.")
    out.append(f"Windows being watched now: {hb.get('in_window', '?')} of "
               f"{hb.get('markets', '?')} open (3 to 13 minutes left).")
    return out


def cmd_status(heartbeat: Path | None = None) -> int:
    path = HEARTBEAT if heartbeat is None else heartbeat
    hb, age = None, None
    try:
        hb = json.loads(path.read_text(encoding="utf-8"))
        age = max(0.0, (time.time() - path.stat().st_mtime) / 60.0)
    except (OSError, ValueError):
        pass
    for line in status_lines(hb if isinstance(hb, dict) else None, age, channel_states(),
                             phone_config()[2]):
        print(line)
    return 0


# ── setup-phone, test ─────────────────────────────────────────────────────────

_TOPIC_LINE = re.compile(r"^﻿?\s*(?:export\s+)?NTFY_TOPIC\s*=")


def new_topic() -> str:
    """A fresh private topic: 144 random bits behind a readable prefix. Unguessable is
    all the protection a free ntfy topic has."""
    import secrets
    return "polybot-" + secrets.token_urlsafe(18)


def write_topic(env_path: Path, topic: str) -> None:
    """Put NTFY_TOPIC=<topic> into .env, leaving every other line byte for byte as it
    was (the Kalshi key settings live there). The new file is written beside the old one
    and swapped in with os.replace: .env is either the old file or the complete new one,
    never half of either. Raises OSError when it cannot be done - nothing is changed.

    .env holds the Kalshi key id and now the topic, so the swap must not make it more
    readable than it was: the new file is created private (0600) and then given the old
    file's permissions. A .env that is a link is followed - the file it points to is
    rewritten and the link stays a link."""
    env_path = Path(env_path)
    if env_path.is_symlink():
        env_path = env_path.resolve()
    try:
        old = env_path.read_bytes().decode("utf-8", errors="surrogateescape")
        had = True
    except FileNotFoundError:
        old, had = "", False
    nl = "\r\n" if "\r\n" in old else "\n"
    # split exactly as the reader splits (read_env_file), and keep whatever ended the
    # line - also one of the rare separators - so no other byte of the file changes
    lines = old.splitlines(keepends=True)
    new_line, done = f"NTFY_TOPIC={topic}", False
    for i, line in enumerate(lines):
        if _TOPIC_LINE.match(line):
            ending = line[len(line.splitlines()[0]):]
            bom = "﻿" if line.startswith("﻿") else ""   # Notepad's mark stays
            lines[i] = (bom + new_line + (ending or nl)) if not done else bom
            done = True
    if not done:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += nl
        lines.append(new_line + nl)
    tmp = env_path.with_name(env_path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write("".join(lines).encode("utf-8", errors="surrogateescape"))
            f.flush()
            os.fsync(f.fileno())
        # 0600 even if a stale .tmp with wider permissions was there; then the old
        # file's own, when there was one
        os.chmod(tmp, stat.S_IMODE(os.stat(env_path).st_mode) if had else 0o600)
        os.replace(tmp, env_path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def cmd_setup_phone(args: list[str], env_path: Path | None = None) -> int:
    env_path = ENV_PATH if env_path is None else env_path
    have = (read_env_file(env_path).get("NTFY_TOPIC") or "").strip()
    if have and "--new" not in args:
        problem = phone_config(env_path)[2]
        if problem:
            print(f"The phone has a topic in .env (topic {mask(have)}) but CANNOT be used: "
                  f"{problem}")
            print("Fix that line in .env, or make a new topic with the command below.")
        else:
            print(f"The phone is already set up (topic {mask(have)}).")
        print("To check it works:        py scripts\\updown_alerts.py test")
        print("To replace it with a new topic (the old one stops receiving alerts, and "
              "the phone must subscribe again):")
        print("                          py scripts\\updown_alerts.py setup-phone --new")
        return 1
    topic = new_topic()
    try:
        write_topic(env_path, topic)
    except OSError as e:
        print(f"Could not write {env_path.name}: {type(e).__name__}: {str(e)[:100]}")
        print("Nothing was changed. Close any program that has .env open and try again.")
        return 1
    print("Phone alerts - set up in three steps")
    print()
    print("  1. On the phone, install the free app \"ntfy\" (App Store or Google Play).")
    print("  2. Open it, press + (\"Subscribe to topic\").")
    print("  3. Type this topic name exactly, then press Subscribe:")
    print()
    print(f"         {topic}")
    print()
    print("Then check it:   py scripts\\updown_alerts.py test")
    print()
    print("KEEP THE TOPIC NAME PRIVATE. Anyone who knows it can read your alerts, so do "
          "not post or share it. It is saved in .env (which is never uploaded) and is "
          "shown only this once.")
    print("If it ever leaks:  py scripts\\updown_alerts.py setup-phone --new")
    if have:
        print("The old topic was replaced: remove it in the phone app and subscribe to "
              "the new one.")
    print("The alert watcher picks the new topic up by itself within a minute.")
    return 0


def cmd_test(channels: dict | None = None) -> int:
    """Send one clearly labelled TEST alert through every channel and say which worked."""
    title = "Polybot: TEST alert"
    body = ("TEST - this is only a test of the alert channels, not a signal\n"
            "a real one looks like: BTC UP - pay 0.42 (2.3x) - fair 54% - edge 9 pts - "
            "9 min left")
    sent, errors = notify(default_channels() if channels is None else channels, title,
                          body, "white_check_mark")
    names = {"toast": "PC pop-up", "phone": "Phone"}
    hint = {"toast": "only on Windows", "phone": "not set up - run: py "
            "scripts\\updown_alerts.py setup-phone"}
    for name, status in sent.items():
        label = names.get(name, name)
        if status is True:
            print(f"{label:<10} SENT - you should see it now")
        elif status == "off":
            print(f"{label:<10} off ({hint.get(name, 'not configured')})")
        else:
            print(f"{label:<10} FAILED: {errors.get(name)}")
    if not any(v is True for v in sent.values()):
        print("No channel delivered the test - real alerts would not reach you either.")
        return 1
    return 0


# ── selftest ──────────────────────────────────────────────────────────────────

def _fake_bars(end_ts: int, last: str = "hammer") -> list[tuple]:
    """Closed one-minute bars ending at end_ts whose candlestick reading is known:
    "hammer" = bullish (sleeve_paper's own selftest bars: a slide, then a hammer);
    "bearish" = five rising bars, then the same bar shape - a hanging man;
    "none" = eight minutes in which nothing traded (a bar with no range is no pattern)."""
    bars = sp._selftest_bars(end_ts, last="hammer")
    if last == "hammer":
        return bars
    px = bars[-9][4]
    if last == "none":
        tail = [(px, px, px, px)] * 8
    else:
        tail = [(px, px, px, px)] * 2
        for i in range(5):                # long upper wicks: rising, but no "soldiers"
            tail.append((px + 0.5 * i, px + 0.5 * i + 0.9, px + 0.5 * i - 0.05,
                         px + 0.5 * i + 0.5))
        top = px + 2.5
        tail.append((top, top + 0.1, top - 0.3, top + 0.1))
    return bars[:-8] + [(bars[-8 + i][0],) + b for i, b in enumerate(tail)]


def _fake_world(now: datetime, btc_ask: float = 0.42, mins: float = 9.0,
                last: str = "hammer", result: dict | None = None):
    """A fake Kalshi + Coinbase for one BTC window: get(url, params). The candles end
    with a bullish hammer unless `last` says otherwise (_fake_bars) and the spot sits a
    hair above the target, so Up is a little better than even and a 42c ask is a setup."""
    now_ts = now.timestamp()
    bars = _fake_bars(int(now_ts) // 60 * 60, last)
    spot = bars[-1][4]
    coinbase = sp._selftest_coinbase({"BTC-USD": bars, "ETH-USD": bars},
                                     {"BTC-USD": spot, "ETH-USD": spot})
    close = datetime.fromtimestamp(now_ts + 60 * mins, tz=timezone.utc)
    market = {"ticker": "KXBTC15M-T1-00", "event_ticker": "KXBTC15M-T1",
              "floor_strike": spot * math.exp(-0.0004), "strike_type": "greater_or_equal",
              "yes_bid_dollars": f"{btc_ask - 0.02:.2f}", "yes_ask_dollars": f"{btc_ask:.2f}",
              "open_time": sp._iso(datetime.fromtimestamp(now_ts + 60 * (mins - 15),
                                                          tz=timezone.utc)),
              "close_time": sp._iso(close)}

    def get(url, params=None):
        if "coinbase.com" in url:
            return coinbase(url, params)
        if url.endswith("/markets"):
            return {"markets": [market] if (params or {}).get("series_ticker") == "KXBTC15M"
                    else []}
        tk = url.rsplit("/", 1)[-1]
        return {"market": dict(market, ticker=tk, **(result or {}))}
    return get, market


def selftest() -> int:
    """Offline, on fakes for Kalshi, Coinbase, the order book, the pop-up and ntfy."""
    import contextlib
    import io
    import tempfile
    now = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        log, hb = td / "updown_alerts.jsonl", td / "updown_alerts_heartbeat.json"
        get, market = _fake_world(now)
        got: list = []
        chans = {"toast": lambda t, b, g: got.append(("toast", t, b)) or (True, None),
                 "phone": lambda t, b, g: got.append(("phone", t, b)) or (True, None)}
        common = dict(log_path=log, heartbeat=hb, channels=chans, say=lambda m: None,
                      channels_on_fn=lambda: {"toast": "on", "phone": "on"})
        # the signal: one line, the call UP, and it writes nothing
        lines, ok = signal(["KXBTC15M"], get=get, now_fn=now.timestamp, clock=lambda: 0.0)
        assert ok and len(lines) == 1 and "->  UP" in lines[0] and "bullish (hammer)" in lines[0]
        assert not log.exists() and not hb.exists()
        # a setup with a full book at the ask: one alert, both channels, one row
        state = {"clock": lambda: 0.0}
        s = run_cycle(get, now, depth_fn=lambda tk, side, p: 10.0, state=state, **common)
        assert s["alerts"] == 1 and s["cannot_alert"] is None and len(got) == 2, s
        row = sp._load_jsonl(log)[0]
        assert row["t"] == "alert" and row["v"] == ALERT_VERSION and row["call"] == "UP"
        assert row["sent"] == {"toast": True, "phone": True} and row["depth"] == 10.0
        assert abs(row["cost"] - (0.42 + 0.18 / 10)) < 1e-9          # 18c fee on the order
        assert abs(row["edge"] - (row["p_side"] - row["cost"])) < 2e-6 and row["edge"] >= 0.08
        assert got[0][2].startswith("BTC UP - pay 0.42 (2.3x) - fair ") and FOOTER in got[0][2]
        # the same window again, also after a restart: no second alert
        assert run_cycle(get, now, depth_fn=lambda *a: 10.0, state=state, **common)["alerts"] == 0
        assert run_cycle(get, now, depth_fn=lambda *a: 10.0, state={"clock": lambda: 0.0},
                         **common)["already"] == 1 and len(got) == 2
        # ... and not for the OTHER side either: one alert a window, as the trader bets
        soon = datetime.fromtimestamp(now.timestamp() + 180, tz=timezone.utc)
        turned, m2 = _fake_world(soon, btc_ask=0.60, mins=6.0, last="bearish")
        m2["floor_strike"] *= 1.0012
        ctx, _ = sp.model_context("KXBTC15M", turned, soon.timestamp(), sp._um().CandleCache())
        assert judge(m2, soon.timestamp(), ctx)[1]["side"] == "no"    # a DOWN setup, alone
        s = run_cycle(turned, soon, depth_fn=lambda *a: 10.0, state=state, **common)
        assert s["alerts"] == 0 and s["already"] == 1 and len(got) == 2
        # a log that cannot be written (here: a folder in its place): the alert still goes
        # out, its row is owed and counted, and it is written once the log can be
        busy = td / "busy.jsonl"
        busy.mkdir()
        st2 = {"clock": lambda: 0.0}
        s = run_cycle(get, now, depth_fn=lambda *a: 10.0, state=st2,
                      **dict(common, log_path=busy))
        assert s["alerts"] == 1 and s["unlogged"] == 1 and s["alerts_today"] == 1
        assert s["cycle_error"] is None and s["log_error"]
        busy.rmdir()
        s = run_cycle(get, now, depth_fn=lambda *a: 10.0, state=st2,
                      **dict(common, log_path=busy))
        assert s["unlogged"] == 0 and s["alerts"] == 0
        assert [r["t"] for r in sp._load_jsonl(busy)] == ["alert"]
        del got[2:]
        # no credentials: a setup, never an alert, and the heartbeat says why
        log2 = td / "b.jsonl"
        s = run_cycle(get, now, depth_fn=None, creds_fn=lambda: False, state={},
                      **dict(common, log_path=log2)) if _depth_lookup() is None else None
        if s is not None:
            assert s["alerts"] == 0 and s["no_credentials"] == 1 and s["fill_gate"] == "off"
            assert "no Kalshi credentials" in s["cannot_alert"] and not log2.exists()
        # a thin book, an edge under 8 points, no agreeing candle: each alone blocks it
        thin = run_cycle(get, now, depth_fn=lambda *a: 9.0, state={},
                         **dict(common, log_path=td / "c.jsonl"))
        assert thin["alerts"] == 0 and thin["no_depth"] == 1
        dear, _ = _fake_world(now, btc_ask=0.47)
        assert run_cycle(dear, now, depth_fn=lambda *a: 10.0, state={},
                         **dict(common, log_path=td / "d.jsonl"))["blocked"] == {"edge": 1}
        flat, _ = _fake_world(now, last="none")
        assert run_cycle(flat, now, depth_fn=lambda *a: 10.0, state={},
                         **dict(common, log_path=td / "e.jsonl"))["blocked"] == {"pattern": 1}
        # scoring: the window closed Up -> won 1 - 0.42 - 0.018 a contract
        later = datetime.fromtimestamp(now.timestamp() + 1200, tz=timezone.utc)
        done, _ = _fake_world(later, result={"result": "yes"})
        s = run_cycle(done, later, depth_fn=lambda *a: 10.0, state={"clock": lambda: 0.0},
                      **common)
        out = [r for r in sp._load_jsonl(log) if r["t"] == "outcome"]
        assert s["scored"] == 1 and out[0]["won"] is True
        assert abs(out[0]["pnl_pc"] - (1 - 0.42 - 0.018)) < 1e-9
        assert any("collecting" in ln for ln in report_lines(sp._load_jsonl(log)))
        # a channel that fails or raises is counted and the alert is still recorded
        boom = {"toast": lambda t, b, g: 1 / 0, "phone": lambda t, b, g: (False, "HTTP 500")}
        s = run_cycle(get, now, depth_fn=lambda *a: 10.0, state={},
                      **dict(common, channels=boom, log_path=td / "f.jsonl"))
        assert s["alerts"] == 1 and s["send_fail"] == {"phone": 1, "toast": 1}
        # the phone: the topic is in the address and nowhere else, not even in an error
        env = td / ".env"
        env.write_text("KALSHI_API_KEY=abc\nNTFY_TOPIC=polybot-SECRETsecret\n", encoding="utf-8")
        seen = {}

        def post(url, data=None, headers=None, timeout=None):
            seen.update(url=url, data=data, headers=headers, timeout=timeout)
        assert send_phone("T", "body", post=post, env_path=env) == (True, None)
        assert seen["url"] == "https://ntfy.sh/polybot-SECRETsecret" and seen["timeout"] == 10
        assert seen["headers"]["Priority"] == "high" and seen["data"] == b"body"

        def down(url, **kw):
            raise ConnectionError(f"Max retries exceeded with url: {url}")
        status, why = send_phone("T", "body", post=down, env_path=env)
        assert status is False and "SECRETsecret" not in why and "poly***" in why
        assert send_phone("T", "b", post=post, env_path=td / "none.env") == ("off", None)
        # a busy server is tried once more, a redirect never; a password in the server
        # address is refused before anything is sent
        tries: list = []

        def busy_once(url, **kw):
            tries.append(url)
            if len(tries) == 1:
                raise PushRefused(503)
        assert send_phone("T", "b", post=busy_once, env_path=env,
                          sleep=lambda s: None) == (True, None) and len(tries) == 2
        assert not push_retryable(PushRefused(307)) and push_retryable(PushRefused(429))
        assert server_problem("https://u:pw@ntfy.example.com") and not server_problem(
            NTFY_DEFAULT_SERVER)
        assert mask("abcd") == "***"
        # setup-phone keeps every other line and prints the topic once
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert cmd_setup_phone([], env_path=env) == 1             # asks for --new
            assert "SECRETsecret" not in buf.getvalue()
            assert cmd_setup_phone(["--new"], env_path=env) == 0
        topic = read_env_file(env)["NTFY_TOPIC"]
        assert topic.startswith("polybot-") and buf.getvalue().count(topic) == 1
        assert env.read_text(encoding="utf-8").startswith("KALSHI_API_KEY=abc\nNTFY_TOPIC=")
        # the pop-up: off away from Windows; on it, the message is never script text
        assert send_toast("t", "b", windows=False) == ("off", None)
        evil = "it's `$(calc)` \"; Remove-Item C:\\ \n $env:X"
        cmd = toast_command(evil, evil)
        script = base64.b64decode(cmd[-1]).decode("utf-16-le")
        assert cmd[:1] == ["powershell"] and cmd[-2] == "-EncodedCommand"
        assert "calc" not in script and "Remove-Item" not in script and _b64(evil) in script
        ran = {}

        def run(argv, **kw):
            ran.update(argv=argv, **kw)
            return SimpleNamespace(returncode=0, stderr="")
        assert send_toast("t", "b", run=run, windows=True, beep=lambda: None) == (True, None)
        assert ran["creationflags"] == NO_WINDOW and ran["timeout"] == TOAST_TIMEOUT_S
        # notifications turned off in Windows: Show() would "succeed" - it must read FAILED

        def off(argv, **kw):
            return SimpleNamespace(returncode=TOAST_OFF_EXIT,
                                   stderr=TOAST_OFF_MARK + "DisabledForUser")
        status, why = send_toast("t", "b", run=off, windows=True, beep=lambda: None)
        assert status is False and "turned off for this Windows user" in why
        # status says, in words, when the watcher cannot alert
        words = "\n".join(status_lines({"fill_gate": "off", "alerts_today": 0}, 0.5,
                                       {"toast": "on", "phone": "off"}))
        assert "RUNNING" in words and "CANNOT ALERT: no Kalshi credentials" in words
    print("updown_alerts selftest: OK")
    return 0


# ── main ──────────────────────────────────────────────────────────────────────

def _lock_dir() -> Path | None:
    """Where the single-instance lock lives: the shared folder for the real alert log, a
    folder beside the log when this watcher was pointed somewhere else (a scratch run
    must neither wait for the live watcher nor take its lock)."""
    if os.environ.get("POLYBOT_LOCK_DIR") or DATA == ROOT / "data":
        return None
    return DATA / "locks"


def _only_watcher() -> bool:
    """Take the single-instance lock for the life of this process. A second watcher on
    the same log would send every alert twice and score every result twice."""
    from lib.single_instance import AlreadyRunning, hold
    try:
        hold(LOCK_NAME, _lock_dir())
    except AlreadyRunning as e:
        print(f"not starting: {e}. One alert watcher per PC - a second one would send "
              f"every alert twice.")
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else ""
    if cmd == "selftest":
        return selftest()
    if cmd == "signal":
        return cmd_signal(args[1:])
    if cmd == "report":
        return cmd_report()
    if cmd == "status":
        return cmd_status()
    if cmd == "setup-phone":
        return cmd_setup_phone(args[1:])
    if cmd == "test":
        return cmd_test()
    if cmd in ("cycle", "run") and not _only_watcher():
        return 1
    if cmd == "cycle":
        print(cycle_line(run_cycle()))
        return 0
    if cmd == "run":
        _say(f"updown alerts v{ALERT_VERSION} - looking every {CYCLE_S}s -> {ALERT_LOG}. "
             f"READ-ONLY: it alerts, it never trades.")
        state: dict = {}
        quiet, told = 0, object()
        while True:
            t0 = time.time()
            try:
                s = run_cycle(state=state)
                if s["cannot_alert"] != told:        # said when it changes, not every minute
                    told = s["cannot_alert"]
                    _say(f"[warn] CANNOT ALERT: {told}" if told else
                         "able to alert: the order book can be checked and a channel is on")
                # a quiet minute is not worth a log line; anything that happened is, and
                # every half hour one line says the watcher is still looking
                quiet += 1
                if quiet >= 30 or any(s[k] for k in (
                        "alerts", "setups", "suppressed", "scored", "gave_up",
                        "list_errors", "model_errors", "poll_errors", "market_errors")):
                    _say(cycle_line(s))
                    quiet = 0
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001 - the heartbeat already carries it
                topic = None
                try:
                    topic = phone_config()[1]
                except Exception:  # noqa: BLE001
                    pass
                _say(f"[warn] cycle failed ({state.get('failed_cycles', 1)} in a row): "
                     + scrub(f"{type(e).__name__}: {e}", topic)[:300])
            time.sleep(max(1.0, CYCLE_S - (time.time() - t0)))
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
