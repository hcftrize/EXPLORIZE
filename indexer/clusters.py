"""Clusters: groups of wallets that one wallet fed with RIZE, found from plain transfers only.

What links two wallets
  A "TX" event of the Transfers feed (a plain RIZE transfer: not a trade, not a liquidity move, not a bridge message, not a mint or a
  burn) of any amount above zero (MIN_AMOUNT = 1 wei) from one wallet to another. Both ends must be ordinary wallets: exchanges, pools, routers, bridges,
  protocols and every other labelled venue are left out, so a cluster never "connects" two strangers through a shared exchange.
  Two guards against distributors: a wallet that pays more than MAX_FANOUT different wallets (an airdrop, a payroll contract) or is paid
  by more than MAX_FANOUT different wallets (a collector) links nobody, and a group larger than MAX_MEMBERS is dropped.

Who is the main wallet, and the name
  The member with the most RIZE moved to or from an exchange (CEX IN + CEX OUT, all time). Without any exchange move: the most RIZE
  traded (buys + sells). Without any: the biggest holder, then the lowest address. The cluster is named "Cluster 0x" + the first
  characters of that wallet ("Cluster 0x8bf") and identified by the whole address of that wallet.

Written to `clusters` (one row per cluster) and `cluster_wallets` (one row per member, the main wallet included). The tables are rebuilt
whole, in one transaction, at most every CLUSTERS_EVERY_HOURS (the first time, and after `python -m indexer clusters`, at once).
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import psycopg2
from psycopg2.extras import execute_values

E18 = 10 ** 18
MIN_AMOUNT = 1                   # any RIZE amount above zero (1 wei) sent from one wallet to another links them
MAX_FANOUT = 40                  # distinct partners above which a wallet is a distributor / collector, not a member
MAX_MEMBERS = 60                 # a bigger group is not reported
CLUSTERS_EVERY_HOURS = 6.0
# labelled addresses of these categories are never members (everything labelled is excluded except these two)
MEMBER_CATEGORIES = ("team", "other")
CEX_CATEGORIES = ("cex", "exchange")
ZERO = bytes(20)
GOVERNANCE = bytes.fromhex("5a134098bdbeb05da9eac35439c5624547ed26ee")     # GovernanceBonding (Base): bonding RIZE never links two wallets


def _excluded(conn) -> set[bytes]:
    out = {ZERO, GOVERNANCE}
    with conn.cursor() as cur:
        cur.execute("SELECT address FROM labels WHERE category <> ALL(%s)", (list(MEMBER_CATEGORIES),))
        out.update(bytes(r[0]) for r in cur.fetchall())
        cur.execute("SELECT pool_key, holder, manager FROM pools")
        for row in cur.fetchall():
            for v in row:
                if v is not None and len(bytes(v)) == 20:
                    out.add(bytes(v))
        cur.execute("SELECT DISTINCT router FROM trades WHERE router IS NOT NULL")
        out.update(bytes(r[0]) for r in cur.fetchall())
    return out


def _edges(conn, excluded: set[bytes], min_amount: int) -> list[tuple[bytes, bytes]]:
    ex = [psycopg2.Binary(a) for a in excluded]
    with conn.cursor() as cur:
        cur.execute("""
            SELECT t.from_addr, t.to_addr
              FROM transfers t
             WHERE t.amount >= %s AND t.from_addr <> t.to_addr
               AND t.from_addr <> ALL(%s::bytea[]) AND t.to_addr <> ALL(%s::bytea[])
               AND NOT EXISTS (SELECT 1 FROM trades x WHERE x.chain_id = t.chain_id AND x.tx_hash = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM liquidity_events y WHERE y.chain_id = t.chain_id AND y.tx_hash = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM ccip_messages c WHERE c.source_chain_id = t.chain_id AND c.source_tx = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM ccip_messages c WHERE c.dest_chain_id = t.chain_id AND c.dest_tx = t.tx_hash)
             GROUP BY t.from_addr, t.to_addr""", (min_amount, ex, ex))
        return [(bytes(a), bytes(b)) for a, b in cur.fetchall()]


def find_groups(edges: list[tuple[bytes, bytes]], max_fanout: int = MAX_FANOUT, max_members: int = MAX_MEMBERS) -> list[set[bytes]]:
    """Connected groups of wallets (size >= 2). Distributors and collectors do not link anyone."""
    outs: dict[bytes, set[bytes]] = {}
    ins: dict[bytes, set[bytes]] = {}
    for a, b in edges:
        outs.setdefault(a, set()).add(b)
        ins.setdefault(b, set()).add(a)
    skip = {a for a, s in outs.items() if len(s) > max_fanout} | {b for b, s in ins.items() if len(s) > max_fanout}
    parent: dict[bytes, bytes] = {}

    def find(x: bytes) -> bytes:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        if a in skip or b in skip:
            continue
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    groups: dict[bytes, set[bytes]] = {}
    for x in list(parent):
        groups.setdefault(find(x), set()).add(x)
    return [g for g in groups.values() if 2 <= len(g) <= max_members]


def _stats(conn, wallets: list[bytes]) -> tuple[dict[bytes, int], dict[bytes, int], dict[bytes, int]]:
    """(RIZE moved to or from an exchange, RIZE traded, RIZE held) per wallet, all time."""
    ws = [psycopg2.Binary(w) for w in wallets]
    cex: dict[bytes, int] = {}
    trade: dict[bytes, int] = {}
    held: dict[bytes, int] = {}
    with conn.cursor() as cur:
        cexs = "(SELECT address FROM labels WHERE category = ANY(%s))"
        cur.execute(f"SELECT from_addr, SUM(amount) FROM transfers WHERE from_addr = ANY(%s::bytea[]) AND to_addr IN {cexs} GROUP BY 1",
                    (ws, list(CEX_CATEGORIES)))
        for a, v in cur.fetchall():
            cex[bytes(a)] = cex.get(bytes(a), 0) + int(v)
        cur.execute(f"SELECT to_addr, SUM(amount) FROM transfers WHERE to_addr = ANY(%s::bytea[]) AND from_addr IN {cexs} GROUP BY 1",
                    (ws, list(CEX_CATEGORIES)))
        for a, v in cur.fetchall():
            cex[bytes(a)] = cex.get(bytes(a), 0) + int(v)
        cur.execute("SELECT trader, SUM(rize) FROM trades WHERE trader = ANY(%s::bytea[]) AND side IN ('buy','sell') GROUP BY 1", (ws,))
        for a, v in cur.fetchall():
            trade[bytes(a)] = int(v)
        cur.execute("SELECT addr, SUM(balance) FROM holder_balances WHERE addr = ANY(%s::bytea[]) GROUP BY 1", (ws,))
        for a, v in cur.fetchall():
            held[bytes(a)] = int(v)
    return cex, trade, held


def build(conn, min_amount: int = MIN_AMOUNT, max_fanout: int = MAX_FANOUT, max_members: int = MAX_MEMBERS,
          timing: dict | None = None) -> list[dict]:
    t = timing if timing is not None else {}
    mark = [time.perf_counter()]

    def lap(name: str) -> None:
        now = time.perf_counter()
        t[name] = round(now - mark[0], 1)
        mark[0] = now

    ex = _excluded(conn)
    lap("exclusions")
    edges = _edges(conn, ex, min_amount)
    lap("links read")
    groups = find_groups(edges, max_fanout, max_members)
    lap("groups")
    if not groups:
        return []
    cex, trade, held = _stats(conn, sorted({w for g in groups for w in g}))
    lap("members stats")
    out, used = [], set()
    for g in groups:
        main = max(g, key=lambda w: (cex.get(w, 0), trade.get(w, 0), held.get(w, 0), bytes(255 - x for x in w)))
        basis = "cex" if cex.get(main, 0) > 0 else "trade" if trade.get(main, 0) > 0 else "size"
        out.append({"main": main, "members": sorted(g), "basis": basis, "held": sum(held.get(w, 0) for w in g)})
    out.sort(key=lambda c: (-c["held"], c["main"]))
    for c in out:                                     # "Cluster 0x8bf": the shortest prefix of the main wallet that nobody else uses
        hx = c["main"].hex()
        n = 3
        while ("0x" + hx[:n]) in used and n < 40:
            n += 1
        used.add("0x" + hx[:n])
        c["id"], c["name"] = "0x" + hx, "Cluster 0x" + hx[:n]
    return out


def store(conn, clusters: list[dict], summary: dict | None = None) -> None:
    """Replace the published clusters, in the caller's transaction. The rows go in a few big statements: one INSERT per row (5,000+ of
    them) took from 20 s to 160 s in round trips to the database from the runner."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM cluster_wallets")
        cur.execute("DELETE FROM clusters")
        execute_values(cur, "INSERT INTO clusters (cluster_id, name, main, members, held, basis) VALUES %s",
                       [(c["id"], c["name"], psycopg2.Binary(c["main"]), len(c["members"]), c["held"], c["basis"]) for c in clusters],
                       page_size=1000)
        execute_values(cur, "INSERT INTO cluster_wallets (wallet, cluster_id) VALUES %s",
                       [(psycopg2.Binary(w), c["id"]) for c in clusters for w in c["members"]], page_size=2000)
        cur.execute("""INSERT INTO clusters_meta (id, updated_at, summary) VALUES (1, now(), %s)
                       ON CONFLICT (id) DO UPDATE SET updated_at = now(), summary = EXCLUDED.summary""",
                    (json.dumps(summary or {}),))


