"""GitHub API client using the current installation token for every request."""

import json
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .api import NoRedirects


class GitHub:
    def __init__(self, token_file, api_version="2022-11-28"):
        self.token_file = token_file
        self.api_version = api_version
        self.opener = build_opener(NoRedirects())

    def raw(self, repo, path, limit):
        """A file of the default branch, as bytes; None when it is larger than limit."""
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Accept": "application/vnd.github.raw", "X-GitHub-Api-Version": self.api_version,
                   "User-Agent": "circus-extras"}
        if self.token_file is not None:
            headers["Authorization"] = "Bearer " + self.token_file.read_text().strip()
        with self.opener.open(Request(url, None, headers), timeout=15) as response:
            body = response.read(limit + 1)
            return body if len(body) <= limit else None

    def request(self, repo, path, method="GET", body=None, **query):
        url = f"https://api.github.com/repos/{repo}/{path}"
        if query:
            url += "?" + urlencode(query)
        headers = {
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": self.api_version,
            "User-Agent": "circus-extras",
        }
        if self.token_file is not None:
            headers["Authorization"] = "Bearer " + self.token_file.read_text().strip()
        data = json.dumps(body).encode() if body is not None else None
        with self.opener.open(Request(url, data, headers, method=method), timeout=15) as response:
            body = response.read()
            return json.loads(body) if body else None
