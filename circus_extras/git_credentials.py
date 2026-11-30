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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--repository", action="append", required=True)
    parser.add_argument("action", choices=("get", "store", "erase"))
    args = parser.parse_args()
    if args.action != "get":
        return

    request = credential_request(sys.stdin)
    if request.get("protocol") != "https" or request.get("host") != "github.com":
        return
    allowed = {repository_path(repo) for repo in args.repository}
    if repository_path(request.get("path", "")) not in allowed:
        return

    try:
        token = args.token_file.read_text().strip()
    except (OSError, UnicodeError):
        return
    if token and token.isascii() and token.isprintable() and not any(c.isspace() for c in token):
        sys.stdout.write(f"username=x-access-token\npassword={token}\n\n")


if __name__ == "__main__":
    main()
