using System;
using System.Collections.Generic;
using System.Linq;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Combat.History.Entries;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.ValueProps;

namespace Sts2Headless;

/// <summary>
/// The combat-history counts a rebuilt board cannot recount (GH #989, #1712),
/// the same scans and wire keys as the mod (`spire-mentor-mod/SimCombatLog.cs`).
/// Each one is something the player can see or count: Spite glows when you
/// lost HP this turn, Tear Asunder prints its hits, Unmovable's doubling and
/// Evil Eye's bonus follow from plays made in front of you.
/// </summary>
internal static class SeatHistory
{
    public static void Add(Dictionary<string, object?> summary, Player player, PlayerCombatState? pcs)
    {
        var creature = player.Creature;
        var state = CombatManager.Instance?.DebugOnlyGetState();
        if (creature == null || state == null) return;
        var history = CombatManager.Instance!.History;
        var damage = history.Entries.OfType<DamageReceivedEntry>().ToList();
        var exhausts = history.Entries.OfType<CardExhaustedEntry>().ToList();

        summary["hp_lost_this_turn"] = damage.Any(e =>
            e.HappenedThisTurn(state) && e.Receiver == creature && e.Result.UnblockedDamage > 0);
        summary["unblocked_hits_this_combat"] = damage.Count(e =>
            e.Receiver == creature && e.Result.UnblockedDamage > 0);
        summary["cards_exhausted_this_combat"] = exhausts.Count(e => e.Actor == creature);
        summary["cards_exhausted_this_turn"] = exhausts.Count(e => e.HappenedThisTurn(state) && e.Actor == creature);
        // The cards the player discarded this turn (`CardDiscardedEntry`,
        // Memento Mori's multiplier). A discard before the first screen
        // (Whispering Earring's turn-1 auto-plays) is otherwise lost.
        summary["discards_this_turn"] = history.Entries.OfType<CardDiscardedEntry>()
            .Count(e => e.HappenedThisTurn(state) && e.Actor == creature);
        // Murder's multiplier (`Murder.cs`: every `CardDrawnEntry` whose Actor
        // is the owner, this combat). The card's `calculateddamage` stat is
        // the unscaled base, so without this count a rebuilt Murder hits for 1.
        summary["cards_drawn_this_combat"] = history.Entries.OfType<CardDrawnEntry>().Count(e => e.Actor == creature);
        // Supermassive's multiplier (`Supermassive.cs`: every
        // `CardGeneratedEntry` whose Creator is the owner). A card generated
        // before the first screen (Radiant Pearl's Luminesce) is otherwise
        // missing from a rebuilt fight.
        summary["cards_generated_this_combat"] = history.Entries.OfType<CardGeneratedEntry>()
            .Count(e => e.Creator != null && e.Creator.Creature == creature);

        // Gold Axe's multiplier (`GoldAxe.cs`: `CardPlaysFinished.Count()`;
        // Thrash folds it too), the plays of ours that finished this combat.
        // Whispering Earring's turn-1 auto-plays finish before the first
        // screen, so a rebuilt fight otherwise misses them (corpus seeds
        // 180000541, 180001899).
        summary["card_plays_finished_this_combat"] = history.CardPlaysFinished
            .Count(f => f.CardPlay?.Card?.Owner == player);

        var finished = history.CardPlaysFinished
            .Where(f => f.CardPlay != null).Select(f => f.CardPlay).ToHashSet();
        var blockGains = history.Entries.OfType<BlockGainedEntry>().Where(e =>
            e.HappenedThisTurn(state) && e.CardPlay != null && finished.Contains(e.CardPlay)
            && e.CardPlay.Card?.Owner?.Creature == creature && e.Props.IsCardOrMonsterMove());
#if GAME_V0114
        // v0.114.0 UnmovablePower counts distinct card plays, not gains.
        summary["card_block_gains_this_turn"] = blockGains.DistinctBy(e => e.CardPlay).Count();
#else
        summary["card_block_gains_this_turn"] = blockGains.Count();
#endif

#if GAME_V0113
        // The Fool's melody (`MelodyCmd`, Motif, Lost Lute): this turn's
        // plays of a card with notes, each by its notes (GH #2177).
        // In the keyed payload only, like every field the view added.
        if (Referee.Keyed && state is CombatState fight && FoolView.MelodyPlays(player, fight) is { Count: > 0 } melody)
            summary["melody_plays_this_turn"] = melody;
#endif

        var enemies = state.Enemies;
        var hits = damage.Where(e => e.Dealer == creature && e.Result.Props.IsPoweredAttack()
            && e.HappenedThisTurn(state)).ToList();
        var rows = new List<Dictionary<string, object?>>();
        for (var i = 0; i < enemies.Count; i++)
        {
            var n = hits.Count(e => e.Receiver == enemies[i]);
            if (n > 0) rows.Add(new Dictionary<string, object?> { ["enemy"] = i, ["hits"] = n });
        }
        summary["powered_hits_this_turn"] = rows;
        // The same hits per creature by CombatId, the creatures this turn's
        // hits took off the board included: `CombatState.RemoveCreature`
        // drops a corpse from Enemies (CombatState.cs:546-548), so the index
        // list above loses the killing blow the player watched land.
        summary["powered_hits_by_combat_id"] = hits
            .Where(e => e.Receiver?.CombatId != null)
            .GroupBy(e => e.Receiver!.CombatId!.Value)
            .OrderBy(g => g.Key)
            .Select(g => new Dictionary<string, object?> { ["combat_id"] = g.Key, ["hits"] = g.Count() })
            .ToList();

        if (pcs != null)
            summary["extra_turns_taken_this_combat"] = Math.Max(0, pcs.TurnNumber - state.RoundNumber);

        if (Referee.Keyed) AddViewCounts(summary, player);
    }

