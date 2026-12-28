"""Measure a warm base's igni: what it holds at ``ready``, and what binding costs.

``docs/CLOUD.md`` §9. Starts the backend in-process as a warm base does —
cloud profile, no producer — against a fake OpenAI-compatible model,
waits for ``ready``, then plays the node agent: writes the token, the
life's rows key (``IGNI_ROWS_KEY_FILE``: the cloud opens no producer
database without it) and ``producer.env``. Measures

* RSS at ``ready`` (what the warm snapshot holds),
* bind latency: ``producer.env`` renamed into place → igni bound,
* bind → first answered request (a client retrying through the refusals),
* the first turn (a user message → ``stream_end``),

and lists the modules imported after ``ready`` — what
:class:`~igni_cloud.guest.warm.WarmImports` should add.

    igni migrate --database-url postgresql://...   # once, for --pg
    python scripts/measure_warm_base.py --out r.json [--pg URL] [--no-warm]

Backend logs go to standard output (the cloud profile's); the summary
goes to standard error and, in full, to ``--out``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import click
from igni_cloud.guest import WarmImports
from igni_cloud.guest.binding import ProducerBinding
from websockets.asyncio.client import connect

from igni_core.backend.app import BackendApp
from igni_core.backend.logging_setup import configure_logging
from igni_core.backend.schemas_lifecycle import BackendLaunch
from igni_core.core.config.managed_policy import ManagedPolicySource

READY_TIMEOUT_S = 60.0
ANSWER_TIMEOUT_S = 60.0


class MeasurementTimeout(Exception):
    """A wait ran out; the message says which one and for how long."""


class FakeModel(BaseHTTPRequestHandler):
    """Answers every chat completion with a streamed "hi"."""

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        chunk = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "fake",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "hi"}, "finish_reason": None}
            ],
        }
        done = dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
        for c in (chunk, done):
            self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


class WarmBaseMeasurement:
    def __init__(
        self,
        *,
        database_url: str | None,
        warm: bool,
        ready_timeout: float = READY_TIMEOUT_S,
        answer_timeout: float = ANSWER_TIMEOUT_S,
    ) -> None:
        self.ready_timeout = ready_timeout
        self.answer_timeout = answer_timeout
        self.tmp = Path(tempfile.mkdtemp(prefix="warm-base-"))
        self.run_dir = self.tmp / "run"
        self.project = self.tmp / "project"
        self.run_dir.mkdir()
        self.project.mkdir()
        (self.tmp / "home").mkdir()
        self.database_url = database_url or f"sqlite:///{self.tmp / 'shared.db'}"
        self.warm = warm
        self.bound_at: float | None = None

    def prepare(self) -> None:
        os.environ.update(
            {
                "IGNI_PROFILE": "cloud",
                "IGNI_RUN_DIR": str(self.run_dir),
                "HOME": str(self.tmp / "home"),
            }
        )
        for name in ("IGNI_DATABASE_URL", "IGNI_ACCESS_TOKEN_FILE", "IGNI_ACCESS_TOKEN"):
            os.environ.pop(name, None)
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        managed = self.tmp / "managed-settings.yaml"
        managed.write_text(
            json.dumps(
                {
                    "models": {
                        "default": "fake",
                        "registry": {
                            "fake": {
                                "provider": "openai_like",
                                "model_id": "fake",
                                "url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                                "api_key": "x",
                                "context_window": 32000,
                            }
                        },
                    }
                }
            )
        )
        ManagedPolicySource.platform_path = staticmethod(lambda: managed)  # type: ignore[method-assign]
        if not self.warm:
            WarmImports.run = lambda self: None  # type: ignore[method-assign]
        measurement = self
        bind = ProducerBinding.bind

        async def timed_bind(binding: ProducerBinding, transport: Any = None) -> Any:
            env = await bind(binding, transport)
            measurement.bound_at = time.perf_counter()
            return env

        ProducerBinding.bind = timed_bind  # type: ignore[method-assign]

    @staticmethod
    def rss_mb() -> float:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])
        return round(int(out.strip()) / 1024, 1)

    def rows_key(self) -> Path:
        """The life's rows key, as Fleet hands it over: 128 hex digits and a newline, 0600."""
        path = self.run_dir / "rows.key"
        path.write_text(os.urandom(64).hex() + "\n")
        path.chmod(0o600)
        return path

    @staticmethod
    def token() -> str:
        def part(value: bytes) -> str:
            return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

        claims = {"sub": "u-ada", "org": "org-acme", "exp": int(time.time()) + 3600}
        return f"{part(b'{}')}.{part(json.dumps(claims).encode())}.sig"

    async def run(self) -> dict[str, Any]:
        app = BackendApp(BackendLaunch(ws_port=0, project_dir=self.project))
        started = time.perf_counter()
        task = asyncio.create_task(app.run())
        while not (self.run_dir / "ready").exists():
            if time.perf_counter() - started > self.ready_timeout:
                raise MeasurementTimeout(
                    f"igni wrote no ready file in {self.run_dir} within {self.ready_timeout:g}s"
                    " (--ready-timeout)"
                )
            await asyncio.sleep(0.005)
        ready_at = time.perf_counter()
        rss_ready = self.rss_mb()
        modules_at_ready = set(sys.modules)
        # Listening, not serving yet: a warm base serves once it is bound.
        assert app.transport is not None
        port = app.transport.inner.port
        (self.run_dir / "token").write_text(self.token())
        rows_key = self.rows_key()
        (self.run_dir / "producer.env.tmp").write_text(
            f"IGNI_ACCESS_TOKEN_FILE={self.run_dir / 'token'}\nIGNI_ORG=org-acme\n"
            f"IGNI_PRODUCER=person:u-ada\nIGNI_PRODUCER_INCARNATION=m-1\n"
            f"IGNI_DATABASE_URL={self.database_url}\nIGNI_ROWS_KEY_FILE={rows_key}\n"
        )
        async with connect(f"ws://127.0.0.1:{port}", max_size=None) as window:
            await window.recv()  # welcome
            handed_at = time.perf_counter()
            os.replace(self.run_dir / "producer.env.tmp", self.run_dir / "producer.env")
            # An igni that stops once bound (its database would not open)
            # says why, rather than leaving the client to time out.
            answer = asyncio.ensure_future(self._first_answer(window, self.answer_timeout))
            await asyncio.wait({answer, task}, return_when=asyncio.FIRST_COMPLETED)
            if not answer.done():
                answer.cancel()
                task.result()
                raise MeasurementTimeout("igni stopped once bound, before it answered")
            answered_at = answer.result()
            sent_at = time.perf_counter()
            await window.send(json.dumps({"type": "user_message", "id": "u1", "text": "say hi"}))
            last = ""
            while last not in ("stream_end", "run_error"):
                last = json.loads(await asyncio.wait_for(window.recv(), timeout=60)).get("type")
            turn_done_at = time.perf_counter()
        imported_after = sorted(set(sys.modules) - modules_at_ready)
        app.request_shutdown()
        try:
            await asyncio.wait_for(task, timeout=10)
        except Exception:
            task.cancel()
        assert self.bound_at is not None
        return {
            "warm": self.warm,
            "database": self.database_url.split(":", 1)[0],
            "start_to_ready_s": round(ready_at - started, 3),
            "rss_at_ready_mb": rss_ready,
            "bind_latency_ms": round((self.bound_at - handed_at) * 1000, 1),
            "bind_to_first_answer_s": round(answered_at - handed_at, 3),
            "first_turn_s": round(turn_done_at - sent_at, 3),
            "rss_after_turn_mb": self.rss_mb(),
            "last_event": last,
            "imported_after_ready": imported_after,
        }

    @staticmethod
    async def _first_answer(window: Any, timeout: float = ANSWER_TIMEOUT_S) -> float:
        deadline = time.perf_counter() + timeout
        attempt = 0
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise MeasurementTimeout(
                    f"igni gave no answer without an error to get_status within {timeout:g}s"
                    f" ({attempt} attempts; --answer-timeout)"
                )
            attempt += 1
            request_id = f"r{attempt}"
            await window.send(
                json.dumps(
                    {"type": "rpc_request", "id": request_id, "method": "get_status", "args": {}}
                )
            )
            while True:
                try:
                    raw = await asyncio.wait_for(
                        window.recv(), timeout=max(deadline - time.perf_counter(), 0.001)
                    )
                except TimeoutError:
                    raise MeasurementTimeout(
                        f"igni did not reply to get_status within {timeout:g}s"
                        f" (attempt {attempt}; --answer-timeout)"
                    ) from None
                message = json.loads(raw)
                if message.get("id") == request_id:
                    break
            if not message.get("error"):
                return time.perf_counter()
            await asyncio.sleep(0.002)


