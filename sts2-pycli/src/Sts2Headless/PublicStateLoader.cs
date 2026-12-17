using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Combat.History;
using MegaCrit.Sts2.Core.Combat.History.Entries;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Powers;
using MegaCrit.Sts2.Core.MonsterMoves.Intents;
using MegaCrit.Sts2.Core.MonsterMoves.MonsterMoveStateMachine;
using MegaCrit.Sts2.Core.ValueProps;

namespace Sts2Headless;

/// <summary>
/// The Spire Bench reference loader (<c>spire-bench/LOADER.md</c>):
/// <c>load_public_state</c> builds a game state from one referee observation
/// and a fill seed. What the observation shows is set field by field; what it
/// hides comes from the fill seed alone (every random stream is re-keyed from
/// it, the unknown part of the draw pile is shuffled by it). Nothing else is
/// read: no episode key, no earlier action.
///
/// Covers <c>combat_play</c> decisions. The reply is the decision payload of
/// the loaded state plus <c>load_report</c>, the list of what the loader had
/// to change or could not match. Needs <c>STS2_KEYED_RNG=1</c> (the
/// referee's payload and re-keyable dice) and a run in progress on the
/// observation's character. Referee mode refuses it like every command that
/// is not on its list.
///
/// The per-field setters follow the AlphaDefect adapter's <c>BenchSync</c>,
/// which repairs a mirror engine from the same view.
/// </summary>
public partial class RunSimulator
{
    public Dictionary<string, object?> LoadPublicState(JsonElement observation, long fillSeed) =>
        _gameThread.Submit(() => LoadPublicStateImpl(observation, fillSeed));

#if !GAME_V0111
    private Dictionary<string, object?> LoadPublicStateImpl(JsonElement obs, long fillSeed) =>
        Error("load_public_state is not built for this game version");
#else
    private const BindingFlags NonPublicInstance = BindingFlags.NonPublic | BindingFlags.Instance;

    private Dictionary<string, object?> LoadPublicStateImpl(JsonElement obs, long fillSeed)
    {
        try
        {
            if (Referee.Mode) return Error("load_public_state is not available in referee mode");
            if (!Referee.Keyed) return Error("load_public_state needs a host started with STS2_KEYED_RNG=1");
            if (_runState == null) return Error("No run in progress");
            string decision = Text(obs, "decision") ?? "";
            if (decision != "combat_play")
                return Error($"load_public_state does not load a '{decision}' decision (combat_play only)");
            var me = _runState.Players[0];
            var shown = obs.GetProperty("player");
            string? character = Text(shown, "character");
            if (character != null && me.Character?.Id.Entry != character)
                return Error($"the run plays {me.Character?.Id.Entry}, the observation {character}");
            if (obs.TryGetProperty("context", out var shownContext) && Number(shownContext, "ascension") is { } ascension
                && ascension != _runState.AscensionLevel)
                return Error($"the run is at ascension {_runState.AscensionLevel}, the observation at {ascension}");

            // A choice left open by an earlier step (a card's "choose a card",
            // a reward) is a suspended piece of the game: nothing can be
            // loaded over it.
            string at = DetectDecisionPoint().TryGetValue("decision", out var open) ? open as string ?? "" : "";
            if (at is not ("combat_play" or "event_choice" or "map_select"))
                return Error($"load_public_state: the host is at a '{at}' decision; load on a new host");

            var rep = new List<string>();
            // Every stream draws anew from the fill seed.
            RefereeRng.Rekey(SHA256.HashData(Encoding.UTF8.GetBytes($"spire-bench fill seed {fillSeed}")));

            LoadPotionSlots(me, shown);
            // New relics each time: one kept from an earlier load keeps what it counted there.
            GetBackingList<RelicModel>(me, "_relics")?.Clear();
            var set = SetPlayerImpl(new Dictionary<string, JsonElement>
            {
                ["hp"] = shown.GetProperty("hp"),
                ["max_hp"] = shown.GetProperty("max_hp"),
                ["gold"] = shown.GetProperty("gold"),
                ["relics"] = JsonSerializer.SerializeToElement(Items(shown, "relics").Select(r => Text(r, "id")).ToList()),
                ["deck"] = JsonSerializer.SerializeToElement(Items(shown, "deck").Select(DeckEntry).ToList()),
                ["potions"] = JsonSerializer.SerializeToElement(
                    Items(shown, "potions").Select(p => Text(p, "entry") ?? Text(p, "id")).Where(p => p != null).ToList()),
            });
            if (set.TryGetValue("type", out var st) && st as string == "error") return set;
            LoadPotionSlots(me, shown);

            // The floor before the fight opens: an encounter rolls its line-up from it.
            if (obs.TryGetProperty("context", out var context))
            {
                LoadRunContext(context, rep);
                LoadFloor(context);
            }
            var entered = EnterRoomImpl("combat", Text(obs, "encounter_id"), null);
            if (entered.TryGetValue("type", out var et) && et as string == "error") return entered;
            if (obs.TryGetProperty("context", out context)) LoadFloor(context);
            var pcs = me.PlayerCombatState;
            if (pcs == null || me.Creature.CombatState is not CombatState cs)
                return Error("load_public_state: the encounter did not open a fight");

            LoadEnemies(cs, obs, rep);
            LoadPiles(me, pcs, cs, obs, fillSeed, rep);
            if (obs.TryGetProperty("round", out var round) && cs.RoundNumber != round.GetInt32())
                cs.RoundNumber = round.GetInt32();
            if (obs.TryGetProperty("energy", out var energy)) pcs.Energy = energy.GetInt32();
            if (obs.TryGetProperty("stars", out var stars) && stars.GetInt32() != pcs.Stars)
                // The backing field: the setter would log a stars change in the fight's history.
                typeof(PlayerCombatState).GetField("_stars", NonPublicInstance)!.SetValue(pcs, stars.GetInt32());
            LoadCreature(me.Creature, shown, obs.TryGetProperty("player_powers", out var pp) ? pp : default, rep);
            PowerSource.LoadDampened(me.Creature, _shownDampened, rep);
            if (obs.TryGetProperty("orbs", out var orbs)) LoadOrbs(me, pcs, orbs, rep);
            if (obs.TryGetProperty("osty", out var osty)) LoadOsty(me, pcs, cs, osty, rep);
            LoadRelics(me, shown, rep);
            LoadDeck(me, shown, rep);
            // Moves last: an intent's shown damage reads the powers set above.
            foreach (var e in Items(obs, "enemies"))
            {
                var cr = cs.Enemies.FirstOrDefault(c => c.CombatId == e.GetProperty("combat_id").GetUInt32());
                if (cr == null) { rep.Add($"enemy {e.GetProperty("combat_id").GetUInt32()} missing"); continue; }
                LoadCreature(cr, e, e.TryGetProperty("powers", out var ep) ? ep : default, rep);
                LoadMove(cr, e, fillSeed, rep);
            }
#if GAME_V0113
            // After the piles (a Shoot card that enters one gives a slot) and
            // the powers (an enemy's Impaled power holds the arrows).
            FoolView.Load(me, pcs, cs, obs, rep);
#endif

            LoadHistory(me, pcs, cs, shown, obs, rep);
            var reply = DetectDecisionPoint();
            reply["load_report"] = rep;
            reply["load_dice"] = RefereeRng.Fingerprint();
            return reply;
        }
        catch (Exception ex) { return ErrorWithTrace("LoadPublicState failed", ex); }
    }

