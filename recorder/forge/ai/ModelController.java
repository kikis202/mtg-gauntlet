// Part of mtg-gauntlet. Extends Forge, so GNU GPL v3 or later.
package forge.ai;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import com.google.common.collect.Lists;

import forge.game.Game;
import forge.game.GameActionUtil;
import forge.game.GameEntity;
import forge.game.GameObject;
import forge.game.ability.AbilityUtils;
import forge.game.ability.ApiType;
import forge.game.ability.effects.CharmEffect;
import forge.game.card.Card;
import forge.game.combat.AttackRequirement;
import forge.game.combat.Combat;
import forge.game.combat.CombatUtil;
import forge.game.cost.Cost;
import forge.game.cost.CostPart;
import forge.game.cost.CostPartMana;
import forge.game.cost.CostPayLife;
import forge.game.cost.CostRemoveAnyCounter;
import forge.game.keyword.KeywordInterface;
import forge.game.phase.PhaseHandler;
import forge.game.phase.PhaseType;
import forge.game.player.Player;
import forge.game.spellability.AbilitySub;
import forge.game.spellability.Spell;
import forge.game.spellability.SpellAbility;
import forge.game.zone.ZoneType;

/**
 * Lets an AI model make the main decisions. In its own main phases (and at the end of the turn
 * before its own) it picks from everything it can legally do, with targets, modes and X. It also picks
 * attacks, blocks and mulligans. At any other time Forge's AI proposes and the model agrees or declines.
 * Triggers, payments and other small choices stay with Forge's AI. So does any decision the model fails to
 * give a legal answer to; the recording marks those.
 */
public class ModelController extends RecordingController {
    private static final int MAX_REPEATS = 5;  // of one play per turn, so free abilities cannot loop
    private static final int MAX_PLAYS = 25;   // per turn
    private static final int THINKING_SECONDS = 30; // for Forge's AI, which has 5 by default and passes when they run out

    private int turn = -1;
    private int plays;
    private final Map<String, Integer> repeats = new HashMap<>();
    private final Set<String> declined = new HashSet<>();
    private PhaseType finished; // the phase of this turn the model chose to stop playing in
    private SpellAbility picked;
    private String pickedLabel;
    private boolean casting;
    private final Set<String> refused = new HashSet<>(); // cards already reported by forgeWillPay
    private Cost extraCosts; // multikicker and the like, chosen so far for the spell being cast
    private String failure = ""; // told to the model with its next choice of play
    private int mulligans;
    private Recorder.Decision pending; // written once the targets are known

    public ModelController(Game game, Player p, LobbyPlayerAi lobby) {
        super(game, p, lobby);
        game.AI_TIMEOUT = THINKING_SECONDS;
    }

    // --- plays ---------------------------------------------------------------

    @Override
    public List<SpellAbility> chooseSpellAbilityToPlay() {
        PhaseHandler ph = getGame().getPhaseHandler();
        if (ph.getTurn() != turn) {
            turn = ph.getTurn();
            plays = 0;
            repeats.clear();
            declined.clear();
            finished = null;
            failure = "";
        }
        if (finished != ph.getPhase()) {
            finished = null; // a turn can have more main phases
        }
        endPending();
        picked = null;
        boolean ownMain = ph.isPlayerTurn(player) && ph.getPhase().isMain();
        boolean lastChance = ph.getPhase() == PhaseType.END_OF_TURN && !ph.isPlayerTurn(player)
                && getGame().getNextPlayerAfter(ph.getPlayerTurn()) == player;
        if (getGame().getStack().isEmpty() && (ownMain || lastChance)) {
            return chooseFreely(ph.getPhase(), ownMain);
        }
        return chooseFromProposal();
    }

