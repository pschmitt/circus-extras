"""Serve rotating GitHub App credentials using the Git credential protocol."""

import argparse
from pathlib import Path
import sys


def credential_request(stream):
    fields = {}
    for line in stream:
        line = line.rstrip("\n")
        if not line:
            break
        key, separator, value = line.partition("=")
        if separator and key in {"protocol", "host", "path"}:
            if key in fields or "\r" in value or "\0" in value:
                return {}
            fields[key] = value
    return fields


def repository_path(path):
    return path.removesuffix(".git").casefold()


def nix_access_token(config_file, repository):
    prefix = f"github.com/{repository}"
    for line in config_file.read_text().splitlines():
        key, _, value = line.partition("=")
        if key.strip() != "extra-access-tokens":
            continue
        for entry in value.split():
            scope, _, token = entry.partition("=")
            if scope.casefold() == prefix:
                return token
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    credentials = parser.add_mutually_exclusive_group(required=True)
    credentials.add_argument("--token-file", type=Path)
    credentials.add_argument("--nix-config-file", type=Path)
    parser.add_argument("--repository", action="append", required=True)
    parser.add_argument("action", choices=("get", "store", "erase"))
    args = parser.parse_args()
    if args.action != "get":
        return

    request = credential_request(sys.stdin)
    if request.get("protocol") != "https" or request.get("host") != "github.com":
        return
    allowed = {repository_path(repo) for repo in args.repository}
    repository = repository_path(request.get("path", ""))
    if repository not in allowed:
        return

    try:
        if args.token_file is not None:
            token = args.token_file.read_text().strip()
        else:
            token = nix_access_token(args.nix_config_file, repository)
    except (OSError, UnicodeError):
        return
    if token and token.isascii() and token.isprintable() and not any(c.isspace() for c in token):
        sys.stdout.write(f"username=x-access-token\npassword={token}\n\n")


if __name__ == "__main__":
    main()
