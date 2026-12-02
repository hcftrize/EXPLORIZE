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

Where the links come from (the part that used to take minutes)
  Reading every transfer ever made, at every run, to find the same links again was the slow part. The links of the past do not change, so
  they are kept in `cluster_edges` (one row per pair "A sent RIZE to B", in a plain transfer, labels not applied): a link is written there
  once its transfer is SAFETY_HOURS old, when its transaction can no longer be re-classified by the next steps of a run. The younger
  transfers are read live at every run (a few rows). The groups, the limits (MAX_FANOUT, MAX_MEMBERS) and the labels / pools / routers
  exclusions are applied to the links at EVERY run, so a new label corrects the whole past at once, and merges and splits are exact.
  The links are rebuilt from the transfers (the old full read, once): the first time, every REFRESH_HOURS, and at once when a trade, a
  liquidity move or a bridge message older than the settled links appears (a transaction re-read late), because that link is then wrong.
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
SAFETY_HOURS = 3.0                # transfers younger than this are read live; older ones are kept in cluster_edges
REFRESH_HOURS = 24.0              # the links are rebuilt from the transfers at least this often (safety net)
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


_FIXED = [ZERO, GOVERNANCE]      # never an end of a link, whatever the labels say: not stored at all

_ELIGIBLE = """t.amount >= %(min)s AND t.from_addr <> t.to_addr
               AND t.from_addr <> ALL(%(fixed)s::bytea[]) AND t.to_addr <> ALL(%(fixed)s::bytea[])
               AND NOT EXISTS (SELECT 1 FROM trades x WHERE x.chain_id = t.chain_id AND x.tx_hash = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM liquidity_events y WHERE y.chain_id = t.chain_id AND y.tx_hash = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM ccip_messages c WHERE c.source_chain_id = t.chain_id AND c.source_tx = t.tx_hash)
               AND NOT EXISTS (SELECT 1 FROM ccip_messages c WHERE c.dest_chain_id = t.chain_id AND c.dest_tx = t.tx_hash)"""


def _params(**kw) -> dict:
    return {"min": MIN_AMOUNT, "fixed": [psycopg2.Binary(a) for a in _FIXED], **kw}


def _signature(conn, upto: datetime) -> tuple[int, int, int]:
    """How many trades, liquidity moves and bridge messages are recorded at or before `upto`: a change means a transaction was re-classified."""
    with conn.cursor() as cur:
        cur.execute("""SELECT (SELECT count(*) FROM trades WHERE block_time <= %(u)s),
                              (SELECT count(*) FROM liquidity_events WHERE block_time <= %(u)s),
                              (SELECT count(*) FROM ccip_messages WHERE sent_at <= %(u)s)""", {"u": upto})
        return tuple(int(x) for x in cur.fetchone())


def _write_edges(conn, lo: datetime | None, hi: datetime) -> int:
    where = "t.block_time <= %(hi)s" + (" AND t.block_time > %(lo)s" if lo is not None else "")
    with conn.cursor() as cur:
        cur.execute(f"""INSERT INTO cluster_edges (a, b)
                        SELECT DISTINCT t.from_addr, t.to_addr FROM transfers t
                         WHERE {where} AND {_ELIGIBLE}
                        ON CONFLICT DO NOTHING""", _params(lo=lo, hi=hi))
        return cur.rowcount