    private static string? Text(JsonElement v, string name) =>
        v.ValueKind == JsonValueKind.Object && v.TryGetProperty(name, out var x) && x.ValueKind == JsonValueKind.String
            ? x.GetString()
            : null;

    private static int? Number(JsonElement v, string name) =>
        v.ValueKind == JsonValueKind.Object && v.TryGetProperty(name, out var x) && x.ValueKind == JsonValueKind.Number
            ? (int)x.GetDecimal()
            : null;

    private static List<JsonElement> Items(JsonElement v, string name) =>
        v.ValueKind == JsonValueKind.Object && v.TryGetProperty(name, out var x) && x.ValueKind == JsonValueKind.Array
            ? x.EnumerateArray().Where(i => i.ValueKind == JsonValueKind.Object).ToList()
            : new List<JsonElement>();

    private static string CardEntry(JsonElement card) => (Text(card, "id") ?? "").Replace("CARD.", "");

    private static bool Upgraded(JsonElement card) =>
        card.TryGetProperty("upgraded", out var u) && (u.ValueKind == JsonValueKind.True
            || (u.ValueKind == JsonValueKind.Number && u.GetInt32() > 0));

    /// <summary>A deck card as <c>set_player</c> takes it: <c>ID[+1][@ENCHANTMENT:amount]</c>.</summary>
    private static string DeckEntry(JsonElement card)
    {
        string entry = CardEntry(card) + (Upgraded(card) ? "+1" : "");
        if (Text(card, "enchantment_id") is { } ench)
            entry += $"@{ench}:{Number(card, "enchantment_amount") ?? 1}";
        return entry;
    }

    /// <summary>A card as the view tells two apart: id, upgraded, enchantment id.</summary>
    private static (string, bool, string) CardKey(CardModel c) =>
        (c.Id.Entry, c.IsUpgraded, c.Enchantment?.Id.Entry ?? "");

    private static (string, bool, string) CardKey(JsonElement c) =>
        (CardEntry(c), Upgraded(c), Text(c, "enchantment_id") ?? "");

    private T GameTask<T>(Func<Task<T>> start)
    {
        var result = start().GetAwaiter().GetResult();
        _syncCtx.Pump();
        WaitForActionExecutor();
        return result;
    }

    // ── the run around the fight ────────────────────────────────────────────

    /// <summary>
    /// The act the run is in and its boss. Each act has variants with their
    /// own pools and encounters; the variant's rooms are rolled anew from the
    /// fill seed, the boss is the shown one.
    /// </summary>
    private void LoadRunContext(JsonElement context, List<string> rep)
    {
        var run = _runState!;
        if (Number(context, "act") is { } act && act - 1 != run.CurrentActIndex && act >= 1 && act <= run.Acts.Count)
            run.CurrentActIndex = act - 1;
        // Always a new act, so its rooms never come from an earlier load.
        if (ModelDb.Acts.FirstOrDefault(a => a.Id.Entry == (Text(context, "act_id") ?? run.Act.Id.Entry)) is { } canon)
        {
            var variant = canon.ToMutable();
            run.SetActDebug(variant);
            variant.GenerateRooms(run.Rng.UpFront, run.UnlockState, false);
        }
        if (context.TryGetProperty("boss", out var boss) && Text(boss, "id") is { } bossId
            && run.Act.BossEncounter.Id.Entry != bossId)
        {
            try
            {
                var rooms = typeof(ActModel).GetField("_rooms", NonPublicInstance)!.GetValue(run.Act)!;
                rooms.GetType().GetProperty("Boss")!.SetValue(
                    rooms, ModelDb.GetById<EncounterModel>(new ModelId("ENCOUNTER", bossId)));
            }
            catch (Exception e) { rep.Add($"boss {bossId}: {e.GetBaseException().Message}"); }
        }
    }

    /// <summary>
    /// The floor counts. The run's floor total is the length of its room
    /// history, of which the view shows the count alone: the history is
    /// padded with fights, or cut, to that length.
    /// </summary>
    private void LoadFloor(JsonElement context)
    {
        var run = _runState!;
        if (Number(context, "floor") is { } floor) run.ActFloor = floor;
        if (Number(context, "total_floor") is not { } total) return;
        if (typeof(MegaCrit.Sts2.Core.Runs.RunState).GetField("_mapPointHistory", NonPublicInstance)?.GetValue(run)
            is not List<List<MegaCrit.Sts2.Core.Runs.History.MapPointHistoryEntry>> history) return;
        while (history.Count <= run.CurrentActIndex) history.Add(new List<MegaCrit.Sts2.Core.Runs.History.MapPointHistoryEntry>());
        var current = history[run.CurrentActIndex];
        // Each entry needs a room: a fight's start writes its monsters to the last one's.
        while (run.TotalFloor < total)
            run.AppendToMapPointHistory(MegaCrit.Sts2.Core.Map.MapPointType.Monster, MegaCrit.Sts2.Core.Rooms.RoomType.Monster, null);
        while (run.TotalFloor > total && current.Count > 1) current.RemoveAt(current.Count - 1);
    }

    // ── the player outside the piles ────────────────────────────────────────

    private static void LoadPotionSlots(Player me, JsonElement shown)
    {
        if (Number(shown, "potion_slots") is not { } slots || slots == me.MaxPotionCount) return;
        if (slots > me.MaxPotionCount) me.AddToMaxPotionCount(slots - me.MaxPotionCount);
        else me.SubtractFromMaxPotionCount(me.MaxPotionCount - slots);
    }

    /// <summary>
    /// What a relic shows beyond its id, matched in order among relics of
    /// one id: its counter, its status, Toy Box's wax. Each relic keeps its
    /// counter in a field of its own, so the loader sets the one field that
    /// makes the shown number the view's.
    /// </summary>
    private static void LoadRelics(Player me, JsonElement shown, List<string> rep)
    {
        var seen = new Dictionary<string, int>();
        foreach (var view in Items(shown, "relics"))
        {
            string id = Text(view, "id") ?? "";
            int nth = seen[id] = seen.GetValueOrDefault(id, -1) + 1;
            var relic = me.Relics.Where(r => r.Id.Entry == id).Skip(nth).FirstOrDefault();
            if (relic == null) { rep.Add($"relic {id} missing"); continue; }
            if (view.TryGetProperty("is_wax", out var wax) && wax.ValueKind is JsonValueKind.True or JsonValueKind.False
                && relic.IsWax != wax.GetBoolean())
                relic.IsWax = wax.GetBoolean();
            if (view.TryGetProperty("is_melted", out var melted) && melted.ValueKind is JsonValueKind.True or JsonValueKind.False
                && relic.IsMelted != melted.GetBoolean())
                relic.IsMelted = melted.GetBoolean();
            // How far the relic's numbers are from the view's: a count the relic
            // keeps to itself is that far off too (Winged Boots' uses).
            var steps = new List<int>();
            view.TryGetProperty("vars", out var vars);
            foreach (var dv in relic.DynamicVars.Values)
                if (vars.ValueKind == JsonValueKind.Object && vars.TryGetProperty(dv.Name, out var v)
                    && v.ValueKind == JsonValueKind.Number && v.GetDecimal() != dv.BaseValue)
                    steps.Add((int)(v.GetDecimal() - dv.BaseValue));
            int? counter = Number(view, "counter");
            if (SafeRelicCounter(relic) != counter && !LoadRelicCounter(relic, counter, steps))
                rep.Add($"relic {id} shows {SafeRelicCounter(relic)}, the view {counter}: no field sets it");
            foreach (var dv in relic.DynamicVars.Values)
                if (vars.ValueKind == JsonValueKind.Object && vars.TryGetProperty(dv.Name, out var v)
                    && v.ValueKind == JsonValueKind.Number && v.GetDecimal() != dv.BaseValue)
                    dv.BaseValue = v.GetDecimal();
            // After the counter: a relic that turns active the turn before it fires keeps that apart.
            if (Text(view, "status") is { } status
                && Enum.TryParse<MegaCrit.Sts2.Core.Entities.Relics.RelicStatus>(status, true, out var want) && relic.Status != want)
                relic.Status = want;
        }
    }