    /// <summary>
    /// The counts the view carries beside them (GH #2176): the rest of what
    /// a card reads from the fight's history. Each is left out when it is
    /// zero. In the keyed payload only, like every field the view added.
    /// </summary>
    private static void AddViewCounts(Dictionary<string, object?> summary, Player player)
    {
        var creature = player.Creature;
        var state = CombatManager.Instance!.DebugOnlyGetState();
        var entries = CombatManager.Instance.History.Entries;

        // Flatten is free once Osty attacked this turn, Rattle hits once
        // more for each time he did (`CreatureAttackedEntry`, actor Osty).
        if (player.Osty is { } osty
            && entries.OfType<CreatureAttackedEntry>().Count(e => e.Actor == osty && e.HappenedThisTurn(state)) is > 0 and var attacks)
            summary["osty_attacks_this_turn"] = attacks;
        // Radiate hits once for each star gained this turn (`StarsModifiedEntry`, gains only).
        if (entries.OfType<StarsModifiedEntry>()
                .Where(e => e.HappenedThisTurn(state) && e.Amount > 0 && e.Actor == creature)
                .Sum(e => e.Amount) is > 0 and var stars)
            summary["stars_gained_this_turn"] = stars;
        // Death's Door repeats its Block if the player applied Doom this turn.
        if (entries.OfType<PowerReceivedEntry>().Any(e =>
                e.HappenedThisTurn(state) && e.Power is MegaCrit.Sts2.Core.Models.Powers.DoomPower && e.Applier == creature))
            summary["doom_applied_this_turn"] = true;
        // Voltaic channels a Lightning for each one channeled this combat.
        if (entries.OfType<OrbChanneledEntry>()
                .Count(e => e.Actor.Player == player && e.Orb is MegaCrit.Sts2.Core.Models.Orbs.LightningOrb) is > 0 and var lightning)
            summary["lightning_channeled_this_combat"] = lightning;
        // Helix Drill hits once for each energy spent this turn.
        if (entries.OfType<EnergySpentEntry>()
                .Where(e => e.HappenedThisTurn(state) && e.Actor.Player == player)
                .Sum(e => e.Amount) is > 0 and var energy)
            summary["energy_spent_this_turn"] = energy;
    }

    /// <summary>
    /// Which cards this turn's plays were, on the cards themselves (GH #2176).
    /// Five readers ask about one card: Fetch draws unless this Fetch was
    /// played this turn; Bolas, Thrumming Hatchet and Bounce come back to the
    /// hand at the start of the turn after one they were played in; History
    /// Course plays a copy of the last Attack of the turn before that was no
    /// copy itself. The three ask a turn later, so at a decision the turn
    /// they will ask about is the one being played. Each mark is left out
    /// when it is false, and both go on every card they hold for, not only
    /// on a card that asks. In the keyed payload only.
    /// </summary>
    public static void AddCardMarks(Dictionary<string, object?> cardInfo, MegaCrit.Sts2.Core.Models.CardModel card)
    {
        if (!Referee.Keyed) return;
        var state = CombatManager.Instance?.DebugOnlyGetState();
        if (state == null) return;
        var finished = CombatManager.Instance!.History.CardPlaysFinished.Where(e => e.HappenedThisTurn(state)).ToList();
        if (finished.Count == 0) return;
        if (finished.Any(e => e.CardPlay.Card == card)) cardInfo["played_this_turn"] = true;
        var lastAttack = finished.LastOrDefault(e =>
            // The card's owner, as above: v0.107.1's CardPlay names no player.
            e.CardPlay.Card.Owner == card.Owner
            && e.CardPlay.Card.Type == MegaCrit.Sts2.Core.Entities.Cards.CardType.Attack
            && !e.CardPlay.Card.IsDupe);
        if (lastAttack != null && lastAttack.CardPlay.Card == card) cardInfo["last_attack_played_this_turn"] = true;
    }
}
