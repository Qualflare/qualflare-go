#!/usr/bin/env python3
"""Assert that an uploaded launch actually reached the project the badge reads.

`qf collect` exiting 0 means the server returned 2xx. It does NOT mean a launch
appeared under the project slug this repo's README links to -- those are two
different things, and they diverged once already: qualflare-jest uploaded 11
consecutive green runs, each reporting "OK Test results collected successfully",
while its badge said "no runs" the whole time. Nothing in CI noticed, because the
CLI's exit code was the only success signal and the CLI was telling the truth.

So this reads what the badge itself is drawn from -- the project's public
record, https://api.qualflare.com/p/<slug>/meta -- and requires the number of
its newest public launch to go UP across the upload. That is the property the
README actually claims.

Usage:
    assert-launch-landed.py <slug> --print          # before the upload
    assert-launch-landed.py <slug> --before <n>     # after the upload

`--print` writes the number of the newest public launch: 0 when the project is
public and shows no launch yet, "missing" when Qualflare has no public project
with this slug, "unknown" when the answer could not be read. Hand that output
to `--before` unchanged.

Deliberately fails OPEN when the number cannot be read at all (network trouble,
a block at the edge, an answer in a new shape): an unverifiable check must not
turn a good run red. A failed read before the upload counts too: with no
number to compare with, only the second case below can still fail the run.
It fails CLOSED in two cases:

  * The number is readable and did not move. That is the exact shape of the bug
    this exists to catch: an upload is filed under the project its token
    belongs to, whatever slug the command names.
  * Qualflare has no public project with this slug. That is not an outage: the
    badge and banner in the README then lead to "Not found".

One limit: two jobs that upload to the same project at the same moment can
satisfy each other's check. They share one token, so an upload to the wrong
project is still caught.

This used to read a run count out of the report page's description. That is
prose; its wording changed, and from then on the check skipped itself.
"""

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

META = "https://api.qualflare.com/p/{slug}/meta"
# Say who is asking. The host answers Python's default User-Agent with a 403
# ("error code: 1010"), and then no read would ever succeed.
UA = "qualflare-launch-check/2 (+https://github.com/Qualflare)"
# What `--print` shows, and `--before` accepts, when there is no public project.
MISSING = "missing"
# Why the last read gave no number, for the warning: "could not read" alone
# cannot tell a block at the edge from a certificate problem on the runner.
last_problem = ""


def seconds(name, default):
    """A whole number of seconds from the environment, `default` without one.

    An empty value counts as not set: a workflow passes one for a variable
    that does not exist. Any other value that is not a whole number of at most
    five digits is named and ignored. It must not end the script: the check
    after the upload would turn a good run red and check nothing.
    """
    text = os.environ.get(name, "").strip()
    if not text:
        return default
    # Five digits at most: nobody means a longer wait, and int() and
    # time.sleep() both refuse a number that is long enough.
    if text.isascii() and text.isdecimal() and len(text) <= 5:
        return int(text)
    # stderr: with --print the workflow captures stdout as the value.
    print(
        f"{name} is not a number of seconds of at most five digits "
        f"({ascii(text[:40])}); using {default}",
        file=sys.stderr,
    )
    return default


# The upload returns before the launch is on the public record, so the check
# waits for it. The budget is above the 120 s a shared cache may keep an answer
# (the endpoint's Cache-Control), so a cached answer cannot fail a run.
# Overridable so the failure path can be exercised without waiting it out.
TIMEOUT_S = seconds("LAUNCH_ASSERT_TIMEOUT", 180)
INTERVAL_S = seconds("LAUNCH_ASSERT_INTERVAL", 5)
# Each wait on the network within one request. Past this the read counts as
# failed and the loop asks again.
REQUEST_TIMEOUT_S = 20
# The real answer is under 1 KiB. More than this is not that answer.
MAX_BODY = 64 * 1024
# When the budget ends on an unreadable answer, ask this many more times: one
# failed request at the very end must not turn "did not move" into "unknown".
LAST_TRIES = 2


def one_line(text):
    """A reason that fits one log line and prints anywhere.

    An error page can carry line breaks, and a character the log's encoding
    cannot take would raise in print().
    """
    plain = " ".join(str(text).split()).encode("ascii", "backslashreplace")
    return plain.decode("ascii")[:120]


def as_text(body):
    return body.decode("utf8", "replace")


def error_code(body):
    """The `code` of a Qualflare error body, or "" if the body is not one."""
    try:
        parsed = json.loads(as_text(body))
    except (ValueError, RecursionError):
        return ""
    code = parsed.get("code") if isinstance(parsed, dict) else None
    return code if isinstance(code, str) else ""