    private List<SpellAbility> chooseFreely(PhaseType phase, boolean ownMain) {
        if (finished == phase || plays >= MAX_PLAYS) {
            return null;
        }
        long started = System.nanoTime();
        List<SpellAbility> options = new ArrayList<>();
        List<String> labels = new ArrayList<>();
        collect(options, labels);
        if (options.isEmpty()) {
            return null;
        }
        String now = !ownMain ? "It is the end of the turn before yours: a last chance to use mana you kept."
                : phase == PhaseType.MAIN1 ? "Your first main phase. Passing moves on to your combat; you get a second main phase after it."
                : "Your second main phase. Passing ends your turn.";
        Model.Answer a = Model.ask(player, "play", failure + now + " Choose one play; you will be asked again after it.", labels, null, 0, 1);
        failure = "";
        if (a == null) {
            return super.chooseSpellAbilityToPlay();
        }
        Recorder.Decision d = Recorder.begin("play", player);
        Recorder.byModel(d, a.why, started);
        for (SpellAbility sa : options) {
            Recorder.considered(player, sa, "Offered");
        }
        SpellAbility chosen = a.picks.isEmpty() ? null : options.get(a.picks.get(0)[0]);
        if (chosen == null) {
            finished = phase;
        } else {
            plays++;
            repeats.merge(labels.get(a.picks.get(0)[0]), 1, Integer::sum);
            if (hasFreeX(chosen)) {
                chooseX(chosen, d);
            }
            picked = chosen;
            pickedLabel = labels.get(a.picks.get(0)[0]);
            if (!chosen.isLandAbility()) {
                pending = d;
                return Lists.newArrayList(chosen);
            }
        }
        List<SpellAbility> result = chosen == null ? null : Lists.newArrayList(chosen);
        Recorder.endPlay(d, result);
        return result;
    }

    private void endPending() {
        if (pending != null) {
            Recorder.endPlay(pending, picked == null ? null : List.of(picked));
            pending = null;
        }
    }

    private List<SpellAbility> chooseFromProposal() {
        Recorder.Decision d = Recorder.begin("play", player);
        List<SpellAbility> proposal = getAi().chooseSpellAbilityToPlay();
        if (proposal != null && !proposal.isEmpty()) {
            long started = System.nanoTime();
            Integer x = hasFreeX(proposal.get(0)) ? proposal.get(0).getXManaCostPaid() : null;
            String label = Table.play(proposal.get(0)) + (x == null ? "" : " with X = " + x) + Table.targets(proposal.get(0));
            String key = label + getGame().getPhaseHandler().getPhase() + getGame().getStack().size();
            if (declined.contains(key)) {
                Recorder.discard(d);
                return null;
            } else {
                Model.Answer a = Model.ask(player, "respond", "You may act now, outside your main phase. "
                        + "Passing keeps the mana and the card for later.", List.of(label), null, 0, 1);
                if (a == null) {
                    Recorder.markFallback(d);
                } else {
                    Recorder.byModel(d, a.why, started);
                    Recorder.considered(player, proposal.get(0), "Offered");
                    if (a.picks.isEmpty()) {
                        declined.add(key);
                        proposal = null;
                    }
                }
            }
        }
        Recorder.endPlay(d, proposal);
        return proposal;
    }

    /** Everything this player could legally play and pay for now, whatever Forge's AI thinks of it. */
    private void collect(List<SpellAbility> options, List<String> labels) {
        var cards = ComputerUtilCard.dedupeCards(ComputerUtilAbility.getAvailableCards(getGame(), player));
        List<SpellAbility> all = ComputerUtilAbility.getSpellAbilities(cards, player);
        var lands = ComputerUtilAbility.getAvailableLandsToPlay(getGame(), player);
        if (lands != null) {
            for (Card land : lands) {
                for (SpellAbility sa : land.getAllPossibleAbilities(player, true)) {
                    if (sa.isLandAbility() && !all.contains(sa)) {
                        all.add(sa);
                    }
                }
            }
        }
        List<SpellAbility> versions = new ArrayList<>(ComputerUtilAbility.getOriginalAndAltCostAbilities(all, player));
        for (SpellAbility sa : all) { // where Forge likes the kicked version it leaves out the plain one
            if (!versions.contains(sa) && !GameActionUtil.getOptionalCostValues(sa).isEmpty()) {
                versions.add(sa);
            }
        }
        for (SpellAbility sa : versions) {
            sa.setActivatingPlayer(player);
            if (sa.isManaAbility() || !possible(sa)) {
                continue;
            }
            String label = Table.play(sa) + (hasFreeX(sa) ? " (X can be up to " + maxX(sa) + " now)" : "");
            if (!labels.contains(label) && repeats.getOrDefault(label, 0) < MAX_REPEATS) {
                options.add(sa);
                labels.add(label);
            }
        }
    }

