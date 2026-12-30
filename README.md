# mtg-gauntlet

Playtest Commander decks without a table. Give it four [Archidekt](https://archidekt.com) decks and it plays
them against each other in full four-player games, several at once, then tells you who won.

- **Rules:** [Forge](https://github.com/Card-Forge/forge), a free Magic engine, runs the games without a window.
- **Players:** Forge's built-in AI, or a language model: Claude, Codex or Gemini.
- **Replays:** step through any recorded game to see what each player did and why.

Contents: [Quick start](#quick-start) · [Test one deck against many](#test-one-deck-against-many) ·
[Let a model play](#let-a-model-play) · [Watch a game back](#watch-a-game-back) · [All options](#all-options) ·
[Results](#results) · [How it works](#how-it-works)

## Quick start

You need Linux on x86_64 and Python 3.9 or newer. There is nothing to install with pip.

    git clone https://github.com/kikis202/mtg-gauntlet.git
    cd mtg-gauntlet
    ./setup.sh        # downloads Forge 2.0.16 and its own Java 17, about 500 MB

Unpacked, they take about 800 MB in this folder. The downloads are kept in `~/.cache/mtg-gauntlet-dl/`.

Then give it four decks. These are Star Trek precons:

    ./gauntlet.py 27859380 27883780 28009052 27814567

This plays 10 games with Forge's AI in every seat. It is free and needs no account. All 10 run at once, which takes
about 15 GB of memory; with less, add `-j 4` to run four at a time.

**Your own decks** must be public on Archidekt and have 100 cards, with one or two commanders in the "Commander"
category. Give the full link or only the id, which is the number in the link. If Forge lacks a card, the tool names it
and plays nothing.

In the examples below, `LINK` stands for a deck link or id.

## Test one deck against many

Put the opponents in a text file, one deck per line. Anything after a `#` is a note for yourself:

    # my playgroup
    https://archidekt.com/decks/27883780/klingon_fury
    https://archidekt.com/decks/28009052    # the name at the end is optional
    27814567                                # only the id

Then give your own deck and the file:

    ./gauntlet.py LINK --against decks.txt -n 60

Your deck plays every game, and the other three seats rotate through the file. All opponents play equally often, give
or take a game, and nobody is stuck in one seat. At the end you see how often your deck won, where 25% is an even share,
and how it did with each opponent at the table.

- The file needs at least three different decks besides your own.
- If your own deck is in the file, it is skipped. So one file with all your decks works for testing each of them.

**To compare two versions of a deck,** test each against the same file and keep both versions out of it. Then they face
the same opponents in the same seats. Only a big difference means anything: with 100 games each, two equally good
versions can end up about 12 points apart by luck.

## Let a model play

Name the players after the deck links:

    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku -n 4 -j 4            # Claude plays all four decks
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku forge -n 12 -j 6     # Claude against Forge's AI
    ./gauntlet.py LINK LINK LINK LINK --players claude:haiku codex:gpt-6-luna -n 12 -j 6    # two models

| Player | What it needs | Who pays |
|---|---|---|
| `forge` | nothing | free |
| `claude:MODEL` | [Claude Code](https://code.claude.com), logged in | counts toward your Claude plan |
| `codex:MODEL` | [Codex CLI](https://github.com/openai/codex), logged in with `codex login` | counts toward your ChatGPT plan |
| `gemini:MODEL` | a [Gemini API key](https://aistudio.google.com/apikey) in the environment variable `GEMINI_API_KEY` | Google bills the key, unless its free limits cover it |

`MODEL` is the name the provider uses, such as `haiku`, `gpt-6-luna` or `gemini-helium`. Before the first game the
tool asks each model one small question, so a missing login or a wrong name shows up at once.

**Without Claude Code, also add `--reviewer` or `--no-notes`.** Claude Opus writes [notes on the decks](#notes-on-the-decks)
by default, whoever plays, and the run stops before the first game if it can't:

    ./gauntlet.py LINK LINK LINK LINK --players codex:gpt-6-luna --reviewer codex:gpt-6-luna -n 1

**Try one game first, with `-n 1`,** to see what it does to your limits. Without `-n` you get 10 games. A game asks a model roughly 100 to 300 questions and takes
about 5 to 30 minutes.

**Gemini has not played a full game yet.** Only its connection and error handling have been tested. It needs a key
because its command-line tool
[no longer serves personal Google accounts](https://github.com/google-gemini/gemini-cli/discussions/28017).

### Who gets which deck

| | One name after `--players` | Two names |
|---|---|---|
| Four decks | plays all of them | two decks each, a different pair every game |
| One deck with `--against` | plays your deck and all the others | the first plays your deck, the second all the others |

With four decks and two players, play a multiple of 12 games, so both get every deck and every seat equally often.

### What the model decides

- **The model picks** main-phase plays, with their targets, modes, X and extra costs, and attacks, blocks and mulligans.
- **At other times** Forge's AI proposes a play and the model agrees or declines. So it never responds with something
  Forge did not think of, except at the end of the turn before its own.
- **Forge picks** triggers, payments and smaller choices.

Each seat has its own conversation and sees only what that player could see. If a model gives no usable answer,
Forge's AI makes that decision and the recording marks it. After three in a row in one seat, the game is stopped and
counts as an error.

### Notes on the decks

A player only knows its deck as a list of names, and sees what a card does once it shows up. So before the first game
another model, the reviewer, reads each deck with the text of every card and writes a short note: its themes, its
gameplan, the key cards, what to look for in an opening hand and what to watch out for.

- Every model gets the note on its own deck and never sees the others. With `--against`, the note on your deck is also
  printed.
- Each note is one longer question on the reviewer's plan or key. It is kept in `~/.cache/mtg-gauntlet-dl/` until the
  deck or the reviewer changes.
- Decks that only Forge's AI plays are not read, because it cannot use notes.
- Whether the notes make a model play better has not been measured. Results with and without them are not comparable.

## Watch a game back

    ./gauntlet.py LINK LINK LINK LINK --record  # games with a model are always recorded
    ./replay.py results/RUN/game-001.jsonl      # writes game-001.html; open it in a browser

`RUN` is the folder of that run, named after the time it started; a recorded run prints
the command to use when it finishes. `replay.py` takes only the recording and has no options.

The page steps through a game one decision at a time; the arrow keys move between them. It shows the whole table, what
the AI did, what else it weighed and why not, and what happened next. Mark decisions good, bad or unsure and add notes;
they stay in your browser until you save them to a file. Card pictures load from Scryfall, so viewing needs internet.

Models give a reason for each decision. Forge's AI does not, so for its seats the page shows what it weighed:

- It covers plays, attacks, blocks and mulligans. Smaller choices, such as what to discard or fetch, only
  show up under "What happened next".
- The AI looks at plays in its own order and takes the first one it likes. Later ones are never weighed.
- Reasons are Forge's own codes in plain words; hover to see the code. Attacks and blocks have none.
- "Liked it but didn't take it" usually means it couldn't pay. Forge checks the cost last and doesn't say.
- The count of permanents that can make mana ignores conditions, such as Temple of the False God's.

## All options

    ./gauntlet.py LINK LINK LINK LINK [options]
    ./gauntlet.py LINK --against FILE [options]

Put the links first: `--players` takes everything after it, up to the next option. `./gauntlet.py --help` prints a
short version of this list.

**Games**

| Option | Default | Meaning |
|---|---|---|
| `--against FILE` | none | Test one deck against the decks in this file. Each game has three of them, so 30 opponents need at least 10 games for each to play once. The tool warns if `-n` is too low for that. |
| `-n`, `--games N` | 10 | How many games to play. |
| `-s`, `--seed N` | 1 | Seed of the first game, 0 or higher; each later game adds one. It sets the luck of the game, not who sits where. |
| `--record` | off | Record the decisions, for `replay.py`. Always on when a model plays. |

**Players**

| Option | Default | Meaning |
|---|---|---|
| `--players PLAYER [PLAYER]` | `forge` | Who plays: one player, or two different ones. Each is `forge`, `claude:MODEL`, `codex:MODEL` or `gemini:MODEL`. |
| `--effort LEVEL` | `low` | How much the playing models think: `low`, `medium` or `high`. The reviewer always uses `medium`. |
| `--reviewer PLAYER` | `claude:opus` | The model that writes the notes on the decks. Named like a player, but not `forge`. Only for games with a model. |
| `--no-notes` | off | Let the models play without notes. Cannot be combined with `--reviewer`. |
| `--claude MODEL` | none | Short for `--players claude:MODEL`. Use one or the other. |
| `--against-forge` | off | Only with `--claude`: adds Forge's AI as the second player, so `--claude haiku --against-forge` is `--players claude:haiku forge`. |

**Speed and limits**

| Option | Default | Meaning |
|---|---|---|
| `-j`, `--jobs N` | 10 | How many games to run at the same time. Each needs about 1.5 GB of memory; the tool warns if that much is not free. |
| `-c`, `--clock SECONDS` | 600, or 3600 with a model | How long a game may take before it is stopped and counts as a timeout. |
| `--memory MB` | 1200 | Most memory Forge's Java may use for its data in one game. The whole game needs about 300 MB more. |

## Results

Each run prints its wins and gets a folder in `results/`:

| File | What it holds |
|---|---|
| `summary.json` | settings, decks, and every game's winner, length and players |
| `game-001.log` | the full game log |
| `game-001.jsonl` | the recorded decisions, for `replay.py`; only with `--record` or a model |
| `game-001-models.json` | how many questions each model got, its tokens, time and failures; only with a model |
| `game-001-models.jsonl` | every question and answer; only with a model |
| `notes/` | the notes on the decks, unless only Forge's AI played or `--no-notes` was used |
| `decks/` | the decks as Forge played them |

In `summary.json`, `rounds` are full loops around the table, while `turns` counts each player's turn.

A game ends as `won`, `draw`, `timeout` (the clock ran out) or `error`. Forge can print a winner after its clock runs
out; those games count as `timeout`.

### How far to trust them

- **Ten games are too few to rank decks.** They show how decks do in the AI's hands, not a person's. Forge's AI
  plays creature decks reasonably, and combo or control decks poorly.
- **With `--against`, trust the total more than the rows.** After 100 games the total can still be off by about 8
  points either way. Each opponent is in only some of the games, and the other two decks at the table affect those too.
  Timeouts and errors are left out of these percentages.
- **Timeouts skew results against slow decks.** Games with very big boards can need longer. If you see several,
  raise `-c` or lower `-j`.
- **A seed may not replay exactly,** because Forge's AI has a time limit per decision. An overloaded machine can
  weaken its play. In games with a model it may think for 30 seconds instead of 5, to prevent that.

As an example, Claude Haiku 5.5 at low effort, without notes on the decks, won all 12 games against Forge's AI with the
four precons from the quick start (December 2026).

## How it works

| File | Job |
|---|---|
| `gauntlet.py` | fetches the decks, runs the games and counts the results |
| `deck_notes.py` | has a model read each deck and write the note for its player |
| `model_player.py` | turns each question into a prompt and talks to the models |
| `recorder/` | Java that is loaded ahead of Forge's own: records decisions and asks the models |
| `replay.py`, `replay.html` | build the page for watching a game back |

To add a provider, write a `Session` class in `model_player.py` and add it to `PROVIDERS`. Run `./setup.sh` again
after changing anything in `recorder/`.

Run the tests with `python3 -m unittest`.

`recorder/` extends Forge and is under Forge's license, GPL v3 or later.