    /// <summary>
    /// Sets the field that makes the relic show <paramref name="want"/>: a
    /// number, or no counter at all (a used-up relic hides it).
    /// </summary>
    private static bool LoadRelicCounter(RelicModel relic, int? want, List<int> steps)
    {
        // A relic with no counter of its own shows whether its one use is spent.
        if (!relic.ShowCounter && RelicLatchFields.TryGetValue(relic.Id.Entry, out var latch) && latch != null)
        {
            latch.SetValue(relic, want is not (null or 0));
            return SafeRelicCounter(relic) == want;
        }
        int had = relic.DisplayAmount;
        for (var type = relic.GetType(); type != null && type != typeof(RelicModel); type = type.BaseType)
            foreach (var f in type.GetFields(NonPublicInstance | BindingFlags.DeclaredOnly))
            {
                if (f.FieldType != typeof(int) || f.IsInitOnly || f.IsLiteral) continue;
                int old = (int)f.GetValue(relic)!;
                // The shown number may be the field, or count up or down from it.
                var candidates = new List<int>();
                if (want is { } number) candidates.AddRange(new[] { number, old + (number - had), old - (number - had) });
                foreach (int step in steps) candidates.AddRange(new[] { old + step, old - step });
                foreach (int candidate in candidates)
                {
                    f.SetValue(relic, candidate);
                    if (SafeRelicCounter(relic) == want) return true;
                }
                f.SetValue(relic, old);
            }
        return false;
    }

    /// <summary>The deck cards' own numbers (a card that counts the fights it was in), in the view's order.</summary>
    private static void LoadDeck(Player me, JsonElement shown, List<string> rep)
    {
        var views = Items(shown, "deck");
        var deck = me.Deck.Cards;
        if (views.Count != deck.Count) { rep.Add($"deck of {deck.Count}, the view {views.Count}"); return; }
        for (int i = 0; i < views.Count; i++)
        {
            if (CardKey(deck[i]) != CardKey(views[i])) { rep.Add($"deck card {i} is {deck[i].Id.Entry}, the view {CardEntry(views[i])}"); continue; }
            LoadCardNumbers(deck[i], views[i]);
        }
    }

    /// <summary>
    /// Necrobinder's Osty as shown: alive with its HP and block, or gone. A
    /// dead Osty stays in the fight as a body its owner no longer has as a pet.
    /// </summary>
    private void LoadOsty(Player me, PlayerCombatState pcs, CombatState cs, JsonElement view, List<string> rep)
    {
        bool alive = view.TryGetProperty("alive", out var a) && a.ValueKind == JsonValueKind.True;
        var osty = me.Osty;
        if (!alive)
        {
            if (osty == null) return;
            osty.SetCurrentHpInternal(0);
            // The player's own handler for a pet's death: it lets go of the pet, without the death's effects.
            typeof(PlayerCombatState).GetMethod("OnPetDied", NonPublicInstance)!.Invoke(pcs, new object[] { osty });
            return;
        }
        if (osty == null)
        {
            var body = cs.Allies.FirstOrDefault(c => c.Monster is MegaCrit.Sts2.Core.Models.Monsters.Osty && c.PetOwner == me);
            if (body != null) pcs.AddPetInternal(body);
            else
            {
                body = GameTask(() => MegaCrit.Sts2.Core.Commands.PlayerCmd.AddPet<MegaCrit.Sts2.Core.Models.Monsters.Osty>(me));
                ModelDb.Power<MegaCrit.Sts2.Core.Models.Powers.DieForYouPower>().ToMutable().ApplyInternal(body, 1, silent: true);
            }
            osty = body;
            rep.Add("summoned Osty");
        }
        if (Number(view, "max_hp") is { } maxHp && osty.MaxHp != maxHp) osty.SetMaxHpInternal(maxHp);
        if (Number(view, "hp") is { } hp && osty.CurrentHp != hp) osty.SetCurrentHpInternal(hp);
        if (Number(view, "block") is { } block)
        {
            if (osty.Block > block) osty.LoseBlockInternal(osty.Block - block);
            else if (osty.Block < block) osty.GainBlockInternal(block - osty.Block);
        }
    }

    // ── the fight's past ────────────────────────────────────────────────────

