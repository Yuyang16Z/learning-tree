"""Loading a conversation path takes a constant number of queries, whatever its depth.

Every question asked builds its context from the path, and each follow-up is a child
node, so a long conversation is a deep path. The walk must also keep the old guards:
stop at a missing parent, a parent in another topic and a corrupted cycle."""

import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["DEFAULT_API_KEY"] = ""

import pytest
from sqlalchemy import event, text
from sqlmodel import Session, SQLModel, create_engine

from app.models import KnowledgeTree, Message, Node
from app.service import _path_node_ids, get_ancestors, get_thread


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'path.db'}", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _chain(session: Session, tree_id: int, depth: int, first_id: int) -> list[int]:
    session.add(KnowledgeTree(id=tree_id, title=f"topic {tree_id}"))
    ids = list(range(first_id, first_id + depth))
    for index, node_id in enumerate(ids):
        session.add(
            Node(
                id=node_id,
                tree_id=tree_id,
                parent_id=ids[index - 1] if index else None,
                title=f"node {node_id}",
            )
        )
        session.add(Message(node_id=node_id, role="user", content=f"q{node_id}"))
        session.add(Message(node_id=node_id, role="assistant", content=f"a{node_id}"))
    session.commit()
    return ids


def _selects(engine, call) -> int:
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        call()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return sum(1 for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH")))


@pytest.mark.parametrize("depth", [2, 40, 400])
def test_query_count_does_not_grow_with_depth(engine, depth):
    with Session(engine) as session:
        ids = _chain(session, 1, depth, 1)
    with Session(engine) as session:
        leaf = session.get(Node, ids[-1])
        assert _selects(engine, lambda: get_thread(session, leaf)) <= 4
        assert _selects(engine, lambda: _path_node_ids(session, leaf)) == 1


def test_path_order_and_messages(engine):
    with Session(engine) as session:
        ids = _chain(session, 1, 5, 1)
    with Session(engine) as session:
        leaf = session.get(Node, ids[-1])
        thread = get_thread(session, leaf)
        assert [node.id for node, _ in thread] == ids
        assert [[m.content for m in messages] for _, messages in thread] == [
            [f"q{i}", f"a{i}"] for i in ids
        ]
        assert [node.id for node, _ in get_ancestors(session, leaf)] == ids[:-1]
        assert _path_node_ids(session, leaf) == ids
        root = session.get(Node, ids[0])
        assert get_ancestors(session, root) == []
        assert _path_node_ids(session, root) == [ids[0]]


def test_walk_stops_at_another_topic_missing_parent_and_cycle(engine):
    with Session(engine) as session:
        other = _chain(session, 2, 3, 100)
        ids = _chain(session, 1, 4, 1)
    with Session(engine) as session:
        # Graft the first node onto another topic's node: the walk must stop there.
        session.execute(
            text("UPDATE node SET parent_id = :p WHERE id = :i"), {"p": other[-1], "i": ids[0]}
        )
        session.commit()
        assert _path_node_ids(session, session.get(Node, ids[-1])) == ids
        # A parent that no longer exists ends the walk too.
        session.execute(text("PRAGMA foreign_keys=OFF"))
        session.execute(text("UPDATE node SET parent_id = 999 WHERE id = :i"), {"i": ids[0]})
        session.commit()
        assert _path_node_ids(session, session.get(Node, ids[-1])) == ids
        # Corrupted data: a cycle. The walk ends where it would revisit a node.
        session.execute(
            text("UPDATE node SET parent_id = :p WHERE id = :i"), {"p": ids[-1], "i": ids[0]}
        )
        session.commit()
        session.expire_all()
        assert _path_node_ids(session, session.get(Node, ids[-1])) == ids
        assert [n.id for n, _ in get_ancestors(session, session.get(Node, ids[1]))] == [
            ids[2],
            ids[3],
            ids[0],
        ]


def test_unflushed_node_sees_its_parents(engine):
    with Session(engine) as session:
        ids = _chain(session, 1, 3, 1)
    with Session(engine) as session:
        pending = Node(tree_id=1, parent_id=ids[-1], title="new")
        session.add(pending)
        assert [node.id for node, _ in get_ancestors(session, pending)] == ids
