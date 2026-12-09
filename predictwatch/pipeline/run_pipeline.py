"""
Main pipeline: fetch from both sources, store a timestamped snapshot.

Storage: Supabase Postgres (free tier). The pipeline connects over the
network using a connection string from the DATABASE_URL environment
variable, so nothing is committed back to the repo and the future
website can query the same live database directly.
"""
import os
import sys
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

import fetch_polymarket_leaderboard
import fetch_polymarket_closed_positions
import fetch_polymarket_activity
import realized_pnl
import sirtio_score

SCHEMA = """
CREATE TABLE IF NOT EXISTS trader_leaderboard_snapshots (
    id BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'polymarket',
    rank INTEGER,
    wallet TEXT NOT NULL,
    username TEXT,
    volume DOUBLE PRECISION,
    pnl DOUBLE PRECISION,
    fetched_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wallet ON trader_leaderboard_snapshots(wallet);
CREATE INDEX IF NOT EXISTS idx_leaderboard_fetched_at ON trader_leaderboard_snapshots(fetched_at);
-- Was append-only (a new row per wallet every single run, forever) --
-- same unbounded-growth pattern as market_snapshots before its
-- 2026-08-14 fix, just never patched here. Contributed to hitting
-- Supabase's free-tier Database Size cap (98% of 0.5GB) alongside the
-- egress cap fix on 2026-08-16. Switched to one row per (source,
-- wallet), upserted in place.
-- REQUIRES a ONE-TIME manual cleanup in Supabase first -- this table
-- almost certainly already has duplicate (source, wallet) pairs from
-- every past daily run, and CREATE UNIQUE INDEX fails outright against
-- existing duplicates (same gotcha documented on market_snapshots
-- above). Run this in the Supabase SQL editor BEFORE deploying the
-- pipeline change below, or every run will fail at cur.execute(SCHEMA):
--
--   DELETE FROM trader_leaderboard_snapshots a USING trader_leaderboard_snapshots b
--   WHERE a.source = b.source AND a.wallet = b.wallet
--   AND a.fetched_at < b.fetched_at;
--
-- (keeps only the most-recent row per source+wallet, deletes the rest)
CREATE UNIQUE INDEX IF NOT EXISTS idx_leaderboard_source_wallet
    ON trader_leaderboard_snapshots(source, wallet);

CREATE TABLE IF NOT EXISTS trader_closed_positions_snapshots (
    id BIGSERIAL PRIMARY KEY,
    wallet TEXT NOT NULL,
    condition_id TEXT,
    market_title TEXT,
    outcome TEXT,
    avg_price DOUBLE PRECISION,
    cur_price DOUBLE PRECISION,
    total_bought DOUBLE PRECISION,
    realized_pnl DOUBLE PRECISION,
    percent_return_approx DOUBLE PRECISION,
    closed_at TIMESTAMPTZ,
    end_date TEXT,
    fetched_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_closed_positions_wallet ON trader_closed_positions_snapshots(wallet);
CREATE UNIQUE INDEX IF NOT EXISTS idx_closed_positions_wallet_condition
    ON trader_closed_positions_snapshots(wallet, condition_id);

CREATE TABLE IF NOT EXISTS trader_realized_pnl_events (
    id BIGSERIAL PRIMARY KEY,
    wallet TEXT NOT NULL,
    condition_id TEXT,
    asset TEXT NOT NULL,
    market_title TEXT,
    outcome TEXT,
    event_type TEXT NOT NULL,
    price DOUBLE PRECISION,
    size DOUBLE PRECISION,
    avg_cost DOUBLE PRECISION,
    realized_pnl DOUBLE PRECISION,
    closed_at TIMESTAMPTZ,
    transaction_hash TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL
);
-- No bare (wallet) index: idx_realized_pnl_wallet_closed_at covers it.
CREATE INDEX IF NOT EXISTS idx_realized_pnl_closed_at ON trader_realized_pnl_events(closed_at);
-- transaction_hash uniquely identifies a real TRADE_SELL/REDEEM event.
-- FORCE_CLOSE_RESOLVED rows (which have no real transaction) use a
-- deterministic synthetic hash instead of a fetch-time value -- so a
-- rerun updates the same row (refreshed closed_at/pnl) instead of
-- inserting a new duplicate every single pipeline run.
-- Unique on a 16-byte md5 of the three columns (2026-11-16). The old
-- (wallet, asset, transaction_hash) index was ~100 MB of the 500 MB free
-- tier. REALIZED_PNL_INSERT_SQL's ON CONFLICT must match this expression.
-- Do NOT re-add the old index here: this SQL runs every pipeline start.
CREATE UNIQUE INDEX IF NOT EXISTS uq_realized_pnl_dedup_hash
    ON trader_realized_pnl_events ((md5(wallet || '|' || asset || '|' || transaction_hash)::uuid));

-- Tracks the latest activity timestamp successfully fetched per wallet,
-- so the daily run only pulls NEW trade/redeem events since last time
-- instead of re-walking up to 2 years of history from scratch every
-- single day. A wallet with no row here is treated as brand new (full
-- 2-year backfill); a wallet with a row only fetches forward from
-- last_activity_ts. See fetch_polymarket_activity.py's run() for how
-- this gets used.
CREATE TABLE IF NOT EXISTS wallet_fetch_state (
    wallet TEXT PRIMARY KEY,
    last_activity_ts BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

-- Persists each wallet's open (never sold/redeemed) position ledger
-- state between runs -- tokens/cost basis per asset, as a JSON blob
-- (structure mirrors realized_pnl.py's in-memory `positions` dict).
-- Required for incremental fetching to stay correct: a position bought
-- before this run's watermark and sold/redeemed after it needs its
-- real prior cost basis restored, not reconstructed from zero, or its
-- realized PnL would be silently skipped/wrong. See realized_pnl.py's
-- build_realized_pnl_events for the full reasoning.
CREATE TABLE IF NOT EXISTS wallet_open_ledger (
    wallet TEXT PRIMARY KEY,
    positions_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
-- total_open_cost, added 2026-08-29 alongside wallet_score_stats below:
-- a precomputed scalar sum of positions_json's per-asset "cost" values,
-- maintained by save_wallet_open_ledger (which already holds the
-- positions dict in memory at write time, so summing it there is
-- free). Lets sirtio_score.py's fetch_open_cost_basis read one float
-- column per wallet instead of the full positions_json blob for every
-- tracked wallet on every run -- see wallet_score_stats below for why
-- full reads on every run stopped being affordable once this pipeline
-- moved from daily to hourly.
ALTER TABLE wallet_open_ledger ADD COLUMN IF NOT EXISTS total_open_cost DOUBLE PRECISION NOT NULL DEFAULT 0;

-- Cached per-wallet sufficient statistics (n, sum, sum-of-squares) for
-- the 30-day realized-PnL return distribution that feeds Sirtio Score's
-- population stats (mu/sigma2/tau2 in sirtio_score.py) -- added
-- 2026-08-29 so moving from daily to hourly runs doesn't mean
-- re-aggregating the ENTIRE trader_realized_pnl_events table 24x more
-- often for an answer that's almost always unchanged. Only wallets with
-- new realized-pnl activity this run, a wallet never cached before, or
-- a wallet whose row here has gone stale get re-aggregated from the
-- real ledger (small, filtered queries); everyone else's contribution
-- to the population stats comes straight from this table, which is one
-- row per wallet rather than one row per closed position. See
-- sirtio_score.py's fetch_position_returns for the full mechanics,
-- including why staleness has to be time-based (a position can age OUT
-- of the rolling 30-day window with no new event at all, so even an
-- unchanged wallet needs an occasional re-check).
CREATE TABLE IF NOT EXISTS wallet_score_stats (
    wallet TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    sum_returns DOUBLE PRECISION NOT NULL,
    sumsq_returns DOUBLE PRECISION NOT NULL,
    wallet_pnl DOUBLE PRECISION NOT NULL,
    wallet_closed_cost DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

-- Sirtio Score v2 (Bayesian shrinkage + Z-score) -- one row per wallet,
-- computed once per pipeline run by sirtio_score.py against the full
-- 30-day ledger, not live SQL per page load. The site reads this table
-- directly instead of deriving the score itself.
CREATE TABLE IF NOT EXISTS trader_sirtio_scores (
    id BIGSERIAL PRIMARY KEY,
    wallet TEXT NOT NULL,
    position_count INTEGER NOT NULL,
    avg_edge_pct DOUBLE PRECISION,
    shrunk_edge_pct DOUBLE PRECISION,
    z_score DOUBLE PRECISION,
    realized_pnl_30d DOUBLE PRECISION,
    -- open_cost_basis/open_fraction, added 2026-08-28: realized_pnl_30d/
    -- avg_edge_pct above are built ENTIRELY from CLOSED positions (see
    -- sirtio_score.py's fetch_position_returns) -- for an active wallet
    -- that keeps most of its capital continuously deployed, that can be
    -- a small, self-selected slice of its real exposure. open_cost_basis
    -- is that same wallet's still-open (unresolved) cost basis from
    -- wallet_open_ledger; open_fraction = open / (open + closed). Found
    -- live 2026-08-28 investigating why our realized_pnl_90d for the
    -- #1-ranked wallet didn't match Polymarket's own leaderboard pnl for
    -- the same wallet (~13x gap, not explained by window length alone):
    -- that wallet had $2.54M of open cost basis against $1.74M of
    -- realized gain, and 108 of 138 then-scored wallets (78%) had OVER
    -- HALF their real capital sitting in positions the score never sees.
    -- Transparency data only -- NOT fed into avg_edge_pct/z_score/
    -- sirtio_score (see fetch_open_cost_basis's docstring for why not).
    open_cost_basis DOUBLE PRECISION,
    open_fraction DOUBLE PRECISION,
    sirtio_score DOUBLE PRECISION,
    computed_at TIMESTAMPTZ NOT NULL,
    leaderboard_snapshot_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_sirtio_scores_wallet_computed
    ON trader_sirtio_scores(wallet, computed_at DESC);

-- One row per (wallet, day) -- captures each wallet's leaderboard rank
-- and Sirtio Score once per pipeline run, purely so the site can show
-- how a trader's rank moved since the previous day. trader_leaderboard_snapshots
-- can't answer that on its own: it's upserted in place (one row per
-- wallet, overwritten every run) to keep storage bounded, so no prior
-- day's rank survives there for a wallet still active today. Bounded
-- growth: roughly one row per tracked wallet per day, pruned after 30
-- days (see prune_old_rank_snapshots) since only yesterday's row is
-- ever actually read.
CREATE TABLE IF NOT EXISTS trader_daily_ranks (
    id BIGSERIAL PRIMARY KEY,
    wallet TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    rank INTEGER NOT NULL,
    sirtio_score DOUBLE PRECISION,
    computed_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_ranks_wallet_date
    ON trader_daily_ranks(wallet, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_daily_ranks_date
    ON trader_daily_ranks(snapshot_date);

-- One row per pipeline run -- lets us watch mu/sigma2/tau2/k drift over
-- time as the wallet pool and their real track records change, and is
-- the actual source for picking real tier cutoffs (Elite/Great/etc.)
-- off real output instead of guessing.
CREATE TABLE IF NOT EXISTS sirtio_score_population_stats (
    id BIGSERIAL PRIMARY KEY,
    mu DOUBLE PRECISION,
    sigma2 DOUBLE PRECISION,
    tau2 DOUBLE PRECISION,
    k DOUBLE PRECISION,
    n_wallets INTEGER,
    computed_at TIMESTAMPTZ NOT NULL
);

-- Tracks each pipeline run's outcome, independent of any individual
-- table's data -- added 2026-08-16 so the site can show a real "last
-- refreshed" timestamp. Deliberately NOT derived from MAX(fetched_at)
-- on trader_realized_pnl_events/etc: every stage in
-- run() below already catches its own exceptions and continues (by
-- design -- a Kalshi failure shouldn't block Polymarket), so a table
-- can have a fresh fetched_at even on a run where something else
-- failed. status='running' is written the moment a run starts;
-- status='success' is only written if EVERY stage completed without
-- hitting its except block. The site should only ever read the most
-- recent status='success' row -- a 'running' or 'failed' row means
-- don't trust it as "current."
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'running'
);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status_completed
    ON pipeline_runs(status, completed_at DESC);
"""

