import json
import tempfile
import unittest
from pathlib import Path

from gauntlet import convert, deck_id, parse
from replay import build, load, shorten

WIN = """Turn: Turn 31 (Ai(2)-B)
Game Outcome: Ai(1)-A has lost because life total reached 0
Game Outcome: Ai(2)-B has won because all opponents have lost
Game Result: Game 1 ended in 45000 ms. Ai(2)-B has won!
"""
ALL_WON = "".join(f"Game Outcome: Ai({i})-X has won because all opponents have lost\n" for i in range(1, 5))
FAKE = ALL_WON + "Game Result: Game 1 ended in 70067 ms. Ai(3)-X has won!\n"


def card(name, category, quantity=1):
    return {"quantity": quantity, "categories": [category], "card": {"oracleCard": {"name": name}}}


class Parse(unittest.TestCase):
    def test_win_maps_seat_to_deck(self):
        r = parse(WIN, [2, 3, 0, 1])
        self.assertEqual((r["status"], r["winner"], r["turns"], r["game_s"]), ("won", 4, 31, 45.0))

    def test_expired_clock_is_never_a_win(self):
        r = parse("Stopping slow match as draw\n" + FAKE, [0, 1, 2, 3])
        self.assertEqual((r["status"], r["winner"]), ("timeout", None))

    def test_four_winners_is_an_error(self):
        self.assertEqual(parse(FAKE, [0, 1, 2, 3])["status"], "error")

    def test_win_by_card_effect(self):
        log = ("Game Outcome: Ai(1)-Has won it all has lost because an opponent has won by spell 'Oracle'\n"
               "Game Outcome: Ai(2)-B has won due to effect of 'Oracle'\n"
               "Game Outcome: Ai(3)-C has lost because an opponent has won by spell 'Oracle'\n"
               "Game Result: Game 1 ended in 5000 ms. Ai(2)-B has won!\n")
        r = parse(log, [0, 1, 2, 3])
        self.assertEqual((r["status"], r["winner"]), ("won", 2))

    def test_draw_crash_and_no_result(self):
        draw = "Game Result: Game 1 ended in a Draw! Took 900 ms.\n"
        self.assertEqual(parse(draw, [0, 1, 2, 3])["status"], "draw")
        self.assertEqual(parse("java.lang.NullPointerException: x\n\tat a.b(C.java:1)\n" + draw, [0, 1, 2, 3])["status"], "error")
        self.assertEqual(parse("", [0, 1, 2, 3])["status"], "error")

    def test_ai_thinking_timeout_is_not_a_crash(self):
        log = ("java.util.concurrent.TimeoutException\n"
               "\tat java.base/java.util.concurrent.FutureTask.get(FutureTask.java:206)\n"
               "\tat forge.ai.AiController.chooseSpellAbilitiesToPlayFromList(AiController.java:2930)\n"
               "Game Result: Game 1 ended in a Draw! Took 900 ms.\n")
        self.assertEqual(parse(log, [0, 1, 2, 3])["status"], "draw")


class Decks(unittest.TestCase):
    def test_links(self):
        for link in ("https://archidekt.com/decks/123/some_name", "https://archidekt.com/decks/123",
                     "archidekt.com/decks/123?x=1", "www.archidekt.com/decks/123#a", "123"):
            self.assertEqual(deck_id(link), "123")
        for link in ("https://moxfield.com/decks/123", "https://archidekt.com/search", ""):
            with self.assertRaises(SystemExit):
                deck_id(link)

    def test_convert(self):
        deck = {"name": "D", "categories": [{"name": "Maybeboard", "includedInDeck": False}],
                "cards": [card("Boss", "Commander"), card("Front // Back", "Land", 99), card("Idea", "Maybeboard")]}
        known = {"Boss": "Boss", "Front // Back": "Front", "Front": "Front"}
        self.assertEqual(convert(deck, known), ("D", {"Boss": 1}, {"Front": 99}, []))
        self.assertIn("Front // Back", convert(deck, {"Boss": "Boss"})[3][0])

    def test_sideboard_and_renamed_commander_category(self):
        deck = {"name": "D", "categories": [{"name": "Sideboard", "includedInDeck": True},
                                            {"name": "Leader", "includedInDeck": True, "isPremier": True}],
                "cards": [card("Boss", "Leader"), card("Land", "Land", 99), card("Extra", "Sideboard", 5)]}
        known = {n: n for n in ("Boss", "Land", "Extra")}
        self.assertEqual(convert(deck, known), ("D", {"Boss": 1}, {"Land": 99}, []))


class Replay(unittest.TestCase):
    ROWS = [{"kind": "players", "players": [{"id": 0, "name": "Ai(1)-A </script> - Set"}, {"id": 1, "name": "Ai(2)-B - Set"}]},
            {"kind": "card", "id": "7", "name": "Clone", "token": True},
            {"kind": "card", "id": "7~1", "name": "Copied", "token": True},
            {"kind": "play", "player": 0, "log": [["TURN", "Ai(2)-B - Set waits"]]}]

    def recording(self, tail=""):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "game-001.jsonl"
        path.write_text("\n".join(map(json.dumps, self.ROWS)) + "\n" + tail)
        return path

    def test_faces_stay_apart_and_a_cut_off_line_is_dropped(self):
        players, cards, steps = load(self.recording('{"kind":"pl'))
        self.assertEqual([cards["7"]["name"], cards["7~1"]["name"], len(steps)], ["Clone", "Copied", 1])

    def test_names_are_shortened_everywhere(self):
        players, _, steps = load(self.recording())
        shorten(players, steps)
        self.assertEqual([p["name"] for p in players], ["A </script>", "B"])
        self.assertEqual(steps[0]["log"][0][1], "B waits")

    def test_deck_name_cannot_close_the_script(self):
        page = build(self.recording()).read_text()
        self.assertNotIn("A </script>", page)
        self.assertIn("A <\\/script>", page)


if __name__ == "__main__":
    unittest.main()
