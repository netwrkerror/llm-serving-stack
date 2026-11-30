#!/usr/bin/env python3
"""
A backend that accepts the request and never answers it.

  python3 benchmark/stall_server.py --port 11436 [--stall-seconds 0]

This is the fault a first-byte budget is actually for, and it is the one the overload
case is not: the connection is established, the HTTP request is accepted, headers may
even come back, and then nothing. No error, no RST, no close. A connect timeout does not
fire, a read timeout fires only after the full `request_timeout`, and without a budget
the gateway's queue slot is held for that entire period.

Answers quickly on the endpoints used for health and model discovery, so the gateway
considers the backend up -- which is the point. A backend that fails its health check is
an easy case; one that is healthy and then silent is not.

Stalls on:
    POST /api/chat                  Ollama native
    POST /api/generate
    POST /v1/chat/completions       OpenAI-compatible

`--stall-seconds 0` means forever (until the client gives up or the process is killed).
Any positive value answers after that delay, which is how you build a backend that is
*slow* rather than *stalled* -- the distinction the overload measurement turns on.

Every stalled POST is timed from accept to close, and the interval is logged:

    closed #7 outcome=abandoned held_ms=1163.2 held=under

`held=under` / `held=over` is that interval against `--under-ms` (default 2000). The
token exists so a run can *assert* the timing, not merely that a close happened: a socket
the gateway held until `request_timeout`, or until the server was shut down at the end of
the run, closes exactly like one abandoned on time and is indistinguishable without it.

Only stalled POSTs are timed. Health checks and model listings are GETs and never enter
this accounting.
"""
import argparse
import json
import select
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STALL_PATHS = ("/api/chat", "/api/generate", "/v1/chat/completions")

STATE = {"stall_seconds": 0.0, "under_ms": 2000.0,
         "accepted": 0, "answered": 0, "abandoned": 0,
         "held_under": 0, "held_over": 0, "held_open_at_shutdown": 0, "held_ms": []}
LOCK = threading.Lock()
# Set on SIGTERM. A handler still parked on a stalled POST at that moment is holding a
# connection the gateway never closed -- which is a failure of the thing under test, not
# of its timing. It must be logged as itself.
SHUTDOWN = threading.Event()


def peer_gone(conn) -> bool:
    """True once the peer has closed its end of `conn`.

    Readable-with-zero-bytes is EOF. MSG_PEEK leaves anything that *is* there in the
    buffer, so this is safe to call in a loop.
    """
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return False
        return conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # one line per event, not per socket detail
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/tags"):
            self._json(200, {"models": [{"name": "stalled:latest", "model": "stalled:latest"}]})
        elif self.path.startswith("/v1/models"):
            self._json(200, {"object": "list", "data": [{"id": "stalled:latest"}]})
        elif self.path.startswith("/stats"):
            with LOCK:
                self._json(200, dict(STATE))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            try:
                self.rfile.read(length)
            except Exception:
                pass

        if not any(self.path.startswith(p) for p in STALL_PATHS):
            self._json(404, {"error": "not found"})
            return

        with LOCK:
            STATE["accepted"] += 1
            n = STATE["accepted"]
        stall = STATE["stall_seconds"]
        accepted_at = time.monotonic()
        print(f"  accepted #{n} on {self.path} — "
              f"{'stalling forever' if stall <= 0 else f'answering in {stall}s'}",
              flush=True)

        # No response is sent. The socket stays open and idle, which is exactly the
        # failure being simulated: the client cannot distinguish this from a backend
        # that is about to answer.
        deadline = None if stall <= 0 else time.monotonic() + stall
        try:
            while deadline is None or time.monotonic() < deadline:
                time.sleep(0.05)
                if SHUTDOWN.is_set():
                    # Still open when the server was asked to stop: the peer never went
                    # away. Logged as outcome=shutdown and given no under/over token, so
                    # a run fails on "the gateway never closed this" rather than on
                    # "the close was late".
                    self._record(n, "shutdown", accepted_at)
                    return
                # Detect the peer hanging up, so the log is direct evidence that the
                # budget actually closed the connection rather than merely stopping
                # reading from it.
                #
                # The obvious check -- self.rfile.closed / self.wfile.closed -- does not
                # work: those describe *our* file objects, not the socket, and never flip
                # when the peer disappears without writing. The first version of this
                # file used them and logged zero abandons across 106 requests that were
                # certainly abandoned.
                #
                # A closed peer makes the socket readable with nothing to read. The
                # request body has already been consumed, so readability now means either
                # EOF (peer closed) or pipelined data we do not expect.
                if peer_gone(self.connection):
                    raise BrokenPipeError
            self._json(200, {"model": "stalled:latest", "done": True,
                             "message": {"role": "assistant", "content": "late"}})
            with LOCK:
                STATE["answered"] += 1
            self._record(n, "answered", accepted_at)
        except (BrokenPipeError, ConnectionResetError, OSError):
            with LOCK:
                STATE["abandoned"] += 1
            print(f"  client abandoned #{n} — the budget fired", flush=True)
            self._record(n, "abandoned", accepted_at)

    def _record(self, n: int, outcome: str, accepted_at: float) -> None:
        """Log how long this stalled POST was held, and which side of --under-ms it fell.

        The bucket is what an expectation can assert. Without it a run can only show
        that connections closed, which a shutdown would also produce.
        """
        held_ms = (time.monotonic() - accepted_at) * 1000
        if outcome == "shutdown":
            # Deliberately no under/over token: this connection has no interval to
            # judge, because nothing on the other end ever ended it.
            with LOCK:
                STATE["held_open_at_shutdown"] += 1
                STATE["held_ms"].append(round(held_ms, 1))
            print(f"  closed #{n} outcome=shutdown held_ms={held_ms:.1f} "
                  f"held=n/a — the gateway never closed this one", flush=True)
            return
        under = held_ms < STATE["under_ms"]
        with LOCK:
            STATE["held_under" if under else "held_over"] += 1
            STATE["held_ms"].append(round(held_ms, 1))
        print(f"  closed #{n} outcome={outcome} held_ms={held_ms:.1f} "
              f"held={'under' if under else 'over'}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=11436)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--stall-seconds", type=float, default=0.0,
                    help="0 = never answer. A positive value makes it slow, not stalled.")
    ap.add_argument("--under-ms", type=float, default=2000.0,
                    help="held_ms below this logs held=under, at or above logs "
                         "held=over. The threshold an arm asserts against.")
    args = ap.parse_args()

    STATE["stall_seconds"] = args.stall_seconds
    STATE["under_ms"] = args.under_ms
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"stall server on {args.host}:{args.port} | "
          f"stall_seconds={args.stall_seconds} | under_ms={args.under_ms} | "
          f"stalls on {', '.join(STALL_PATHS)}", flush=True)
    def on_term(_sig, _frame):
        # Let parked handlers notice and log themselves before the process goes away.
        SHUTDOWN.set()
        time.sleep(0.4)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        SHUTDOWN.set()
        time.sleep(0.4)
    finally:
        with LOCK:
            held = STATE["held_ms"]
            summary = ""
            if held:
                ordered = sorted(held)
                summary = (f" | held_ms p50={ordered[len(ordered)//2]} "
                           f"min={ordered[0]} max={ordered[-1]}")
            print(f"stall server stopping | accepted={STATE['accepted']} "
                  f"answered={STATE['answered']} abandoned={STATE['abandoned']} "
                  f"held_under={STATE['held_under']} held_over={STATE['held_over']} "
                  f"open_at_shutdown={STATE['held_open_at_shutdown']}"
                  f"{summary}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