    /// <summary>
    /// The fight's history. The game keeps one entry per event (a card
    /// played, drawn, exhausted, a hit taken) and cards, powers and relics
    /// read it (Lethality: the first Attack each turn). The view shows
    /// counts of it under <c>player</c>. The opened fight's own history is
    /// dropped and entries are written that add up to the counts: this
    /// turn's with the fight's round, earlier ones with a round no turn is in.
    /// Which cards they were the view does not say, beyond their type for
    /// this turn's plays.
    /// </summary>
    private void LoadHistory(
        Player me, PlayerCombatState pcs, CombatState cs, JsonElement shown, JsonElement obs, List<string> rep)
    {
        var history = CombatManager.Instance.History;
        if (typeof(CombatHistory).GetField("_entries", NonPublicInstance)?.GetValue(history) is not List<CombatHistoryEntry> entries)
        {
            rep.Add("history: no list of entries to write to");
            return;
        }
        entries.Clear();
        var players = cs.Players;
        int now = cs.RoundNumber;
        const int Earlier = 0;
        var side = cs.CurrentSide;
        // An entry records the player's turn count when it is written, and
        // "last turn" is read from that. The count runs ahead of the round by
        // the extra turns taken; an earlier entry gets a count no turn has, so
        // it never becomes last turn's.
        int turn = now + (Number(shown, "extra_turns_taken_this_combat") ?? 0);
        var turnCount = typeof(PlayerCombatState).GetProperty(nameof(PlayerCombatState.TurnNumber))!;
        void At(int round)
        {
            int count = round == Earlier ? -1 : turn;
            if (pcs.TurnNumber != count) turnCount.SetValue(pcs, count);
        }
        var mine = pcs.AllCards.ToList();
        var spares = new Dictionary<CardType, CardModel?>();
        // A card with notes stands only for a melody play: Motif and the
        // melody cards count the notes played this turn.
        CardModel? CardOf(CardType? type)
        {
            if (mine.FirstOrDefault(c => (type == null || c.Type == type) && FoolView.Notes(c) == null) is { } held) return held;
            var kind = type ?? CardType.Attack;
            if (spares.TryGetValue(kind, out var spare)) return spare;
            // No card of the type is in a pile any more (a played Power leaves
            // them all): one that is in none, as a played Power is.
            try { spare = cs.CreateCard(ModelDb.AllCards.First(c => c.Type == kind && FoolView.Notes(c) == null), me); }
            catch (Exception e) { rep.Add($"history: no {kind} card: {e.GetBaseException().Message}"); }
            return spares[kind] = spare;
        }
        CardPlay? Played(CardType? type, int round) => CardOf(type) is { } card ? PlayedCard(card, round) : null;
        CardPlay PlayedCard(CardModel card, int round)
        {
            var play = new CardPlay
            {
                Card = card,
                Player = me,
                Target = null,
                ResultPile = PileType.Discard,
                Resources = new ResourceInfo { EnergySpent = 0, EnergyValue = 0, StarsSpent = 0, StarValue = 0 },
                IsAutoPlay = false,
                PlayIndex = 0,
                PlayCount = 1,
            };
            At(round);
            entries.Add(new CardPlayStartedEntry(play, round, side, history, players));
            entries.Add(new CardPlayFinishedEntry(play, round, side, history, players));
            return play;
        }
        void Hit(Creature receiver, Creature? dealer, ValueProp props, int round)
        {
            At(round);
            entries.Add(new DamageReceivedEntry(
                new DamageResult(receiver, props) { UnblockedDamage = 1 }, receiver, dealer, null, round, side, history, players));
        }

        var types = new[] { CardType.Attack, CardType.Skill, CardType.Power, CardType.Curse, CardType.Status };
        var playedNow = new int[types.Length];
        if (shown.TryGetProperty("cards_played_this_turn", out var buckets) && buckets.ValueKind == JsonValueKind.Array)
        {
            int i = 0;
            foreach (var bucket in buckets.EnumerateArray())
            {
                if (i < playedNow.Length && bucket.ValueKind == JsonValueKind.Number) playedNow[i] = bucket.GetInt32();
                i++;
            }
        }
        int exhaustedNow = Number(shown, "cards_exhausted_this_turn") ?? 0;
        bool lostHpNow = shown.TryGetProperty("hp_lost_this_turn", out var lost) && lost.ValueKind == JsonValueKind.True;
        var any = CardOf(null);
        var gone = pcs.ExhaustPile.Cards.FirstOrDefault() ?? any;

        // Earlier turns first, so the entries stand in the order they happened.
        for (int i = (Number(shown, "card_plays_finished_this_combat") ?? 0) - playedNow.Sum(); i > 0; i--) Played(null, Earlier);
        At(Earlier);
        if (any != null)
        {
            for (int i = Number(shown, "cards_drawn_this_combat") ?? 0; i > 0; i--)
                entries.Add(new CardDrawnEntry(any, Earlier, side, true, history, players));
            for (int i = Number(shown, "cards_generated_this_combat") ?? 0; i > 0; i--)
                entries.Add(new CardGeneratedEntry(any, me, Earlier, side, history, players));
        }
        for (int i = (Number(shown, "cards_exhausted_this_combat") ?? 0) - exhaustedNow; i > 0 && gone != null; i--)
            entries.Add(new CardExhaustedEntry(gone, Earlier, side, history, players));
        var attacker = cs.Enemies.FirstOrDefault();
        for (int i = (Number(shown, "unblocked_hits_this_combat") ?? 0) - (lostHpNow ? 1 : 0); i > 0; i--)
            Hit(me.Creature, attacker, ValueProp.Move, Earlier);

        // This turn.
        At(now);
        for (int i = exhaustedNow; i > 0 && gone != null; i--)
            entries.Add(new CardExhaustedEntry(gone, now, side, history, players));
        for (int i = Number(shown, "discards_this_turn") ?? 0; i > 0 && any != null; i--)
            entries.Add(new CardDiscardedEntry(any, now, side, history, players));
        // HP lost on the player's own turn: not an enemy's attack.
        if (lostHpNow) Hit(me.Creature, null, ValueProp.Unpowered, now);
        // This turn's plays. The view counts them by type and marks the pile
        // cards that were played (GH #2176: Fetch, Bolas, Thrumming Hatchet
        // and Bounce each ask about themselves). A marked card is one play.
        // The rest (a Power, which left the piles; a second play of a card;
        // a copy) is a card in no pile, so that no card the view leaves
        // unmarked was played. A stand-in Attack is a copy: History Course
        // plays the turn's last Attack that is none, which is the card the
        // view marks for it, written after every other marked Attack. The
        // melody plays keep the order the view lists them in.
        var marked = _shownPlayed.Where(c => c != _shownLastAttack).ToList();
        if (_shownLastAttack != null) marked.Add(_shownLastAttack);
        List<CardModel> plainNow = new(), melodyNow = new(), spareNow = new();
        CardModel? StandIn(CardType type, Func<CardModel, bool> fits, string what)
        {
            try
            {
                var made = cs.CreateCard(ModelDb.AllCards.First(c => c.Type == type && fits(c)), me);
                return type == CardType.Attack ? made.CreateDupe(me) : made;
            }
            catch (Exception e)
            {
                rep.Add($"history: no {what} card: {e.GetBaseException().Message}");
                return null;
            }
        }
        // The melody plays, each as a card with exactly its notes. The
        // view counts the turn's plays by type, so each melody play takes a
        // type its notes come in, and together they have to fit the counts.
        var left = (int[])playedNow.Clone();
        var melody = FoolView.ShownMelodyPlays(shown);
        var kinds = melody.Select(notes => marked.Concat(mine).Concat(ModelDb.AllCards)
            .Where(c => FoolView.Notes(c) == notes && Array.IndexOf(types, c.Type) >= 0)
            .Select(c => c.Type).Distinct().ToList()).ToList();
        var kind = new CardType?[melody.Count];
        var slotCard = new CardModel?[melody.Count];
        // The marked cards take their plays first, so that no other play
        // takes a marked card's type. One with notes takes a melody play of
        // its notes: the marked last Attack the last one (a card played twice
        // is the turn's last Attack by its second play), then the other
        // Attacks the first ones, which lie before it, then the rest.
        var byTurn = marked.Where(c => c == _shownLastAttack)
            .Concat(marked.Where(c => c != _shownLastAttack && c.Type == CardType.Attack))
            .Concat(marked.Where(c => c != _shownLastAttack && c.Type != CardType.Attack));
        foreach (var card in byTurn)
        {
            int t = Array.IndexOf(types, card.Type);
            string? notes = FoolView.Notes(card);
            int slot = -1;
            if (notes != null)
                for (int i = 0; i < melody.Count; i++)
                    if (slotCard[i] == null && melody[i] == notes)
                    {
                        slot = i;
                        if (card != _shownLastAttack) break;
                    }
            if (t < 0 || left[t] == 0 || (notes != null && slot < 0))
            {
                rep.Add($"history: {card.Id.Entry} is marked as played this turn, and the turn's plays have no {(notes == null || slot >= 0 ? card.Type.ToString() : notes)} left for it");
                continue;
            }
            left[t]--;
            if (notes == null) plainNow.Add(card);
            else (slotCard[slot], kind[slot]) = (card, card.Type);
        }
        bool Assign(int i)
        {
            while (i < melody.Count && kind[i] != null) i++;
            if (i == melody.Count) return true;
            foreach (var type in kinds[i])
            {
                int t = Array.IndexOf(types, type);
                if (left[t] == 0) continue;
                left[t]--;
                kind[i] = type;
                if (Assign(i + 1)) return true;
                left[t]++;
                kind[i] = null;
            }
            return false;
        }
        if (!Assign(0)) rep.Add($"history: this turn's melody plays ({string.Join(" ", melody)}) do not fit its plays by type");
        for (int i = 0; i < melody.Count; i++)
        {
            if (kind[i] is not { } type) continue;
            string notes = melody[i];
            var card = slotCard[i] ?? StandIn(type, c => FoolView.Notes(c) == notes, notes);
            if (card != null) melodyNow.Add(card);
        }
        var standIns = new Dictionary<CardType, CardModel?>();
        for (int t = 0; t < types.Length; t++)
            for (int i = left[t]; i > 0; i--)
            {
                if (!standIns.TryGetValue(types[t], out var spare))
                    standIns[types[t]] = spare = StandIn(types[t], c => FoolView.Notes(c) == null, types[t].ToString());
                if (spare != null) spareNow.Add(spare);
            }
        // A marked last Attack with notes stands among the melody plays, where
        // the Attacks after it are copies; one without is the last entry.
        bool lastIsPlain = _shownLastAttack != null && plainNow.Remove(_shownLastAttack);
        var cardsNow = plainNow.Concat(melodyNow).Concat(spareNow).ToList();
        if (lastIsPlain) cardsNow.Add(_shownLastAttack!);
        var playsNow = cardsNow.Select(c => PlayedCard(c, now)).ToList();
        int gains = Number(shown, "card_block_gains_this_turn") ?? 0;
        if (gains > 0 && playsNow.Count == 0) rep.Add($"history: {gains} block gains from cards this turn, and no card played");
        for (int i = 0; i < gains && playsNow.Count > 0; i++)
            entries.Add(new BlockGainedEntry(1, ValueProp.Move, playsNow[i % playsNow.Count], me.Creature, now, side, history, players));
        foreach (var row in Items(shown, "powered_hits_this_turn"))
        {
            if (Number(row, "enemy") is not { } index || index < 0 || index >= cs.Enemies.Count) continue;
            for (int i = Number(row, "hits") ?? 0; i > 0; i--)
                Hit(cs.Enemies[index], me.Creature, ValueProp.Move, now);
        }
        At(now);

        // The counts with one or two readers each (GH #2176): Osty's attacks
        // (Flatten, Rattle), stars gained (Radiate), Doom applied (Death's
        // Door), energy spent (Helix Drill) this turn, and the Lightning
        // channeled this fight (Voltaic). One entry per attack and per orb;
        // the sums as one entry.
        if (Number(shown, "osty_attacks_this_turn") is > 0 and var ostyAttacks)
        {
            if (me.Osty is { } osty)
                for (int i = 0; i < ostyAttacks; i++)
                    entries.Add(new CreatureAttackedEntry(osty, new List<DamageResult>(), now, side, history, players));
            else rep.Add($"history: Osty attacked {ostyAttacks} times this turn, and there is no Osty");
        }
        if (Number(shown, "stars_gained_this_turn") is > 0 and var starsGained)
            entries.Add(new StarsModifiedEntry(starsGained, me, now, side, history, players));
        if (Number(shown, "energy_spent_this_turn") is > 0 and var energySpent)
            entries.Add(new EnergySpentEntry(energySpent, me, now, side, history, players));
        if (shown.TryGetProperty("doom_applied_this_turn", out var doomed) && doomed.ValueKind == JsonValueKind.True)
        {
            // Any Doom: Death's Door asks only whether the player applied one.
            var doom = cs.Enemies.Select(e => e.GetPower<DoomPower>()).FirstOrDefault(p => p != null)
                       ?? (DoomPower)ModelDb.Power<DoomPower>().ToMutable();
            entries.Add(new PowerReceivedEntry(doom, 1, me.Creature, now, side, history, players));
        }
        if (Number(shown, "lightning_channeled_this_combat") is > 0 and var lightning)
        {
            var orb = ModelDb.Orbs.First(o => o is MegaCrit.Sts2.Core.Models.Orbs.LightningOrb).ToMutable();
            orb.Owner = me;
            for (int i = 0; i < lightning; i++)
                entries.Add(new OrbChanneledEntry(orb, now, side, history, players));
        }

        // A power's own count of the turn, where the view's counts give it.
        // Juggling counts this turn's Attacks from the history when it is
        // applied; Chains of Binding keeps the flag the view shows.
        bool bound = shown.TryGetProperty("bound_card_played_this_turn", out var flag) && flag.ValueKind == JsonValueKind.True;
        foreach (var power in me.Creature.Powers)
        {
            (string field, object value)? own = power switch
            {
                JugglingPower => ("attacksPlayedThisTurn", playedNow[0]),
                ChainsOfBindingPower => ("boundCardPlayed", bound),
                _ => null,
            };
            if (own is not { } set) continue;
            object? data = typeof(PowerModel).GetField("_internalData", NonPublicInstance)?.GetValue(power);
            if (data?.GetType().GetField(set.field, BindingFlags.Public | NonPublicInstance) is { } target) target.SetValue(data, set.value);
            else rep.Add($"history: {power.Id.Entry} has no {set.field}");
        }
    }

