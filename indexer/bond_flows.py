"""Bond flows: the RIZE that goes into and out of the governance bonds, attributed to the OWNER of each bond (Base only).

Why this exists
  The RIZE of a bond sits in the GovernanceBonding contract, not in the wallet that owns the bond. A wallet's real total at a given day is
  "RIZE held + RIZE in its bonds". The transfers alone cannot give the second part when somebody else paid for the bond (vesting) or when
  a release is sent to another address. The contract's own events say who owns what, so we read them.

What is stored
  bond_owner   one row per bond NFT: its owner (BondNFT is soulbound: it never changes) and when it was created.
  bond_flows   signed RIZE moves, one row per event, attributed to the owner of the bond:
                 create     +amount   BondCreated      (newBond / newVestedBond: the RIZE enters the contract)
                 increase   +amount   increaseBond     (no event exists: found from the deposit transfer and the call data)
                 release    -amount   TokensReleased   (the RIZE leaves the contract, to any address)
                 claw       -amount   VestedTokenClawed
               breakBond (BondBroken) moves RIZE from "bonded" to "queued for release" inside the same bond: nothing to store.
  bond_flows_state  progress of the scan, and the result of the last check against the contract.
  bond_flow_diffs   bonds whose flows do not add up to what the contract says (bonded + queued): the history of their owner is then
                    flagged "approximate".

How it is used
  total(wallet, day) = RIZE held (every transfer, the governance contract included) + sum of bond_flows of the wallet up to that day.

Checks (never block a run: they write anomalies)
  - a deposit transfer into the contract that no event explains and whose call data cannot be read ("unattributed deposit");
  - a release / claw of a bond we never saw created;
  - after each Top Holders snapshot: for every bond, sum of flows up to the snapshot block == bonded + queued read on the contract.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

from .logs import fetch_logs_adaptive
from .rpc import RpcError

CHAIN_ID = 8453
GOVERNANCE = "0x5a134098bdbeb05da9eac35439c5624547ed26ee"          # GovernanceBonding (Base)
GOVERNANCE_BYTES = bytes.fromhex(GOVERNANCE[2:])
START_BLOCK = 30_000_000          # the first bond was created at block 30,245,406 (2025-05-15); nothing exists before
WINDOW = 500_000                  # blocks per scan step (progress is saved after each one)
LOG_CAP_DEFAULT = 10_000

# keccak256 of the event signatures
T_CREATED = "0xc84811f597037acafad07a1ab155053adb302b494fabe62ee4058b339d9ba79e"    # BondCreated(address,uint256,uint16,uint256)
T_RELEASED = "0xa6c812047c4dc10f52f9e7943b1b3dfafae864d5e0d4ded081bbbde69dd6ff0d"   # TokensReleased(uint256,address,uint256)
T_CLAWED = "0xbcd25cc7f469ef8b450e87a3cad7edaefc46c3de439731538b388ab8605e219e"     # VestedTokenClawed(uint256,uint256,address)
SEL_INCREASE = "4da20bd9"                                                         # increaseBond(uint256,uint256)


def _word(h: str, i: int) -> int:
    return int(h[i * 64:(i + 1) * 64], 16)


def decode_event(lg: dict) -> dict | None:
    """One governance log -> {kind, nft, amount, owner?, block, tx, log_index, ts?} or None (an event we do not use)."""
    t = lg.get("topics") or []
    if lg.get("removed") or not t:
        return None
    data = (lg.get("data") or "0x")[2:]
    base = {"block": int(lg["blockNumber"], 16), "tx": bytes.fromhex(lg["transactionHash"][2:]), "log_index": int(lg["logIndex"], 16),
            "ts": int(lg["blockTimestamp"], 16) if lg.get("blockTimestamp") else None}
    t0 = t[0].lower()
    if t0 == T_CREATED and len(t) >= 4 and len(data) >= 64:
        return {**base, "kind": "create", "owner": bytes.fromhex(t[1][-40:]), "nft": int(t[2], 16), "amount": _word(data, 0)}
    if t0 == T_RELEASED and len(t) >= 3 and len(data) >= 64:
        return {**base, "kind": "release", "nft": int(t[1], 16), "amount": _word(data, 0)}
    if t0 == T_CLAWED and len(t) >= 2 and len(data) >= 64:
        return {**base, "kind": "claw", "nft": int(t[1], 16), "amount": _word(data, 0)}
    return None


def increase_calls(tx_input: str) -> list[tuple[int, int]]:
    """Every increaseBond(tokenId, amount) call found in a transaction's input, direct or wrapped in a multisig / router call."""
    h = (tx_input or "0x")[2:].lower()
    out, i = [], 0
    while True:
        i = h.find(SEL_INCREASE, i)
        if i < 0:
            return out
        body = h[i + 8:i + 8 + 128]
        if len(body) == 128:
            out.append((int(body[:64], 16), int(body[64:], 16)))
        i += 8