    private boolean possible(SpellAbility sa) {
        Card host = sa.getHostCard();
        try {
            if (sa.isLandAbility()) {
                return sa.canPlay();
            }
            if (getAi().hasFailedToCast(sa) || !sa.canCastTiming(player)) {
                return false;
            }
            sa.setLastStateBattlefield(getGame().getLastStateBattlefield());
            sa.setLastStateGraveyard(getGame().getLastStateGraveyard());
            if (sa instanceof Spell) {
                Card face = ((Spell) sa).canPlayFromHost();
                if (face == null) {
                    return false;
                }
                sa.setHostCard(face);
                face.setCastSA(sa);
            } else if (!sa.canPlay()) {
                return false;
            }
            if (sa.getApi() == ApiType.Charm) { // it only has targets once its modes are chosen
                int modes = CharmEffect.makePossibleOptions(sa).size();
                String least = sa.getParamOrDefault("MinCharmNum", sa.getParamOrDefault("CharmNum", "1"));
                if (modes == 0 || !sa.hasParam("CanRepeatModes") && modes < AbilityUtils.calculateAmount(host, least, sa)) {
                    return false;
                }
            } else {
                for (SpellAbility a = sa; a != null; a = a.getSubAbility()) {
                    if (a.usesTargeting()) {
                        a.resetTargets();
                        if (a.getMinTargets() > 0 && candidates(a).size() < a.getMinTargets()) {
                            return false;
                        }
                    }
                }
            }
            if (hasFreeX(sa)) {
                sa.setXManaCostPaid(null); // it may hold an X from when there was more mana
            }
            return ComputerUtilCost.canPayCost(sa, player, false) && forgeWillPay(sa)
                    && (!hasFreeX(sa) || maxX(sa) >= minX(sa));
        } catch (RuntimeException e) {
            System.err.println("The model is not offered " + sa + ": " + e + " at " + java.util.Arrays.stream(e.getStackTrace()).filter(f -> f.getClassName().startsWith("forge.")).limit(3).toList());
            return false;
        } finally {
            if (sa.getHostCard() != host) {
                sa.setHostCard(host);
            }
            if (sa.isSpell()) {
                host.setCastSA(null);
            }
            sa.clearLastState();
        }
    }

    /** Forge's AI picks what to sacrifice, discard and so on. If it will not, the play would only be taken back. */
    private boolean forgeWillPay(SpellAbility sa) {
        for (CostPart part : sa.getPayCosts().getCostParts()) {
            if (part instanceof CostRemoveAnyCounter && !sa.getHostCard().hasSVar("AIRemoveCounterCostPriority")) {
                sa.getHostCard().setSVar("AIRemoveCounterCostPriority", "ANY"); // without this it keeps useful counters
            }
            if (!(part instanceof CostPartMana) && part.convertAmount() != null // an X is not known yet
                    && part.accept(new AiCostDecision(player, sa, false)) == null) {
                if (refused.add(sa.getHostCard().getName())) {
                    System.err.println("The model is not offered " + sa.getHostCard() + ": Forge will not pay " + part);
                }
                return false;
            }
        }
        return true;
    }

    /** Whether the player chooses X while paying, in mana or in something else such as life. */
    private static boolean hasFreeX(SpellAbility sa) {
        return sa.getPayCosts() != null && sa.getPayCosts().hasXInAnyCostPart() && "Count$xPaid".equals(sa.getSVar("X"));
    }

    /** Some cards do not allow X to be 0. */
    private static int minX(SpellAbility sa) {
        return sa.costHasManaX() ? Math.max(0, sa.getPayCosts().getCostMana().getXMin()) : 0;
    }

    private int maxX(SpellAbility sa) {
        int max = ComputerUtilCost.setMaxXValue(sa, player, false);
        sa.setXManaCostPaid(null); // Forge notes the maximum on the card, which would then count as its cost
        for (CostPart part : sa.getPayCosts().getCostParts()) {
            if (part instanceof CostPayLife && "X".equals(part.getAmount())) {
                max = Math.min(max, player.getLife() - 1);
            }
        }
        return Math.max(0, max);
    }