@click.command()
@click.option("--out", "out", type=click.Path(path_type=Path), required=True)
@click.option("--pg", "database_url", default=None, help="A migrated PostgreSQL database URL.")
@click.option("--no-warm", is_flag=True, default=False, help="Skip WarmImports, for a baseline.")
@click.option(
    "--ready-timeout",
    default=READY_TIMEOUT_S,
    show_default=True,
    help="Seconds to wait for igni's ready file.",
)
@click.option(
    "--answer-timeout",
    default=ANSWER_TIMEOUT_S,
    show_default=True,
    help="Seconds to retry get_status for the first answer after binding.",
)
def main(
    out: Path,
    database_url: str | None,
    no_warm: bool,
    ready_timeout: float,
    answer_timeout: float,
) -> None:
    measurement = WarmBaseMeasurement(
        database_url=database_url,
        warm=not no_warm,
        ready_timeout=ready_timeout,
        answer_timeout=answer_timeout,
    )
    measurement.prepare()
    configure_logging(debug_flag=False)
    try:
        result = asyncio.run(measurement.run())
    except MeasurementTimeout as exc:
        print(f"error: {exc}", file=sys.stderr)
        os._exit(1)
    out.write_text(json.dumps(result, indent=1))
    summary = {k: v for k, v in result.items() if k != "imported_after_ready"}
    summary["imported_after_ready"] = len(result["imported_after_ready"])
    print(json.dumps(summary), file=sys.stderr)
    os._exit(0)


if __name__ == "__main__":
    main()
