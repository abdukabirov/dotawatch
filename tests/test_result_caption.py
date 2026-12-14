import unittest
from unittest.mock import patch

from formatter import build_result_caption
from stratz_fetcher import normalize_match


class ResultCaptionScoreTests(unittest.TestCase):
    def assert_caption(self, details, radiant_won):
        radiant_name = details["radiant_name"]
        dire_name = details["dire_name"]
        series = "2:0" if radiant_won else "0:2"
        winner = radiant_name if radiant_won else dire_name
        score = "20 - 33" if radiant_name == "DO KONCA" else "33 - 20"
        self.assertEqual(
            build_result_caption({
                **details,
                "best_of": 3,
                "series_label": "BO3",
                "game_number": 2,
                "series_score": {"radiant": 2 if radiant_won else 0, "dire": 0 if radiant_won else 2},
                "score_includes_current": True,
            }),
            f"<b>Pro Match</b>\n\n{radiant_name} [{series}] {dire_name}\n"
            f"BO3 | Game 2\n\n<b>Winner:</b> <b>{winner}</b>\n"
            f"<b>Score:</b> {score}\n<b>Time:</b> 38:58",
        )

    def test_opendota_scores_match_caption_order(self):
        teams = ((101, "DO KONCA", 20), (202, "1win", 33))
        for radiant, dire in (teams, teams[::-1]):
            for radiant_won in (True, False):
                with self.subTest(radiant=radiant[1], radiant_won=radiant_won):
                    self.assert_caption({
                        "radiant_team_id": radiant[0],
                        "dire_team_id": dire[0],
                        "radiant_name": radiant[1],
                        "dire_name": dire[1],
                        "radiant_score": radiant[2],
                        "dire_score": dire[2],
                        "radiant_win": radiant_won,
                        "duration": 2338,
                    }, radiant_won)

    @patch("stratz_fetcher.get_hero_map", return_value={})
    @patch("stratz_fetcher.get_item_map", return_value={})
    def test_stratz_scores_follow_side_even_when_players_are_interleaved(self, _items, _heroes):
        teams = ((101, "DO KONCA", (3, 4, 2, 5, 6)), (202, "1win", (2, 8, 9, 3, 11)))
        for radiant, dire in (teams, teams[::-1]):
            for radiant_won in (True, False):
                with self.subTest(radiant=radiant[1], radiant_won=radiant_won):
                    players = []
                    for radiant_kills, dire_kills in zip(radiant[2], dire[2]):
                        players.append({"isRadiant": False, "kills": dire_kills})
                        players.append({"isRadiant": True, "kills": radiant_kills})
                    details = normalize_match({
                        "radiantTeam": {"id": radiant[0], "name": radiant[1]},
                        "direTeam": {"id": dire[0], "name": dire[1]},
                        "didRadiantWin": radiant_won,
                        "durationSeconds": 2338,
                        "players": players,
                    })
                    self.assertEqual(details["radiant_team"]["id"], radiant[0])
                    self.assertEqual(details["dire_team"]["id"], dire[0])
                    self.assertEqual(details["radiant_score"], sum(radiant[2]))
                    self.assertEqual(details["dire_score"], sum(dire[2]))
                    self.assert_caption(details, radiant_won)