    private void chooseX(SpellAbility sa, Recorder.Decision d) {
        int min = minX(sa);
        int max = maxX(sa);
        int x = min;
        if (max > min) {
            Model.Answer a = Model.ask(player, "number", "Choose X for " + Table.play(sa) + ".", List.of(), null, min, max);
            if (a == null) {
                forgeHelps(d);
                x = sa.costHasManaX() ? max : min; // never all of its life, or every creature
            } else {
                x = a.picks.get(0)[0];
            }
        }
        sa.setXManaCostPaid(x);
    }

    private static void forgeHelps(Recorder.Decision d) {
        Recorder.markFallback(null); // the play itself is still the model's
        if (d != null) {
            d.helped = true;
        }
    }

    @Override
    public boolean playChosenSpellAbility(SpellAbility sa) {
        if (sa != picked || sa.isLandAbility()) {
            return super.playChosenSpellAbility(sa);
        }
        casting = true;
        extraCosts = null;
        try {
            if (!playWithRollback(sa, this::chooseTargets) && pending != null) {
                pending.failed = true;
                failure = "Your last play could not be completed and was taken back: " + pickedLabel
                        + ". You cannot try it again this turn. ";
            }
        } finally {
            casting = false;
            endPending();
        }
        return true;
    }

    @Override
    public List<AbilitySub> chooseModeForAbility(SpellAbility sa, List<AbilitySub> possible, int min, int num, boolean allowRepeat) {
        // Forge handles the rare spells that repeat a mode or give modes a price.
        if (casting && !sa.isTrigger() && possible.size() >= Math.max(1, min) && !allowRepeat && !sa.hasParam("Pawprint")) {
            List<String> labels = new ArrayList<>();
            for (AbilitySub mode : possible) {
                labels.add(mode.getDescription());
            }
            Model.Answer a = Model.ask(player, "choose", "Choose the mode(s) for " + sa.getHostCard().getName() + ".",
                    labels, null, min, Math.min(num, possible.size()));
            if (a != null) {
                List<AbilitySub> chosen = new ArrayList<>();
                a.picks.forEach(p -> chosen.add(possible.get(p[0])));
                return chosen;
            }
        }
        if (casting && !sa.isTrigger()) {
            forgeHelps(pending);
        }
        return super.chooseModeForAbility(sa, possible, min, num, allowRepeat);
    }

    /** How often to pay a multikicker, replicate or squad cost. */
    @Override
    public int chooseNumberForKeywordCost(SpellAbility sa, Cost cost, KeywordInterface keyword, String prompt, int max) {
        // Forge asks about each keyword as if it were the only one, so add what this cast already costs extra.
        SpellAbility soFar = casting && extraCosts != null ? sa.copyWithDefinedCost(sa.getPayCosts().copy().add(extraCosts)) : sa;
        int most = super.chooseNumberForKeywordCost(soFar, cost, keyword, prompt, max); // as often as it can be paid
        if (!casting || most < 1) {
            return most;
        }
        Model.Answer a = Model.ask(player, "number", "How many times do you pay the extra cost of " + cost.toSimpleString()
                + " (" + keyword.getKeyword() + ") for " + sa.getHostCard().getName() + "?", List.of(), null, 0, most);
        if (a == null) {
            forgeHelps(pending);
        }
        int times = a == null ? most : a.picks.get(0)[0];
        for (int i = 0; i < times; i++) {
            extraCosts = extraCosts == null ? cost.copy() : extraCosts.add(cost);
        }
        return times;
    }

    // --- targets -------------------------------------------------------------

    private static List<GameEntity> candidates(SpellAbility sa) {
        return sa.getTargetRestrictions().getAllCandidates(sa);
    }

