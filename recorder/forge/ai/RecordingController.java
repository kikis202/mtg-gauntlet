// Part of mtg-gauntlet. Extends Forge, so GNU GPL v3 or later.
package forge.ai;

import java.lang.reflect.Field;
import java.util.List;

import forge.game.Game;
import forge.game.combat.Combat;
import forge.game.player.Player;
import forge.game.spellability.SpellAbility;

/** Forge's AI, unchanged, with every decision reported to the {@link Recorder}. */
public class RecordingController extends PlayerControllerAi {

    public RecordingController(Game game, Player p, LobbyPlayerAi lobby) {
        super(game, p, lobby);
        try {
            // The field is private and final, and has no setter.
            Field brains = PlayerControllerAi.class.getDeclaredField("brains");
            brains.setAccessible(true);
            brains.set(this, new Brains(p, game));
        } catch (ReflectiveOperationException e) {
            throw new IllegalStateException("The recorder does not fit this Forge version", e);
        }
    }

    /** Notes the AI's opinion of each play it looks at. */
    private static final class Brains extends AiController {
        private final ThreadLocal<Integer> depth = ThreadLocal.withInitial(() -> 0);

        Brains(Player player, Game game) {
            super(player, game);
        }

        @Override
        public AiPlayDecision canPlaySa(SpellAbility sa) {
            // Some cards make the AI ask about their inner abilities too. Those are not plays.
            int outer = depth.get();
            AiAbilityDecision.LAST.remove();
            AiPlayDecision opinion;
            depth.set(outer + 1);
            try {
                opinion = super.canPlaySa(sa);
            } finally {
                depth.set(outer);
            }
            if (outer > 0) {
                return opinion;
            }
            String reason = String.valueOf(opinion);
            // CantPlayAi only means "no". The card's own logic just gave the reason.
            AiAbilityDecision last = AiAbilityDecision.LAST.get();
            if (opinion == AiPlayDecision.CantPlayAi && last != null) {
                reason = last.decision().willingToPlay() ? "LowRating" : String.valueOf(last.decision());
            }
            Recorder.considered(getPlayer(), sa, reason);
            return opinion;
        }
    }

    @Override
    public List<SpellAbility> chooseSpellAbilityToPlay() {
        Recorder.Decision d = Recorder.begin("play", player);
        List<SpellAbility> chosen = super.chooseSpellAbilityToPlay();
        Recorder.endPlay(d, chosen);
        return chosen;
    }

    @Override
    public void declareAttackers(Player attacker, Combat combat) {
        Recorder.Decision d = Recorder.begin("attack", attacker);
        super.declareAttackers(attacker, combat);
        Recorder.endAttack(d, combat, getAi().getAttackAggression());
    }

    @Override
    public void declareBlockers(Player defender, Combat combat) {
        Recorder.Decision d = Recorder.begin("block", defender);
        super.declareBlockers(defender, combat);
        Recorder.endBlock(d, combat);
    }

    @Override
    public boolean mulliganKeepHand(Player firstPlayer, int cardsToReturn) {
        Recorder.Decision d = Recorder.begin("mulligan", player);
        boolean keep = super.mulliganKeepHand(firstPlayer, cardsToReturn);
        Recorder.endMulligan(d, keep);
        return keep;
    }
}
