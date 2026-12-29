import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_player import Players, letter, prompt, read_answer
from gauntlet import claude_decks, claude_seats, convert, deck_id, parse, seating, winning_side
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


def question(options=3, against=None, low=0, high=1):
    return {"options": [f"option {i}" for i in range(options)], "against": against, "min": low, "max": high, "kind": "play",
            "log": [], "cards": {"Bolt": "3 damage"}, "table": "Turn 1", "question": "Choose"}


class ClaudeAnswers(unittest.TestCase):
    def test_one_choice(self):
        self.assertEqual(read_answer("PICK: 2\nWHY: It is  best.", question()), ("1", "It is best."))
        self.assertEqual(read_answer("**PICK:** **2**\n**WHY:** Best", question()), ("1", "Best"))
        self.assertEqual(read_answer("PICK: 0\nWHY: wait", question()), ("", "wait"))

    def test_answers_that_do_not_fit(self):
        for text, q in (("PICK: 4", question()), ("PICK: 1, 2", question()), ("PICK: 0", question(low=1)),
                        ("I would pass", question()), ("PICK: none of these", question()), ("", question())):
            self.assertIsNone(read_answer(text, q), text)

    def test_several_choices(self):
        self.assertEqual(read_answer("PICK: 3, 1\nWHY: x", question(high=2))[0], "2,0")
        self.assertEqual(read_answer("PICK: 2, 2", question(high=2))[0], "1")

    def test_an_amount_is_the_number_itself(self):
        q = {**question(options=0, high=5), "kind": "number"}
        self.assertEqual(read_answer("PICK: 0\nWHY: too dear", q), ("0", "too dear"))
        self.assertEqual(read_answer("PICK: 5", q)[0], "5")
        for bad in ("PICK: 6", "PICK: 1, 2", "PICK: none"):
            self.assertIsNone(read_answer(bad, q), bad)
        self.assertIn("from 0 to 5", prompt(q, set()))

    def test_pairs(self):
        q = question(against=["Ann", "Bob"], high=3)
        self.assertEqual(read_answer("PICK: 1>A, 3>B\nWHY: open", q), ("0>0,2>1", "open"))
        self.assertEqual(read_answer("PICK: 0\nWHY: hold", q), ("", "hold"))
        for bad in ("PICK: 1>C", "PICK: 4>A", "PICK: 1>A, 1>B", "PICK: 1"):
            self.assertIsNone(read_answer(bad, q), bad)

    def test_pairs_with_a_shared_letter(self):
        q = question(options=5, against=["Ann", "Bob"], high=5)
        self.assertEqual(read_answer("PICK: 1, 2, 3 > A, 5>B", q)[0], "0>0,1>0,2>0,4>1")
        self.assertIsNone(read_answer("PICK: 1>A, 3", q))

    def test_letters_go_past_z(self):
        self.assertEqual([letter(i) for i in (0, 25, 26, 27, 52)], ["A", "Z", "AA", "AB", "BA"])

    def test_a_card_is_explained_once_per_session(self):
        known = set()
        self.assertIn("3 damage", prompt(question(), known))
        self.assertNotIn("3 damage", prompt(question(), known))


class FakeSession:
    """Answers from a list instead of asking Claude."""
    replies, prompts, contexts = [], [], []

    def __init__(self, *_):
        self.known, self.context, self.cost = set(), 0, 0.0

    def ask(self, text):
        self.prompts.append(text)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        self.context = self.contexts.pop(0) if self.contexts else 1000
        return {"result": reply, "usage": {}, "modelUsage": {"claude-haiku-5-5": {}}}

    def close(self):
        pass


class ClaudeSeats(unittest.TestCase):
    def ask(self, replies, contexts=(), times=1, **changes):
        FakeSession.replies, FakeSession.prompts, FakeSession.contexts = list(replies), [], list(contexts)
        q = {**question(), "seat": 0, "name": "Ann", "turn": 3, "kind": "play", "deck": ["Bolt"], **changes}
        with tempfile.TemporaryDirectory() as d, mock.patch("claude_player.Session", FakeSession):
            players = Players("haiku", "low", Path(d) / "game-001-claude.json")
            lines = [players.answer(q) for _ in range(times)]
            players.close()
            return lines, json.loads((Path(d) / "game-001-claude.json").read_text())

    def test_an_amount_is_remembered(self):
        lines, _ = self.ask(["PICK: 0\nWHY: no"], kind="number", options=[], max=3)
        self.assertEqual(lines, ["ok\t0\tno"])

    def test_a_bad_answer_gets_a_reminder(self):
        lines, stats = self.ask(["no idea", "PICK: 1\nWHY: ok"])
        self.assertEqual((lines, stats["retries"], stats["fallbacks"]), (["ok\t0\tok"], 1, 0))
        self.assertNotIn("Turn 1", FakeSession.prompts[1])

    def test_a_fresh_session_gets_the_whole_question_again(self):
        self.ask(["no idea", "PICK: 1"], contexts=[90_000, 1000])
        self.assertIn("Turn 1", FakeSession.prompts[1])
        self.ask([TimeoutError("slow"), "PICK: 1"])
        self.assertIn("Turn 1", FakeSession.prompts[1])

    def test_the_game_stops_when_claude_is_no_use(self):
        lines, stats = self.ask(["no idea"] * 6, times=3)
        self.assertEqual((lines, stats["fallbacks"]), (["fallback", "fallback", "stop"], 3))


class AgainstForge(unittest.TestCase):
    def test_twelve_games_are_fair(self):
        decks, seats = [0] * 4, [0] * 4
        for game in range(12):
            for d in claude_decks(game, True):
                decks[d] += 1
            for seat in claude_seats(game, True):
                seats[seat] += 1
        self.assertEqual((decks, seats), ([6] * 4, [6] * 4))
        self.assertEqual((claude_decks(5, False), claude_seats(5, False)), ((0, 1, 2, 3), [0, 1, 2, 3]))

    def test_seats_follow_the_rotation(self):
        self.assertEqual((seating(1), claude_decks(1, True), claude_seats(1, True)), ([1, 2, 3, 0], (0, 2), [1, 3]))

    def test_the_win_goes_to_whoever_played_the_deck(self):
        # Seat 4 wins: deck 1 in the second game, which Claude plays, and deck 2 in the third, which it does not.
        log = WIN.replace("Ai(1)", "Ai(0)").replace("Ai(2)", "Ai(4)")
        for game, side in ((1, "Claude"), (2, "Forge")):
            r = {**parse(log, seating(game)), "claude_decks": [d + 1 for d in claude_decks(game, True)]}
            self.assertEqual((r["winner"], winning_side(r)), (seating(game)[3] + 1, side))
        self.assertIsNone(winning_side({"winner": None, "claude_decks": [1, 2]}))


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