# ------------------------------------------------------------------------------------------------ database helpers
def _state(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT last_block, complete, checked_block, mismatches FROM bond_flows_state WHERE id = 1")
        r = cur.fetchone()
    conn.rollback()
    return {"last_block": r[0], "complete": bool(r[1]), "checked_block": r[2], "mismatches": r[3]} if r else \
           {"last_block": None, "complete": False, "checked_block": None, "mismatches": None}


def _save_state(cur, last_block: int, complete: bool) -> None:
    cur.execute("""INSERT INTO bond_flows_state (id, last_block, complete, updated_at) VALUES (1, %s, %s, now())
                   ON CONFLICT (id) DO UPDATE SET last_block = EXCLUDED.last_block, complete = EXCLUDED.complete, updated_at = now()""",
                (last_block, complete))


def _times(conn, client, events: list[dict]) -> dict[int, datetime]:
    """block number -> time of every event: from our own transfers (same transaction), else the log, else the node."""
    out: dict[int, datetime] = {}
    txs = sorted({e["tx"] for e in events})
    with conn.cursor() as cur:
        for i in range(0, len(txs), 5000):
            cur.execute("SELECT block_number, block_time FROM transfers WHERE chain_id = %s AND tx_hash = ANY(%s::bytea[])",
                        (CHAIN_ID, [psycopg2.Binary(x) for x in txs[i:i + 5000]]))
            for bn, bt in cur.fetchall():
                out[bn] = bt
    for e in events:
        if e["block"] not in out and e["ts"]:
            out[e["block"]] = datetime.fromtimestamp(e["ts"], timezone.utc)
    missing = sorted({e["block"] for e in events} - set(out))
    if missing:
        for bn, ts in client.get_block_timestamps(missing).items():
            out[bn] = datetime.fromtimestamp(ts, timezone.utc)
    return out


def _store_events(conn, client, events: list[dict], anoms: list, log) -> int:
    if not events:
        return 0
    times = _times(conn, client, events)
    with conn.cursor() as cur:
        creates = [e for e in events if e["kind"] == "create"]
        if creates:
            psycopg2.extras.execute_values(cur, "INSERT INTO bond_owner (nft_id, owner, created_at, block_number) VALUES %s "
                                                "ON CONFLICT (nft_id) DO UPDATE SET owner = EXCLUDED.owner",
                                           [(e["nft"], psycopg2.Binary(e["owner"]), times[e["block"]], e["block"]) for e in creates])
        ids = sorted({e["nft"] for e in events})
        cur.execute("SELECT nft_id, owner FROM bond_owner WHERE nft_id = ANY(%s)", (ids,))
        owners = {i: bytes(o) for i, o in cur.fetchall()}
        rows = []
        for e in events:
            owner = owners.get(e["nft"])
            if owner is None:
                anoms.append((f"bondflows:noowner:{e['nft']}", "bond flows / unknown bond",
                              f"bond #{e['nft']}: a {e['kind']} of {e['amount'] / 1e18:,.4f} RIZE (block {e['block']:,}) but no creation was read"))
                continue
            if e["amount"] == 0:
                continue
            rows.append((psycopg2.Binary(e["tx"]), e["log_index"], e["kind"], e["nft"], psycopg2.Binary(owner), e["block"], times[e["block"]],
                         e["amount"] if e["kind"] == "create" else -e["amount"]))
        if rows:
            psycopg2.extras.execute_values(cur, "INSERT INTO bond_flows (tx_hash, log_index, kind, nft_id, owner, block_number, block_time, delta) "
                                                "VALUES %s ON CONFLICT DO NOTHING", rows)
    return len(rows)


def _increases(conn, client, lo: int, hi: int, anoms: list, log) -> tuple[int, int]:
    """Deposits into the contract that no BondCreated explains are increaseBond calls: read them from the transaction input.
    Returns (stored, unattributed)."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT t.tx_hash, SUM(t.amount), COALESCE(f.s, 0), MIN(t.block_number), MIN(t.block_time)
              FROM transfers t
              LEFT JOIN (SELECT tx_hash, SUM(delta) FILTER (WHERE delta > 0) AS s FROM bond_flows GROUP BY tx_hash) f ON f.tx_hash = t.tx_hash
             WHERE t.chain_id = %s AND t.to_addr = %s AND t.block_number BETWEEN %s AND %s AND t.amount > 0
               AND NOT EXISTS (SELECT 1 FROM bond_flows_skipped k WHERE k.tx_hash = t.tx_hash)
             GROUP BY t.tx_hash, f.s
            HAVING SUM(t.amount) > COALESCE(f.s, 0)""", (CHAIN_ID, psycopg2.Binary(GOVERNANCE_BYTES), lo, hi))
        todo = [(bytes(r[0]), int(r[1]), int(r[2]), r[3], r[4]) for r in cur.fetchall()]
    stored = bad = 0
    for tx, paid, booked, bn, bt in todo:
        want = paid - booked
        try:
            obj = client.call("eth_getTransactionByHash", ["0x" + tx.hex()])
        except RpcError:
            raise
        calls = increase_calls((obj or {}).get("input", "0x")) if obj else []
        with conn.cursor() as cur:
            ids = sorted({n for n, _ in calls})
            cur.execute("SELECT nft_id, owner FROM bond_owner WHERE nft_id = ANY(%s)", (ids,)) if ids else None
            owners = {i: bytes(o) for i, o in cur.fetchall()} if ids else {}
            good = [(n, a) for n, a in calls if n in owners and a > 0]
            if good and sum(a for _, a in good) == want:
                psycopg2.extras.execute_values(cur, "INSERT INTO bond_flows (tx_hash, log_index, kind, nft_id, owner, block_number, block_time, delta) "
                                                    "VALUES %s ON CONFLICT DO NOTHING",
                                               [(psycopg2.Binary(tx), k, "increase", n, psycopg2.Binary(owners[n]), bn, bt, a) for k, (n, a) in enumerate(good)])
                stored += len(good)
            else:
                bad += 1
                cur.execute("INSERT INTO bond_flows_skipped (tx_hash, paid, booked) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                            (psycopg2.Binary(tx), paid, booked))
                anoms.append((f"bondflows:deposit:{tx.hex()}", "bond flows / unattributed deposit",
                              f"tx 0x{tx.hex()} (block {bn:,}): {want / 1e18:,.4f} RIZE went into the governance contract and no bond could be "
                              f"identified from the events or the call data"))
    return stored, bad


# ------------------------------------------------------------------------------------------------ scan
def scan(conn, client, chain, log, anoms: list, *, max_seconds: float = 600.0, log_cap: int = LOG_CAP_DEFAULT) -> dict:
    """Read the governance events from where the last scan stopped up to the block the transfers are synced to."""
    t0 = time.monotonic()
    with conn.cursor() as cur:
        cur.execute("SELECT last_block FROM chain_state WHERE chain_id = %s", (CHAIN_ID,))
        r = cur.fetchone()
    conn.rollback()
    head = r[0] if r else None
    if head is None:
        return {"scanned": False, "reason": "no synced block yet"}
    st = _state(conn)
    lo = START_BLOCK if st["last_block"] is None else max(START_BLOCK, st["last_block"] - chain.reorg_margin)
    if lo > head:
        return {"scanned": True, "events": 0, "increases": 0, "up_to": head, "complete": True}
    # the last blocks are read again every run (a reorganisation may have moved them): forget what was stored from there
    with conn.cursor() as cur:
        cur.execute("DELETE FROM bond_flows WHERE block_number >= %s", (lo,))
        cur.execute("DELETE FROM bond_owner WHERE block_number >= %s", (lo,))
        cur.execute("DELETE FROM bond_flows_skipped WHERE tx_hash IN (SELECT tx_hash FROM transfers WHERE chain_id = %s AND block_number >= %s)", (CHAIN_ID, lo))
    conn.commit()
    n_events = n_inc = n_bad = 0
    stats: dict = {}
    pos = lo
    while pos <= head:
        end = min(pos + WINDOW - 1, head)
        logs = fetch_logs_adaptive(client, GOVERNANCE, [[T_CREATED, T_RELEASED, T_CLAWED]], pos, end, log_cap, stats)
        events = [e for e in (decode_event(l) for l in logs) if e]
        n_events += _store_events(conn, client, events, anoms, log)
        s, b = _increases(conn, client, pos, end, anoms, log)
        n_inc, n_bad = n_inc + s, n_bad + b
        with conn.cursor() as cur:
            _save_state(cur, end, end >= head)
        conn.commit()
        pos = end + 1
        if pos <= head and time.monotonic() - t0 > max_seconds:
            log(f"Bond flows: time budget used, stopped at block {end:,} of {head:,} (the next run goes on)")
            return {"scanned": True, "events": n_events, "increases": n_inc, "unattributed": n_bad, "up_to": end, "complete": False}
    return {"scanned": True, "events": n_events, "increases": n_inc, "unattributed": n_bad, "up_to": head, "complete": True, "splits": stats.get("splits", 0)}


# ------------------------------------------------------------------------------------------------ check against the contract
def reconcile(conn, anoms: list, log) -> dict:
    """For every bond: flows up to the Top Holders snapshot block must equal bonded + queued read on the contract at that block."""
    st = _state(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT base_block FROM holders_meta WHERE id = 1")
        r = cur.fetchone()
    conn.rollback()
    snap = r[0] if r else None
    if not st["complete"] or snap is None or st["last_block"] is None or st["last_block"] < snap:
        return {"checked": False, "reason": "scan not complete or no snapshot"}
    if st["checked_block"] == snap:
        return {"checked": False, "reason": "already checked at this snapshot", "mismatches": st["mismatches"]}
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COALESCE(f.nft_id, b.nft_id), o.owner, COALESCE(f.s, 0), COALESCE(b.c, 0)
              FROM (SELECT nft_id, SUM(delta) AS s FROM bond_flows WHERE block_number <= %s GROUP BY nft_id) f
              FULL JOIN (SELECT nft_id, bonded + queued AS c FROM bonds) b ON b.nft_id = f.nft_id
              LEFT JOIN bond_owner o ON o.nft_id = COALESCE(f.nft_id, b.nft_id)
             WHERE COALESCE(f.s, 0) <> COALESCE(b.c, 0)
             ORDER BY ABS(COALESCE(f.s, 0) - COALESCE(b.c, 0)) DESC""", (snap,))
        diffs = cur.fetchall()
        cur.execute("DELETE FROM bond_flow_diffs")
        rows = [(i, psycopg2.Binary(bytes(o)) if o is not None else None, int(f), int(c), snap) for i, o, f, c in diffs]
        if rows:
            psycopg2.extras.execute_values(cur, "INSERT INTO bond_flow_diffs (nft_id, owner, flows, contract, block_number) VALUES %s", rows)
        cur.execute("UPDATE bond_flows_state SET checked_block = %s, mismatches = %s WHERE id = 1", (snap, len(diffs)))
    conn.commit()
    total = sum(abs(int(f) - int(c)) for _, _, f, c in diffs)
    if diffs:
        anoms.append((f"bondflows:diff:{len(diffs)}:{total}", "bond flows / contract",
                      f"Base block {snap:,}: {len(diffs)} bond(s) whose flows differ from the contract (total {total / 1e18:,.4f} RIZE); their owners' "
                      f"RIZE history is shown as approximate"))
        for i, o, f, c in diffs[:5]:
            anoms.append((f"bondflows:nft:{i}:{int(f) - int(c)}", "bond flows / bond",
                          f"bond #{i}: flows {int(f) / 1e18:,.4f} RIZE, contract {int(c) / 1e18:,.4f} RIZE (difference {(int(f) - int(c)) / 1e18:,.4f})"))
    log(f"Bond flows: checked against the contract at block {snap:,}: {len(diffs)} difference(s)")
    return {"checked": True, "block": snap, "mismatches": len(diffs)}


def update(conn, client, chain, log, anoms: list, *, max_seconds: float = 600.0, log_cap: int = LOG_CAP_DEFAULT) -> dict:
    res = scan(conn, client, chain, log, anoms, max_seconds=max_seconds, log_cap=log_cap)
    if res.get("scanned"):
        log(f"Bond flows: up to block {res['up_to']:,}  events {res['events']}  increases {res['increases']}"
            f"  unattributed {res.get('unattributed', 0)}  {'complete' if res['complete'] else 'in progress'}")
        res["check"] = reconcile(conn, anoms, log)
    return res
