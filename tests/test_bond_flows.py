"""Bond flows: governance events -> signed RIZE moves attributed to the owner of each bond, and the check against the contract."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg2
import pytest

from indexer import bond_flows as bf
from tests.test_entities import b

E18 = 10 ** 18
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
GOV = bf.GOVERNANCE
A, B, C, P, X = ("0x" + c * 20 for c in ("a1", "b2", "c3", "d4", "e5"))
CHAIN = SimpleNamespace(reorg_margin=5)


def h32(n: int) -> str:
    return "0x" + n.to_bytes(32, "big").hex()


def word(n: int) -> str:
    return n.to_bytes(32, "big").hex()


def topic_addr(a: str) -> str:
    return "0x" + "00" * 12 + a[2:]


def lg(block, idx, tx, topics, data):
    return {"blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": h32(tx), "topics": topics, "data": "0x" + data}


def created(block, tx, owner, nft, amount, idx=1):
    return lg(block, idx, tx, [bf.T_CREATED, topic_addr(owner), h32(nft), h32(2)], word(amount))


def released(block, tx, nft, to, amount, idx=1):
    return lg(block, idx, tx, [bf.T_RELEASED, h32(nft), topic_addr(to)], word(amount))


def clawed(block, tx, nft, to, amount, idx=1):
    return lg(block, idx, tx, [bf.T_CLAWED, h32(nft)], word(amount) + word(int(to, 16)))


def call_data(nft, amount):
    return "0x" + bf.SEL_INCREASE + word(nft) + word(amount)


class Node:
    def __init__(self, logs, inputs, head):
        self.logs, self.inputs, self.head = logs, inputs, head
        self.calls = 0

    def get_logs(self, address, topics, lo, hi):
        assert address.lower() == GOV
        return [dict(l) for l in self.logs if lo <= int(l["blockNumber"], 16) <= hi]

    def call(self, method, params, **kw):
        assert method == "eth_getTransactionByHash"
        self.calls += 1
        i = self.inputs.get(params[0])
        return {"input": i} if i else None

    def get_block_timestamps(self, blocks):
        return {x: int((T0 + timedelta(days=x)).timestamp()) for x in blocks}


def transfer(cur, block, tx, frm, to, amount, idx=0):
    cur.execute("INSERT INTO transfers VALUES (8453,%s,%s,%s,%s,%s,%s,%s)",
                (block, T0 + timedelta(days=block), psycopg2.Binary(bytes.fromhex(h32(tx)[2:])), idx, b(frm), b(to), amount))


def seed(conn, head=200):
    """nft 1: owner A, paid by P (vesting). nft 2: owner A, self-paid, then increased. Release of nft 1 to B, a clawback to C, and one
    deposit nobody can explain."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO chain_state (chain_id, slug, token, last_block) VALUES (8453,'base',%s,%s)", (psycopg2.Binary(bytes(20)), head))
        transfer(cur, 100, 1, P, GOV, 1000 * E18)
        transfer(cur, 110, 2, A, GOV, 500 * E18)
        transfer(cur, 120, 3, A, GOV, 200 * E18)
        transfer(cur, 130, 4, GOV, B, 400 * E18)
        transfer(cur, 140, 5, GOV, C, 100 * E18)
        transfer(cur, 150, 6, X, GOV, 50 * E18)
    conn.commit()
    logs = [created(100, 1, A, 1, 1000 * E18), created(110, 2, A, 2, 500 * E18),
            released(130, 4, 1, B, 400 * E18), clawed(140, 5, 1, C, 100 * E18)]
    inputs = {h32(3): "0x1cff79cd" + "00" * 12 + word(0x5a) + call_data(2, 200 * E18)[2:] + "00" * 20,   # wrapped in another call
              h32(6): "0xdeadbeef"}
    return Node(logs, inputs, head)


@pytest.fixture(autouse=True)
def small_windows(monkeypatch):
    monkeypatch.setattr(bf, "START_BLOCK", 1)
    monkeypatch.setattr(bf, "WINDOW", 60)