    private void chooseTargets(SpellAbility root) {
        for (SpellAbility a = root; a != null; a = a.getSubAbility()) {
            if (!a.usesTargeting()) {
                continue;
            }
            a.resetTargets();
            if (a.hasParam("TargetingPlayer")) { // another player chooses these
                AbilityUtils.getDefinedPlayers(a.getHostCard(), a.getParam("TargetingPlayer"), a).getFirst()
                        .getController().chooseTargetsFor(a);
                continue;
            }
            List<GameEntity> options = candidates(a);
            int min = a.getMinTargets();
            int max = Math.min(a.getMaxTargets(), options.size());
            if (max < 1) {
                continue;
            }
            List<GameEntity> chosen = options;
            if (options.size() > min) {
                List<String> labels = new ArrayList<>();
                options.forEach(o -> labels.add(Table.entity(o, player)));
                String what = a.getDescription() == null || a.getDescription().isBlank() ? "" : " (" + a.getDescription() + ")";
                Model.Answer answer = Model.ask(player, "choose",
                        "Choose the target(s) for " + root.getHostCard().getName() + what + ".", labels, null, min, max);
                if (answer == null) {
                    forgeHelps(pending);
                    getAi().doTrigger(a, true);
                    continue;
                }
                chosen = new ArrayList<>();
                for (int[] p : answer.picks) {
                    chosen.add(options.get(p[0]));
                }
            }
            for (GameObject o : chosen) {
                if (a.canTarget(o)) { // some targets rule out others
                    a.getTargets().add(o);
                }
            }
            int count = a.getTargets().size();
            if (a.isDividedAsYouChoose() && count > 0) {
                int total = AbilityUtils.calculateAmount(a.getHostCard(), a.getParam("DividedAsYouChoose"), a);
                int i = 0;
                for (GameObject o : a.getTargets()) {
                    a.addDividedAllocation(o, total / count + (i++ < total % count ? 1 : 0));
                }
            }
        }
        Recorder.targets(pending, root); // Forge may clear them, or have put them on a copy, once the play is made
    }

    // --- combat --------------------------------------------------------------

    /** Which creatures could block there. Only the attacked player's own untapped creatures can. */
    private static String blockers(GameEntity defender, List<Card> attackers) {
        Player p = defender instanceof Player ? (Player) defender : protector((Card) defender);
        List<String> names = new ArrayList<>();
        for (Card b : p.getCardsIn(ZoneType.Battlefield)) {
            long stops = b.isCreature() ? attackers.stream().filter(a -> CombatUtil.canBlock(a, b)).count() : 0;
            if (stops > 0) {
                List<String> not = new ArrayList<>();
                attackers.stream().filter(a -> stops < attackers.size() && !CombatUtil.canBlock(a, b)).forEach(a -> not.add(Table.name(a)));
                names.add(Table.permanent(b) + (not.isEmpty() ? "" : " [cannot block " + String.join(", ", not) + "]"));
            }
        }
        return names.isEmpty() ? "nothing there can block your attackers" : "can block: " + String.join("; ", names);
    }

    /** A battle is defended by its protector, not by the player who controls it. */
    private static Player protector(Card c) {
        return c.getProtectingPlayer() != null ? c.getProtectingPlayer() : c.getController();
    }

    @Override
    public void declareAttackers(Player attacker, Combat combat) {
        long started = System.nanoTime();
        List<Card> able = new ArrayList<>();
        List<String> labels = new ArrayList<>();
        List<GameEntity> defenders = new ArrayList<>(combat.getDefenders());
        List<String> against = new ArrayList<>();
        for (Card c : attacker.getCardsIn(ZoneType.Battlefield)) {
            if (c.isCreature() && defenders.stream().anyMatch(e -> CombatUtil.canAttack(c, e))) {
                AttackRequirement must = combat.getAttackConstraints().getRequirements().get(c);
                able.add(c);
                labels.add(Table.permanent(c) + (must != null && must.hasRequirement() ? " - must attack if able" : ""));
            }
        }
        defenders.forEach(e -> against.add(Table.entity(e, player) + " - " + blockers(e, able)));
        if (able.isEmpty()) {
            super.declareAttackers(attacker, combat);
            return;
        }
        String question = "Declare your attackers. Each attacker may go to a different defender. "
                + "Creatures that attack tap (unless they have vigilance) and cannot block until your next turn. "
                + "Only the player you attack can block, with the creatures listed for them; other players' creatures play no part.";
        for (int attempt = 0; attempt < 2; attempt++) {
            Model.Answer a = Model.ask(player, "attack", question, labels, against, 0, able.size());
            if (a == null) {
                break;
            }
            for (int[] p : a.picks) {
                if (!combat.isAttacking(able.get(p[0])) && CombatUtil.canAttack(able.get(p[0]), defenders.get(p[1]))) {
                    combat.addAttacker(able.get(p[0]), defenders.get(p[1]));
                }
            }
            if (CombatUtil.validateAttackers(combat)) {
                Recorder.Decision d = Recorder.begin("attack", attacker);
                Recorder.byModel(d, a.why, started);
                Recorder.endAttack(d, combat, 0);
                return;
            }
            combat.clearAttackers();
            Model.illegal(player, attempt > 0);
            List<String> legal = new ArrayList<>();
            combat.getAttackConstraints().getLegalAttackers().getLeft().forEach((c, e) ->
                    legal.add(labels.get(able.indexOf(c)) + " attacking " + Table.entity(e, player)));
            question = "That attack is not legal, because some creatures have to attack or cannot attack like that. "
                    + "This would be legal: " + (legal.isEmpty() ? "no attack" : String.join("; ", legal)) + ". Declare your attackers again.";
        }
        super.declareAttackers(attacker, combat);
    }

