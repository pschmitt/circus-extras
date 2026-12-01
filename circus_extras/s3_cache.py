"""Serve a private S3 Nix cache over HTTP for stock Circus's cache checks."""

from argparse import ArgumentParser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import shutil


CACHE_KEY = re.compile(
    r"nix-cache-info|[0-9a-z]{32}\.narinfo|nar/[0-9a-z]+\.nar(?:\.(?:zst|xz|bz2|gz|lz4|br))?"
    # Build logs niks3 uploads next to the outputs, read by the dashboard.
    r"|log/[0-9a-z]{32}-[A-Za-z0-9+._?=-]{1,200}\.drv"
)


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, client, bucket, client_error, **kwargs):
        self.client = client
        self.bucket = bucket
        self.client_error = client_error
        args[0].settimeout(30)
        super().__init__(*args, **kwargs)

    def do_HEAD(self):
        self.serve_object(head=True)

    def do_GET(self):
        self.serve_object(head=False)

    def serve_object(self, *, head):
        key = self.path.removeprefix("/")
        if not self.path.startswith("/") or not CACHE_KEY.fullmatch(key):
            self.send_error(404)
            return
        operation = self.client.head_object if head else self.client.get_object
        try:
            result = operation(Bucket=self.bucket, Key=key)
        except self.client_error as error:
            status = error.response["ResponseMetadata"]["HTTPStatusCode"]
            self.send_error(404 if status == 404 else 502)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(result["ContentLength"]))
        self.send_header("Content-Type", result.get("ContentType", "application/octet-stream"))
        self.end_headers()
        if not head:
            with result["Body"] as body:
                try:
                    shutil.copyfileobj(body, self.wfile, length=256 * 1024)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass

    def log_message(self, *_args):
        pass


def main():
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--endpoint-url", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--port", type=int, default=8905)
    args = parser.parse_args()
    client = boto3.Session(profile_name=args.profile, region_name=args.region).client(
        "s3", endpoint_url=args.endpoint_url,
        config=Config(s3={"addressing_style": "path"}, max_pool_connections=64,
                      connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 2}),
    )
    handler = partial(Handler, client=client, bucket=args.bucket, client_error=ClientError)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