LEADERBOARD_INSERT_SQL = """
INSERT INTO trader_leaderboard_snapshots
(source, rank, wallet, username, volume, pnl, fetched_at)
VALUES (%(source)s, %(rank)s, %(wallet)s, %(username)s, %(volume)s, %(pnl)s, %(fetched_at)s)
ON CONFLICT (source, wallet) DO UPDATE SET
    rank = EXCLUDED.rank,
    username = EXCLUDED.username,
    volume = EXCLUDED.volume,
    pnl = EXCLUDED.pnl,
    fetched_at = EXCLUDED.fetched_at
"""

CLOSED_POSITIONS_INSERT_SQL = """
INSERT INTO trader_closed_positions_snapshots
(wallet, condition_id, market_title, outcome, avg_price, cur_price,
 total_bought, realized_pnl, percent_return_approx, closed_at, end_date, fetched_at)
VALUES (%(wallet)s, %(condition_id)s, %(market_title)s, %(outcome)s, %(avg_price)s,
        %(cur_price)s, %(total_bought)s, %(realized_pnl)s, %(percent_return_approx)s,
        %(closed_at)s, %(end_date)s, %(fetched_at)s)
ON CONFLICT (wallet, condition_id) DO UPDATE SET
    market_title = EXCLUDED.market_title,
    outcome = EXCLUDED.outcome,
    avg_price = EXCLUDED.avg_price,
    cur_price = EXCLUDED.cur_price,
    total_bought = EXCLUDED.total_bought,
    realized_pnl = EXCLUDED.realized_pnl,
    percent_return_approx = EXCLUDED.percent_return_approx,
    closed_at = EXCLUDED.closed_at,
    end_date = EXCLUDED.end_date,
    fetched_at = EXCLUDED.fetched_at
"""

