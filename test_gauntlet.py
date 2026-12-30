import contextlib
import http.client
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from model_player import PROVIDERS, CodexSession, GeminiSession, Players, Reply, Session, letter, problem, prompt, read_answer
from gauntlet import (convert, deck_id, deck_players, options, parse, pool_report, pool_seatings, read_opponents, rounds, schedule,
                      seat_players, seating, winning_player)
from replay import build, load, number_rounds, shorten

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


class Answers(unittest.TestCase):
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


class FakeSession(Session):
    """Answers from a list instead of asking a model."""
    replies, prompts, contexts = [], [], []

    def __init__(self, *_):
        super().__init__()

    def ask(self, text):
        self.prompts.append(text)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        self.context = self.contexts.pop(0) if self.contexts else 1000
        return Reply(reply, ["m-1"], 10, 0, 5)


class ModelSeats(unittest.TestCase):
    SEATS = ("claude:haiku", "codex:luna", "forge", "forge")

    def ask(self, replies, contexts=(), seats=(0,), **changes):
        FakeSession.replies, FakeSession.prompts, FakeSession.contexts = list(replies), [], list(contexts)
        q = {**question(), "name": "Ann", "turn": 3, "kind": "play", "deck": ["Bolt"], **changes}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(PROVIDERS, claude=FakeSession, codex=FakeSession):
            out = Path(d) / "game-001-models.json"
            players = Players("low", out, self.SEATS)
            lines = [players.answer({**q, "seat": seat}) for seat in seats]
            players.close()
            return lines, json.loads(out.read_text())

    def test_an_amount_is_remembered(self):
        lines, _ = self.ask(["PICK: 0\nWHY: no"], kind="number", options=[], max=3)
        self.assertEqual(lines, ["ok\t0\tno"])

    def test_a_bad_answer_gets_a_reminder(self):
        lines, stats = self.ask(["no idea", "PICK: 1\nWHY: ok"])
        stats = stats["claude:haiku"]
        self.assertEqual((lines, stats["retries"], stats["fallbacks"]), (["ok\t0\tok"], 1, 0))
        self.assertNotIn("Turn 1", FakeSession.prompts[1])

    def test_a_fresh_session_gets_the_whole_question_again(self):
        self.ask(["no idea", "PICK: 1"], contexts=[90_000, 1000])
        self.assertIn("Turn 1", FakeSession.prompts[1])
        self.ask([TimeoutError("slow"), "PICK: 1"])
        self.assertIn("Turn 1", FakeSession.prompts[1])

    def test_the_game_stops_when_a_model_is_no_use(self):
        lines, stats = self.ask(["no idea"] * 6, seats=(0, 0, 0))
        self.assertEqual((lines, stats["claude:haiku"]["fallbacks"]), (["fallback", "fallback", "stop"], 3))

    def test_a_good_seat_does_not_hide_a_dead_one(self):
        dead = [RuntimeError("no login")] * 2
        with mock.patch.object(self, "SEATS", ("claude:haiku",) * 4):
            lines, _ = self.ask([*dead, "PICK: 1", *dead, "PICK: 1", *dead], seats=(0, 1, 0, 1, 0))
            self.assertEqual(lines[-1], "stop")
        lines, stats = self.ask([*dead, "PICK: 1", *dead, "PICK: 1", *dead], seats=(0, 1, 0, 1, 0))
        self.assertEqual(lines, ["fallback", "ok\t0\t", "fallback", "ok\t0\t", "stop"])
        self.assertEqual([stats[p]["questions"] for p in self.SEATS[:2]], [3, 2])
        self.assertEqual(stats["codex:luna"]["output_tokens"], 10)


