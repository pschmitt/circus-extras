"""Copy outputs that Circus serves only from its own store to Niks3.

After each build the queue-runner records the narinfo of the whole output
closure from the server's local store, and its upsert replaces a row that
pointed at S3 (an agent's presigned upload) with the local route
`nar/<hash>.nar?hash=<store hash>`. Circus serves that route only while the
path is valid in the server's store, so once the nix-gc timer or Circus's own
GC deletes it, the narinfo answers 404 and the output is gone for every
consumer; later evaluations reuse the build and never upload it again.

Each run reads the recently written local-route rows, keeps the paths still
valid here, holds them under temporary GC roots and pushes them to Niks3
(unpinned: they stay there until Niks3's GC, days after the last push), so
consumers can substitute them from the shared cache after this store dropped
them. Niks3 uploads only what the bucket lacks. Run it from a timer, as a
user that can read the Circus database.
"""

import argparse
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

LOG = logging.getLogger(__name__)
LOCAL_ROUTE = "nar/%?hash=%"


def local_route_paths(psql, database, hours):
    """Store paths whose narinfo row points at the local route, newest first."""
    query = (
        "select store_path from narinfo_cache "
        f"where url like '{LOCAL_ROUTE}' "
        f"and updated_at > now() - make_interval(hours => {int(hours)}) "
        "order by updated_at desc"
    )
    result = subprocess.run(
        [psql, "-X", "--no-password", "--quiet", "--tuples-only", "--no-align",
         "--set", "ON_ERROR_STOP=1", "--dbname", database, "--command", query],
        check=True, capture_output=True, text=True, timeout=300,
    )
    return [line for line in result.stdout.splitlines() if line.startswith("/nix/store/")]


def invalid_paths(paths, chunk=500):
    """The subset of paths that is not valid in the local store."""
    invalid = set()
    for start in range(0, len(paths), chunk):
        result = subprocess.run(
            ["nix-store", "--check-validity", "--print-invalid", *paths[start:start + chunk]],
            check=True, capture_output=True, text=True, timeout=300,
        )
        invalid.update(result.stdout.split())
    return invalid


def root_paths(paths, root_dir, chunk=500):
    """Hold paths under indirect GC roots (root_dir/r-<n>-<i>) while they upload.

    A path that vanished since the validity check only fails its chunk; the
    chunk's other paths are dropped from this run and retried on the next one.
    """
    held = []
    for number, start in enumerate(range(0, len(paths), chunk)):
        part = paths[start:start + chunk]
        result = subprocess.run(
            ["nix-store", "--realise", "--option", "substitute", "false",
             "--add-root", str(root_dir / f"r-{number}"), "--indirect", *part],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False, timeout=600,
        )
        if result.returncode == 0:
            held.extend(part)
        else:
            LOG.warning("could not root %d paths: %s", len(part), result.stderr.strip()[-300:])
    return held


def niks3_credentials(secrets_file, secret_name):
    entry = json.loads(Path(secrets_file).read_text())[secret_name]["data"]
    return entry["token"], entry["server_url"]


def push(niks3, paths, token, server_url, runtime_dir):
    with tempfile.NamedTemporaryFile(mode="w", dir=runtime_dir, prefix="niks3-", delete=True) as token_file:
        os.fchmod(token_file.fileno(), 0o600)
        token_file.write(token)
        token_file.flush()
        env = {**os.environ, "NIKS3_AUTH_TOKEN_FILE": token_file.name, "NIKS3_SERVER_URL": server_url}
        subprocess.run([niks3, "push", "--stdin"], input="\n".join(paths) + "\n", text=True,
                       check=True, env=env, timeout=6 * 3600)


def sync(args):
    rows = local_route_paths(args.psql, args.database, args.hours)
    invalid = invalid_paths(rows) if rows else set()
    valid = [path for path in dict.fromkeys(rows) if path not in invalid]
    LOG.info("%d local-route rows in the last %dh, %d still in the store", len(rows), args.hours, len(valid))
    if not valid:
        return 0
    root_dir = Path(tempfile.mkdtemp(prefix="roots-", dir=args.runtime_dir))
    try:
        held = root_paths(valid, root_dir)
        if held:
            token, server_url = niks3_credentials(args.secrets_file, args.secret_name)
            push(args.niks3, held, token, server_url, args.runtime_dir)
            LOG.info("pushed %d paths to Niks3", len(held))
    finally:
        shutil.rmtree(root_dir, ignore_errors=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", default="circus")
    parser.add_argument("--psql", default="psql")
    parser.add_argument("--niks3", default="niks3")
    parser.add_argument("--hours", type=int, default=30,
                        help="look at rows written this recently (longer than the GC interval)")
    parser.add_argument("--secrets-file", required=True, help="effects secrets JSON with the Niks3 entry")
    parser.add_argument("--secret-name", required=True, help="entry with data.token and data.server_url")
    parser.add_argument("--runtime-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return sync(args)


if __name__ == "__main__":
    raise SystemExit(main())
