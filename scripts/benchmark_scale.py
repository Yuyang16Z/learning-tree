"""Scale benchmarks: conversation depth and data volume, on a synthetic database.

Run from the repository root:

    uv run python scripts/benchmark_scale.py depth     # thread/context load vs. conversation depth
    uv run python scripts/benchmark_scale.py volume    # 100k nodes, 200k messages, 20k facts

Each run uses a new temporary database and touches no personal data or model API.
Results depend on the machine; compare commits on the same machine.
"""

import argparse
import os
import platform
import random
import sqlite3
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = Path(tempfile.mkdtemp(prefix="learning-tree-scale-"))
_DB = _TMP / "scale.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
os.environ["DEFAULT_API_KEY"] = ""
os.environ["MEMORY_RETRIEVAL_MODE"] = "lexical"
# Starlette's TestClient sends "Host: testserver", which the host guard rejects by
# default; it is not a loopback name either, so turn the phone-access check off too.
os.environ.setdefault("ALLOWED_HOSTS", "testserver")
os.environ.setdefault("ACCESS_TOKEN_MODE", "off")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlmodel import Session  # noqa: E402

import app.db as database  # noqa: E402
from app.main import app  # noqa: E402
from app.retrieval import RetrievalConfig, retrieve_memory  # noqa: E402
from app.service import get_ancestors  # noqa: E402

RUNS = 30
WARMUP = 3
# Mixed Chinese/English vocabulary so FTS and BM25 see realistic, overlapping terms.
VOCAB = (
    "gradient descent learning rate overfitting regularization tensor kernel cache "
    "latency throughput index transaction lock replica shard queue backpressure "
    "梯度 下降 学习率 过拟合 正则化 张量 缓存 延迟 吞吐 索引 事务 锁 副本 分片 队列"
).split()


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def _make_lexicon() -> tuple[list[str], list[float]]:
    """About 5,000 words with Zipf-like frequencies, as in natural text.

    The topic words sit in the middle of the frequency range, so a query term matches a
    realistic share of rows instead of nearly every row (the worst case for full-text
    search and keyword ranking)."""
    rng = random.Random(1)
    syllables = ["ka", "lo", "mi", "ren", "sha", "tu", "vey", "zo", "an", "el", "qi", "xu"]
    synthetic = list(
        dict.fromkeys(
            "".join(rng.choice(syllables) for _ in range(rng.randint(2, 4))) for _ in range(6000)
        )
    )[:5000]
    words = synthetic[:60] + VOCAB + synthetic[60:]
    weights = [1 / (rank + 1) for rank in range(len(words))]
    return words, weights


_WORDS, _WEIGHTS = _make_lexicon()


def _text(rng: random.Random, words: int) -> str:
    return " ".join(rng.choices(_WORDS, _WEIGHTS, k=words))


def _timed(call, runs: int = RUNS) -> dict:
    for _ in range(WARMUP):
        call()
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        call()
        timings.append((time.perf_counter() - started) * 1000)
    return {"median_ms": statistics.median(timings), "p95_ms": _percentile(timings, 0.95)}


