#!/usr/bin/env python3
"""
Load team game log box score stats from NBA API
Populates: fg_made, fg_attempted, three_pt_made, three_pt_attempted,
           ft_made, ft_attempted, rebounds, assists, turnovers
"""

import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import pandas as pd
import psycopg2

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from nba.config.database import get_games_db_config
from nba.utils.season import season_for_date, season_label

sys.path.append(str(Path(__file__).resolve().parent.parent / "utilities"))
from nba_api_wrapper import NBAApiWrapper

DB_CONFIG = get_games_db_config()

# team_game_logs column -> the API's team game log column
STAT_COLUMNS = (
    ("fg_made", "FGM"),
    ("fg_attempted", "FGA"),
    ("three_pt_made", "FG3M"),
    ("three_pt_attempted", "FG3A"),
    ("ft_made", "FTM"),
    ("ft_attempted", "FTA"),
    ("rebounds", "REB"),
    ("assists", "AST"),
    ("turnovers", "TOV"),
)


def season_type_of(game_id: str) -> str:
    """The API's season type for a game id: ids starting 004 are playoff games."""
    return "Playoffs" if str(game_id).startswith("004") else "Regular Season"


def team_ids(api: NBAApiWrapper) -> Dict[str, int]:
    """Team abbreviation -> the API's team id."""
    teams = api.get_all_teams()
    return {row["abbreviation"]: int(row["id"]) for _, row in teams.iterrows()}


def box_score_values(team_logs: pd.DataFrame, game_id: str) -> Optional[Tuple[int, ...]]:
    """The nine box score numbers of one game from a team's game log; None if it is not there."""
    if team_logs.empty:
        return None
    match = team_logs[team_logs["Game_ID"] == game_id]
    if match.empty:
        return None
    row = match.iloc[0]
    return tuple(int(row[api_column]) for _, api_column in STAT_COLUMNS)


def main():
    print("\n" + "=" * 80)
    print("LOADING TEAM GAME LOG BOX SCORES FROM NBA API")
    print("=" * 80 + "\n")

    api = NBAApiWrapper(requests_per_minute=15)
    conn = psycopg2.connect(**DB_CONFIG)
    cur = conn.cursor()

    # Every team game log that needs box score data, in one pass: a game the API does not
    # return is reported and left, and cannot hold back the rows after it
    cur.execute(
        "SELECT game_log_id, team_abbrev, game_id, game_date, opponent, is_home "
        "FROM team_game_logs WHERE fg_made IS NULL ORDER BY game_date, game_id;"
    )

    logs = cur.fetchall()
    print(f"Found {len(logs)} team game logs needing box score data")

    if len(logs) == 0:
        print("All team game logs already have box score data!")
        cur.close()
        conn.close()
        return 0

    ids = team_ids(api)
    assignments = ", ".join(f"{column} = %s" for column, _ in STAT_COLUMNS)

    fixed_count = 0
    for i, (log_id, team, game_id, game_date, opp, _is_home) in enumerate(logs, 1):
        try:
            print(f"[{i}/{len(logs)}] {game_date} {team} vs {opp}...", end=" ")

            if team not in ids:
                print("Team not known to the API")
                continue

            # One call per team and season; the wrapper caches it for the team's other games
            team_logs = api.get_team_game_logs(
                ids[team], season_label(season_for_date(game_date)), season_type_of(game_id)
            )
            values = box_score_values(team_logs, game_id)

            if values is None:
                print("Game not found in logs")
                continue

            cur.execute(
                f"UPDATE team_game_logs SET {assignments} WHERE game_log_id = %s;",
                (*values, log_id),
            )

            conn.commit()
            fixed_count += 1
            print(f"OK {values[0]}/{values[1]} FG, {values[6]} REB, {values[7]} AST")

        except (psycopg2.Error, OSError, KeyError, TypeError, ValueError) as e:
            print(f"Error: {e}")
            conn.rollback()
            continue

    print(f"\nUpdated {fixed_count}/{len(logs)} team game logs")

    # Show remaining work
    cur.execute("SELECT COUNT(*) FROM team_game_logs WHERE fg_made IS NULL;")
    remaining = cur.fetchone()[0]
    if remaining:
        print(f"WARNING {remaining} team game logs still need box score data")

    cur.close()
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
