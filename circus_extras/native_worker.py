"""Run a stock Circus agent on a bounded native CI worker."""

from argparse import ArgumentParser
from http import HTTPStatus
import json
import os
import re
import signal
import subprocess
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

from .api import NoRedirects
from .native_capacity import ARM_FEATURES, NATIVE_SLOTS, PREFIX


IDLE_SECONDS = 15 * 60
QUIET_SECONDS = 120
JOIN_SECONDS = 10 * 60


def jobs_at(opener, endpoint, name, token):
    request = Request(
        endpoint + "?" + urlencode({"name": name}),
        headers={"Authorization": "Bearer " + token},
    )
    try:
        with opener.open(request, timeout=10) as response:
            return int(json.load(response)["current_jobs"])
    except HTTPError as error:
        error.close()
        if error.code == HTTPStatus.NOT_FOUND:
            return None
        raise


def monitor(process, endpoint, name, token):
    opener = build_opener(NoRedirects())
    started = monotonic()
    idle = None
    while True:
        try:
            return process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        now = monotonic()
        try:
            jobs = jobs_at(opener, endpoint, name, token)
        except (OSError, URLError, ValueError, KeyError):
            idle = None
            continue
        if jobs is None:
            idle = None
            if now - started >= JOIN_SECONDS:
                print("Native worker did not register within ten minutes", flush=True)
                return 1
        elif jobs:
            idle = None
        elif idle is None:
            idle = now
        elif now - idle >= IDLE_SECONDS + QUIET_SECONDS:
            print("Native worker retired after its idle period", flush=True)
            return 0


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--runner-url", required=True)
    parser.add_argument("--status-url", required=True)
    parser.add_argument("--work-dir", required=True)
    args = parser.parse_args()
    status = urlsplit(args.status_url)
    runner = urlsplit(args.runner_url)
    if status.scheme != "https" or status.query or status.fragment or status.username or not status.hostname:
        parser.error("Expected a fixed HTTPS worker status endpoint")
    if runner.scheme != "circus+tls" or runner.query or runner.fragment or runner.username or not runner.hostname:
        parser.error("Expected a fixed TLS Circus worker endpoint")
    if not re.fullmatch(re.escape(PREFIX) + r"[0-9a-f]{12}", args.name):
        parser.error("Invalid native worker name")
    token = os.environ.get("CIRCUS_AGENT_JOIN_TOKEN")
    if not token:
        parser.error("Native worker registration token is unavailable")
    command = [
        args.agent, "--name", args.name, "--runner-url", args.runner_url, "--work-dir",
        args.work_dir, "--system", "aarch64-linux", "--max-jobs", str(NATIVE_SLOTS),
        "--mandatory-feature", "circus-extras-native-arm",
    ]
    for feature in ARM_FEATURES:
        command.extend(["--supported-feature", feature])
    with subprocess.Popen(command) as process:
        try:
            return monitor(process, args.status_url, args.name, token)
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    process.kill()


if __name__ == "__main__":
    raise SystemExit(main())
