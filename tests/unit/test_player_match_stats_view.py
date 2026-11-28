"""player_match_stats (migration 078) — the gates it must carry, and the sum it must equal.

Two layers, same split as the plausibility-audit suite:
1. the migration text itself is well-formed — pure file reading, always runs;
2. the migrated view in a disposable database returns the same totals as the
   hand-rolled GROUP BY for representative valid and excluded rows.
"""
from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

MIGRATION = _REPO_ROOT / "migrations" / "078_player_match_stats_view.sql"

# The hand-rolled query records_awards.py ran before the view existed. It is
# the behaviour contract: the view may be tidier, never different.
LEGACY_SUM_SQL = """
    SELECT r.match_id, pcs.player_guid,
           SUM(pcs.damage_given), SUM(pcs.kills), SUM(pcs.xp),
           SUM(pcs.gibs), SUM(pcs.revives_given), SUM(pcs.headshots),
           SUM(pcs.time_played_seconds)
    FROM player_comprehensive_stats pcs
    JOIN rounds r ON r.id = pcs.round_id
    WHERE pcs.round_number IN (1, 2)
      AND pcs.time_played_seconds > 0
      AND r.is_valid IS DISTINCT FROM FALSE
      AND r.round_status IS DISTINCT FROM 'orphan_r2'
      AND r.match_id IS NOT NULL
    GROUP BY r.match_id, pcs.player_guid
"""

VIEW_SUM_SQL = """
    SELECT match_id, player_guid,
           damage_given, kills, xp, gibs, revives_given, headshots,
           time_played_seconds
    FROM player_match_stats
"""


def _migration_text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def test_migration_exists_and_is_idempotent():
    """Re-running a migration must not fail the ledger's replay."""
    sql = _migration_text()
    assert "CREATE OR REPLACE VIEW player_match_stats" in sql


def test_view_carries_the_structural_gates():
    """These four are what keep a record from being built on a doubled or
    invalid row — the same gates records_awards.py used to spell out inline."""
    sql = _migration_text()
    for gate in (
        "pcs.round_number IN (1, 2)",
        "pcs.time_played_seconds > 0",
        "r.is_valid IS DISTINCT FROM FALSE",
        "r.round_status IS DISTINCT FROM 'orphan_r2'",
    ):
        assert gate in sql, f"view lost its {gate!r} gate"


def test_view_leaves_bot_policy_to_callers():
    """Baking the [BOT]/OMNIBOT filter in would make the view useless for the
    bot-round diagnostics that need exactly those rows. Checked as PREDICATES,
    not as words — the header prose explains this policy and would otherwise
    trip the assertion."""
    sql = _migration_text()
    assert "NOT LIKE '[BOT]" not in sql
    assert "NOT LIKE 'OMNIBOT" not in sql


def test_grants_are_role_guarded():
    """A fresh CI database has etlegacy_user but not website_app; an
    unguarded GRANT would abort the whole migration there."""
    sql = _migration_text()
    assert "pg_roles" in sql and "website_app" in sql


# ── DB-dependent: the view must equal the query it replaced ────────────────


@pytest.fixture(scope="module")
def db_conn(canonical_sql_db):
    with canonical_sql_db.cursor() as cur:
        # Exercise the migration itself, including replay, independently of the
        # view definition bundled with the schema snapshot.
        cur.execute(_migration_text())
        cur.execute(_migration_text())
        cur.execute("""
            INSERT INTO rounds (id, match_id, round_number, is_valid, round_status) VALUES
              (101, 'paired', 1, true, 'completed'),
              (102, 'paired', 2, true, 'completed'),
              (103, 'paired', 0, true, 'completed'),
              (104, 'orphan', 2, true, 'orphan_r2'),
              (105, 'invalid', 1, false, 'completed'),
              (106, NULL, 1, true, 'completed'),
              (107, 'single', 1, true, 'completed')
        """)
        cur.execute("""
            INSERT INTO player_comprehensive_stats
              (round_id, round_date, map_name, round_number, player_guid, player_name,
               damage_given, kills, xp, gibs, revives_given, headshots, time_played_seconds)
            SELECT r.id, '2026-11-27', 'supply', r.round_number, 'player', 'Player',
                   samples.damage, samples.kills, 3, 4, 5, 6, 60
            FROM rounds r
            JOIN (VALUES (101, 100, 1), (102, 200, 2), (103, 10000, 100),
                         (104, 10000, 100), (105, 10000, 100), (106, 10000, 100),
                         (107, 400, 4)) samples(id, damage, kills) ON samples.id = r.id
        """)
        cur.execute("""
            INSERT INTO player_comprehensive_stats
              (round_id, round_date, map_name, round_number, player_guid, player_name,
               damage_given, kills, time_played_seconds)
            VALUES (101, '2026-11-27', 'supply', 1, 'spectator', 'Spectator', 10000, 100, 0)
        """)
    return canonical_sql_db


def test_view_equals_the_query_it_replaced(db_conn):
    """Row-for-row, column-for-column. A single differing row means a record
    on the site changed value the day the view went live."""
    with db_conn.cursor() as cur:
        cur.execute(LEGACY_SUM_SQL)
        legacy = {(r[0], r[1]): tuple(r[2:]) for r in cur.fetchall()}
        cur.execute(VIEW_SUM_SQL)
        view = {(r[0], r[1]): tuple(r[2:]) for r in cur.fetchall()}

    assert legacy == {
        ("paired", "player"): (300, 3, 6, 8, 10, 12, 120),
        ("single", "player"): (400, 4, 3, 4, 5, 6, 60),
    }
    assert set(view) == set(legacy), (
        f"match/player keys differ: {len(set(view) ^ set(legacy))} unmatched"
    )
    differing = [k for k in legacy if view[k] != legacy[k]]
    assert not differing, f"{len(differing)} rows differ, e.g. {differing[:3]}"


def test_view_reports_how_many_halves_a_row_covers(db_conn):
    """`halves` is what lets a caller demand a complete match; a value outside
    1..2 would mean the grouping key is wrong (two matches folded into one)."""
    with db_conn.cursor() as cur:
        cur.execute("SELECT match_id, player_guid, halves FROM player_match_stats ORDER BY match_id")
        assert cur.fetchall() == [("paired", "player", 2), ("single", "player", 1)]