def _count_selects(call) -> int:
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        call()
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    return sum(1 for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH")))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(sep=" ")


class Seeder:
    """Bulk rows through the stdlib driver: the ORM would dominate seeding time.

    FTS triggers installed by init_db still fire, so the search index is real."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(_DB)
        self.next_tree = 1
        self.next_node = 1

    def tree(self, title: str) -> int:
        tree_id = self.next_tree
        self.next_tree += 1
        self.conn.execute(
            "INSERT INTO knowledgetree (id, title, archived, created_at) VALUES (?, ?, 0, ?)",
            (tree_id, title, _now()),
        )
        return tree_id

    def nodes(self, tree_id: int, parents: list[int | None], rng, answer_words: int) -> list[int]:
        """Insert one answered question per parent entry; parents index into the new ids."""
        ids = list(range(self.next_node, self.next_node + len(parents)))
        self.next_node += len(parents)
        now = _now()
        self.conn.executemany(
            "INSERT INTO node (id, tree_id, parent_id, title, kind, status, title_state, "
            "created_at) VALUES (?, ?, ?, ?, 'followup', 'complete', 'manual', ?)",
            [
                (node_id, tree_id, ids[p] if p is not None else None, f"node {node_id}", now)
                for node_id, p in zip(ids, parents, strict=True)
            ],
        )
        rows = []
        for node_id in ids:
            rows.append((node_id, "user", _text(rng, 12), now))
            rows.append((node_id, "assistant", _text(rng, answer_words), now))
        self.conn.executemany(
            "INSERT INTO message (node_id, role, status, content, created_at) "
            "VALUES (?, ?, 'complete', ?, ?)",
            rows,
        )
        return ids

    def facts(self, tree_id: int, node_ids: list[int], count: int, rng) -> None:
        now = _now()
        self.conn.executemany(
            "INSERT INTO memory (kind, content, tree_id, source_node_id, created_at, fact_type, "
            "origin) VALUES ('fact', ?, ?, ?, ?, 'conclusion', 'extracted')",
            [(_text(rng, 14), tree_id, rng.choice(node_ids), now) for _ in range(count)],
        )

    def commit(self) -> None:
        self.conn.commit()
        self.conn.close()


def bench_depth(depths: list[int]) -> None:
    rng = random.Random(3)
    with TestClient(app) as client:
        seeder = Seeder()
        leaves = {}
        for depth in depths:
            tree_id = seeder.tree(f"depth {depth}")
            # A chain: every question follows up the previous one.
            ids = seeder.nodes(tree_id, [None, *range(depth - 1)], rng, answer_words=300)
            leaves[depth] = ids[-1]
        seeder.commit()
        print(f"thread and context path load by conversation depth ({RUNS} timed runs each):")
        for depth, leaf in leaves.items():

            def thread(leaf=leaf):
                response = client.get(f"/nodes/{leaf}/thread")
                assert response.status_code == 200, response.text
                assert len(response.json()["nodes"]) == depth

            def ancestors(leaf=leaf):
                with Session(database.engine) as session:
                    from app.models import Node

                    assert len(get_ancestors(session, session.get(Node, leaf))) == depth - 1

            api = _timed(thread)
            ctx = _timed(ancestors)
            print(
                f"  depth {depth:>4}: GET /nodes/{{id}}/thread median {api['median_ms']:.1f} ms "
                f"p95 {api['p95_ms']:.1f} ms, {_count_selects(thread)} SELECTs | "
                f"ask-context path median {ctx['median_ms']:.1f} ms, "
                f"{_count_selects(ancestors)} SELECTs"
            )


def bench_volume(topics: int, nodes_per_topic: int, facts: int) -> None:
    rng = random.Random(5)
    with TestClient(app) as client:
        seeder = Seeder()
        started = time.perf_counter()
        last_node_of: dict[int, int] = {}
        for index in range(topics):
            tree_id = seeder.tree(f"topic {index}")
            # Random branching tree, like the existing topic-load benchmark.
            parents = [None] + [rng.randint(0, i - 1) for i in range(1, nodes_per_topic)]
            ids = seeder.nodes(tree_id, parents, rng, answer_words=120)
            seeder.facts(tree_id, ids, facts // topics, rng)
            last_node_of[tree_id] = ids[-1]
        seeder.commit()
        seed_s = time.perf_counter() - started
        size_mb = _DB.stat().st_size / 1e6
        total_nodes = topics * nodes_per_topic
        print(
            f"seeded {topics} topics, {total_nodes:,} nodes, {2 * total_nodes:,} messages, "
            f"{facts:,} facts in {seed_s:.0f} s; database {size_mb:.0f} MB"
        )
        tree_id = topics // 2
        leaf = last_node_of[tree_id]

        def topic_list():
            assert client.get("/trees").status_code == 200

        def topic_load():
            response = client.get(f"/trees/{tree_id}")
            assert response.status_code == 200 and len(response.json()) == nodes_per_topic

        queries = ["gradient", "索引", "latency cache", "事务 锁"]

        def search():
            for q in queries:
                response = client.get(f"/trees/{tree_id}/search", params={"q": q})
                assert response.status_code == 200

        with Session(database.engine) as session:
            from app.models import Node
            from app.service import _path_node_ids

            path = _path_node_ids(session, session.get(Node, leaf))

        def recall(config: RetrievalConfig):
            def run():
                with Session(database.engine) as session:
                    retrieve_memory(
                        session,
                        tree_id,
                        path,
                        "how does the cache index affect latency",
                        config=config,
                    )

            return run

        rows = [
            ("GET /trees (topic list)", _timed(topic_list), _count_selects(topic_list)),
            (f"GET /trees/{{id}} ({nodes_per_topic} nodes)", _timed(topic_load), None),
            (
                f"topic search, {len(queries)} queries per run",
                _timed(search),
                _count_selects(search),
            ),
            (
                "memory recall, current path only",
                _timed(recall(RetrievalConfig())),
                None,
            ),
            (
                f"memory recall, all topics ({facts:,} facts)",
                _timed(recall(RetrievalConfig(include_siblings=True, include_other_trees=True))),
                None,
            ),
        ]
        for label, timing, selects in rows:
            extra = f", {selects} SELECTs" if selects is not None else ""
            print(
                f"  {label}: median {timing['median_ms']:.1f} ms | "
                f"p95 {timing['p95_ms']:.1f} ms{extra}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    depth = sub.add_parser("depth")
    depth.add_argument("--depths", type=int, nargs="+", default=[50, 200, 500])
    volume = sub.add_parser("volume")
    volume.add_argument("--topics", type=int, default=50)
    volume.add_argument("--nodes-per-topic", type=int, default=2000)
    volume.add_argument("--facts", type=int, default=20000)
    args = parser.parse_args()
    print(
        f"machine: {platform.platform()} | python {platform.python_version()} | {os.cpu_count()} CPUs"
    )
    if args.command == "depth":
        bench_depth(args.depths)
    else:
        bench_volume(args.topics, args.nodes_per_topic, args.facts)


if __name__ == "__main__":
    main()