    // ── enemies ─────────────────────────────────────────────────────────────

    /// <summary>
    /// The enemies the view lists, under its combat ids and in its order. An
    /// encounter that draws its line-up at random drew its own here: a monster
    /// the view does not show leaves without dying (no death effect belongs
    /// to this state), one it shows and the fight lacks is added.
    /// </summary>
    private void LoadEnemies(CombatState cs, JsonElement obs, List<string> rep)
    {
        var want = Items(obs, "enemies");
        var free = cs.Enemies.ToList();
        var taken = new List<Creature?>();
        foreach (var e in want)
        {
            uint id = e.GetProperty("combat_id").GetUInt32();
            string? monster = Text(e, "id");
            var cr = free.FirstOrDefault(c => c.CombatId == id && c.Monster?.Id.Entry == monster)
                     ?? free.FirstOrDefault(c => c.Monster?.Id.Entry == monster);
            if (cr != null) free.Remove(cr);
            taken.Add(cr);
        }
        foreach (var cr in free)
        {
            rep.Add($"removed {cr.Monster?.Id.Entry} {cr.CombatId}");
            cs.RemoveCreature(cr);
        }
        for (int i = 0; i < want.Count; i++)
        {
            if (taken[i] != null) continue;
            string monster = Text(want[i], "id") ?? "";
            try
            {
                var model = ModelDb.GetById<MonsterModel>(new ModelId("MONSTER", monster)).ToMutable();
                taken[i] = GameTask(() => MegaCrit.Sts2.Core.Commands.CreatureCmd.Add(model, cs, CombatSide.Enemy, null));
                rep.Add($"added {monster}");
            }
            catch (Exception x) { rep.Add($"add {monster}: {x.GetBaseException().Message}"); }
        }
        for (int i = 0; i < want.Count; i++)
        {
            uint id = want[i].GetProperty("combat_id").GetUInt32();
            if (taken[i] is { } cr && cr.CombatId != id)
            {
                rep.Add($"renumbered {cr.Monster?.Id.Entry} {cr.CombatId} -> {id}");
                cr.CombatId = id;
            }
        }
        if (typeof(CombatState).GetField("_enemies", NonPublicInstance)?.GetValue(cs) is List<Creature> list)
        {
            var order = taken.Where(c => c != null).Select(c => c!).ToList();
            var sorted = order.Concat(list.Where(c => !order.Contains(c))).ToList();
            if (!sorted.SequenceEqual(list)) { list.Clear(); list.AddRange(sorted); }
        }
    }

