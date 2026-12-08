#!/usr/bin/env python3
"""The web-search wrapper's rules, asserted without an instance, a cluster, or a model.

`bin/mc-search` is the only route from the pod to the public web, so its refusals are the boundary: an
unconfigured deployment must say so rather than guess a destination, a query over the cap must be refused
*before* anything leaves the pod, and a failed lookup must come back as a reason the agent can repeat instead
of a zero exit and an empty page. Each of those is a case below, run against a stub SearXNG on localhost -
the same shape `test-gate.py` uses for the kubectl shim: the real wrapper as a real process, and the network
stood in for by something that answers on our terms.

No dependencies, no network beyond 127.0.0.1, and safe in the gate step's bare image.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
SEARCH = HERE / "bin" / "mc-search"

FAILURES: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        FAILURES.append(what)


class Stub:
    """A SearXNG-shaped endpoint. The mode decides what it answers; every request is recorded."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.results_count = 12
        self.requests: list[str] = []
        outer = self
        suite = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence the access log; the suite prints its own lines
                pass

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's name
                suite.requests.append(self.path)
                if outer.mode == "hang":
                    time.sleep(30)  # the wrapper's own timeout must fire long before this ends
                    return
                if outer.mode == "503":
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"unavailable")
                    return
                if outer.mode == "html":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><body>not the JSON API</body></html>")
                    return
                if outer.mode == "no-results-key":
                    payload = {"query": "something else entirely"}
                elif outer.mode == "empty":
                    payload = {"results": []}
                elif outer.mode == "sparse":
                    payload = {"results": [{"title": ""}, {"content": "no url here"}]}
                else:
                    payload = {"results": [
                        {"title": f"Result {i}", "url": f"https://example.test/{i}", "content": "y" * 500}
                        for i in range(outer.results_count)
                    ]}
                if outer.mode == "proxy-urls":
                    # What the instance actually returns for engines behind its redirect proxy when its
                    # settings name no public base URL: a scheme, no host, and a token path.
                    payload["results"][0]["url"] = "http:///go/v1/AY9fTWAaLwkeaxd2"
                    payload["results"][1] = {"title": "Result 1", "url": "",
                                             "content": "second result, no link at all"}
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # The hang case leaves a request handler asleep in a thread; without this the suite would wait for it
        # at interpreter exit, which reads exactly like a slow test and is not one.
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run(args: list[str], env: dict | None = None, timeout: float = 30) -> tuple[int, str, str]:
    """The wrapper as a real process. The environment is built here, not inherited: a variable this suite did
    not set must not be able to configure the answer."""
    base = {"PATH": "/usr/bin:/bin", "HOME": str(HERE)}
    base.update(env or {})
    proc = subprocess.run([sys.executable, str(SEARCH), *args], capture_output=True, text=True,
                          env=base, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def main() -> int:
    stub = Stub()
    configured = {"MCBOT_SEARXNG_URL": stub.url}
    try:
        print("the lookup that works")
        code, out, err = run(["paper", "plugin", "1.21"], configured)
        check(code == 0, f"a successful lookup exits 0 (got {code}: {err.strip()[:120]})")
        check("8 search result(s)" in out, "the header reports how many results came back")
        numbered = sum(1 for line in out.splitlines() if line[:3].strip().rstrip(".").isdigit() and ". " in line)
        check(numbered == 8, f"twelve results were sent but eight were printed (got {numbered})")
        check("https://example.test/0" in out, "each result carries its link")
        check("..." in out, "an over-long snippet is truncated rather than pasted whole")
        check(all(len(line.split("   ", 1)[-1]) <= 303 for line in out.splitlines() if line.startswith("   y")),
              "no snippet line exceeds the cap by more than its ellipsis")
        sent = parse_qs(urlsplit(stub.requests[-1]).query)
        check(sent.get("q") == ["paper plugin 1.21"],
              f"the arguments became one query string (got {sent.get('q')})")
        check(sent.get("format") == ["json"], "the JSON API was asked for by name, not guessed from content")
        check("mc-search: lookup took" in err, "the wrapper says how long the lookup took, on stderr")

        print("an empty result list is an answer, not a failure")
        stub.mode = "empty"
        code, out, err = run(["nothing like this exists"], configured)
        check(code == 0 and "no results" in out, f"zero results exits 0 and says so (rc={code})")

        print("results that are missing fields still format")
        stub.mode = "sparse"
        code, out, err = run(["x"], configured)
        check(code == 0 and "(untitled)" in out, f"a titleless result degrades honestly (rc={code})")

        print("a link with no host is not a link")
        stub.mode = "proxy-urls"
        code, out, err = run(["x"], configured)
        check(code == 0, f"hostless result URLs do not fail the lookup (rc={code})")
        check("go/v1/" not in out and "http:///" not in out,
              "a redirect-proxy URL with no host is dropped rather than printed broken")
        check("Result 1" in out and "no link at all" in out,
              "the title and snippet of a linkless result still reach the model")
        check("https://example.test/2" in out, "results with a real host are unaffected")

        print("refusals, before anything leaves the pod")
        code, out, err = run(["x"], {})
        check(code == 1 and "MCBOT_SEARXNG_URL" in err and "docs/configuration.md" in err,
              f"an unconfigured deployment refuses and names the variable (rc={code})")
        before = len(stub.requests)
        code, out, err = run(["x"], {"MCBOT_SEARXNG_URL": ""})
        check(code == 1 and "MCBOT_SEARXNG_URL" in err, "an empty value refuses exactly like an unset one")
        for label, url, phrase in [("file scheme", "file:///etc/passwd", "scheme"),
                                   ("credentials", "http://user:pass@example.test/", "credentials"),
                                   ("no host", "https://", "host")]:
            code, out, err = run(["x"], {"MCBOT_SEARXNG_URL": url})
            check(code == 1 and phrase in err and "Traceback" not in err,
                  f"a {label} URL is refused by name (rc={code})")
        check(len(stub.requests) == before, "no refusal reached the network")
        code, out, err = run([], configured)
        check(code == 1 and "no query" in err, f"no query refuses (rc={code})")
        before = len(stub.requests)
        code, out, err = run(["z" * 600], configured)
        check(code == 1 and "500" in err, f"an over-cap query refuses and states the cap (rc={code})")
        check(len(stub.requests) == before, "an over-cap query was refused before it was sent")

        print("failures that name themselves")
        stub.mode = "503"
        code, out, err = run(["x"], configured)
        check(code == 2 and "HTTP 503" in err, f"an HTTP error exits 2 and quotes the status (rc={code})")
        stub.mode = "html"
        code, out, err = run(["x"], configured)
        check(code == 2 and "format=json" in err,
              f"a non-JSON answer suggests what is probably wrong (rc={code})")
        stub.mode = "no-results-key"
        code, out, err = run(["x"], configured)
        check(code == 2 and "results list" in err, f"a response without results is a failure (rc={code})")

        stub.mode = "hang"
        started = time.monotonic()
        code, out, err = run(["x"], {**configured, "MCBOT_SEARXNG_TIMEOUT": "0.5"})
        elapsed = time.monotonic() - started
        check(code == 2 and "within 0.5s" in err,
              f"a hung endpoint gives up on the configured budget and says which (rc={code})")
        check(elapsed < 5, f"the timeout fired rather than waiting on the stub ({elapsed:.1f}s)")

        print("a misconfigured knob is a refusal, not a traceback")
        for value, phrase in [("abc", "not a number"), ("0", "positive"), ("-3", "positive")]:
            code, out, err = run(["x"], {**configured, "MCBOT_SEARXNG_TIMEOUT": value})
            check(code == 1 and phrase in err and "Traceback" not in err,
                  f"MCBOT_SEARXNG_TIMEOUT={value!r} refuses cleanly (rc={code})")
    finally:
        stub.stop()

    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURE(S):")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("\nall search wrapper checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())