REALIZED_PNL_INSERT_SQL = """
INSERT INTO trader_realized_pnl_events
(wallet, condition_id, asset, market_title, outcome, event_type, price,
 size, avg_cost, realized_pnl, closed_at, transaction_hash, fetched_at)
VALUES (%(wallet)s, %(condition_id)s, %(asset)s, %(market_title)s, %(outcome)s,
        %(event_type)s, %(price)s, %(size)s, %(avg_cost)s, %(realized_pnl)s,
        %(closed_at)s, %(transaction_hash)s, %(fetched_at)s)
-- Matches uq_realized_pnl_dedup_hash, a unique index on a 16-byte hash of
-- the same three columns (2026-11-16). The old 3-text-column index was
-- 109 MB of a 500 MB free-tier database.
ON CONFLICT ((md5(wallet || '|' || asset || '|' || transaction_hash)::uuid)) DO UPDATE SET
    market_title = EXCLUDED.market_title,
    outcome = EXCLUDED.outcome,
    event_type = EXCLUDED.event_type,
    price = EXCLUDED.price,
    size = EXCLUDED.size,
    avg_cost = EXCLUDED.avg_cost,
    realized_pnl = EXCLUDED.realized_pnl,
    closed_at = EXCLUDED.closed_at,
    fetched_at = EXCLUDED.fetched_at
"""


def start_pipeline_run() -> int:
    """
    Call once, at the very top of run(). Inserts a 'running' row and
    returns its id, so finish_pipeline_run can update the SAME row
    rather than guessing which one to close out (relevant once this
    runs every 2 hours -- concurrent/overlapping runs shouldn't be
    possible given GitHub Actions' default concurrency, but keying off
    a real id rather than "the latest running row" avoids relying on
    that assumption).
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(
                "INSERT INTO pipeline_runs (started_at, status) VALUES (%s, 'running') RETURNING id",
                (datetime.now(timezone.utc).isoformat(),),
            )
            run_id = cur.fetchone()[0]
        conn.commit()
        return run_id
    finally:
        conn.close()


def finish_pipeline_run(run_id: int, status: str):
    """
    status: 'success' if every stage in run() completed without
    hitting its except block, 'failed' otherwise. completed_at is set
    either way -- a failed run still finished executing, it just
    didn't finish cleanly, and leaving completed_at NULL forever on
    failure would make a real (non-crashed) failed run indistinguishable
    from one that's still actually running.
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(
                "UPDATE pipeline_runs SET completed_at = %s, status = %s WHERE id = %s",
                (datetime.now(timezone.utc).isoformat(), status, run_id),
            )
        conn.commit()
    finally:
        conn.close()


def get_connection():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print(
            "ERROR: DATABASE_URL environment variable is not set.\n"
            "Get this from Supabase: Project Settings -> Database -> Connection string "
            "(use the 'Transaction' pooler URI, port 6543, for serverless-style "
            "connections like GitHub Actions).\n"
            "Set it locally with: export DATABASE_URL='postgresql://...'\n"
            "Set it in GitHub Actions as a repo secret named DATABASE_URL."
        )
        sys.exit(1)
    return psycopg2.connect(db_url)