    /// <summary>HP, max HP, block and powers as shown.</summary>
    private static void LoadCreature(Creature cr, JsonElement v, JsonElement powers, List<string> rep)
    {
        if (Number(v, "max_hp") is { } maxHp && cr.MaxHp != maxHp) cr.SetMaxHpInternal(maxHp);
        if (Number(v, "hp") is { } hp && cr.CurrentHp != hp) cr.SetCurrentHpInternal(hp);
        if (Number(v, "block") is { } block)
        {
            if (cr.Block > block) cr.LoseBlockInternal(cr.Block - block);
            else if (cr.Block < block) cr.GainBlockInternal(block - cr.Block);
        }
        var shown = powers.ValueKind == JsonValueKind.Array
            ? powers.EnumerateArray().Where(p => p.ValueKind == JsonValueKind.Object).ToList()
            : new List<JsonElement>();
        foreach (var p in cr.Powers.ToList())
        {
            int k = shown.FindIndex(x => Text(x, "id") == p.Id.Entry);
            if (k < 0)
            {
                if (p.IsVisible) { p.RemoveInternal(); rep.Add($"power -{p.Id.Entry} on {Name(cr)}"); }
                continue;
            }
            if (Number(shown[k], "amount") is { } amount && p.Amount != amount) p.SetAmount(amount, silent: true);
            PowerSource.LoadApplier(cr, p, shown[k], isNew: false, rep);
            PowerSource.LoadCasters(cr, p, shown[k], rep);
            LoadPowerVars(p, shown[k]);
            if (Number(shown[k], "display_amount") is { } display) LoadPowerDisplay(p, display, rep);
            shown.RemoveAt(k);
        }
        foreach (var x in shown)
        {
            string id = Text(x, "id") ?? "";
            try
            {
                int amount = Number(x, "amount") ?? 0;
                var power = ModelDb.GetById<PowerModel>(new ModelId("POWER", id)).ToMutable();
                power.ApplyInternal(cr, amount == 0 ? 1 : amount, silent: true);
                PowerSource.LoadApplier(cr, power, x, isNew: true, rep);
                PowerSource.LoadCasters(cr, power, x, rep);
                LoadPowerVars(power, x);
                if (Number(x, "display_amount") is { } display) LoadPowerDisplay(power, display, rep);
            }
            catch (Exception e) { rep.Add($"power {id} on {Name(cr)}: {e.GetBaseException().Message}"); }
        }
    }

    private static string Name(Creature cr) => cr.Monster?.Id.Entry ?? "player";

    /// <summary>A power's own numbers as shown (Rupture's Strength per loss, a counter a relic set).</summary>
    private static void LoadPowerVars(PowerModel p, JsonElement shown)
    {
        if (!shown.TryGetProperty("vars", out var vars) || vars.ValueKind != JsonValueKind.Object) return;
        foreach (var dv in p.DynamicVars.Values)
            if (vars.TryGetProperty(dv.Name, out var v) && v.ValueKind == JsonValueKind.Number && v.GetDecimal() != dv.BaseValue)
                dv.BaseValue = v.GetDecimal();
        // What the view carries beside them (RunSimulator.PowerVars): a flag
        // the power has a property for (Skittish blocked this turn, the side
        // Surrounded faces), Test Subject's extra claw hits.
        foreach (var shownVar in vars.EnumerateObject())
        {
            if (shownVar.Value.ValueKind != JsonValueKind.Number || p.DynamicVars.ContainsKey(shownVar.Name)) continue;
            int number = (int)shownVar.Value.GetDecimal();
            if (p.GetType().GetProperty(shownVar.Name) is { CanWrite: true } property)
            {
                var type = property.PropertyType;
                property.SetValue(p, type == typeof(bool) ? number != 0 : type.IsEnum ? Enum.ToObject(type, number) : Convert.ChangeType(number, type));
            }
            else if (shownVar.Name == "ExtraMultiClawCount" && p.Owner?.Monster is { } monster)
                monster.GetType().GetField("_extraMultiClawCount", NonPublicInstance)?.SetValue(monster, number);
            // Void Form's and Hellraiser's count for the turn, in private data.
            else if (PowerSource.LoadTurnCount(p, shownVar.Name, number)) { }
            // Yah's flag for the turn, in the power's private data.
            else if (shownVar.Name == "TriggeredThisTurn"
                     && typeof(PowerModel).GetField("_internalData", NonPublicInstance)?.GetValue(p) is { } own
                     && own.GetType().GetField("triggeredThisTurn") is { } triggered && triggered.FieldType == typeof(bool))
                triggered.SetValue(own, number != 0);
        }
    }

    /// <summary>
    /// A counter a power shows instead of its amount (Sloth's cards played
    /// this turn) lives in a private field: set the one that makes the shown
    /// number the view's.
    /// </summary>
    private static void LoadPowerDisplay(PowerModel p, int want, List<string> rep)
    {
        if (p.DisplayAmount == want) return;
        int had = p.DisplayAmount, d = want - had;
        bool Try(Func<decimal> get, Action<decimal> set)
        {
            decimal old = get();
            foreach (var candidate in new[] { (decimal)want, old + d, old - d })
            {
                set(candidate);
                if (p.DisplayAmount == want) return true;
            }
            set(old);
            return false;
        }
        bool TryFields(object target, IEnumerable<FieldInfo> fields)
        {
            foreach (var f in fields)
            {
                if (f.IsInitOnly || f.IsLiteral) continue;
                if (f.FieldType == typeof(int) && Try(() => (int)f.GetValue(target)!, x => f.SetValue(target, (int)x))) return true;
                if (f.FieldType == typeof(decimal) && Try(() => (decimal)f.GetValue(target)!, x => f.SetValue(target, x))) return true;
            }
            return false;
        }
        bool ok = false;
        for (var type = p.GetType(); !ok && type != null && type != typeof(PowerModel); type = type.BaseType)
            ok = TryFields(p, type.GetFields(NonPublicInstance | BindingFlags.DeclaredOnly));
        if (!ok && typeof(PowerModel).GetField("_internalData", NonPublicInstance)?.GetValue(p) is { } data)
            ok = TryFields(data, data.GetType().GetFields(NonPublicInstance | BindingFlags.Public));
        if (!ok)
            foreach (var (_, dv) in p.DynamicVars)
                if (Try(() => dv.BaseValue, x => dv.BaseValue = x)) { ok = true; break; }
        if (!ok) rep.Add($"power {p.Id.Entry} shows {had}, the view {want}: no field sets it");
    }

