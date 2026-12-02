"""Clusters kept in `cluster_edges`: the links of the past are written once, every run gives what a full read of the transfers would."""
from datetime import datetime, timedelta, timezone

import psycopg2

from indexer import clusters
from tests.test_entities import b

T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
E18 = 10 ** 18
N = [10_000]


def w(i: int) -> str:
    return "0x" + f"{i:040x}"


A, B, C, D, E, F, G, H = (w(0x1000 + i) for i in range(8))


def tx(cur, frm, to, when, amount=5 * E18):
    N[0] += 1
    h = N[0].to_bytes(32, "big")
    cur.execute("INSERT INTO transfers VALUES (8453,%s,%s,%s,0,%s,%s,%s)", (N[0], when, psycopg2.Binary(h), b(frm), b(to), amount))
    return h


def make_trade(cur, h, when):
    cur.execute("INSERT INTO trades (chain_id, tx_hash, block_number, block_time, side, trader, rize) VALUES (8453,%s,1,%s,'buy',%s,1)",
                (psycopg2.Binary(h), when, b(A)))


def groups(conn, now):
    cl = clusters.build(conn, now=now)
    return {frozenset(m.hex() for m in c["members"]) for c in cl}


def reference(conn):
    return {frozenset(m.hex() for m in g) for g in clusters.reference_groups(conn)}


def seed(conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM transfers; DELETE FROM labels; DELETE FROM trades; DELETE FROM pools; DELETE FROM holder_balances;"
                    "DELETE FROM ccip_messages; DELETE FROM cluster_edges; DELETE FROM cluster_edges_state")
        old = T0 - timedelta(days=2)
        tx(cur, A, B, old); tx(cur, B, C, old)                  # a cluster A-B-C
        tx(cur, D, E, old)                                      # and a pair D-E
    conn.commit()


def x(*ws):
    return frozenset(v[2:] for v in ws)