def fetch_latest_leaderboard_timestamp(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(fetched_at) FROM trader_leaderboard_snapshots")
        row = cur.fetchone()
        return row[0].isoformat() if row and row[0] else None


def fetch_followed_wallets(conn):
    """
    Wallets any site user follows (site/components/FollowButton.tsx writes
    to this table directly via Supabase, so it lives in the same Postgres
    database this pipeline connects to -- no separate credential needed).

    Followed wallets get merged into this run's wallet list (see run()
    below) so a trader doesn't stop getting fresh activity/scores just
    because they fell off Polymarket's own top-100 monthly leaderboard --
    a user who followed them still needs a live, updating page. Wrapped in
    a try/except at the call site: if the `follows` table doesn't exist
    yet in some environment, that shouldn't take down the whole pipeline
    run, just fall back to leaderboard-only wallets like before.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT wallet FROM follows WHERE wallet IS NOT NULL")
        return {row[0] for row in cur.fetchall()}


def fetch_top_scored_wallets(conn, limit=100):
    """
    Wallets currently in Sirtio's OWN top-{limit} by Sirtio Score --
    added 2026-08-25 alongside fetch_followed_wallets, to close a real
    gap it exposed. Activity-fetch eligibility was previously gated on
    being in THIS run's Polymarket top-100 monthly pull (leaderboard_
    wallets below) -- a completely different ranking than what the site
    actually surfaces traders by. A wallet could rank #2 on Sirtio's own
    leaderboard while having fallen off Polymarket's internal 30-day-
    profit list days earlier; its trader_realized_pnl_events ledger then
    silently froze at that point, forever, even as trader_sirtio_scores
    kept recomputing a fresh row for it daily off the now-stale ledger --
    confirmed live via Flipadelphia, whose ledger froze the exact day he
    fell off Polymarket's list while the site kept ranking him #2 with
    no indication anything had stopped updating.

    Latest score per wallet, ORDER BY sirtio_score DESC NULLS LAST,
    wallet ASC as a deterministic tiebreaker, computed off yesterday's
    scores at the start of each run (today's scores don't exist yet
    until this same run computes them further down). Bounded growth,
    same property fetch_followed_wallets already has: always ~limit
    wallets regardless of how many have ever been discovered, unlike
    "track every wallet forever" (rejected as unbounded -- see the
    2026-08-18 retention discussion referenced below) -- this just
    anchors the bound to Sirtio's own ranking instead of Polymarket's.

    Deliberately NOT ranked the same way site/lib/queries.ts ranks the
    public leaderboard anymore. getLeaderboard/getTraderStats gained a
    MIN_POSITIONS_FOR_RANKING floor on 2026-10-13 (see that constant's
    comment in site/lib/tiers.ts) that excludes/unranks wallets with
    too few resolved positions to trust a score against -- a display
    legibility gate, not a signal that a wallet's activity has stopped
    mattering. Applying that same floor here would be
    self-defeating: a wallet sitting just below it only ever crosses
    it by having its activity fetched and new resolved positions
    counted, so excluding it from this set would freeze its
    position_count below the floor forever -- the exact Flipadelphia-
    style "silently stopped updating" failure this function exists to
    prevent, just triggered by position count instead of falling off
    Polymarket's list. site/lib/queries.ts's raw_ranked CTE (used for
    is_tracked) already relies on this function staying unfloored --
    see its comment there.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH latest_scores AS (
                SELECT DISTINCT ON (wallet) wallet, sirtio_score
                FROM trader_sirtio_scores
                ORDER BY wallet, computed_at DESC
            )
            SELECT wallet
            FROM latest_scores
            WHERE sirtio_score IS NOT NULL
            ORDER BY sirtio_score DESC, wallet ASC
            LIMIT %s
            """,
            (limit,),
        )
        return {row[0] for row in cur.fetchall()}


def prune_old_sirtio_scores(conn, retention_days=90):
    """
    trader_sirtio_scores is append-only by design (see save_sirtio_scores)
    -- getTraderScoreHistory only ever charts the last 30 days, so full
    history beyond that is pure unused storage growth, same category of
    problem already fixed once for market_snapshots and
    trader_leaderboard_snapshots (see their upsert comments above).

    Deliberately NOT a blanket "delete anything older than N days": that
    would erase the *current* score for any wallet that hasn't been
    re-scored recently (e.g. a followed-but-currently-inactive trader),
    which is exactly the data this change is trying to keep alive. The
    EXISTS clause protects each wallet's single most-recent row
    unconditionally, however old it is -- only strictly-older rows for
    a wallet that already has a newer one get deleted.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM trader_sirtio_scores a
            WHERE a.computed_at < NOW() - (%s * INTERVAL '1 day')
              AND EXISTS (
                SELECT 1 FROM trader_sirtio_scores b
                WHERE b.wallet = a.wallet AND b.computed_at > a.computed_at
              )
            """,
            (retention_days,),
        )
        deleted = cur.rowcount
    conn.commit()
    return deleted


def save_daily_rank_snapshot(conn):
    """
    Writes today's rank + Sirtio Score for every wallet on the current
    leaderboard cohort into trader_daily_ranks, one row per
    (wallet, snapshot_date). This is what site/lib/queries.ts's
    getLeaderboard() reads as prev_rank to drive the leaderboard's
    up/down mover arrows.

    Ranking here must match getLeaderboard()'s own tie-break exactly
    (ORDER BY sirtio_score DESC NULLS LAST, then Polymarket rank ASC)
    so prev_rank means the same thing as the rank a visitor actually
    saw that day.

    ON CONFLICT (wallet, snapshot_date) DO UPDATE so re-running the
    pipeline more than once in a day (manual workflow_dispatch,
    retries) overwrites today's row instead of erroring or duplicating.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH latest_leaderboard_time AS (
                SELECT MAX(fetched_at) AS t FROM trader_leaderboard_snapshots
            ),
            latest_leaderboard AS (
                SELECT * FROM trader_leaderboard_snapshots
                WHERE fetched_at >= (SELECT t FROM latest_leaderboard_time) - INTERVAL '1 minute'
            ),
            latest_scores AS (
                SELECT DISTINCT ON (wallet) *
                FROM trader_sirtio_scores
                ORDER BY wallet, computed_at DESC
            ),
            ranked AS (
                SELECT
                    l.wallet,
                    ROW_NUMBER() OVER (
                        ORDER BY s.sirtio_score DESC NULLS LAST, l.rank ASC
                    ) AS rank,
                    s.sirtio_score
                FROM latest_leaderboard l
                LEFT JOIN latest_scores s ON s.wallet = l.wallet
            )
            INSERT INTO trader_daily_ranks
                (wallet, snapshot_date, rank, sirtio_score, computed_at)
            SELECT wallet, CURRENT_DATE, rank, sirtio_score, NOW()
            FROM ranked
            ON CONFLICT (wallet, snapshot_date) DO UPDATE SET
                rank = EXCLUDED.rank,
                sirtio_score = EXCLUDED.sirtio_score,
                computed_at = EXCLUDED.computed_at
            """
        )
        saved = cur.rowcount
    conn.commit()
    return saved


def prune_old_rank_snapshots(conn, retention_days=30):
    """
    trader_daily_ranks only ever needs to answer "what was this wallet's
    rank yesterday" -- unlike trader_sirtio_scores, no "always keep the
    latest row" exception is needed here, so this is a plain age-based
    delete.
    """
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM trader_daily_ranks WHERE snapshot_date < CURRENT_DATE - (%s * INTERVAL '1 day')",
            (retention_days,),
        )
        deleted = cur.rowcount
    conn.commit()
    return deleted


def prune_old_realized_pnl_events(conn, retention_days=30):
    """
    trader_realized_pnl_events is the raw trade-level ledger -- both
    consumers of it (sirtio_score.py's population computation and
    site/lib/queries.ts's getTraderPositions) only ever read
    closed_at >= NOW() - 30 days, so anything older is pure unused
    storage growth. Same category of bug already fixed for
    trader_leaderboard_snapshots and trader_closed_positions_snapshots
    (see their SCHEMA comments) -- this table just never got the same
    treatment, and was 409MB (73% of the whole 0.5GB free-tier cap) by
    2026-10-13 as a result.

    Window shrunk from 90 to 30 days on 2026-10-15: even with this
    prune already running correctly, the table was still 330MB/431K
    rows and the database as a whole was at 482MB against the free
    tier's 500MB cap, with no further bug to fix -- just the organic
    cost of a 90-day trade-level ledger. 30 days cuts row count by
    ~60% (258,410 of 431,115 rows were already >30 days old when this
    was measured), which is by far the single biggest lever available
    short of paying for more storage. This narrows what "Sirtio Score"
    and "90-day PnL" mean site-wide, not just a backend retention knob
    -- see site/lib/tiers.ts, the methodology page, and every "90-day"
    label across the site, all updated alongside this change. Scores
    need a full recompute against the new window, not just a prune --
    see run()'s wallet_score_stats cache-clear around this call.

    Plain age-based delete, not the "keep each wallet's latest row"
    pattern prune_old_sirtio_scores uses -- this table has no "current
    state" concept to protect (that's what wallet_open_ledger is for);
    every row here is a historical event, and events past the 30-day
    window are read by nothing.

    A row with closed_at IS NULL (rare -- only when the source activity
    event was missing a timestamp) is never matched by `<`, so it's
    left alone rather than deleted, same as it's already excluded from
    every 30-day read query.
    """
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM trader_realized_pnl_events WHERE closed_at < NOW() - (%s * INTERVAL '1 day')",
            (retention_days,),
        )
        deleted = cur.rowcount
    conn.commit()
    return deleted


def save_leaderboard_to_supabase(rows):
    # source defaulted here rather than assumed present on each row --
    # fetch_polymarket_leaderboard.py's exact row shape wasn't in hand
    # when this upsert was added, and the new SQL below requires the
    # key. Safe no-op if rows already include it.
    for r in rows:
        r.setdefault("source", "polymarket")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            psycopg2.extras.execute_batch(cur, LEADERBOARD_INSERT_SQL, rows)
        conn.commit()
    finally:
        conn.close()


def save_closed_positions_to_supabase(rows):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            psycopg2.extras.execute_batch(cur, CLOSED_POSITIONS_INSERT_SQL, rows)
        conn.commit()
    finally:
        conn.close()


def save_realized_pnl_to_supabase(rows):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            psycopg2.extras.execute_batch(cur, REALIZED_PNL_INSERT_SQL, rows)
        conn.commit()
    finally:
        conn.close()


def get_wallet_watermarks(wallets: list[str]) -> dict:
    """
    Load last-successfully-fetched activity timestamps for the given
    wallets from wallet_fetch_state. A wallet with no row here has
    never been successfully fetched before -- fetch_polymarket_activity
    treats an absent wallet as "needs full backfill" automatically, so
    this only needs to return whatever DOES exist, not fill in gaps.
    """
    if not wallets:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(
                "SELECT wallet, last_activity_ts FROM wallet_fetch_state WHERE wallet = ANY(%s)",
                (wallets,),
            )
            return {row[0]: row[1] for row in cur.fetchall()}
    finally:
        conn.close()


def save_wallet_watermarks(watermarks: dict):
    """
    Upsert new last-fetched timestamps so next run only pulls activity
    since this point for each wallet, instead of re-walking full
    history every day.
    """
    if not watermarks:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [
        {"wallet": w, "last_activity_ts": ts, "updated_at": now_iso}
        for w, ts in watermarks.items()
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            psycopg2.extras.execute_batch(
                cur,
                """
                INSERT INTO wallet_fetch_state (wallet, last_activity_ts, updated_at)
                VALUES (%(wallet)s, %(last_activity_ts)s, %(updated_at)s)
                ON CONFLICT (wallet) DO UPDATE SET
                    last_activity_ts = EXCLUDED.last_activity_ts,
                    updated_at = EXCLUDED.updated_at
                """,
                rows,
            )
        conn.commit()
    finally:
        conn.close()


def get_wallet_open_ledger(wallets: list[str]) -> dict:
    """
    Load each wallet's persisted open-position ledger state (see
    wallet_open_ledger in SCHEMA for why this exists). Returns
    wallet -> {asset: pos_dict}, matching realized_pnl.py's expected
    initial_open_positions shape exactly.
    """
    if not wallets:
        return {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(
                "SELECT wallet, positions_json FROM wallet_open_ledger WHERE wallet = ANY(%s)",
                (wallets,),
            )
            return {row[0]: row[1] for row in cur.fetchall()}
    finally:
        conn.close()


def save_wallet_open_ledger(new_open_positions: dict, processed_wallets: list):
    """
    Overwrite each wallet's open-ledger state with the freshly computed
    result from realized_pnl.run() -- NOT a merge, since the returned
    dict already IS the correct merge of prior state + this run's new
    events (see realized_pnl.run's docstring).

    processed_wallets: every wallet actually run through realized_pnl
    this pass (activity_wallets from the caller). Any wallet in this
    list but absent from new_open_positions had all its open positions
    resolved/force-closed this run -- its old wallet_open_ledger row is
    deleted rather than left stale, since a leftover row would make a
    future run wrongly restore already-settled positions as if still
    open. A wallet NOT in processed_wallets (e.g. skipped this run
    entirely) is left untouched either way.
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            if new_open_positions:
                now_iso = datetime.now(timezone.utc).isoformat()
                rows = [
                    {
                        "wallet": w,
                        "positions_json": psycopg2.extras.Json(positions),
                        "total_open_cost": sum(float(p.get("cost") or 0.0) for p in positions.values()),
                        "updated_at": now_iso,
                    }
                    for w, positions in new_open_positions.items()
                ]
                psycopg2.extras.execute_batch(
                    cur,
                    """
                    INSERT INTO wallet_open_ledger (wallet, positions_json, total_open_cost, updated_at)
                    VALUES (%(wallet)s, %(positions_json)s, %(total_open_cost)s, %(updated_at)s)
                    ON CONFLICT (wallet) DO UPDATE SET
                        positions_json = EXCLUDED.positions_json,
                        total_open_cost = EXCLUDED.total_open_cost,
                        updated_at = EXCLUDED.updated_at
                    """,
                    rows,
                )
            now_fully_closed = [w for w in processed_wallets if w not in new_open_positions]
            if now_fully_closed:
                cur.execute(
                    "DELETE FROM wallet_open_ledger WHERE wallet = ANY(%s)",
                    (now_fully_closed,),
                )
        conn.commit()
    finally:
        conn.close()


def prune_untracked_wallet_state(conn, tracked_wallets: set):
    """
    Delete wallet_open_ledger and wallet_fetch_state rows for any wallet
    NOT in this run's tracked set (leaderboard_wallets | top_scored_wallets
    | followed_wallets, computed in run() before this is called) -- the
    only three things that keep a wallet's activity getting re-fetched
    (see run()'s comment on "Still bounded growth" above them). A wallet
    that falls out of all three has nothing left that will ever fetch its
    activity again, so its ledger/watermark rows are pure dead weight --
    this was unbounded growth hiding behind a claim of bounded growth:
    wallet_open_ledger had no prune of its own (unlike market_snapshots,
    trader_realized_pnl_events, and trader_sirtio_scores, which each got
    one when they hit the same problem) even though the wallet SET
    feeding it is bounded. Confirmed live 2026-10-15: 539 of 639
    wallet_open_ledger rows belonged to wallets no longer in the tracked
    set, accounting for ~50MB of the table's ~94MB on-disk size, right as
    the database hit its storage cap.

    Both tables are deleted together, never just wallet_open_ledger alone:
    leaving wallet_fetch_state's watermark behind would make a future
    re-fetch of this wallet (score climbs back into the top 100, or it
    gets followed again) resume incrementally from that stale watermark
    with NO carried-forward open-position state -- silently dropping any
    position that was genuinely open at prune time, the exact
    Flipadelphia-style survivorship gap fetch_top_scored_wallets exists to
    prevent, just reintroduced via this prune instead of Polymarket's own
    list. Deleting wallet_fetch_state too forces a correct full backfill
    instead.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM wallet_open_ledger
            WHERE NOT (wallet = ANY(%(wallets)s))
            """,
            {"wallets": list(tracked_wallets)},
        )
        pruned_ledger = cur.rowcount
        cur.execute(
            """
            DELETE FROM wallet_fetch_state
            WHERE NOT (wallet = ANY(%(wallets)s))
            """,
            {"wallets": list(tracked_wallets)},
        )
        pruned_watermarks = cur.rowcount
    conn.commit()
    return pruned_ledger, pruned_watermarks