class Codex(unittest.TestCase):
    TURN = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    def ask(self, *messages):
        s = CodexSession.__new__(CodexSession)
        s.requests, s.effort, s.thread, s.model, s.context = 0, "low", "t", "luna", 0
        s.send, waiting = lambda m: None, list(messages)
        s.receive = lambda deadline: waiting.pop(0)
        return s.ask("hi"), s.context

    @staticmethod
    def item(**item):
        return {"method": "item/completed", "params": {"item": item}}

    def test_an_answer(self):
        usage = {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {
            "totalTokens": 120, "inputTokens": 100, "cachedInputTokens": 60, "outputTokens": 20}}}}
        reply, context = self.ask({"id": 1, "result": {}}, self.item(type="reasoning"), self.item(type="agentMessage", text="PICK: 1"), usage, self.TURN)
        self.assertEqual((tuple(reply), context), (("PICK: 1", ["luna"], 40, 60, 20), 120))

    def test_tools_and_failures_are_no_answer(self):
        failed = {"method": "turn/completed", "params": {"turn": {"status": "failed", "error": {"message": "sign in again"}}}}
        for messages, why in (([self.item(type="mcpToolCall")], "tool"), ([failed], "sign in again"),
                              ([{"id": 1, "error": {"message": "no such thread"}}], "no such thread")):
            with self.assertRaisesRegex(RuntimeError, why):
                self.ask(*messages, self.TURN)