def flows(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT kind, nft_id, owner, delta FROM bond_flows ORDER BY block_number, kind")
        rows = [(k, n, bytes(o).hex(), int(d)) for k, n, o, d in cur.fetchall()]
    conn.rollback()
    return rows


def test_events_and_call_data_are_decoded():
    e = bf.decode_event(created(100, 1, A, 7, 5 * E18))
    assert e["kind"] == "create" and e["nft"] == 7 and e["owner"].hex() == A[2:] and e["amount"] == 5 * E18
    assert bf.decode_event(released(1, 1, 7, B, 9))["kind"] == "release"
    assert bf.decode_event(clawed(1, 1, 7, C, 9))["amount"] == 9
    assert bf.decode_event(lg(1, 1, 1, ["0x" + "11" * 32], "")) is None
    assert bf.increase_calls(call_data(2, 200)) == [(2, 200)]
    assert bf.increase_calls("0xaa" + bf.SEL_INCREASE + word(1) + word(5) + bf.SEL_INCREASE + word(2) + word(6)) == [(1, 5), (2, 6)]
    assert bf.increase_calls("0x") == [] and bf.increase_calls(None) == []


def test_flows_are_attributed_to_the_owner_not_to_the_payer(conn):
    node = seed(conn)
    anoms: list = []
    res = bf.update(conn, node, CHAIN, lambda *_: None, anoms)
    assert res["complete"] and res["events"] == 4 and res["increases"] == 1 and res["unattributed"] == 1
    rows = flows(conn)
    a = A[2:]
    assert rows == [("create", 1, a, 1000 * E18), ("create", 2, a, 500 * E18), ("increase", 2, a, 200 * E18),
                    ("release", 1, a, -400 * E18), ("claw", 1, a, -100 * E18)]
    # A owns both bonds: the payer P never gets the bond, B and C only received RIZE (their held), no bond
    assert sum(r[3] for r in rows) == 1200 * E18
    assert {k for k, *_ in rows if k == "create"} == {"create"}
    kinds = [x[1] for x in anoms]
    assert "bond flows / unattributed deposit" in kinds


def test_the_scan_is_idempotent_and_resumes(conn):
    node = seed(conn)
    bf.update(conn, node, CHAIN, lambda *_: None, [])
    first = flows(conn)
    res = bf.update(conn, node, CHAIN, lambda *_: None, [])          # again, same node: the last blocks are read again
    assert flows(conn) == first and res["complete"]
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM bond_owner"); assert cur.fetchone()[0] == 2
        cur.execute("SELECT last_block, complete FROM bond_flows_state"); assert cur.fetchone() == (200, True)
    conn.rollback()


def test_a_time_budget_stops_and_the_next_run_goes_on(conn):
    node = seed(conn)
    res = bf.scan(conn, node, CHAIN, lambda *_: None, [], max_seconds=-1)          # stops after the first window
    assert not res["complete"] and res["up_to"] < 200
    res = bf.scan(conn, node, CHAIN, lambda *_: None, [])
    assert res["complete"] and len(flows(conn)) == 5


def test_check_against_the_contract(conn):
    node = seed(conn)
    anoms: list = []
    bf.update(conn, node, CHAIN, lambda *_: None, anoms)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO holders_meta (id, updated_at, base_block) VALUES (1, now(), 200)")
        for nft, bonded, queued in ((1, 300 * E18, 200 * E18), (2, 650 * E18, 0)):          # nft 2: contract says 650, flows say 700
            cur.execute("INSERT INTO bonds (nft_id, owner, bonded, queued, vested_locked) VALUES (%s,%s,%s,%s,0)", (nft, b(A), bonded, queued))
    conn.commit()
    anoms.clear()
    r = bf.reconcile(conn, anoms, lambda *_: None)
    assert r == {"checked": True, "block": 200, "mismatches": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT nft_id, encode(owner,'hex'), flows, contract FROM bond_flow_diffs")
        assert [(n, o, int(f), int(c)) for n, o, f, c in cur.fetchall()] == [(2, A[2:], 700 * E18, 650 * E18)]
    conn.rollback()
    assert any(k.startswith("bondflows:diff:1:") for k, _, _ in anoms)
    # fixed contract value: a new snapshot clears the differences
    with conn.cursor() as cur:
        cur.execute("UPDATE bonds SET bonded = %s WHERE nft_id = 2", (700 * E18,))
        cur.execute("UPDATE holders_meta SET base_block = 199")
    conn.commit()
    assert bf.reconcile(conn, [], lambda *_: None)["mismatches"] == 0
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM bond_flow_diffs"); assert cur.fetchone()[0] == 0
    conn.rollback()


def test_a_release_of_an_unknown_bond_is_an_anomaly_not_a_crash(conn):
    node = seed(conn)
    node.logs.append(released(160, 9, 99, B, 5 * E18))
    anoms: list = []
    bf.update(conn, node, CHAIN, lambda *_: None, anoms)
    assert any(k == "bondflows:noowner:99" for k, _, _ in anoms)
    assert len(flows(conn)) == 5
