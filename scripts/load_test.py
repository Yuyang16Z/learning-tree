"""Concurrency load test against a real uvicorn server with the offline demo model.

Run from the repository root:

    uv run python scripts/load_test.py                       # 10, 50 and 100 concurrent learners
    uv run python scripts/load_test.py --concurrency 25 --asks 4

The server runs in its own process on a temporary database and a random loopback
port. The demo model streams a fixed answer; `--chunk-delay-ms` paces its chunks like a
real model's tokens (default 20 ms per 4-character chunk, so an answer streams for a
few seconds and many streams overlap). Each learner owns a topic and asks follow-up
questions one after another; a separate reader opens topics and threads the whole
time, as other windows would. No model API is called and no personal data is read.

What it measures: time to first streamed token (TTFT) and full answer time as the
client sees them, read latency while answers stream, failed requests, and the server
process's threads and resident memory at the end. It is one process on one machine,
not a capacity claim for a deployment; LearningTree is a local, single-user app.
"""

import argparse
import asyncio
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def _cpu_seconds(pid: int) -> float:
    """User plus system CPU time of the server process so far (Linux /proc only)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return float("nan")


def _proc_status(pid: int) -> dict:
    """Threads and resident memory of the server process (Linux /proc only)."""
    status = {}
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("Threads", "VmRSS", "VmHWM"):
                status[key] = value.strip()
    except OSError:
        pass
    return status


SERVER = """
import os, sys, time
sys.path.insert(0, {root!r})
import uvicorn
import app.llm as llm
delay = float(os.environ["LOAD_CHUNK_DELAY_MS"]) / 1000
answer = llm.MOCK_ANSWER * int(os.environ["LOAD_ANSWER_REPEAT"])
original = llm._chunks
def paced(text, n=4):
    # Only the demo answer is paced and lengthened; other mock text is unchanged.
    if text == llm.MOCK_ANSWER:
        text = answer
    for chunk in original(text, n):
        if delay:
            time.sleep(delay)
        yield chunk