    /// <summary>One intent as the view shows it: type, the move's own damage, hits, status cards.</summary>
    private static string IntentKey(AbstractIntent i)
    {
        string s = i.IntentType.ToString();
        if (i is AttackIntent a)
        {
            int damage = 0;
            try { damage = a.DamageCalc != null ? (int)a.DamageCalc() : 0; } catch { /* a move that cannot price itself yet */ }
            s += $":{damage}x{a.Repeats}";
        }
        if (i is StatusIntent status) s += $":c{status.CardCount}";
        return s;
    }

    private static string IntentKey(JsonElement i)
    {
        string s = Text(i, "type") ?? "";
        if (i.TryGetProperty("hits", out _)) s += $":{Number(i, "base_damage") ?? 0}x{Number(i, "hits") ?? 1}";
        if (Number(i, "card_count") is { } cards) s += $":c{cards}";
        return s;
    }

    /// <summary>The enemy's next move: the state of its move machine whose intents are the shown ones.</summary>
    private static void LoadMove(Creature cr, JsonElement e, long fillSeed, List<string> rep)
    {
        var monster = cr.Monster;
        if (monster == null) return;
        string want = string.Join("|", Items(e, "intents").Select(IntentKey));
        if (string.Join("|", monster.NextMove.Intents.Select(IntentKey)) == want) return;
        if (want == "Stun")
        {
            // A stun from a card or power: a move outside the monster's own states.
            cr.StunInternal(_ => Task.CompletedTask, null);
            return;
        }
        var machine = monster.MoveStateMachine;
        var candidates = machine?.States.Values.OfType<MoveState>()
            .Where(m => string.Join("|", m.Intents.Select(IntentKey)) == want).ToList();
        if (candidates == null || candidates.Count == 0)
        {
            string have = string.Join(", ", machine?.States.Values.OfType<MoveState>()
                .Select(m => $"{m.Id}=[{string.Join("|", m.Intents.Select(IntentKey))}]") ?? []);
            rep.Add($"move of {monster.Id.Entry}: no state shows [{want}] (it has {have})");
            return;
        }
        var move = candidates[0];
        if (candidates.Count > 1)
        {
            // Moves that look alike: which one it is is hidden, so the fill seed says.
            candidates.Sort((a, b) => string.CompareOrdinal(a.Id, b.Id));
            move = candidates[new Random(unchecked((int)(fillSeed * 40503 + (cr.CombatId ?? 0)))).Next(candidates.Count)];
            rep.Add($"move of {monster.Id.Entry}: {candidates.Count} states show [{want}], took {move.Id}");
        }
        // The rolled move is the log's last entry until it is performed
        // (MonsterMoveStateMachine.RollMove): replace it too, or a forecast
        // that reads the log (CannotRepeat, cooldowns) still sees the old roll.
        var log = machine!.StateLog;
        var old = monster.NextMove;
        monster.SetMoveImmediate(move, forceTransition: true);
        if (log.Count > 0 && ReferenceEquals(log[^1], old)) log[^1] = move;
        else log.Add(move);
    }

    private static void LoadOrbs(Player me, PlayerCombatState pcs, JsonElement orbs, List<string> rep)
    {
        var want = orbs.EnumerateArray().Select(o => Text(o, "type") ?? "").ToList();
        var have = pcs.OrbQueue.Orbs.Select(o => o.GetType().Name.Replace("Orb", "")).ToList();
        if (want.SequenceEqual(have)) return;
        foreach (var o in pcs.OrbQueue.Orbs.ToList()) pcs.OrbQueue.Remove(o);
        foreach (string type in want)
        {
            var canon = ModelDb.Orbs.FirstOrDefault(o => o.GetType().Name == type + "Orb");
            if (canon == null) { rep.Add($"orb {type} unknown"); continue; }
            var orb = canon.ToMutable();
            orb.Owner = me;
            if (pcs.OrbQueue.Orbs.Count >= pcs.OrbQueue.Capacity) pcs.OrbQueue.AddCapacity(1);
            pcs.OrbQueue.Insert(pcs.OrbQueue.Orbs.Count, orb);
        }
    }

    // ── piles ───────────────────────────────────────────────────────────────

    /// <summary>
    /// The four piles as shown. A shown card takes a combat card of its key
    /// (id, upgraded, enchantment) or is created; a card the view shows in no
    /// pile leaves the fight. The hand, the discard and the exhaust pile take
    /// the view's order. The draw pile keeps the positions the view shows as
    /// known and takes the rest in an order drawn from the fill seed.
    /// </summary>
    /// <summary>The pile cards of this load that the view shows Dampen holds upgrades of.</summary>
    private readonly List<(CardModel card, int levels)> _shownDampened = new();

    /// <summary>The pile cards of this load that the view marks as played this turn (GH #2176).</summary>
    private readonly List<CardModel> _shownPlayed = new();

    /// <summary>The one it marks as the turn's last Attack that is no copy.</summary>
    private CardModel? _shownLastAttack;

    private void LoadPiles(Player me, PlayerCombatState pcs, CombatState cs, JsonElement obs, long fillSeed, List<string> rep)
    {
        var piles = new (string name, CardPile pile)[]
        {
            ("hand", pcs.Hand), ("draw_pile", pcs.DrawPile), ("discard_pile", pcs.DiscardPile), ("exhaust_pile", pcs.ExhaustPile),
        };
        var pool = piles.SelectMany(p => p.pile.Cards).ToList();
        var want = new Dictionary<string, List<(CardModel card, JsonElement view)>>();
        _shownDampened.Clear();
        _shownPlayed.Clear();
        _shownLastAttack = null;
        static bool Marked(JsonElement view, string mark) =>
            view.TryGetProperty(mark, out var set) && set.ValueKind == JsonValueKind.True;
        foreach (var (name, _) in piles)
        {
            var list = new List<(CardModel, JsonElement)>();
            foreach (var view in Items(obs, name))
            {
                var key = CardKey(view);
                // A card Dampen took upgrades from (GH #2185) is the upgraded
                // card the fight came with, without them. It is made anew and
                // takes that card's place and its deck card.
                int dampened = Number(view, "dampened") ?? 0;
                var upgradedKey = (key.Item1, true, key.Item3);
                var before = dampened > 0 ? pool.FirstOrDefault(c => CardKey(c) == upgradedKey) : null;
                var card = dampened > 0 ? null : pool.FirstOrDefault(c => CardKey(c) == key);
                if (card != null) pool.Remove(card);
                else
                {
                    card = NewCombatCard(me, cs, view, rep);
                    if (card == null) continue;
                    if (before != null)
                    {
                        pool.Remove(before);
                        card.DeckVersion = before.DeckVersion;
                        before.Pile?.RemoveInternal(before, silent: true);
                        cs.RemoveCard(before);
                    }
                    else
                    {
                        // A deck card the view shows in a pile is no combat copy:
                        // link it to a deck card of its key that no combat card has.
                        var deckKey = dampened > 0 ? upgradedKey : key;
                        var linked = pcs.AllCards.Select(c => c.DeckVersion).Where(d => d != null).ToHashSet();
                        if (me.Deck.Cards.FirstOrDefault(d => CardKey(d) == deckKey && !linked.Contains(d)) is { } deckCard)
                            card.DeckVersion = deckCard;
                    }
                }
                if (dampened > 0) _shownDampened.Add((card, dampened));
                if (Marked(view, "played_this_turn")) _shownPlayed.Add(card);
                if (Marked(view, "last_attack_played_this_turn")) _shownLastAttack = card;
                list.Add((card, view));
            }
            want[name] = list;
        }
        foreach (var card in pool)
        {
            card.Pile?.RemoveInternal(card, silent: true);
            cs.RemoveCard(card);
        }

        // The draw pile, top first: the known top, the unknown middle in the
        // fill seed's order, the known bottom (the view lists it bottom first).
        int top = Items(obs, "draw_pile_top").Count, bottom = Items(obs, "draw_pile_bottom").Count;
        var draw = want["draw_pile"];
        if (top + bottom > draw.Count) { top = 0; bottom = 0; }
        var middle = draw.Skip(top).Take(draw.Count - top - bottom).ToList();
        var dice = new Random(unchecked((int)(fillSeed * 2654435761L)));
        for (int i = middle.Count - 1; i > 0; i--)
        {
            int j = dice.Next(i + 1);
            (middle[i], middle[j]) = (middle[j], middle[i]);
        }
        want["draw_pile"] = draw.Take(top).Concat(middle).Concat(draw.Skip(draw.Count - bottom)).ToList();

        foreach (var (name, pile) in piles)
        {
            var cards = want[name].Select(w => w.card).ToList();
            if (!pile.Cards.SequenceEqual(cards))
            {
                foreach (var c in cards) c.Pile?.RemoveInternal(c, silent: true);
                foreach (var c in pile.Cards.ToList()) pile.RemoveInternal(c, silent: true);
                foreach (var c in cards) pile.AddInternal(c, -1, silent: true);
            }
            // Silent adds skip CardPile.ContentsChanged, through which NetCombatCardDb ids new cards.
            foreach (var c in cards) MegaCrit.Sts2.Core.GameActions.Multiplayer.NetCombatCardDb.Instance.IdCardForTesting(c);
            foreach (var (card, view) in want[name]) LoadCardState(card, view, rep);
        }
        var drawn = want["draw_pile"].Select(w => w.card).ToList();
        KnownDrawOrder.SetKnown(
            pcs.DrawPile, drawn.Take(top), Enumerable.Reverse(drawn).Take(bottom));
    }

