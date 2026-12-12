"""
Fetch Current Season Games from NBA API
Uses the LeagueGameFinder and BoxScore endpoints to get the current season's game logs,
keyed by the league's own player ids.

Usage:
    # Fetch the season's games
    python fetch_nba_current_games.py

    # Fetch and insert into database
    python fetch_nba_current_games.py --insert
"""

import argparse
import logging
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from nba.config.database import get_players_db_config
from nba.utils.season import current_nba_season, season_end_year

# Add utilities to path
sys.path.append(os.path.join(os.path.dirname(__file__), "..", "utilities"))
# Direct imports for specific endpoints
from nba_api.stats.endpoints import BoxScoreTraditionalV2, LeagueGameFinder
from nba_api_wrapper import NBAApiWrapper

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Database connection params
DB_CONFIG = get_players_db_config()


def minutes_played(value) -> int:
    """Whole minutes from a box score MIN value: "29:53", "29.000000:53", a number, or missing."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return 0
    text = str(value).strip()
    if not text:
        return 0
    return int(float(text.split(":")[0]))


def game_sides(game_rows: pd.DataFrame) -> Dict[str, Tuple[str, bool]]:
    """Each team's opponent and whether it is at home, from a game's MATCHUP texts.

    The game finder has one row per team: "BOS vs. WAS" on the home team's row and "WAS @ BOS"
    on the visitor's. Either row names both teams, so one row is enough for both sides.
    """
    sides: Dict[str, Tuple[str, bool]] = {}
    for matchup in game_rows["MATCHUP"].dropna():
        if " vs. " in matchup:
            home, away = (part.strip() for part in matchup.split(" vs. ", 1))
        elif " @ " in matchup:
            away, home = (part.strip() for part in matchup.split(" @ ", 1))
        else:
            continue
        sides[home] = (away, True)
        sides[away] = (home, False)
    return sides


class NBACurrentGameFetcher:
    """Fetches current season games from NBA API"""

    def __init__(self):
        self.api = NBAApiWrapper(requests_per_minute=15)
        self.conn = None
        self.player_logs = []
        self.games_processed = set()
        self.games_failed = set()

    def connect(self):
        """Establish database connection"""
        try:
            self.conn = psycopg2.connect(**DB_CONFIG)
            logger.info("Connected to the players schema")
        except (psycopg2.Error, KeyError, ValueError, TypeError) as e:
            logger.error(f"Database connection failed: {e}")
            raise

    def close(self):
        """Close database connection"""
        if self.conn:
            self.conn.close()
            logger.info("Database connection closed")

    def fetch_current_season_games(self, season: Optional[str] = None) -> pd.DataFrame:
        """
        Fetch all games for current season

        Args:
            season: Season string (e.g., "2025-26")

        Returns:
            DataFrame with game information
        """
        season = season or current_nba_season()
        logger.info(f"\nFetching games for {season} season...")

        try:
            time.sleep(2)
            games_finder = LeagueGameFinder(
                season_nullable=season,
                season_type_nullable="Regular Season",
                league_id_nullable="00",
            )

            df = games_finder.get_data_frames()[0]

            logger.info(f"Found {len(df)} game records")

            # Get unique games (each game appears twice, once per team)
            unique_games = df["GAME_ID"].nunique()
            logger.info(f"Unique games: {unique_games}")

            return df

        except (OSError, KeyError, ValueError, TypeError) as e:
            # A failed read is not a season without games: the caller must see the error.
            logger.error(f"Failed to fetch games: {e}")
            raise

    def fetch_box_score(self, game_id: str) -> Dict:
        """
        Fetch box score for a specific game

        Args:
            game_id: NBA game ID

        Returns:
            Dictionary with player and team stats
        """
        logger.info(f"  Fetching box score for game {game_id}...")

        try:
            time.sleep(2)  # Rate limit
            box_score = BoxScoreTraditionalV2(game_id=game_id)

            dfs = box_score.get_data_frames()

            return {
                "player_stats": dfs[0] if len(dfs) > 0 else pd.DataFrame(),
                "team_stats": dfs[1] if len(dfs) > 1 else pd.DataFrame(),
            }

        except (OSError, KeyError, ValueError, TypeError) as e:
            logger.warning(f"  Failed to fetch box score: {e}")
            self.games_failed.add(game_id)
            return {"player_stats": pd.DataFrame(), "team_stats": pd.DataFrame()}

    def parse_box_score(
        self,
        box_score: Dict,
        game_id: str,
        game_date: str,
        season: int,
        sides: Dict[str, Tuple[str, bool]],
    ) -> List[Dict]:
        """
        Parse box score into player game logs

        Args:
            box_score: Box score data
            game_id: Game ID
            game_date: Game date (YYYY-MM-DD)
            season: Season as its end year (2025-26 is 2026)
            sides: Each team's opponent and home flag (see game_sides); the box score itself
                does not say who was at home

        Returns:
            List of player game log dictionaries
        """
        player_stats = box_score["player_stats"]

        if player_stats.empty:
            logger.warning("    No player stats in box score")
            return []

        player_logs = []

        for _, row in player_stats.iterrows():
            try:
                # Players who did not play have no minutes
                minutes = minutes_played(row["MIN"])
                if minutes == 0:
                    continue

                team_abbrev = row["TEAM_ABBREVIATION"]
                if team_abbrev not in sides:
                    logger.warning(f"      No matchup known for {team_abbrev}; row skipped")
                    continue
                opponent_abbrev, is_home = sides[team_abbrev]

                player_log = {
                    "player_id": int(row["PLAYER_ID"]),
                    "game_id": game_id,
                    "game_date": game_date,
                    "season": season,
                    "team_abbrev": team_abbrev,
                    "opponent_abbrev": opponent_abbrev,
                    "is_home": is_home,
                    "minutes_played": minutes,
                    "points": int(row["PTS"]) if pd.notna(row["PTS"]) else 0,
                    "rebounds": int(row["REB"]) if pd.notna(row["REB"]) else 0,
                    "assists": int(row["AST"]) if pd.notna(row["AST"]) else 0,
                    "steals": int(row["STL"]) if pd.notna(row["STL"]) else 0,
                    "blocks": int(row["BLK"]) if pd.notna(row["BLK"]) else 0,
                    "turnovers": int(row["TO"]) if pd.notna(row["TO"]) else 0,
                    "three_pointers_made": int(row["FG3M"]) if pd.notna(row["FG3M"]) else 0,
                    "fg_made": int(row["FGM"]) if pd.notna(row["FGM"]) else 0,
                    "fg_attempted": int(row["FGA"]) if pd.notna(row["FGA"]) else 0,
                    "three_pt_attempted": int(row["FG3A"]) if pd.notna(row["FG3A"]) else 0,
                    "ft_made": int(row["FTM"]) if pd.notna(row["FTM"]) else 0,
                    "ft_attempted": int(row["FTA"]) if pd.notna(row["FTA"]) else 0,
                    "plus_minus": int(row["PLUS_MINUS"]) if pd.notna(row["PLUS_MINUS"]) else 0,
                }

                player_logs.append(player_log)

            except (KeyError, ValueError, TypeError) as e:
                logger.warning(f"      Failed to parse player: {e}")
                continue

        logger.info(f"    Parsed {len(player_logs)} player logs")
        return player_logs

    def insert_game_logs(self, game_logs: List[Dict]) -> int:
        """
        Insert game logs into database

        Args:
            game_logs: List of game log dictionaries

        Returns:
            Number of records inserted
        """
        if not game_logs:
            logger.warning("No game logs to insert")
            return 0

        cursor = self.conn.cursor()

        # Get valid player IDs
        cursor.execute("SELECT player_id FROM player_profile")
        valid_player_ids = set(row[0] for row in cursor.fetchall())
        logger.info(f"Found {len(valid_player_ids)} valid player IDs in database")

        # Prepare data
        insert_data = []
        skipped_players = set()

        for log in game_logs:
            # Skip if player not in database
            if log["player_id"] not in valid_player_ids:
                skipped_players.add(log["player_id"])
                continue

            insert_data.append(
                (
                    log["player_id"],
                    log["game_id"],
                    log["game_date"],
                    log["season"],
                    log["team_abbrev"],
                    log["opponent_abbrev"],
                    log["is_home"],
                    log["minutes_played"],
                    log["points"],
                    log["rebounds"],
                    log["assists"],
                    log["steals"],
                    log["blocks"],
                    log["turnovers"],
                    log["three_pointers_made"],
                    log["fg_made"],
                    log["fg_attempted"],
                    log["three_pt_attempted"],
                    log["ft_made"],
                    log["ft_attempted"],
                    log["plus_minus"],
                )
            )

        if not insert_data:
            logger.warning("No valid game logs to insert (all players skipped)")
            if skipped_players:
                logger.warning(f"Skipped {len(skipped_players)} players not in database")
            return 0

        # Insert with UPSERT
        insert_query = """
            INSERT INTO player_game_logs
            (player_id, game_id, game_date, season, team_abbrev, opponent_abbrev, is_home,
             minutes_played, points, rebounds, assists, steals, blocks, turnovers,
             three_pointers_made, fg_made, fg_attempted, three_pt_attempted,
             ft_made, ft_attempted, plus_minus)
            VALUES %s
            ON CONFLICT (player_id, game_id, game_date)
            DO UPDATE SET
                minutes_played = EXCLUDED.minutes_played,
                points = EXCLUDED.points,
                rebounds = EXCLUDED.rebounds,
                assists = EXCLUDED.assists,
                steals = EXCLUDED.steals,
                blocks = EXCLUDED.blocks,
                turnovers = EXCLUDED.turnovers,
                three_pointers_made = EXCLUDED.three_pointers_made,
                fg_made = EXCLUDED.fg_made,
                fg_attempted = EXCLUDED.fg_attempted,
                three_pt_attempted = EXCLUDED.three_pt_attempted,
                ft_made = EXCLUDED.ft_made,
                ft_attempted = EXCLUDED.ft_attempted,
                plus_minus = EXCLUDED.plus_minus
        """

        execute_values(cursor, insert_query, insert_data)
        self.conn.commit()

        logger.info(f"Inserted {len(insert_data)} game logs into database")

        if skipped_players:
            logger.warning(f"Skipped {len(skipped_players)} players not in database")

        return len(insert_data)

    def run(self, season: Optional[str] = None, insert: bool = False):
        """
        Main execution flow

        Args:
            season: Season to fetch
            insert: Whether to insert into database
        """
        season = season or current_nba_season()
        season_year = season_end_year(season)
        try:
            # Fetch games
            games_df = self.fetch_current_season_games(season)

            if games_df.empty:
                logger.warning("No games found")
                return

            # Get unique game IDs
            unique_game_ids = games_df["GAME_ID"].unique()
            logger.info(f"\nProcessing {len(unique_game_ids)} unique games...")

            # Process each game
            for i, game_id in enumerate(unique_game_ids, 1):
                # Get game info
                game_rows = games_df[games_df["GAME_ID"] == game_id]
                game_date = pd.to_datetime(game_rows.iloc[0]["GAME_DATE"]).strftime("%Y-%m-%d")

                logger.info(f"\n[{i}/{len(unique_game_ids)}] Game {game_id} ({game_date})")

                # Fetch box score
                box_score = self.fetch_box_score(game_id)

                # Parse player logs
                player_logs = self.parse_box_score(
                    box_score, game_id, game_date, season_year, game_sides(game_rows)
                )

                if player_logs:
                    self.player_logs.extend(player_logs)
                    self.games_processed.add(game_id)

            # Summary
            logger.info("\nFETCH SUMMARY:")
            logger.info(f"   Games processed: {len(self.games_processed)}")
            if self.games_failed:
                logger.warning(f"   Box scores not read: {len(self.games_failed)}")
            logger.info(f"   Player logs extracted: {len(self.player_logs)}")

            # Insert into database
            if insert and self.player_logs:
                logger.info("\nInserting into database...")
                self.insert_game_logs(self.player_logs)

                logger.info("\nSuccessfully fetched and stored current season games!")
            elif not insert:
                logger.info("\nFetch complete (use --insert to save to database)")

        except (psycopg2.Error, OSError, KeyError, ValueError, TypeError) as e:
            logger.error(f"Fetch failed: {e}")
            if self.conn:
                self.conn.rollback()
            raise


def main():
    parser = argparse.ArgumentParser(description="Fetch current season games from NBA API")
    parser.add_argument(
        "--season", type=str, default=None, help="Season to fetch (default: the current season)"
    )
    parser.add_argument(
        "--insert", action="store_true", help="Insert into database (default: False)"
    )

    args = parser.parse_args()

    fetcher = NBACurrentGameFetcher()

    try:
        fetcher.connect()
        fetcher.run(season=args.season, insert=args.insert)

    except (psycopg2.Error, OSError, KeyError, ValueError, TypeError) as e:
        logger.error(f"Failed: {e}")
        raise
    finally:
        fetcher.close()


if __name__ == "__main__":
    main()