class Gemini(unittest.TestCase):
    ANSWER = {"model": "helium-1", "choices": [{"message": {"content": "PICK: 1"}}],
              "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 130, "prompt_tokens_details": {"cached_tokens": 60}}}

    def ask(self, *answers, times=1):
        self.sent = []

        def urlopen(request, timeout):
            self.sent.append(json.loads(request.data))
            a = answers[min(len(self.sent), len(answers)) - 1]
            if isinstance(a, Exception):
                raise a
            if isinstance(a, int):
                raise urllib.error.HTTPError("", a, "", {}, io.BytesIO(b'[{"error": {"message": "bad key secret-1"}}]'))
            return io.BytesIO(json.dumps(a).encode())

        with mock.patch.dict("os.environ", GEMINI_API_KEY="secret-1\r"), mock.patch("urllib.request.urlopen", urlopen), mock.patch("time.sleep"):
            s = GeminiSession("helium", "low", "rules", "")
            return [s.ask(f"q{i}") for i in range(times)][-1]

    def test_it_sends_the_whole_conversation(self):
        reply = self.ask(self.ANSWER, times=2)
        self.assertEqual(tuple(reply), ("PICK: 1", ["helium-1"], 40, 60, 30))
        self.assertEqual([m["content"] for m in self.sent[1]["messages"]], ["rules", "q0", "PICK: 1", "q1"])

    def test_it_waits_when_busy_but_not_when_refused(self):
        self.assertEqual(self.ask(429, 503, self.ANSWER).text, "PICK: 1")
        with self.assertRaisesRegex(RuntimeError, r"HTTP 400: bad key \*\*\*$"):
            self.ask(400, self.ANSWER)
        self.assertEqual(len(self.sent), 1)

    def test_a_lost_connection_is_tried_again(self):
        for lost in (http.client.IncompleteRead(b""), ConnectionResetError("reset"), TimeoutError()):
            self.assertEqual(self.ask(lost, self.ANSWER).text, "PICK: 1")


class Setup(unittest.TestCase):
    def test_a_player_that_cannot_play_is_named_before_the_games(self):
        for player in ("haiku", "gpt:x", "claude:", "codex:a b", "forge", "codex:a,b"):
            self.assertIn("is not a player", problem(player, "low"), player)
        with mock.patch.dict("os.environ", clear=True):
            self.assertIn("GEMINI_API_KEY", problem("gemini:helium", "low"))


class Options(unittest.TestCase):
    def players(self, *words):
        with contextlib.redirect_stderr(io.StringIO()):
            args = options(["1", "2", "3", "4", *words])
        return args.players, args.record, args.clock

    def test_who_plays(self):
        self.assertEqual(self.players(), (["forge"], False, 600))
        self.assertEqual(self.players("--claude", "haiku"), (["claude:haiku"], True, 3600))
        self.assertEqual(self.players("--claude", "haiku", "--against-forge")[0], ["claude:haiku", "forge"])
        self.assertEqual(self.players("--players", "codex:luna", "gemini:x", "-c", "60"), (["codex:luna", "gemini:x"], True, 60))
        for bad in (["--against-forge"], ["--claude", "a", "--players", "b"], ["--players", "a", "a"], ["--players", "a", "b", "c"]):
            with self.assertRaises(SystemExit):
                self.players(*bad)


class TwoPlayers(unittest.TestCase):
    BOTH = ["a", "b"]

    def test_twelve_games_are_fair(self):
        for player in self.BOTH:
            decks = [sum(deck_players(g, self.BOTH)[i] == player for g in range(12)) for i in range(4)]
            seats = [sum(seat_players(seating(g), deck_players(g, self.BOTH))[i] == player for g in range(12)) for i in range(4)]
            self.assertEqual((decks, seats), ([6] * 4, [6] * 4))

    def test_seats_follow_the_rotation(self):
        self.assertEqual((seating(1), deck_players(1, self.BOTH), seat_players(seating(1), deck_players(1, self.BOTH))),
                         ([1, 2, 3, 0], ["a", "b", "a", "b"], ["b", "a", "b", "a"]))
        self.assertEqual(seat_players(seating(5), deck_players(5, ["a"])), ["a"] * 4)

    def test_the_win_goes_to_whoever_played_the_deck(self):
        # Seat 4 wins: deck 1 in the second game, which a plays, and deck 2 in the third, which b plays.
        log = WIN.replace("Ai(1)", "Ai(0)").replace("Ai(2)", "Ai(4)")
        for game, player in ((1, "a"), (2, "b")):
            r = {**parse(log, seating(game)), "players": deck_players(game, self.BOTH)}
            self.assertEqual((r["winner"], winning_player(r)), (seating(game)[3] + 1, player))
        self.assertIsNone(winning_player({"winner": None, "players": self.BOTH * 2}))


class OneDeck(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            path = Path(d) / "decks.txt"
            path.write_text(text)
            return read_opponents(str(path), "1")

    def test_the_file(self):
        self.assertEqual(self.read("# rivals\n\n2  # the fast one\nhttps://archidekt.com/decks/3/x#a\r\n1\n2\n  4\n"), ["2", "3", "4"])
        with self.assertRaisesRegex(SystemExit, "line 2: Not an Archidekt"):
            self.read("2\nhttps://moxfield.com/decks/3\n4\n5\n")
        with self.assertRaisesRegex(SystemExit, "at least 3"):
            self.read("1\n2\n3\n3\n")
        with self.assertRaisesRegex(SystemExit, "Cannot read"):
            read_opponents("/no/such/file", "1")

    def test_the_options(self):
        args = options(["1", "--against", "f", "--claude", "haiku", "--against-forge"])
        self.assertEqual((args.decks, args.players), (["1"], ["claude:haiku", "forge"]))
        json.dumps(vars(args))  # they go into summary.json
        for bad in (["1"], ["1", "2", "3", "4", "--against", "f"], ["1", "--against", ""], ["1", "2", "3", "4", "5"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                options(bad)

    def test_the_tables_are_fair(self):
        for size in (3, 4, 5, 6, 10, 23):
            for games in (1, 7, 40, 60):
                tables = pool_seatings(size, games)
                self.assertTrue(all(len(set(t)) == 4 and t.count(0) == 1 for t in tables))
                for counts in ([sum(d in t for t in tables) for d in range(1, size + 1)],
                               [sum(t[seat] == 0 for t in tables) for seat in range(4)]):
                    self.assertLessEqual(max(counts) - min(counts), 1, (size, games))
        self.assertEqual(pool_seatings(6, 60)[:20], pool_seatings(6, 20))

    def test_no_opponent_is_tied_to_a_seat_or_to_another(self):
        spread = lambda counts: max(counts) - min(counts)
        for size in (4, 5, 6, 8, 10):
            tables, pool = pool_seatings(size, 60), range(1, size + 1)
            for d in pool:
                games = [t for t in tables if d in t]
                self.assertLessEqual(spread([sum(t[s] == 0 for t in games) for s in range(4)]), 2, (size, d))
                self.assertLessEqual(spread([sum(t[s] == d for t in games) for s in range(4)]), 3, (size, d))
                self.assertLessEqual(spread([sum((t.index(d) - t.index(0)) % 4 == s for t in games) for s in (1, 2, 3)]), 3, (size, d))
            pairs = [sum(a in t and b in t for t in tables) for a in pool for b in pool if a < b]
            self.assertLessEqual(spread(pairs), 5, size)

    def test_the_first_player_has_the_tested_deck(self):
        args = options(["1", "--against", "f", "--players", "a", "b", "-n", "8"])
        for seats, by_deck in schedule(args, 7):
            self.assertEqual([p == "a" for p in seat_players(seats, by_deck)], [d == 0 for d in seats])
        r = {**parse(WIN, [0, 6, 2, 3]), "players": by_deck}
        self.assertEqual((r["winner"], winning_player(r)), (7, "b"))

    def test_the_report(self):
        decks = [{"name": n} for n in "MABCDE"]
        game = lambda winner, *seats, status="won": {"status": status, "winner": winner, "seats": seats}
        lines = pool_report([game(1, 1, 2, 3, 4), game(5, 1, 2, 3, 5), game(None, 1, 2, 3, 5, status="timeout")], decks)
        self.assertIn("M: 1 of 2 wins (50%", lines[0])
        self.assertEqual([line.split() for line in lines[-5:]], [
            ["1", "0", "(0%)", "1", "(100%)", "D", "(deck", "5)"], ["2", "1", "(50%)", "0", "(0%)", "A", "(deck", "2)"], ["2", "1", "(50%)", "0", "(0%)", "B", "(deck", "3)"],
            ["1", "1", "(100%)", "0", "(0%)", "C", "(deck", "4)"], ["0", "-", "-", "E", "(deck", "6)"]])
        self.assertEqual(pool_report([], decks), ["No game was played to the end."])


class Parse(unittest.TestCase):
    def test_win_maps_seat_to_deck(self):
        r = parse(WIN, [2, 3, 0, 1])
        self.assertEqual((r["status"], r["winner"], r["turns"], r["game_s"]), ("won", 4, 31, 45.0))

    def test_rounds_are_loops_around_the_table(self):
        # Player 2 is out after the first round, and player 3 takes an extra turn in the second.
        self.assertEqual(list(rounds(enumerate("12341334134", 1)).values()), [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3])
        self.assertEqual(rounds([]), {})
        log = "".join(f"Turn: Turn {n} (Ai({p})-X)\n" for n, p in enumerate("123413", 1))
        r = parse(log, [0, 1, 2, 3])
        self.assertEqual((r["turns"], r["rounds"]), (6, 2))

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
            {"kind": "play", "player": 0, "turn": 1, "log": [["TURN", "Ai(2)-B - Set waits"]]}]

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

    def test_rounds_replace_turn_numbers(self):
        steps = [{"turn": 0, "log": []}, {"turn": 2, "log": [["TURN", "Turn 1 (Ai(1)-A)"], ["TURN", "Turn 2 (Ai(2)-B (x))"]]},
                 {"turn": 3, "log": [["TURN", "Turn 3 (Ai(1)-A)"], ["DAMAGE", "Turn 9 (no)"],
                                      ["GAME_OUTCOME", "Turn 2"], ["GAME_OUTCOME", "A has won"]]}]
        number_rounds(steps)
        self.assertEqual([s["round"] for s in steps], [0, 1, 2])
        self.assertEqual([e[1] for s in steps for e in s["log"]], ["Round 1 (Ai(1)-A)", "Round 1 (Ai(2)-B (x))", "Round 2 (Ai(1)-A)", "Turn 9 (no)", "A has won"])

    def test_deck_name_cannot_close_the_script(self):
        page = build(self.recording()).read_text()
        self.assertNotIn("A </script>", page)
        self.assertIn("A <\\/script>", page)


if __name__ == "__main__":
    unittest.main()