    private static CardModel? NewCombatCard(Player me, CombatState cs, JsonElement view, List<string> rep)
    {
        string entry = CardEntry(view);
        try
        {
            var card = cs.CreateCard(ModelDb.GetById<CardModel>(new ModelId("CARD", entry)), me);
            if (Upgraded(view) && card.MaxUpgradeLevel > 0) { card.UpgradeInternal(); card.FinalizeUpgradeInternal(); }
            if (Text(view, "enchantment_id") is { } ench)
                MegaCrit.Sts2.Core.Commands.CardCmd.Enchant(
                    ModelDb.GetById<EnchantmentModel>(new ModelId("ENCHANTMENT", ench)).ToMutable(),
                    card,
                    Number(view, "enchantment_amount") ?? 1);
            return card;
        }
        catch (Exception e)
        {
            rep.Add($"card {entry}: {e.GetBaseException().Message}");
            return null;
        }
    }

    /// <summary>What the view shows on a card beyond its key: its numbers, its affliction, its cost now.</summary>
    private static void LoadCardState(CardModel c, JsonElement view, List<string> rep)
    {
        LoadCardNumbers(c, view);
        string affliction = Text(view, "affliction_id") ?? "";
        int afflictionAmount = Number(view, "affliction_amount") ?? 0;
        if ((c.Affliction?.Id.Entry ?? "") != affliction || (affliction != "" && c.Affliction!.Amount != afflictionAmount))
        {
            if (c.Affliction != null) c.ClearAfflictionInternal();
            if (affliction != "")
            {
                try { c.AfflictInternal(ModelDb.GetById<AfflictionModel>(new ModelId("AFFLICTION", affliction)).ToMutable(), afflictionAmount); }
                catch (Exception e) { rep.Add($"affliction {affliction} on {c.Id.Entry}: {e.GetBaseException().Message}"); }
            }
        }
        if (Number(view, "star_cost") is { } starCost && !c.HasStarCostX && c.CurrentStarCost >= 0 && c.CurrentStarCost != starCost)
            c.SetStarCostThisTurn(starCost);
        LoadCost(c, view, rep);
    }

    /// <summary>The numbers a card carries: its variables (Kingly Punch's damage grows each draw) and its enchantment's amount (Momentum).</summary>
    private static void LoadCardNumbers(CardModel c, JsonElement view)
    {
        if (view.TryGetProperty("stats", out var stats) && stats.ValueKind == JsonValueKind.Object)
            foreach (var dv in c.DynamicVars.Values)
                if (stats.TryGetProperty(dv.Name.ToLowerInvariant(), out var shown)
                    && shown.ValueKind == JsonValueKind.Number && shown.GetDecimal() != dv.BaseValue)
                    dv.BaseValue = shown.GetDecimal();
        if (c.Enchantment is { } ench && Number(view, "enchantment_amount") is { } enchAmount && ench.Amount != enchAmount)
            ench.Amount = enchAmount;
    }

    /// <summary>
    /// The card's own cost. The view shows it four times: now
    /// (<c>base_cost</c>), after the card is played, after the turn ends, and
    /// after both. Four changes rebuild those four numbers, one per lifetime
    /// the game has: for the fight, until played, this turn, and this turn or
    /// until played. What powers add (<c>cost</c>) follows from the powers.
    /// </summary>
    private static void LoadCost(CardModel c, JsonElement view, List<string> rep)
    {
        var cost = c.EnergyCost;
        if (cost == null) return;
        if (cost.CostsX)
        {
            // An X card shows the X it was last played for.
            if (Number(view, "cost") is { } x && x >= 0 && cost.CapturedXValue != x) cost.CapturedXValue = x;
            return;
        }
        if (Number(view, "base_cost") is not { } now || now < 0) return;
        int own = cost.GetWithModifiers(CostModifiers.None);
        if (own < 0 || LocalModifiersField?.GetValue(cost) is not List<LocalCostModifier> changes) return;
        changes.Clear();
        if (Number(view, "stable_cost") is not { } stable)
        {
            // No change on the card: the shown cost is its own.
            if (own != now) cost.SetCustomBaseCost(now);
            return;
        }
        int afterTurn = Number(view, "persistent_cost") ?? stable, afterPlay = Number(view, "played_cost") ?? stable;
        cost.AddThisCombat(stable - own);
        cost.AddUntilPlayed(afterTurn - stable);
        cost.AddThisTurn(afterPlay - stable);
        cost.AddThisTurnOrUntilPlayed(now - afterTurn - afterPlay + stable);
        // A change of nothing is still a change the view shows, and nothing
        // shows how long it lasts: it gets the game's usual lifetime.
        if (changes.Count == 0)
            changes.Add(new LocalCostModifier(
                0, LocalCostType.Relative, LocalCostModifierExpiration.EndOfTurn | LocalCostModifierExpiration.WhenPlayed, false));
        if (cost.GetWithModifiers(CostModifiers.Local) != now)
            rep.Add($"cost of {c.Id.Entry}: {cost.GetWithModifiers(CostModifiers.Local)}, the view {now}");
    }
#endif
}