def save_sirtio_scores(results: list, pop_stats: dict, leaderboard_snapshot_at: str):
    if not results:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [{**r, "computed_at": now_iso, "leaderboard_snapshot_at": leaderboard_snapshot_at} for r in results]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            psycopg2.extras.execute_batch(
                cur,
                """
                INSERT INTO trader_sirtio_scores
                (wallet, position_count, avg_edge_pct, shrunk_edge_pct,
                 z_score, realized_pnl_30d, open_cost_basis, open_fraction,
                 sirtio_score, computed_at, leaderboard_snapshot_at)
                VALUES (%(wallet)s, %(position_count)s, %(avg_edge_pct)s,
                        %(shrunk_edge_pct)s, %(z_score)s, %(realized_pnl_30d)s,
                        %(open_cost_basis)s, %(open_fraction)s,
                        %(sirtio_score)s, %(computed_at)s, %(leaderboard_snapshot_at)s)
                """,
                rows,
            )
            cur.execute(
                """
                INSERT INTO sirtio_score_population_stats
                (mu, sigma2, tau2, k, n_wallets, computed_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (pop_stats["mu"], pop_stats["sigma2"], pop_stats["tau2"],
                 pop_stats["k"], pop_stats["n_wallets"], now_iso),
            )
        conn.commit()
    finally:
        conn.close()


def run():
    run_id = start_pipeline_run()
    stage_failures = []  # short labels; non-empty at the end means status='failed'

    try:
        try:
            leaderboard_rows = fetch_polymarket_leaderboard.run()
            print(f"Polymarket leaderboard: {len(leaderboard_rows)} traders")
            if leaderboard_rows:
                save_leaderboard_to_supabase(leaderboard_rows)
                print(f"Saved {len(leaderboard_rows)} leaderboard rows to Supabase")
        except Exception as e:
            print(f"Polymarket leaderboard fetch failed: {e}")
            stage_failures.append("leaderboard")
            leaderboard_rows = []

        # Wallet list, rewritten 2026-08-25 -- was Polymarket's leaderboard
        # UNION followed wallets; now Polymarket's leaderboard UNION
        # Sirtio's own top-100-by-score UNION followed wallets. Each piece
        # does a different job:
        #   - leaderboard_wallets (Polymarket's current top-100 monthly
        #     pull): DISCOVERY. A wallet can't be ranked by Sirtio Score
        #     until it's been scored at least once, and it can't be scored
        #     until its ledger has been fetched at least once -- this is
        #     the only source of genuinely new candidates.
        #   - top_scored_wallets (Sirtio's own top-100 by score, see
        #     fetch_top_scored_wallets above): RETENTION for traders who
        #     matter by OUR ranking. Without this, a wallet ranked #2 on
        #     Sirtio's own leaderboard could go stale forever the moment
        #     Polymarket's own internal list dropped it, even with zero
        #     followers -- confirmed live via Flipadelphia (see that
        #     function's docstring for the full incident).
        #   - followed_wallets: RETENTION for traders a real user cares
        #     about, regardless of either ranking.
        # Still bounded growth, same property as before: leaderboard_wallets
        # and top_scored_wallets are each capped at ~100 by construction,
        # and followed_wallets only grows via real user follows -- nowhere
        # close to "every wallet that has ever transiently ranked" (that
        # was rejected as unbounded, see the 2026-08-18 retention
        # discussion).
        leaderboard_wallets = {r["wallet"] for r in leaderboard_rows if r.get("wallet")}
        wallet_set_complete = True
        try:
            conn = get_connection()
            try:
                followed_wallets = fetch_followed_wallets(conn)
                top_scored_wallets = fetch_top_scored_wallets(conn, limit=100)
            finally:
                conn.close()
            print(f"Followed wallets to keep tracking: {len(followed_wallets)}")
            print(f"Sirtio top-100-by-score wallets to keep tracking: {len(top_scored_wallets)}")
        except Exception as e:
            print(f"Fetching followed/top-scored wallets failed: {e} -- continuing with "
                  f"leaderboard wallets only")
            followed_wallets = set()
            top_scored_wallets = set()
            wallet_set_complete = False
        wallets = list(leaderboard_wallets | top_scored_wallets | followed_wallets)

        try:
            if wallets:
                print(f"Fetching closed positions for {len(wallets)} tracked wallets...")
                # Skipped 2026-11-15: /closed-positions is retired (410 Gone) and this
                # stage only fed bot detection. The activity stage has its own
                # ACTIVITY_EVENT_CAP bot filter, so bots are still caught.
                closed_rows, bot_wallets = [], set()
                print(f"Polymarket closed positions: {len(closed_rows)} rows across {len(wallets)} wallets")
                # NOTE: no longer saved to Supabase as of 2026-08-16.
                # trader_closed_positions_snapshots was 357MB (73% of the
                # entire 0.5GB free-tier Database Size cap) despite nothing
                # on the site reading it -- the site moved off this table
                # on 2026-08-13 (see site/lib/queries.ts's comments on
                # getTraderStats/getTraderPositions) in favor of
                # trader_realized_pnl_events, which doesn't share this
                # table's survivorship bias. closed_rows is kept in memory
                # here only because bot_wallets (below) is derived from it
                # during this same fetch -- the persisted copy was pure
                # unused storage, same category as trader_positions_snapshots,
                # removed 2026-08-13 for the same reason.
        except Exception as e:
            print(f"Polymarket closed positions fetch failed: {e}")
            stage_failures.append("closed_positions")
            closed_rows, bot_wallets = [], set()

        # Bot filter: a wallet with an extreme resolved-position count in a
        # 30-day window isn't a human placing predictions -- it's almost
        # certainly a market-making / arbitrage script. These wallets were
        # dominating pipeline runtime (each one triggering huge pagination
        # above, and a huge full-history activity/ledger fetch below) without
        # representing the kind of trader this leaderboard is meant to
        # surface. bot_wallets comes straight from fetch_polymarket_closed_
        # positions.run() above, which now stops paginating a wallet the
        # moment its running count crosses BOT_POSITION_CAP, rather than
        # fetching everything first and judging afterward.
        if bot_wallets:
            print(f"Filtering out {len(bot_wallets)} likely-bot wallet(s) from the "
                  f"activity fetch (exceeded resolved-position cap): {sorted(bot_wallets)}")
        activity_wallets = [w for w in wallets if w not in bot_wallets]

        # Trade-level realized PnL -- the actual fix for /closed-positions'
        # survivorship bias (see fetch_polymarket_activity.py and
        # realized_pnl.py for the full reasoning). This is what the site's
        # "30-day PnL" leaderboard column should be computed from, not the
        # closed-positions table above, which only reflects wins.
        #
        # INCREMENTAL FETCHING, added 2026-08-14: without this, every run
        # (including a scheduled daily one) re-walks up to LOOKBACK_DAYS
        # (2 years) of full history for every wallet, forever -- that's what
        # drove pipeline runtime to 4.5+ hours before this fix. Watermarks
        # (wallet_fetch_state) track the last successfully-fetched point per
        # wallet, so a wallet seen before only fetches NEW activity since
        # then. A wallet seen for the first time still gets a full backfill.
        changed_wallets = set()  # wallets with new realized-pnl this run --
        # passed to sirtio_score.run() below so it only re-aggregates the
        # real ledger for wallets that actually changed (see
        # wallet_score_stats in SCHEMA above). Stays empty if this stage
        # is skipped or fails, which is the safe default -- sirtio_score
        # then falls back to its own never-cached/stale-cache checks.
        try:
            if activity_wallets:
                watermarks = get_wallet_watermarks(activity_wallets)
                new_wallet_count = len(activity_wallets) - len(watermarks)
                print(f"Fetching trade/redeem activity for {len(activity_wallets)} tracked wallets "
                      f"({len(watermarks)} incremental, {new_wallet_count} full backfill)...")
                wallet_events, activity_bot_wallets, new_watermarks = fetch_polymarket_activity.run(
                    activity_wallets, watermarks=watermarks
                )
                if activity_bot_wallets:
                    print(f"  {len(activity_bot_wallets)} additional wallet(s) hit the "
                          f"activity event cap (likely bot, caught here rather than by "
                          f"the closed-positions cap): {sorted(activity_bot_wallets)}")
                total_events = sum(len(v) for v in wallet_events.values())
                print(f"Polymarket activity: {total_events} trade/redeem events across {len(activity_wallets)} wallets")

                open_ledger = get_wallet_open_ledger(activity_wallets)
                print(f"Building realized PnL ledger ({len(open_ledger)} wallets carrying forward "
                      f"open-position state, including force-close of abandoned resolved positions)...")
                realized_rows, new_open_positions = realized_pnl.run(
                    wallet_events, initial_open_positions=open_ledger
                )
                print(f"Realized PnL: {len(realized_rows)} events across {len(activity_wallets)} wallets")
                changed_wallets = {r["wallet"] for r in realized_rows}
                if realized_rows:
                    now = datetime.now(timezone.utc).isoformat()
                    for r in realized_rows:
                        r["fetched_at"] = now
                    save_realized_pnl_to_supabase(realized_rows)
                    print(f"Saved {len(realized_rows)} realized PnL rows to Supabase")
                save_wallet_open_ledger(new_open_positions, activity_wallets)
                print(f"Saved open-ledger state for next run "
                      f"({len(new_open_positions)} wallets still have open positions)")
                if new_watermarks:
                    save_wallet_watermarks(new_watermarks)
                    print(f"Saved fetch watermarks for {len(new_watermarks)} wallets "
                          f"(next run will only fetch activity newer than this)")
        except Exception as e:
            print(f"Polymarket trade-level realized PnL fetch failed: {e}")
            stage_failures.append("realized_pnl")

        # Sirtio Score v2 (Bayesian shrinkage + Z-score) -- population stats
        # need to reflect every tracked wallet's current 30-day ledger, not
        # just wallets with new activity today. As of 2026-08-29 this is
        # incremental (see wallet_score_stats in SCHEMA above): only
        # changed_wallets, never-cached wallets, and stale cache entries get
        # re-read from the real ledger; everyone else comes from cache. See
        # sirtio_score.py for the full derivation.
        try:
            print(f"Computing Sirtio Score (Bayesian shrinkage + Z-score) -- "
                  f"incrementally refreshing {len(changed_wallets)} wallet(s) with new "
                  f"activity this run against the real ledger, plus never-cached/stale "
                  f"wallets, everyone else from cache...")
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(SCHEMA)
                results, pop_stats = sirtio_score.run(conn, changed_wallets=changed_wallets, all_wallets=wallets)
                latest_leaderboard_fetch = fetch_latest_leaderboard_timestamp(conn)
            finally:
                conn.close()
            print(f"  mu={pop_stats['mu']:.2f}  sigma2={pop_stats['sigma2']:.1f}  "
                  f"tau2={pop_stats['tau2']:.2f}  k={pop_stats['k']:.4f}  "
                  f"across {pop_stats['n_wallets']} wallets")
            if results:
                save_sirtio_scores(results, pop_stats, latest_leaderboard_fetch)
                print(f"Saved {len(results)} Sirtio Scores to Supabase")
        except Exception as e:
            print(f"Sirtio Score computation failed: {e}")
            stage_failures.append("sirtio_score")

        # Daily rank snapshot for the leaderboard's up/down mover arrows.
        # Not a fetch stage -- doesn't affect stage_failures, same
        # reasoning as the retention cleanup blocks below (a failure here
        # shouldn't mark an otherwise-good refresh as failed).
        try:
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(SCHEMA)
                saved = save_daily_rank_snapshot(conn)
            finally:
                conn.close()
            print(f"Saved {saved} trader_daily_ranks row(s) for today")
        except Exception as e:
            print(f"Daily rank snapshot save failed: {e}")

        # Retention cleanup, not a fetch stage -- doesn't affect
        # stage_failures/success status, since a failure here shouldn't
        # mark an otherwise-good refresh as failed.
        try:
            conn = get_connection()
            try:
                deleted = prune_old_sirtio_scores(conn)
            finally:
                conn.close()
            print(f"Pruned {deleted} trader_sirtio_scores row(s) older than "
                  f"90 days (each wallet's latest row is always kept)")
        except Exception as e:
            print(f"trader_sirtio_scores retention cleanup failed: {e}")

        try:
            conn = get_connection()
            try:
                deleted = prune_old_rank_snapshots(conn)
            finally:
                conn.close()
            print(f"Pruned {deleted} trader_daily_ranks row(s) older than 30 days")
        except Exception as e:
            print(f"trader_daily_ranks retention cleanup failed: {e}")

        try:
            conn = get_connection()
            try:
                deleted = prune_old_realized_pnl_events(conn)
            finally:
                conn.close()
            print(f"Pruned {deleted} trader_realized_pnl_events row(s) older than 30 days")
        except Exception as e:
            print(f"trader_realized_pnl_events retention cleanup failed: {e}")

        # Rebuild the trader page's precomputed positions (2026-12-09) from
        # the ledger, after the prune so the 30-day window is current. See
        # refresh_trader_positions() in Supabase and getTraderPositions in
        # site/lib/queries.ts. Small (~5 MB) and fully replaced each run.
        try:
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT refresh_trader_positions()")
                conn.commit()
            finally:
                conn.close()
            print("Refreshed trader_positions_display / trader_positions_summary")
        except Exception as e:
            print(f"trader positions refresh failed: {e}")
            stage_failures.append("trader_positions")

        # Early warning for the 500 MB Supabase free-tier cap (2026-11-16).
        try:
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_database_size(current_database())")
                    db_mb = cur.fetchone()[0] / 1048576
            finally:
                conn.close()
            flag = "WARNING: " if db_mb >= 400 else ""
            print(f"{flag}Database size: {db_mb:.0f} MB of 500 MB free tier")
        except Exception as e:
            print(f"Database size check failed: {e}")

        # Only prune wallet_open_ledger/wallet_fetch_state against this
        # run's tracked set when every source that feeds it actually
        # succeeded -- "leaderboard" in stage_failures or
        # wallet_set_complete False means `wallets` is an incomplete
        # picture of what's really still tracked, not genuine churn, and
        # pruning against it would wrongly delete ledger/watermark state
        # for wallets that are still tracked but just missing from this
        # one run's (failed) fetch.
        if wallet_set_complete and "leaderboard" not in stage_failures and wallets:
            try:
                conn = get_connection()
                try:
                    pruned_ledger, pruned_watermarks = prune_untracked_wallet_state(conn, set(wallets))
                finally:
                    conn.close()
                print(f"Pruned open-ledger state for {pruned_ledger} untracked wallet(s) "
                      f"and fetch watermarks for {pruned_watermarks} untracked wallet(s)")
            except Exception as e:
                print(f"wallet_open_ledger/wallet_fetch_state retention cleanup failed: {e}")

        if stage_failures:
            print(f"\nPipeline run completed with failures in: {stage_failures} "
                  f"-- NOT marking as a successful refresh.")
            finish_pipeline_run(run_id, "failed")
        else:
            print("\nPipeline run completed successfully -- all stages OK.")
            finish_pipeline_run(run_id, "success")

    except Exception as e:
        # Safety net for anything that escapes every stage-level
        # try/except above (a bug in the orchestration itself, not a
        # stage). Without this, an uncaught crash here would leave the
        # run's row stuck at status='running' forever instead of ever
        # resolving to 'failed'. Re-raised after marking failed so
        # GitHub Actions still shows a red X for a real crash.
        print(f"\nPipeline run crashed outside normal stage handling: {e}")
        finish_pipeline_run(run_id, "failed")
        raise


if __name__ == "__main__":
    run()