    @Override
    public void declareBlockers(Player defender, Combat combat) {
        long started = System.nanoTime();
        List<Card> incoming = new ArrayList<>();
        List<String> against = new ArrayList<>();
        for (Card c : combat.getAttackers()) {
            if (combat.getDefenderPlayerByAttacker(c) == defender) {
                incoming.add(c);
                against.add(Table.permanent(c) + " attacking " + Table.entity(combat.getDefenderByAttacker(c), player));
            }
        }
        List<Card> able = new ArrayList<>();
        List<String> labels = new ArrayList<>();
        for (Card b : defender.getCardsIn(ZoneType.Battlefield)) {
            if (b.isCreature() && incoming.stream().anyMatch(c -> CombatUtil.canBlock(c, b, combat))) {
                able.add(b);
                labels.add(Table.permanent(b));
            }
        }
        if (able.isEmpty()) {
            super.declareBlockers(defender, combat);
            return;
        }
        Model.Answer a = Model.ask(player, "block", "You are being attacked. Declare your blockers. Several may block the same attacker.",
                labels, against, 0, able.size());
        if (a != null) {
            List<Card> blocking = new ArrayList<>();
            for (int[] p : a.picks) {
                Card b = able.get(p[0]);
                if (!blocking.contains(b) && CombatUtil.canBlock(incoming.get(p[1]), b, combat)) {
                    combat.addBlocker(incoming.get(p[1]), b);
                    blocking.add(b);
                }
            }
            if (CombatUtil.validateBlocks(combat, defender) == null) {
                Recorder.Decision d = Recorder.begin("block", defender);
                Recorder.byModel(d, a.why, started);
                Recorder.endBlock(d, combat);
                return;
            }
            blocking.forEach(combat::undoBlockingAssignment);
            Model.illegal(player, true);
        }
        super.declareBlockers(defender, combat);
    }

    @Override
    public boolean mulliganKeepHand(Player firstPlayer, int cardsToReturn) {
        long started = System.nanoTime();
        var hand = player.getCardsIn(ZoneType.Hand);
        // Forge has already put the cards for earlier mulligans on the bottom. In multiplayer the first one is free.
        Model.Answer a = Model.ask(player, "mulligan", "Keep this opening hand? It has " + hand.size() + " cards, "
                + hand.stream().filter(Card::isLand).count() + " of them lands. If you keep it, you start with exactly these cards. "
                + "If you mulligan, your next hand will have " + (player.getStartingHandSize() - mulligans) + " cards.",
                List.of("Keep", "Mulligan"), null, 1, 1);
        if (a == null) {
            boolean keep = super.mulliganKeepHand(firstPlayer, cardsToReturn);
            mulligans += keep ? 0 : 1;
            return keep;
        }
        boolean keep = a.picks.get(0)[0] == 0;
        mulligans += keep ? 0 : 1;
        Recorder.Decision d = Recorder.begin("mulligan", player);
        Recorder.byModel(d, a.why, started);
        Recorder.endMulligan(d, keep);
        return keep;
    }
}