llm._chunks = paced
from app.main import app
uvicorn.run(app, host="127.0.0.1", port=int(os.environ["LOAD_PORT"]), log_level="warning")
"""


class Server:
    def __init__(self, chunk_delay_ms: float, answer_repeat: int) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="learning-tree-load-"))
        self.port = _free_port()
        env = {
            **os.environ,
            "DATABASE_URL": f"sqlite:///{self.dir / 'load.db'}",
            "DEFAULT_API_KEY": "mock",
            "DEFAULT_LABEL": "Demo (offline)",
            "DEFAULT_BASE_URL": "https://mock.invalid/v1",
            "DEFAULT_LLM_MODEL": "mock",
            "TAVILY_API_KEY": "",
            "MEMORY_RETRIEVAL_MODE": "lexical",
            "ACCESS_TOKEN_FILE": str(self.dir / "phone-access-token"),
            "LOAD_PORT": str(self.port),
            "LOAD_CHUNK_DELAY_MS": str(chunk_delay_ms),
            "LOAD_ANSWER_REPEAT": str(answer_repeat),
        }
        script = self.dir / "server.py"
        script.write_text(SERVER.format(root=str(ROOT)))
        self.process = subprocess.Popen([sys.executable, str(script)], cwd=self.dir, env=env)
        self.base = f"http://127.0.0.1:{self.port}"

    def wait_ready(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base}/trees", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise RuntimeError("server did not start")

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=15)


async def _ask(client: httpx.AsyncClient, node_id: int, question: str) -> dict:
    """POST one question and read its SSE stream to the end."""
    started = time.perf_counter()
    first = None
    result: dict = {"ok": False}
    body = {"question": question, "request_id": uuid.uuid4().hex}
    try:
        async with client.stream("POST", f"/nodes/{node_id}/ask", json=body) as response:
            if response.status_code != 200:
                await response.aread()
                result["error"] = f"HTTP {response.status_code} {response.text[:160]}"
                return result
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                if "delta" in event and first is None:
                    first = time.perf_counter()
                if event.get("done"):
                    result.update(ok=True, node_id=event["node_id"])
                elif "error" in event:
                    result["error"] = event["error"]
    except httpx.HTTPError as exc:
        result["error"] = type(exc).__name__
    ended = time.perf_counter()
    if first is not None:
        result["ttft_ms"] = (first - started) * 1000
    result["total_ms"] = (ended - started) * 1000
    return result


async def _learner(client, index: int, asks: int, results: list) -> None:
    response = await client.post("/trees", json={"title": f"learner {index}"})
    response.raise_for_status()
    node_id = response.json()["root_node_id"]
    for turn in range(asks):
        outcome = await _ask(client, node_id, f"learner {index} question {turn}")
        results.append(outcome)
        if outcome.get("ok"):
            node_id = outcome["node_id"]  # Follow up on the answer just given.


async def _reader(client, stop: asyncio.Event, latencies: list, errors: list) -> None:
    """Another window: list topics, open one and read a thread, about 20 reads/s."""
    response = await client.post("/trees", json={"title": "reader"})
    response.raise_for_status()
    tree = response.json()
    answered = await _ask(client, tree["root_node_id"], "reader question")
    leaf = answered.get("node_id", tree["root_node_id"])
    paths = ("/trees", f"/trees/{tree['id']}", f"/nodes/{leaf}/thread")
    while not stop.is_set():
        for path in paths:
            started = time.perf_counter()
            try:
                response = await client.get(path)
                if response.status_code != 200:
                    errors.append(f"{path} HTTP {response.status_code}")
            except httpx.HTTPError as exc:
                errors.append(f"{path} {type(exc).__name__}")
            latencies.append((time.perf_counter() - started) * 1000)
        await asyncio.sleep(0.15)


async def _sample_threads(pid: int, stop: asyncio.Event, peak: list) -> None:
    while not stop.is_set():
        threads = _proc_status(pid).get("Threads")
        if threads and threads.isdigit():
            peak[0] = max(peak[0], int(threads))
        await asyncio.sleep(0.1)


async def _run_level(base: str, pid: int, concurrency: int, asks: int) -> dict:
    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency)
    timeout = httpx.Timeout(120.0)
    async with httpx.AsyncClient(base_url=base, limits=limits, timeout=timeout) as client:
        results: list[dict] = []
        reads: list[float] = []
        read_errors: list[str] = []
        stop = asyncio.Event()
        reader = asyncio.create_task(_reader(client, stop, reads, read_errors))
        peak_threads = [0]
        sampler = asyncio.create_task(_sample_threads(pid, stop, peak_threads))
        started = time.perf_counter()
        cpu_before = _cpu_seconds(pid)
        await asyncio.gather(*(_learner(client, i, asks, results) for i in range(concurrency)))
        wall = time.perf_counter() - started
        cpu = _cpu_seconds(pid) - cpu_before
        stop.set()
        await reader
        await sampler
    ok = [r for r in results if r.get("ok")]
    ttft = [r["ttft_ms"] for r in ok if "ttft_ms" in r]
    total = [r["total_ms"] for r in ok]
    errors = [r.get("error", "no done event") for r in results if not r.get("ok")]
    return {
        "concurrency": concurrency,
        "answers": len(results),
        "ok": len(ok),
        "errors": errors + read_errors,
        "wall_s": wall,
        "answers_per_s": len(ok) / wall if wall else 0.0,
        "ttft_p50": statistics.median(ttft) if ttft else float("nan"),
        "ttft_p95": _percentile(ttft, 0.95),
        "ttft_p99": _percentile(ttft, 0.99),
        "total_p50": statistics.median(total) if total else float("nan"),
        "total_p95": _percentile(total, 0.95),
        "read_p50": statistics.median(reads) if reads else float("nan"),
        "read_p95": _percentile(reads, 0.95),
        "reads": len(reads),
        "peak_threads": peak_threads[0],
        "cpu_percent": 100 * cpu / wall if wall else float("nan"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--concurrency", type=int, nargs="+", default=[10, 50, 100])
    parser.add_argument("--asks", type=int, default=5, help="questions per learner")
    parser.add_argument("--chunk-delay-ms", type=float, default=20.0)
    parser.add_argument(
        "--answer-repeat", type=int, default=6, help="demo answer length multiplier"
    )
    args = parser.parse_args()
    print(
        f"machine: {platform.platform()} | python {platform.python_version()} | {os.cpu_count()} CPUs"
    )
    print(
        f"demo model: {args.chunk_delay_ms:g} ms per chunk, answer x{args.answer_repeat}; "
        f"{args.asks} follow-up questions per learner; one reader at about 20 reads/s"
    )
    for level in args.concurrency:
        server = Server(args.chunk_delay_ms, args.answer_repeat)  # A fresh database per level.
        try:
            server.wait_ready()
            report = asyncio.run(_run_level(server.base, server.process.pid, level, args.asks))
            proc = _proc_status(server.process.pid)
        finally:
            server.stop()
        print(
            f"\n{level} concurrent learners: {report['ok']}/{report['answers']} answers complete, "
            f"{len(report['errors'])} failed requests, {report['answers_per_s']:.1f} answers/s "
            f"over {report['wall_s']:.1f} s"
        )
        print(
            f"  TTFT p50 {report['ttft_p50']:.0f} ms | p95 {report['ttft_p95']:.0f} ms | "
            f"p99 {report['ttft_p99']:.0f} ms; full answer p50 {report['total_p50']:.0f} ms | "
            f"p95 {report['total_p95']:.0f} ms"
        )
        print(
            f"  reads during load ({report['reads']}): p50 {report['read_p50']:.1f} ms | "
            f"p95 {report['read_p95']:.1f} ms"
        )
        if proc:
            print(
                f"  server: {report['cpu_percent']:.0f}% CPU (100% = one core), "
                f"peak {report['peak_threads']} threads, peak RSS {proc.get('VmHWM')}"
            )
        for error in sorted(set(report["errors"]))[:5]:
            print(f"  error: {error}")


if __name__ == "__main__":
    main()
