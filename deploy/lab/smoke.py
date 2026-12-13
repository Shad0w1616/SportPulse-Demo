"""Check the public contract of an isolated SportsPulse installation."""

import argparse
import json
import ssl
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, Request, build_opener


def check(origin, host, ca_file):
    opener = build_opener(
        HTTPSHandler(context=ssl.create_default_context(cafile=ca_file))
    )

    def read(path, expected=200):
        headers = {"Host": host} if host else {}
        try:
            request = Request(origin + path, headers=headers)
            with opener.open(request, timeout=15) as reply:
                status, body = reply.status, reply.read()
        except HTTPError as error:
            with error:
                status, body = error.code, b""
        if status != expected:
            raise ValueError(f"{path}: expected HTTP {expected}, got {status}")
        print(f"{status} {path}")
        return body

    ready = json.loads(read("/health/ready"))
    if ready.get("database") != "ok":
        raise ValueError("Readiness did not confirm the database")
    if b'id="navigation"' not in read("/"):
        raise ValueError("Home page is missing the dashboard navigation")
    read("/dashboard/assets/style.css")
    font = read("/dashboard/assets/pt-serif-cyrillic-700-normal.woff2")
    if not font.startswith(b"wOF2"):
        raise ValueError("Cyrillic stylesheet font is not WOFF2")
    data = json.loads(read("/dashboard/data"))
    if not data.get("catalog", {}).get("clubs") or data.get("observations") is not None:
        raise ValueError("Unexpected guest catalog response")
    if not isinstance(json.loads(read("/dashboard/news")).get("items"), list):
        raise TypeError("News endpoint did not return a list of items")
    read("/api/v1/me", 401 if urlsplit(origin).scheme == "https" else 403)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="e.g. http://127.0.0.1:8080 or an HTTPS Route")
    parser.add_argument("--host", help="override the HTTP Host for port forwarding")
    parser.add_argument("--ca-file", help="trust a local CA for HTTPS")
    args = parser.parse_args()
    origin = args.origin.rstrip("/")
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        parser.error("provide a complete HTTP(S) origin without a path or credentials")
    try:
        check(origin, args.host, args.ca_file)
    except (OSError, TypeError, ValueError) as error:
        parser.exit(1, f"Smoke check failed: {error}\n")


if __name__ == "__main__":
    main()
