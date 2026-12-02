"""Clusters: wallets fed by one wallet through plain transfers."""
from datetime import datetime, timezone

import psycopg2

from indexer import clusters
from tests.test_entities import b

E18 = 10 ** 18
NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
MAIN = "0x8bf955a6137f1124ba47310c8fb9961aae42ec44"
M1, M2, M3 = "0x" + "a1" * 20, "0x" + "a2" * 20, "0x" + "a3" * 20
CEX, POOL, STRANGER1, STRANGER2 = "0x" + "c0" * 20, "0x" + "d0" * 20, "0x" + "e1" * 20, "0x" + "e2" * 20
ROUTER = "0x" + "f0" * 20
N = [0]


def tx(cur, a, c, amount, chain=8453):
    N[0] += 1
    cur.execute("INSERT INTO transfers VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (chain, N[0], NOW, psycopg2.Binary(N[0].to_bytes(32, "big")), 0, b(a), b(c), amount))


def seed(conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM transfers; DELETE FROM labels; DELETE FROM trades; DELETE FROM pools; DELETE FROM holder_balances")
        cur.execute("INSERT INTO labels (address, chain_id, label, category) VALUES (%s,0,'MEXC','cex')", (b(CEX),))
        cur.execute("INSERT INTO labels (address, chain_id, label, category) VALUES (%s,0,'Aero','dex')", (b(POOL),))
        tx(cur, CEX, MAIN, 5_000_000 * E18)                           # main withdrew from the exchange
        for m in (M1, M2, M3):
            tx(cur, MAIN, m, 2_000 * E18)                             # and fed three wallets
        tx(cur, MAIN, STRANGER1, 1)                                   # even 1 wei links two wallets (no minimum any more)
        tx(cur, STRANGER1, POOL, 5_000 * E18)                         # pool: never a member
        tx(cur, STRANGER2, POOL, 5_000 * E18)
        tx(cur, M1, POOL, 5_000 * E18)
        cur.execute("INSERT INTO holder_balances VALUES (8453,%s,%s)", (b(M1), 7 * E18))
        cur.execute("INSERT INTO holder_balances VALUES (8453,%s,%s)", (b(MAIN), 30 * E18))
    conn.commit()


def test_a_cluster_is_found_named_after_its_main_wallet_and_stored(conn):
    seed(conn)
    cl = clusters.build(conn)
    assert len(cl) == 1
    c = cl[0]
    assert c["id"] == MAIN and c["name"] == "Cluster 0x8bf" and c["basis"] == "cex"
    assert {w.hex() for w in c["members"]} == {x[2:] for x in (MAIN, M1, M2, M3, STRANGER1)}
    assert c["held"] == 37 * E18
    clusters.store(conn, cl); conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM cluster_wallets WHERE cluster_id = %s", (MAIN,))
        assert cur.fetchone()[0] == 5


def test_bridges_trades_and_distributors_do_not_link_wallets(conn):
    seed(conn)
    with conn.cursor() as cur:
        # a trade transaction between two wallets is not a plain transfer
        N[0] += 1
        h = psycopg2.Binary(N[0].to_bytes(32, "big"))
        cur.execute("INSERT INTO transfers VALUES (8453,%s,%s,%s,0,%s,%s,%s)", (N[0], NOW, h, b(STRANGER1), b(STRANGER2), 9_000 * E18))
        cur.execute("INSERT INTO trades (chain_id, tx_hash, block_number, block_time, side, trader, rize) VALUES (8453,%s,%s,%s,'buy',%s,1)",
                    (h, N[0], NOW, b(STRANGER1)))
        # a distributor paying 50 wallets links nobody
        for i in range(50):
            tx(cur, ROUTER, "0x" + f"{i + 1:02x}" * 20, 5_000 * E18)
    conn.commit()
    ids = [c["id"] for c in clusters.build(conn)]
    assert ids == [MAIN]


def test_the_exchange_flow_decides_the_main_wallet_then_trades(conn):
    seed(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM transfers WHERE from_addr = %s", (b(CEX),))      # no exchange move at all
        cur.execute("INSERT INTO trades (chain_id, tx_hash, block_number, block_time, side, trader, rize) VALUES (8453,%s,1,%s,'sell',%s,%s)",
                    (psycopg2.Binary(b"\x01" * 32), NOW, b(M2), 900 * E18))
    conn.commit()
    c = clusters.build(conn)[0]
    assert c["id"] == M2 and c["basis"] == "trade"


def test_update_rebuilds_only_when_due(conn):
    seed(conn)
    msgs = []
    r = clusters.update(conn, msgs.append, NOW)
    assert r["rebuilt"] and r["clusters"] == 1
    assert clusters.update(conn, msgs.append, NOW)["rebuilt"] is False
    assert clusters.update(conn, msgs.append, NOW, force=True)["rebuilt"] is True


def test_bonding_in_the_governance_contract_never_links_two_wallets(conn):
    seed(conn)
    gov = "0x5a134098bdbeb05da9eac35439c5624547ed26ee"
    with conn.cursor() as cur:
        tx(cur, STRANGER2, gov, 500 * E18)                  # two strangers bond RIZE in the same contract
        tx(cur, gov, "0x" + "e3" * 20, 500 * E18)           # and one of them gets RIZE back from it
    conn.commit()
    ids = [c["id"] for c in clusters.build(conn)]
    assert ids == [MAIN]


def test_update_logs_where_the_time_goes(conn):
    seed(conn)
    msgs = []
    r = clusters.update(conn, msgs.append, NOW)
    assert set(r["timings"]) == {"exclusions", "links read", "groups", "members stats", "store"}
    assert any("store" in m and "links read" in m for m in msgs)