def due(conn, now: datetime, every_hours: float) -> tuple[bool, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT updated_at FROM clusters_meta WHERE id = 1")
        row = cur.fetchone()
    conn.rollback()
    if not row:
        return True, "never built"
    if every_hours <= 0 or now - row[0] >= timedelta(hours=every_hours):
        return True, f"last built {row[0]:%Y-%m-%d %H:%M} UTC"
    return False, f"built {row[0]:%Y-%m-%d %H:%M} UTC"


def update(conn, log, now: datetime | None = None, every_hours: float | None = None, force: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    every = every_hours if every_hours is not None else float(os.environ.get("CLUSTERS_EVERY_HOURS") or CLUSTERS_EVERY_HOURS)
    ok, why = (True, "forced") if force else due(conn, now, every)
    if not ok:
        log(f"Clusters: kept as published ({why})")
        return {"rebuilt": False, "reason": why}
    timing: dict = {}
    clusters = build(conn, timing=timing)
    summary = {"clusters": len(clusters), "wallets": sum(len(c["members"]) for c in clusters)}
    t0 = time.perf_counter()
    store(conn, clusters, summary)
    conn.commit()
    timing["store"] = round(time.perf_counter() - t0, 1)
    log(f"Clusters: rebuilt ({why}): {summary['clusters']} clusters, {summary['wallets']} wallets")
    log("Clusters: " + ", ".join(f"{k} {v}s" for k, v in timing.items()))
    return {"rebuilt": True, **summary, "timings": timing}
