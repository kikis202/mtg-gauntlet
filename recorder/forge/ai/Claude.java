// Part of mtg-gauntlet. Uses Forge, so GNU GPL v3 or later.
package forge.ai;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import forge.game.card.Card;
import forge.game.player.Player;
import forge.game.zone.ZoneType;

/**
 * Asks claude_player.py, which runs one Claude session per seat. One question and one answer per line:
 * JSON out, and back "ok TAB picks TAB reason", "fallback" (no usable answer) or "stop" (Claude is gone).
 */
final class Claude {
    private static final String COMMAND = System.getProperty("gauntlet.claude");

    private static BufferedWriter out;
    private static BufferedReader in;
    private static final Map<Player, Integer> logSeen = new HashMap<>();

    static final class Answer {
        /** Option numbers from 0; attacks and blocks add the number of what they go against. */
        final List<int[]> picks = new ArrayList<>();
        String why;
    }

    private Claude() { }

    /** Whether Claude plays this seat: all of them, or those in gauntlet.claude.seats, counted from 0. */
    static boolean plays(Player p) {
        String seats = System.getProperty("gauntlet.claude.seats");
        return COMMAND != null && (seats == null || List.of(seats.split(",")).contains(String.valueOf(p.getId())));
    }

    /** Null means Claude gave no usable answer, so Forge's AI has to decide. */
    static synchronized Answer ask(Player me, String kind, String question, List<String> options, List<String> against, int min, int max) {
        try {
            if (out == null) {
                Process p = new ProcessBuilder(COMMAND.split("\n")).redirectError(ProcessBuilder.Redirect.INHERIT).start();
                out = new BufferedWriter(new OutputStreamWriter(p.getOutputStream(), StandardCharsets.UTF_8));
                in = new BufferedReader(new InputStreamReader(p.getInputStream(), StandardCharsets.UTF_8));
            }
            List<String> log = Table.log(me.getGame(), logSeen.getOrDefault(me, 0));
            logSeen.put(me, me.getGame().getGameLog().getLogEntries(null).size());
            List<String> texts = new ArrayList<>();
            Table.texts(me).forEach((name, text) -> texts.add(Recorder.quote(name) + ":" + Recorder.quote(text)));
            send("{\"seat\":" + me.getId() + ",\"name\":" + Recorder.quote(me.getName())
                    + ",\"turn\":" + me.getGame().getPhaseHandler().getTurn() + ",\"kind\":" + Recorder.quote(kind)
                    + ",\"question\":" + Recorder.quote(question) + ",\"options\":" + strings(options)
                    + ",\"against\":" + (against == null ? "null" : strings(against)) + ",\"min\":" + min + ",\"max\":" + max
                    + ",\"table\":" + Recorder.quote(Table.describe(me)) + ",\"log\":" + strings(log)
                    + ",\"deck\":" + strings(deck(me)) + ",\"cards\":{" + String.join(",", texts) + "}}");
            String line = in.readLine();
            if (line == null || line.equals("stop")) {
                System.err.println("Claude stopped answering, so this game does not count");
                System.exit(3);
            }
            if (line.equals("fallback")) {
                Recorder.nextIsFallback();
                return null;
            }
            String[] parts = line.split("\t", 3);
            Answer a = new Answer();
            a.why = parts[2];
            for (String pick : parts[1].isEmpty() ? new String[0] : parts[1].split(",")) {
                String[] pair = pick.split(">");
                a.picks.add(new int[] { Integer.parseInt(pair[0]), pair.length > 1 ? Integer.parseInt(pair[1]) : -1 });
            }
            return a;
        } catch (IOException e) {
            System.err.println("Claude stopped answering, so this game does not count: " + e);
            System.exit(3);
            return null;
        }
    }

    /** The answer could be read but the rules do not allow it. After the last try, Forge's AI decides. */
    static synchronized void illegal(boolean last) {
        if (last) {
            Recorder.nextIsFallback();
        }
        try {
            send("{\"illegal\":true,\"last\":" + last + "}");
        } catch (IOException e) {
            System.err.println("Claude: " + e);
        }
    }

    private static void send(String line) throws IOException {
        out.write(line);
        out.write('\n');
        out.flush();
    }

    private static List<String> deck(Player me) {
        List<String> names = new ArrayList<>();
        for (ZoneType z : new ZoneType[] { ZoneType.Library, ZoneType.Hand }) {
            for (Card c : me.getCardsIn(z)) {
                names.add(c.getName());
            }
        }
        names.sort(null); // never the order of the library
        return names;
    }

    private static String strings(List<String> items) {
        List<String> quoted = new ArrayList<>();
        items.forEach(s -> quoted.add(Recorder.quote(s)));
        return "[" + String.join(",", quoted) + "]";
    }
}