def sync_edges(conn, now: datetime, synced_until: datetime | None = None) -> dict:
    """Bring `cluster_edges` up to date with the transfers older than SAFETY_HOURS. Returns what was done (mode full | incremental).
    `synced_until`: the block time the slowest chain is indexed up to. A link is never settled beyond it (minus SAFETY_HOURS): if a chain
    is late, its missing transfers will arrive after, and must still be read."""
    target = (min(now, synced_until) if synced_until else now) - timedelta(hours=SAFETY_HOURS)
    with conn.cursor() as cur:
        cur.execute("SELECT settled_until, refreshed_at, n_trades, n_liquidity, n_ccip FROM cluster_edges_state WHERE id = 1")
        row = cur.fetchone()
    why = "first build"
    if row:
        settled, refreshed, sig = row[0], row[1], tuple(int(x) for x in row[2:])
        if _signature(conn, settled) != sig:
            why = "a trade, liquidity move or bridge message older than the settled links was recorded"
        elif now - refreshed >= timedelta(hours=float(os.environ.get("CLUSTERS_LINKS_REFRESH_HOURS") or REFRESH_HOURS)):
            why = f"links older than {float(os.environ.get('CLUSTERS_LINKS_REFRESH_HOURS') or REFRESH_HOURS):g} h"
        else:
            why = ""
    if why:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM cluster_edges")
        added, settled, refreshed, mode = _write_edges(conn, None, target), target, now, "full"
    else:
        mode = "incremental"
        if target > settled:
            added = _write_edges(conn, settled, target)
            settled = target
        else:
            added = 0
    n = _signature(conn, settled)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO cluster_edges_state (id, settled_until, refreshed_at, n_trades, n_liquidity, n_ccip)
                       VALUES (1, %s, %s, %s, %s, %s)
                       ON CONFLICT (id) DO UPDATE SET settled_until = EXCLUDED.settled_until, refreshed_at = EXCLUDED.refreshed_at,
                         n_trades = EXCLUDED.n_trades, n_liquidity = EXCLUDED.n_liquidity, n_ccip = EXCLUDED.n_ccip""",
                    (settled, refreshed, *n))
    return {"mode": mode, "why": why, "added": added, "settled_until": settled}


def _edges_now(conn, excluded: set[bytes], settled_until: datetime, max_fanout: int = MAX_FANOUT) -> list[tuple[bytes, bytes]]:
    """The links that can join wallets, labels and the fan-out limit applied: the settled ones from `cluster_edges` plus the young ones read
    live from the transfers. The filtering is done in the database, so only the few links that matter come back."""
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _cl_ex (addr bytea PRIMARY KEY)")
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _cl_e (a bytea NOT NULL, b bytea NOT NULL)")
        cur.execute("TRUNCATE _cl_ex, _cl_e")
        cur.execute("INSERT INTO _cl_ex SELECT DISTINCT unnest(%s::bytea[])", ([psycopg2.Binary(a) for a in excluded],))
        cur.execute("ANALYZE _cl_ex")
        cur.execute("""INSERT INTO _cl_e
                       SELECT e.a, e.b FROM cluster_edges e
                        WHERE NOT EXISTS (SELECT 1 FROM _cl_ex x WHERE x.addr = e.a)
                          AND NOT EXISTS (SELECT 1 FROM _cl_ex x WHERE x.addr = e.b)""")
        cur.execute(f"""INSERT INTO _cl_e
                        SELECT DISTINCT t.from_addr, t.to_addr FROM transfers t
                         WHERE t.block_time > %(lo)s AND {_ELIGIBLE}
                           AND NOT EXISTS (SELECT 1 FROM _cl_ex x WHERE x.addr = t.from_addr)
                           AND NOT EXISTS (SELECT 1 FROM _cl_ex x WHERE x.addr = t.to_addr)""", _params(lo=settled_until))
        cur.execute("""WITH d  AS (SELECT DISTINCT a, b FROM _cl_e),
                            sk AS (SELECT a AS w FROM d GROUP BY a HAVING count(*) > %(f)s
                                   UNION SELECT b FROM d GROUP BY b HAVING count(*) > %(f)s)
                       SELECT a, b FROM d
                        WHERE NOT EXISTS (SELECT 1 FROM sk WHERE sk.w = d.a) AND NOT EXISTS (SELECT 1 FROM sk WHERE sk.w = d.b)""",
                    {"f": max_fanout})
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


def reference_groups(conn, max_fanout: int = MAX_FANOUT, max_members: int = MAX_MEMBERS) -> list[set[bytes]]:
    """The groups from a full read of the transfers (what every run used to do). Kept to check `build` against it in the tests."""
    return find_groups(_edges(conn, _excluded(conn), MIN_AMOUNT), max_fanout, max_members)


def build(conn, max_fanout: int = MAX_FANOUT, max_members: int = MAX_MEMBERS, now: datetime | None = None,
          timing: dict | None = None, info: dict | None = None, synced_until: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    t = timing if timing is not None else {}
    mark = [time.perf_counter()]

    def lap(name: str) -> None:
        t2 = time.perf_counter()
        t[name] = round(t2 - mark[0], 1)
        mark[0] = t2

    ex = _excluded(conn)
    lap("exclusions")
    done = sync_edges(conn, now, synced_until)
    if info is not None:
        info.update(done)
    lap("links update")
    edges = _edges_now(conn, ex, done["settled_until"], max_fanout)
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
    """Replace the published clusters, in the caller's transaction. Rows go in a few big statements: one INSERT per row (5,000+ of them)
    cost minutes in round trips to the database from the runner."""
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


def update(conn, log, now: datetime | None = None, every_hours: float | None = None, force: bool = False,
           synced_until: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    every = every_hours if every_hours is not None else float(os.environ.get("CLUSTERS_EVERY_HOURS") or CLUSTERS_EVERY_HOURS)
    ok, why = (True, "forced") if force else due(conn, now, every)
    if not ok:
        log(f"Clusters: kept as published ({why})")
        return {"rebuilt": False, "reason": why}
    timing: dict = {}
    info: dict = {}
    clusters = build(conn, now=now, timing=timing, info=info, synced_until=synced_until)
    summary = {"clusters": len(clusters), "wallets": sum(len(c["members"]) for c in clusters)}
    t0 = time.perf_counter()
    store(conn, clusters, summary)
    conn.commit()
    timing["store"] = round(time.perf_counter() - t0, 1)
    log(f"Clusters: rebuilt ({why}): {summary['clusters']} clusters, {summary['wallets']} wallets")
    log(f"Clusters: links {info['mode']}{' (' + info['why'] + ')' if info['why'] else ''}, +{info['added']} settled; "
        + ", ".join(f"{k} {v}s" for k, v in timing.items()))
    return {"rebuilt": True, **summary, "links": info["mode"], "timings": timing}
