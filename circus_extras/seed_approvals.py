"""Reconcile existing open PRs when installing a stock Circus worker policy."""

from argparse import ArgumentParser
from pathlib import Path
import json
import subprocess

from .github import GitHub
from .github_webhook import ApprovalStore, repository_slug


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--policy-file", type=Path, required=True)
    parser.add_argument("--author-file", type=Path)
    parser.add_argument("--github-token-file", type=Path, required=True)
    parser.add_argument("--database", default="circus")
    parser.add_argument("--psql", default="psql")
    args = parser.parse_args()
    if args.author_file is not None:
        github = GitHub(args.github_token_file)
        store = ApprovalStore(args.database, args.author_file, args.psql)
        for row in json.loads(args.policy_file.read_bytes()):
            if not (row["arm_pull_requests"] or row["kvm_pull_requests"]):
                continue
            repo = repository_slug(row["repository_url"])
            if repo is None:
                continue
            page = 1
            while True:
                pulls = github.request(repo, "pulls", state="open", per_page=100, page=page)
                for pull in pulls:
                    payload = {"action": "opened", "number": pull["number"], "pull_request": pull}
                    store.record(payload, repo, None)
                if len(pulls) < 100:
                    break
                page += 1

    subprocess.run(
        [args.psql, "-X", "--no-password", "--quiet", "--set", "ON_ERROR_STOP=1", "--dbname",
         args.database, "--command", """
           UPDATE public.builds SET required_features = required_features
           WHERE status = 'pending' AND system IN ('x86_64-linux', 'aarch64-linux')
         """],
        check=True,
    )


if __name__ == "__main__":
    main()