def read_latest(slug):
    """Number of the slug's newest public launch.

    0 when the project is public and shows no launch yet, MISSING when there is
    no public project, None when it cannot be determined.
    """
    global last_problem
    url = META.format(slug=urllib.parse.quote(slug, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            body = resp.read(MAX_BODY)
    except urllib.error.HTTPError as err:
        try:
            detail = err.read(MAX_BODY)
        except (http.client.HTTPException, OSError):
            detail = b""
        code = error_code(detail)
        # Only "no public project" is an answer. Any other 404 (a moved route),
        # a block or a server error says nothing about the project.
        if err.code == 404 and code == "project.not_found":
            last_problem = "HTTP 404 project.not_found"
            return MISSING
        last_problem = one_line(f"HTTP {err.code} {code or as_text(detail[:60])}")
        return None
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        ValueError,
        OverflowError,
    ) as err:
        # HTTPException: an answer cut short or malformed. ValueError and
        # OverflowError: a redirect to an address that is not one. None of them
        # is an OSError, and uncaught each would turn a good run red.
        last_problem = one_line(getattr(err, "reason", "") or err) or type(err).__name__
        return None

    try:
        meta = json.loads(as_text(body))
    except (ValueError, RecursionError):
        last_problem = one_line(f"the answer is not JSON: {as_text(body[:60])!r}")
        return None
    if not isinstance(meta, dict) or "latest" not in meta:
        last_problem = 'the answer has no "latest" field'
        return None
    latest = meta["latest"]
    # null is a real, readable zero -- not an unknown.
    if latest is None:
        return 0
    seq = latest.get("seq") if isinstance(latest, dict) else None
    # bool is an int in Python; a launch number is neither true nor below 1.
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        last_problem = one_line(f'"latest" carries no launch number: {json.dumps(latest)[:60]}')
        return None
    return seq


def no_public_project(slug):
    print(
        f"::error::the upload reported success but Qualflare has no public "
        f"project named {slug}: it does not exist, its public report is off, "
        f"or it is suspended. The README's badge and banner read that "
        f"project. Turn on the public report for {slug}, and check that "
        f"QF_TOKEN belongs to it: an upload is filed under the token's "
        f"project, whatever slug the command names."
    )
    return 1


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    slug = argv[1]

    if argv[2] == "--print":
        latest = read_latest(slug)
        if latest is None:
            # stderr: the workflow captures stdout as the value.
            print(
                f"could not read {slug}'s newest public launch: {last_problem}",
                file=sys.stderr,
            )
        print("unknown" if latest is None else latest)
        return 0

    if argv[2] != "--before" or len(argv) < 4:
        print(__doc__, file=sys.stderr)
        return 2

    # "unknown", or nothing at all if the read before the upload did not finish.
    # There is then no number to compare with, but whether the project is
    # public needs none.
    if argv[3] != MISSING and not (argv[3].isascii() and argv[3].isdecimal()):
        if read_latest(slug) == MISSING:
            return no_public_project(slug)
        print(
            f"::warning::could not read {slug}'s newest public launch before the "
            "upload; skipping the launch-landed assertion"
        )
        return 0
    # A project that was not public before the upload showed no launch.
    before = 0 if argv[3] == MISSING else int(argv[3])
    was = f"launch #{before}" if before else "no public launch"

    deadline = time.monotonic() + TIMEOUT_S
    last_tries = LAST_TRIES
    while True:
        latest = read_latest(slug)
        if isinstance(latest, int) and latest > before:
            print(f"launch landed: {slug} went from {was} to launch #{latest}")
            return 0
        # An upload does not make a project public, so waiting cannot help.
        if latest == MISSING:
            break
        if time.monotonic() >= deadline:
            if latest is not None or last_tries == 0:
                break
            last_tries -= 1
        time.sleep(INTERVAL_S)

    if latest is None:
        print(
            f"::warning::could not read {slug}'s newest public launch after the "
            f"upload ({last_problem}); skipping the launch-landed assertion"
        )
        return 0

    if latest == MISSING:
        return no_public_project(slug)

    now = f"is still at launch #{latest}" if latest else "shows no public launch"
    print(
        f"::error::the upload reported success but no launch reached {slug}: it "
        f"{now} after {TIMEOUT_S}s (was {was}). The server accepted the report, "
        f"so this is not a reporter bug. Most likely QF_TOKEN belongs to a "
        f"different project than the badge reads: an upload is filed under the "
        f"token's project, whatever slug the command names. If the token is the "
        f"right one, the upload was accepted without being added to the public "
        f"report."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
