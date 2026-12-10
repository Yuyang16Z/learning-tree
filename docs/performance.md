# Performance measurements

Three scripts measure latency, data volume and concurrency on temporary databases with no personal data. The [scale and load results](#scale-and-load-2026-12-10) come first; the earlier [topic load and stream relay results](#topic-load-and-stream-relay-2026-10-07) follow.

## Scale and load (2026-12-10)

```bash
uv run python scripts/benchmark_scale.py depth     # thread and ask path at depth 50, 200, 500
uv run python scripts/benchmark_scale.py volume    # 50 topics x 2,000 nodes, 20,000 facts
uv run python scripts/load_test.py --concurrency 10 50 100 --asks 3
```

- **Depth**: one topic holding a single chain of follow-ups 50, 200 and 500 nodes deep, two messages per node. `GET /nodes/{id}/thread` on the deepest node through the ASGI test client, and the path that every new question builds for its context (`get_ancestors`). 3 warm-up runs, then 30 timed runs; the script also counts SELECT statements for one run.
- **Volume**: 50 topics of 2,000 nodes each (100,000 nodes, 200,000 messages, 20,000 memory facts; a 595 MB database), bulk-seeded from a 5,000-word vocabulary with Zipf-like word frequencies. It times the topic list, one 2,000-node topic, topic search (4 queries a run), and memory recall for the current path only and across all topics.
- **Load**: a real `uvicorn` server in a subprocess on a temporary database, driven over HTTP by `httpx`. The model is the built-in demo model, paced at 20 ms per streamed chunk so that answers stay open about 1.8 s like a real stream. Each simulated learner creates a topic and asks 3 follow-ups in a row, each one as soon as the previous answer ends; one reader keeps loading the topic list, a topic and a thread about 20 times a second. TTFT is the time from sending a question to its first streamed token. Server CPU and peak RSS come from `/proc`.

### Results

Cloud Linux VM, 4 vCPUs, Python 3.11.18. The old code (`46cffe0`) and this branch were run on the same machine, alternating; ranges are across runs (3 runs for depth, 2 for volume and load).

| Measurement | Before (`46cffe0`) | After | Change |
|---|---|---|---|
| Thread load at depth 500, median | 222.0–242.0 ms | 39.5–42.2 ms | about 5.6× faster |
| SELECTs per thread load at depth 500 | 1,000 | 5 | constant in depth |
| Ask context path at depth 500, median | 206.7–212.8 ms | 20.0–20.5 ms | about 10× faster |
| Memory recall across all topics, 20,000 facts, median | 1,162.9–1,211.5 ms | 225.1–256.5 ms | about 4.7× faster |
| 10 concurrent learners, answers complete | 29/30 (one 409) | 30/30 | |
| 50 concurrent learners, answers complete | 8/150 | 150/150 | |
| 50 learners, TTFT p50 / p95 | 595–674 ms / 90.7 s | 275–307 ms / 408–451 ms | |
| 50 learners, answers per second | 0.1 | 17.2–17.9 | |
| 100 concurrent learners, answers complete | did not finish in 20 min | 300/300 | |
| 100 learners, TTFT p50 / p95 | | 786–794 ms / 1,060–1,254 ms | |
| 100 learners, answers per second | | 19.3–20.2 | |

At the volume above, the topic list (3.6–4.3 ms median), a 2,000-node topic (60.3–72.6 ms), topic search (about 115 ms for 4 queries) and recall on the current path (3.7–4.4 ms) were the same before and after.

### What changed

- **Ancestor path.** Opening a thread, and building the context for every new question, walked up the tree one `SELECT` per ancestor. One recursive CTE now returns the whole path, with a guard against cycles and against parents in another topic, and the path's messages come in one chunked `IN` query. `tests/test_path_queries.py` keeps the query count constant from depth 2 to 400.
- **Connection pool.** Under 50 concurrent learners every request failed after 30 s. Sync endpoints run in Starlette's 40-thread pool, and FastAPI closes a request's database session only after the response, in that same pool. SQLAlchemy's default pool allows 15 connections, so the threads holding them waited for pool threads to close them, while every pool thread waited for a connection (a deadlock that only the 30 s pool timeout ended). A streaming answer also kept its request's connection for the whole stream. Now the streaming endpoints close their session before they stream, and a file database's pool never makes a session wait: it keeps 20 connections and opens more when needed (`tests/test_db_pool.py`, `test_streaming_ask_returns_its_database_connection`).
- **Busy check.** A follow-up sent the moment an answer ended was rejected with 409 "this node is generating", because a finished answer stays registered until its worker thread removes it. Only an answer that is still running counts as busy now (`test_follow_up_right_after_answer_is_not_rejected_as_busy`).
- **Recall across topics.** BM25 tokenized every candidate fact again for each question and counted document frequency over every token. Token counts are now cached per fact text (bounded LRU, 32,768 entries), document frequency loops over the query's terms only, and the candidate queries load three columns instead of whole ORM rows.
- **Write cost.** Each streaming answer saves a checkpoint twice a second. In WAL mode the database now uses `synchronous=NORMAL`, which skips one `fsync` per commit; a power cut can lose the last commits but cannot corrupt the file.

### Limits

- One server process on a 4-vCPU VM, with a demo model instead of real model calls. A real model adds its own latency before the first token, so these TTFT numbers measure the server's share only.
- Throughput stops at about 20 answers a second because the process saturates one CPU core (105–107% CPU at 100 learners): Python threads share one interpreter lock. More throughput would need several processes, and SQLite allows one writer at a time across them.
- LearningTree is a local app for one person; the load test shows how it behaves under many concurrent streams, not how many users it can serve in production.
- The data is synthetic. Real notes have other word frequencies, which change recall and search times.

## Topic load and stream relay (2026-10-07)

`scripts/benchmark.py` measures two paths:

```bash
uv run python scripts/benchmark.py
```

- **Topic load**: `GET /trees/{id}` for a topic with 2,000 nodes and 4,000 messages, where one question in ten carries a 150 KB image. Three warm-up requests, then 20 timed requests through the ASGI test client; the script also counts SELECT statements for one request.
- **Stream relay**: one viewer follows an answer while a worker thread emits 300 events at random 1–20 ms intervals. Latency is the time from `emit` to the viewer handling the event. Before the events start, the viewer waits 2 s with nothing to send, and the script counts how often it reads the log.

### Results

Apple M3, macOS 27, Python 3.11.15. Each commit was run three times on the same machine; the table shows the median of the three runs (the range is in brackets).

| Measurement | Before (`e4cdb0c`) | After | Change |
|---|---|---|---|
| Topic load, median | 243.9 ms [234.3–246.4] | 22.1 ms [21.6–22.3] | about 11× faster |
| Topic load, p95 | 277.5 ms [275.7–328.5] | 58.2 ms [55.2–60.3] | |
| SELECT statements per topic load | 2,002 | 3 | constant in topic size |
| Stream relay, mean latency | 12.98 ms [12.92–13.52] | 0.69 ms [0.19–0.72] | |
| Stream relay, p95 latency | 25.51 ms [25.03–26.17] | 1.87 ms [0.50–2.10] | |
| Idle viewer log reads | 37.5 /s [36.0–37.5] | 1.5 /s | |

### What changed

- **Topic load.** The listing only needs to know whether each node has a message, but it ran one query per node and loaded every message body, including image data URLs. It now finds answered nodes with one grouped query, and the topic list finds every root node with one grouped query. `tests/test_tree_listing_queries.py` keeps the query count constant as topics grow.
- **Stream relay.** Each viewer polled the event log every 25 ms. A viewer now waits on an `asyncio.Event` that the producer thread sets through `call_soon_threadsafe` whenever it appends an event, stops, finishes or the node is deleted. A 1 s re-check only guards against a missed wake-up. `tests/test_stream_wakeup.py` raises that re-check to 30 s, so its streams can finish quickly only through wake-ups.

### Limits

These are single-machine, in-process numbers through the ASGI test client, not load tests: no network, no concurrent users, and the mock database is synthetic. Compare commits on the same machine rather than reading the absolute values as server capacity.