def test_first_build_reads_everything_then_only_the_new_links(conn):
    seed(conn)
    assert groups(conn, T0) == {x(A, B, C), x(D, E)} == reference(conn)
    assert clusters.sync_edges(conn, T0)["mode"] == "incremental"
    with conn.cursor() as cur:
        tx(cur, C, F, T0 - timedelta(hours=1))                 # young transfer: read live
    conn.commit()
    now = T0 + timedelta(minutes=30)
    info = {}
    clusters.build(conn, now=now, info=info)
    assert info["mode"] == "incremental" and info["added"] == 0   # not settled yet, not in cluster_edges
    assert groups(conn, now) == {x(A, B, C, F), x(D, E)} == reference(conn)
    later = T0 + timedelta(hours=5)                              # now settled: written once to cluster_edges
    info = {}
    clusters.build(conn, now=later, info=info)
    assert info["mode"] == "incremental" and info["added"] == 1
    assert groups(conn, later) == {x(A, B, C, F), x(D, E)} == reference(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM cluster_edges")
        assert cur.fetchone()[0] == 4


def test_a_label_added_later_corrects_the_whole_past_without_rebuilding_the_links(conn):
    seed(conn)
    now = T0 + timedelta(hours=5)
    assert groups(conn, now) == {x(A, B, C), x(D, E)}
    with conn.cursor() as cur:                                   # B was an exchange deposit address nobody had labelled yet
        cur.execute("INSERT INTO labels (address, chain_id, label, category) VALUES (%s,0,'MEXC deposit','cex')", (b(B),))
    conn.commit()
    info = {}
    cl = clusters.build(conn, now=now + timedelta(minutes=10), info=info)
    assert info["mode"] == "incremental"                          # no rebuild of the links was needed
    assert {frozenset(m.hex() for m in c["members"]) for c in cl} == {x(D, E)} == reference(conn)
    with conn.cursor() as cur:                                   # and when the label is removed, the cluster is back
        cur.execute("DELETE FROM labels")
    conn.commit()
    assert groups(conn, now + timedelta(minutes=20)) == {x(A, B, C), x(D, E)} == reference(conn)


def test_a_transaction_re_classified_late_makes_the_links_be_rebuilt(conn):
    seed(conn)
    now = T0 + timedelta(hours=5)
    assert groups(conn, now) == {x(A, B, C), x(D, E)}
    with conn.cursor() as cur:                                   # the D->E transaction was a crashed trade, read again later
        cur.execute("SELECT tx_hash FROM transfers WHERE from_addr = %s", (b(D),))
        make_trade(cur, bytes(cur.fetchone()[0]), T0 - timedelta(days=2))
    conn.commit()
    info = {}
    cl = clusters.build(conn, now=now + timedelta(minutes=10), info=info)
    assert info["mode"] == "full" and "recorded" in info["why"]
    assert {frozenset(m.hex() for m in c["members"]) for c in cl} == {x(A, B, C)} == reference(conn)


def test_a_trade_found_while_the_transfer_is_still_young_never_becomes_a_link(conn):
    seed(conn)
    with conn.cursor() as cur:
        h = tx(cur, F, G, T0 - timedelta(hours=1))
    conn.commit()
    assert groups(conn, T0) == {x(A, B, C), x(D, E), x(F, G)}    # read live, a link for now
    with conn.cursor() as cur:
        make_trade(cur, h, T0 - timedelta(hours=1))               # classified by a later step of the run, before it settles
    conn.commit()
    later = T0 + timedelta(hours=5)
    assert groups(conn, later) == {x(A, B, C), x(D, E)} == reference(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM cluster_edges WHERE a = %s", (b(F),))
        assert cur.fetchone()[0] == 0


def test_the_links_are_rebuilt_at_least_once_a_day(conn):
    seed(conn)
    groups(conn, T0)
    info = {}
    clusters.build(conn, now=T0 + timedelta(hours=23), info=info)
    assert info["mode"] == "incremental"
    clusters.build(conn, now=T0 + timedelta(hours=25), info=info)
    assert info["mode"] == "full" and "24 h" in info["why"]


def test_merges_and_big_groups_follow_the_new_links(conn):
    seed(conn)
    now = T0 + timedelta(hours=5)
    assert groups(conn, now) == {x(A, B, C), x(D, E)}
    with conn.cursor() as cur:
        tx(cur, C, D, T0 + timedelta(hours=4))                    # one new transfer merges two clusters
    conn.commit()
    assert groups(conn, now + timedelta(hours=1)) == {x(A, B, C, D, E)} == reference(conn)
    with conn.cursor() as cur:
        for i in range(70):                                       # and a chain longer than MAX_MEMBERS makes the whole group disappear
            tx(cur, w(0x2000 + i), w(0x2001 + i), T0 + timedelta(hours=5))
        tx(cur, E, w(0x2000), T0 + timedelta(hours=5))
    conn.commit()
    assert groups(conn, now + timedelta(hours=9)) == set() == reference(conn)


def test_update_logs_where_the_time_goes(conn):
    seed(conn)
    msgs = []
    r = clusters.update(conn, msgs.append, T0)
    assert r["links"] == "full" and set(r["timings"]) >= {"exclusions", "links update", "links read", "groups", "members stats", "store"}
    assert any("links full" in m for m in msgs)


def test_a_chain_that_is_late_is_not_settled_past_its_last_synced_block(conn):
    """If one chain is hours behind, the transfers it will bring have old block times: they must still be read when they arrive."""
    seed(conn)
    behind = T0 - timedelta(hours=4)                              # the slowest chain is indexed up to here only
    info = {}
    clusters.build(conn, now=T0 + timedelta(hours=10), info=info, synced_until=behind)
    assert info["settled_until"] == behind - timedelta(hours=clusters.SAFETY_HOURS)
    with conn.cursor() as cur:
        tx(cur, F, G, T0 - timedelta(hours=5))                    # the late chain delivers an old transfer, after the run
    conn.commit()
    now = T0 + timedelta(hours=11)
    cl = clusters.build(conn, now=now, synced_until=T0 + timedelta(hours=10))
    assert {frozenset(m.hex() for m in c["members"]) for c in cl} == {x(A, B, C), x(D, E), x(F, G)} == reference(conn)
