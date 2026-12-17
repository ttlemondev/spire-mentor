using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Sts2Headless;

/// <summary>
/// Referee mode: what a client is allowed to see.
///
/// The host's decision payloads were built for parity work and carry hidden
/// state (the draw pile in draw order, RNG seed and counters, enemy AI
/// internals). This projects every reply onto an allow-list, so a field is
/// sent only because someone decided a player can see it:
///
/// * a field on <see cref="Allow"/> is kept;
/// * a field on <see cref="Deny"/> is dropped (known hidden state);
/// * anything else is dropped too and recorded in <see cref="Unclassified"/>,
///   which the tests require to stay empty. A new host field therefore fails
///   a test instead of leaking.
///
/// Paths use <c>.</c> for object members, <c>[]</c> for list elements and a
/// trailing <c>.*</c> for a map with open keys and scalar values. A leading
/// <c>combat.</c> (the combat state embedded in a mid-combat card selection)
/// follows the same rules as the top level.
/// </summary>
internal static class RefereeView
{
    /// <summary>
    /// The view contract's version (<c>spire-bench/PROTOCOL.md</c>, "The view
    /// contract"), major.minor. Minor: a field was added. Major: a field was
    /// removed, renamed, retyped or changed meaning. Below 1.0 the contract is
    /// a draft and any change may come between seasons. A change to the
    /// allow-list changes <c>spire-bench/view-schema/</c>, and the reviewer of
    /// that diff decides which number moves.
    /// </summary>
    public const string ViewVersion = "0.6";

    /// <summary>
    /// What the contract says about one allowed value: the JSON kinds it may
    /// have (<c>i</c> integer, <c>n</c> any number, <c>s</c> string,
    /// <c>b</c> boolean), the enum whose member names a string is one of, and
    /// whether it may be absent when the object that holds it is present.
    /// The view never carries a JSON null: an absent value is left out.
    /// </summary>
    private sealed record Field(string Kinds, string? Enum, bool Optional);

    // Allowed fields written without a type. The tests require none.
    // Declared before Allow: BuildAllow fills it.
    private static readonly SortedSet<string> Untyped = new();
    private static readonly Dictionary<string, Field> Allow = BuildAllow();
    private static readonly HashSet<string> Prefixes = BuildPrefixes(Allow.Keys);
    // For each object path, the members that are there whenever it is.
    private static readonly Dictionary<string, List<string>> Required = BuildRequired(Allow);

    private static readonly HashSet<string> Deny = new()
    {
        // RNG seed and per-stream counters.
        "rng",
        // Enemy AI internals: move log, forced next move, and the id of the
        // current move. The player sees intents, not move ids.
        "enemies[].ai", "enemies[].move_state",
        "dead_enemies[].ai", "dead_enemies[].move_state",
        "removed_enemies[].ai", "removed_enemies[].move_state",
        // Private monster fields the default payload discloses for state
        // reconstruction: which bot the Fabricator built last, the Knowledge
        // Demon's curse counter.
        "enemies[].fabricator_last_spawned", "enemies[].curse_of_knowledge_counter",
        "dead_enemies[].fabricator_last_spawned", "dead_enemies[].curse_of_knowledge_counter",
        "removed_enemies[].fabricator_last_spawned", "removed_enemies[].curse_of_knowledge_counter",
        // Position in the draw pile. The pile itself is sent sorted.
        "draw_pile[].index",
        // Duplicates of top-level fields inside the attached map.
        "map.type", "map.context",
    };

    private static readonly object Gate = new();
    private static readonly SortedSet<string> Unclassified = new();
    private static readonly SortedSet<string> Mistyped = new();
    private static readonly SortedSet<string> Missing = new();

    /// <summary>Fields the host emitted that are on neither list.</summary>
    public static string[] UnclassifiedFields()
    {
        lock (Gate) return Unclassified.ToArray();
    }

    /// <summary>
    /// Allowed fields the host sent with a JSON kind, or an enum word, the
    /// contract does not give them: "<path> (<what was sent>)". The value is
    /// still sent; the tests require this to stay empty.
    /// </summary>
    public static string[] MistypedFields()
    {
        lock (Gate) return Mistyped.ToArray();
    }

    /// <summary>
    /// Fields the contract says are always there that an observation lacked.
    /// </summary>
    public static string[] MissingFields()
    {
        lock (Gate) return Missing.ToArray();
    }

    /// <summary>Serialises a reply for a referee client.</summary>
    public static string Render(Dictionary<string, object?> data, JsonSerializerOptions options)
    {
        var node = JsonSerializer.SerializeToNode(data, options);
        return node is JsonObject reply ? Render(reply, options) : "{}";
    }

    /// <summary>The projection itself, on an already parsed reply.</summary>
    /// <param name="record">
    /// Whether this observation's legal actions become the list the next
    /// action is checked against. True for the host's own replies only.
    /// </param>
    public static string Render(JsonObject reply, JsonSerializerOptions options, bool record = true)
    {
        string? type = reply["type"]?.GetValue<string>();
        if (type == "decision")
        {
            var combatLegal = reply[CombatLegalKey] as JsonObject;
            reply.Remove(CombatLegalKey);
            var belt = reply[PotionBeltKey] as JsonObject;
            reply.Remove(PotionBeltKey);
            DropSoldCardType(reply);
            var projected = (JsonObject?)Project(reply, "") ?? new JsonObject();
            SortDrawPile(projected);
            DropHiddenIntents(projected);
            if (projected["combat"] is JsonObject combat)
            {
                SortDrawPile(combat);
                DropHiddenIntents(combat);
            }
            var legal = LegalActions(projected, combatLegal);
            AddPotionBelt(legal, belt);
            if (record) lock (Gate) _lastLegal = (JsonArray)legal.DeepClone();
            projected["legal_actions"] = legal;
            if (DecisionFields.TryGetValue(projected["decision"]?.GetValue<string>() ?? "", out var always))
            {
                foreach (var name in always)
                    if (!projected.ContainsKey(name))
                        lock (Gate) Missing.Add($"{projected["decision"]}: {name}");
            }
            return projected.ToJsonString(options);
        }
        if (type == "error")
        {
            // A fixed code only. The host's free-text message can quote game
            // internals; it stays on the operator's side (stderr).
            string code = reply["code"]?.GetValue<string>() ?? "rejected";
            Console.Error.WriteLine($"[REFEREE] error {code}: {reply["message"]}");
            return new JsonObject { ["type"] = "error", ["code"] = code }.ToJsonString(options);
        }
        // ready, quit_result, referee_* diagnostics: no game state.
        return reply.ToJsonString(options);
    }

    /// <summary>
    /// Key under which Program hands over the host's combat legality (card
    /// playability and potion usability are game rules, not view fields).
    /// </summary>
    public const string CombatLegalKey = "__combat_legal";

    /// <summary>
    /// Key under which Program hands over the potion belt outside combat
    /// (RunSimulator.PotionBelt: which held potions the popup lets the player
    /// drink or discard).
    /// </summary>
    public const string PotionBeltKey = "__potion_belt";

    /// <summary>
    /// GH #1282: the out-of-combat screens on which the top bar's potion belt
    /// is clickable and the host can apply a drink or discard. Not the card
    /// selection overlays (card_select, card_reward, bundle_select), whose
    /// game task waits on the pick; potion_swap has its own discard.
    /// </summary>
    public static readonly HashSet<string> PotionScreens = new()
    {
        "map_select", "event_choice", "rest_site", "shop", "rewards",
    };

    // Out-of-combat use_potion / discard_potion, appended after the screen's
    // own actions. The host decides usability; the view only lists it.
    private static void AddPotionBelt(JsonArray legal, JsonObject? belt)
    {
        if (belt?["slots"] is not JsonArray slots) return;
        foreach (var flag in new[] { ("usable", "use_potion"), ("discardable", "discard_potion") })
        {
            foreach (var slot in slots.OfType<JsonObject>())
            {
                if (slot[flag.Item1]?.GetValue<bool>() != true) continue;
                legal.Add(new JsonObject
                {
                    ["action"] = flag.Item2,
                    ["args"] = new JsonObject { ["potion_index"] = slot["potion_index"]!.GetValue<int>() },
                });
            }
        }
    }

    private static JsonArray? _lastLegal;

    /// <summary>
    /// Whether an action is one of the legal actions of the last observation.
    /// The host is never asked to apply anything else.
    /// </summary>
    public static bool IsLegal(string action, JsonObject? args)
    {
        JsonArray? legal;
        lock (Gate) legal = _lastLegal;
        if (legal == null) return false;
        var given = Canonical(args);
        foreach (var entry in legal)
        {
            if (entry is not JsonObject candidate) continue;
            if (candidate["action"]?.GetValue<string>() != action) continue;
            if (candidate["choose"] is JsonObject choose)
            {
                if (MatchesChoice(given, choose)) return true;
                continue;
            }
            var wanted = Canonical(candidate["args"] as JsonObject);
            if (wanted.Count == given.Count && wanted.All(kv => given.TryGetValue(kv.Key, out var v) && v == kv.Value))
                return true;
        }
        return false;
    }

    private static Dictionary<string, string> Canonical(JsonObject? args)
    {
        var canonical = new Dictionary<string, string>();
        if (args == null) return canonical;
        foreach (var (name, value) in args)
            if (value != null) canonical[name] = value.ToJsonString();
        return canonical;
    }

    // select_cards: `indices` is a comma-separated list of distinct offered
    // indices, between min and max of them.
    private static bool MatchesChoice(Dictionary<string, string> given, JsonObject choose)
    {
        if (given.Count != 1 || !given.TryGetValue("indices", out var raw)) return false;
        string text = raw.Trim('"');
        var offered = (choose["from"] as JsonArray ?? new JsonArray()).Select(n => n!.GetValue<int>()).ToHashSet();
        var picked = new HashSet<int>();
        foreach (var part in text.Split(',', StringSplitOptions.RemoveEmptyEntries))
        {
            if (!int.TryParse(part.Trim(), out int index) || !offered.Contains(index) || !picked.Add(index))
                return false;
        }
        int min = choose["min"]!.GetValue<int>(), max = choose["max"]!.GetValue<int>();
        return picked.Count >= min && picked.Count <= max;
    }

    /// <summary>
    /// Every action the client may send for this observation, in the exact
    /// shape it sends it. Built from the view (plus the host's combat
    /// legality), so it cannot say more than the view does.
    /// </summary>
    private static JsonArray LegalActions(JsonObject view, JsonObject? combatLegal)
    {
        var legal = new JsonArray();
        void Add(string action, params (string Name, JsonNode? Value)[] args)
        {
            var entry = new JsonObject { ["action"] = action };
            if (args.Length > 0)
            {
                var bag = new JsonObject();
                foreach (var (name, value) in args) bag[name] = value;
                entry["args"] = bag;
            }
            legal.Add(entry);
        }
        IEnumerable<JsonObject> Items(string name) =>
            (view[name] as JsonArray ?? new JsonArray()).OfType<JsonObject>();
        static int Int(JsonNode? node, int fallback = 0) =>
            node is JsonValue v && v.TryGetValue<int>(out int i) ? i : fallback;
        static bool Flag(JsonNode? node, bool fallback) =>
            node is JsonValue v && v.TryGetValue<bool>(out bool b) ? b : fallback;
        int gold = Int(view["player"]?["gold"]);

        switch (view["decision"]?.GetValue<string>())
        {
            case "map_select":
                foreach (var choice in Items("choices"))
                    Add("select_map_node", ("col", Int(choice["col"])), ("row", Int(choice["row"])));
                break;

            case "combat_play":
            {
                var potionTargets = ((view["player"]?["potions"]) as JsonArray ?? new JsonArray())
                    .OfType<JsonObject>()
                    .ToDictionary(p => Int(p["index"]), p => p["target_type"]?.GetValue<string>());
                foreach (var entry in (combatLegal?["actions"] as JsonArray ?? new JsonArray()).OfType<JsonObject>())
                {
                    switch (entry["action"]?.GetValue<string>())
                    {
                        case "play_card" when entry["target_index"] is null:
                            Add("play_card", ("card_index", Int(entry["card_index"])));
                            break;
                        case "play_card":
                            Add("play_card", ("card_index", Int(entry["card_index"])),
                                ("target_index", Int(entry["target_index"])));
                            break;
                        case "end_turn":
                            Add("end_turn");
                            break;
                        // LegalActions fans an AnyEnemy potion out per living
                        // enemy itself (GH #1604), as it does a targeted card.
                        case "use_potion" when entry["target_index"] is null:
                            Add("use_potion", ("potion_index", Int(entry["potion_index"])));
                            break;
                        case "use_potion":
                            Add("use_potion", ("potion_index", Int(entry["potion_index"])),
                                ("target_index", Int(entry["target_index"])));
                            break;
                    }
                }
                foreach (int slot in potionTargets.Keys.OrderBy(k => k))
                    Add("discard_potion", ("potion_index", slot));
                break;
            }

            case "event_choice":
                foreach (var option in Items("options").Where(o => !Flag(o["is_locked"], false)))
                    Add("choose_option", ("option_index", Int(option["index"])));
                if (legal.Count == 0) Add("leave_room");
                break;

            case "rest_site":
                foreach (var option in Items("options").Where(o => Flag(o["is_enabled"], true)))
                    Add("choose_option", ("option_index", Int(option["index"])));
                if (Flag(view["can_leave"], false) || legal.Count == 0) Add("leave_room");
                break;

            case "card_reward":
                foreach (var card in Items("cards"))
                    Add("select_card_reward", ("card_index", Int(card["index"])));
                foreach (var alternative in Items("alternatives"))
                    Add("card_reward_alternative", ("alternative_index", Int(alternative["index"])));
                if (Flag(view["can_skip"], false) || legal.Count == 0) Add("skip_card_reward");
                break;

            case "bundle_select":
                foreach (var bundle in Items("bundles"))
                    Add("select_bundle", ("bundle_index", Int(bundle["index"])));
                break;

            case "card_select":
            {
                var offered = new JsonArray();
                foreach (var card in Items("cards")) offered.Add(Int(card["index"]));
                int min = Int(view["min_select"]), max = Math.Min(Int(view["max_select"]), offered.Count);
                if (offered.Count > 0 && max >= 1)
                {
                    legal.Add(new JsonObject
                    {
                        ["action"] = "select_cards",
                        ["choose"] = new JsonObject { ["from"] = offered, ["min"] = Math.Max(1, Math.Min(min, max)), ["max"] = max },
                    });
                }
                if (Flag(view["cancelable"], false) || min == 0 || legal.Count == 0) Add("skip_select");
                break;
            }

            case "shop":
                foreach (var card in Items("cards").Where(c => Flag(c["is_stocked"], false) && Int(c["cost"], int.MaxValue) <= gold))
                    Add("buy_card", ("card_index", Int(card["index"])));
                foreach (var relic in Items("relics").Where(r => Flag(r["is_stocked"], false) && Int(r["cost"], int.MaxValue) <= gold))
                    Add("buy_relic", ("relic_index", Int(relic["index"])));
                foreach (var potion in Items("potions").Where(p => Flag(p["is_stocked"], false) && Int(p["cost"], int.MaxValue) <= gold))
                    Add("buy_potion", ("potion_index", Int(potion["index"])));
                if (view["card_removal_cost"] is JsonValue && Int(view["card_removal_cost"], int.MaxValue) <= gold)
                    Add("remove_card");
                Add("leave_room");
                break;

            case "rewards":
                // GH #1282: each reward is taken or skipped on its own, in any
                // order; proceed leaves whatever is still on the screen.
                foreach (var reward in Items("rewards"))
                    Add("take_reward", ("reward_index", Int(reward["index"])));
                // A set built WithSkippingDisallowed (NeowsBones) is taken
                // whole: no skip, no proceed (GH #1641).
                if (!Flag(view["can_skip"], true)) break;
                foreach (var reward in Items("rewards"))
                    Add("skip_reward", ("reward_index", Int(reward["index"])));
                Add("proceed");
                break;

            case "potion_swap":
                Add("potion_swap");
                foreach (var option in Items("options").Where(o => o["discard_slot"] is JsonValue))
                    Add("potion_swap", ("discard_slot", Int(option["discard_slot"])));
                break;

            case "crystal_sphere":
                // Only fogged cells take a click; either tool costs one divination.
                foreach (var cell in Items("cells").Where(c => Flag(c["hidden"], false)))
                {
                    foreach (var tool in new[] { "big", "small" })
                        Add("crystal_sphere_click", ("x", Int(cell["x"])), ("y", Int(cell["y"])), ("tool", tool));
                }
                break;

            case "game_over":
                break;

            default:
                Add("proceed");
                break;
        }
        return legal;
    }

    private static string Normalise(string path) =>
        path.StartsWith("combat.", StringComparison.Ordinal) ? Normalise(path["combat.".Length..]) : path;

    private static JsonNode? Project(JsonNode? node, string path)
    {
        string key = Normalise(path);
        if (Deny.Contains(key)) return null;

        switch (node)
        {
            case JsonObject obj:
            {
                // A map with open keys: scalar values of one declared type
                // ("stats.*"), object values with declared members
                // ("title_vars.*.model"), or both.
                bool open = Allow.ContainsKey(key + ".*") || Prefixes.Contains(key + ".*");
                if (path.Length > 0 && !open && !Prefixes.Contains(key))
                    return Unknown(path);
                var kept = new JsonObject();
                foreach (var (name, value) in obj)
                {
                    string child = path.Length == 0 ? name : path + "." + name;
                    if (open)
                    {
                        if (value is null) continue;
                        var entry = Project(value, path + ".*");
                        if (entry != null) kept[name] = entry;
                        continue;
                    }
                    if (value is null)
                    {
                        string childKey = Normalise(child);
                        if (Deny.Contains(childKey)) continue;
                        if (!Allow.ContainsKey(childKey) && !Prefixes.Contains(childKey)) Unknown(child);
                        continue;
                    }
                    var projected = Project(value, child);
                    if (projected != null) kept[name] = projected;
                }
                if (Required.TryGetValue(key, out var required))
                {
                    foreach (var name in required)
                        if (!kept.ContainsKey(name)) lock (Gate) Missing.Add(key + "." + name);
                }
                return kept;
            }
            case JsonArray array:
            {
                string element = path + "[]";
                string elementKey = Normalise(element);
                if (!Allow.ContainsKey(elementKey) && !Prefixes.Contains(elementKey))
                    return Unknown(path);
                var kept = new JsonArray();
                foreach (var item in array)
                {
                    var projected = item is null ? null : Project(item, element);
                    if (projected != null) kept.Add(projected);
                }
                return kept;
            }
            case JsonValue value:
                if (!Allow.TryGetValue(key, out var field)) return Unknown(path);
                if (Mismatch(value, field) is { } sent) lock (Gate) Mistyped.Add($"{key} ({sent})");
                return value.DeepClone();
            default:
                return null;
        }
    }

    /// <summary>What was sent, when it is not what the contract allows.</summary>
    private static string? Mismatch(JsonValue value, Field field)
    {
        switch (value.GetValueKind())
        {
            case JsonValueKind.True or JsonValueKind.False:
                return field.Kinds.Contains('b') ? null : "boolean";
            case JsonValueKind.Number:
                if (field.Kinds.Contains('n')) return null;
                bool whole = value.TryGetValue<long>(out _)
                    || (value.TryGetValue<JsonElement>(out var number) && number.TryGetInt64(out _));
                if (!whole) return "number";
                return field.Kinds.Contains('i') ? null : "integer";
            case JsonValueKind.String:
                if (!field.Kinds.Contains('s')) return "string";
                // The word itself stays out of the report: paths only.
                return field.Enum == null || Array.IndexOf(Enums[field.Enum], value.GetValue<string>()) >= 0
                    ? null : "not a " + field.Enum;
            default:
                return value.GetValueKind().ToString();
        }
    }

    /// <summary>
    /// The top-level fields an observation of each decision always has.
    /// Everything else at the top level is there when the screen shows it
    /// (an orb row only for a character with orbs, a description only for an
    /// event page that has one).
    /// </summary>
    private static readonly SortedDictionary<string, string[]> DecisionFields = BuildDecisionFields();

    private static SortedDictionary<string, string[]> BuildDecisionFields()
    {
        var fields = new SortedDictionary<string, string[]>(StringComparer.Ordinal);
        // A decision in a run: where the player is, what they hold, the act map.
        const string run = "type decision legal_actions context player map ";
        void Add(string decision, string names, string common = run) =>
            fields[decision] = (common + names).Split(' ', StringSplitOptions.RemoveEmptyEntries);
        Add("map_select", "act act_name act_id floor choices");
        Add("combat_play", "round energy max_energy hand draw_pile discard_pile exhaust_pile "
                           + "draw_pile_count discard_pile_count exhaust_pile_count enemies");
        Add("card_reward", "cards can_skip");
        Add("card_select", "cards min_select max_select cancelable");
        Add("bundle_select", "bundles");
        Add("event_choice", "event_name event_id options");
        Add("rest_site", "options can_leave");
        Add("shop", "cards relics potions");
        Add("rewards", "rewards");
        Add("potion_swap", "potion options");
        Add("crystal_sphere", "divinations_left divinations_total grid cells");
        // The outcome only.
        Add("game_over", "victory act floor", "type decision legal_actions ");
        return fields;
    }

    /// <summary>
    /// The enums a string field is one of. A game enum lists the build's own
    /// members, by name; the rest are the host's words.
    /// </summary>
    private static readonly SortedDictionary<string, string[]> Enums = BuildEnums();

    private static SortedDictionary<string, string[]> BuildEnums()
    {
        var enums = new SortedDictionary<string, string[]>(StringComparer.Ordinal);
        void Game<T>() where T : struct, Enum => enums[typeof(T).Name] = Enum.GetNames<T>();
        void Host(string name, string members) =>
            enums[name] = members.Split(' ', StringSplitOptions.RemoveEmptyEntries);
        Game<MegaCrit.Sts2.Core.Entities.Cards.CardType>();
        Game<MegaCrit.Sts2.Core.Entities.Cards.CardRarity>();
        Game<MegaCrit.Sts2.Core.Entities.Cards.TargetType>();
        Game<MegaCrit.Sts2.Core.Entities.Potions.PotionRarity>();
        Game<MegaCrit.Sts2.Core.MonsterMoves.Intents.IntentType>();
        Game<MegaCrit.Sts2.Core.Map.MapPointType>();
#if GAME_V0113
        Game<MegaCrit.Sts2.Core.Entities.FoolArrows.ArrowStatus>();
        Host("Melody", FoolView.MelodyWords);
#endif
        Host("Decision", "map_select combat_play card_reward card_select bundle_select event_choice rest_site "
                         + "shop rewards potion_swap crystal_sphere game_over");
        Host("RewardType", "gold relic potion card special_card card_removal other");
        Host("RelicStatus", "normal active disabled");
        return enums;
    }

    /// <summary>
    /// The contract in machine-readable form: every allowed path with its
    /// type, the enums, and the hidden paths. <c>spire-bench/view-schema/</c>
    /// holds one per game build, and a test fails when this differs from the
    /// checked-in file, so a change to the view is always a visible diff.
    /// </summary>
    public static JsonObject Schema(string gameVersion)
    {
        static string Kind(char k) => k switch { 'i' => "integer", 'n' => "number", 'b' => "boolean", _ => "string" };
        var fields = new JsonObject();
        var paths = new SortedSet<string>(Allow.Keys.Concat(Prefixes), StringComparer.Ordinal);
        foreach (var path in paths)
        {
            // A field the view removes is no field of the view, even where
            // its parent's shared card or enemy fields name it.
            if (Deny.Contains(path)) continue;
            var entry = new JsonObject();
            if (Allow.TryGetValue(path, out var field))
            {
                var kinds = field.Kinds.Select(Kind).ToArray();
                entry["type"] = kinds.Length == 1 ? kinds[0] : new JsonArray(kinds.Select(k => (JsonNode)k).ToArray());
                if (field.Enum != null) entry["enum"] = field.Enum;
                if (field.Optional) entry["optional"] = true;
            }
            // A container. One path can be both a scalar and a container
            // ("title_vars.*": a number, or an object naming a model).
            bool list = Prefixes.Contains(path + "[]") || Allow.ContainsKey(path + "[]");
            bool map = Prefixes.Contains(path + ".*") || Allow.ContainsKey(path + ".*");
            if (Prefixes.Contains(path))
            {
                string container = list ? "array" : map ? "map" : "object";
                if (entry["type"] is JsonNode scalar)
                    entry["type"] = new JsonArray(scalar is JsonArray many
                        ? many.Select(k => (JsonNode)k!.GetValue<string>()).Append(container).ToArray()
                        : new JsonNode[] { scalar.GetValue<string>(), container });
                else
                    entry["type"] = container;
            }
            fields[path] = entry;
        }
        var decisions = new JsonObject();
        foreach (var (name, always) in DecisionFields)
            decisions[name] = new JsonObject { ["always"] = new JsonArray(always.Select(f => (JsonNode)f).ToArray()) };
        var enums = new JsonObject();
        foreach (var (name, members) in Enums)
            enums[name] = new JsonArray(members.Select(m => (JsonNode)m).ToArray());
        return new JsonObject
        {
            ["view_version"] = ViewVersion,
            ["game_version"] = gameVersion,
            ["fields"] = fields,
            ["enums"] = enums,
            ["decisions"] = decisions,
            // Not a field of the allow-list: built from the view, in every observation.
            ["legal_actions"] = "array of {action, args} or {action, choose: {from, min, max}}",
            ["hidden"] = new JsonArray(Deny.OrderBy(d => d, StringComparer.Ordinal).Select(d => (JsonNode)d).ToArray()),
        };
    }

    private static JsonNode? Unknown(string path)
    {
        lock (Gate) Unclassified.Add(path);
        return null;
    }

    /// <summary>
    /// The draw pile is public as a set and secret as a sequence: send it in
    /// an order that depends only on its contents.
    /// </summary>
    /// <summary>
    /// A <c>HiddenIntent</c> draws nothing: no sprite, no number, no tooltip
    /// (decomp HiddenIntent: SpritePath null, HasIntentTip false). On screen
    /// it looks like a move with no intents, so it is sent like one. On
    /// v0.111.0 and v0.113 only the Architect (the victory event, no combat
    /// decision) and test monsters use it.
    /// </summary>
    private static void DropHiddenIntents(JsonObject state)
    {
        foreach (string list in new[] { "enemies", "dead_enemies", "removed_enemies" })
        {
            if (state[list] is not JsonArray enemies) continue;
            foreach (var enemy in enemies.OfType<JsonObject>())
            {
                if (enemy["intents"] is not JsonArray intents) continue;
                var hidden = intents
                    .Where(i => i is JsonObject o && o["type"]?.GetValue<string>() == "Hidden")
                    .ToList();
                foreach (var i in hidden) intents.Remove(i);
                if (intents.Count == 0) enemy.Remove("intents");
            }
        }
    }

    /// <summary>
    /// A shop slot whose card was bought has no card: the host writes "?"
    /// for its id, name and type. "?" is not a card type, so the view leaves
    /// the type out; <c>is_stocked</c> says the slot is empty.
    /// </summary>
    private static void DropSoldCardType(JsonObject reply)
    {
        if (reply["cards"] is not JsonArray cards) return;
        foreach (var card in cards.OfType<JsonObject>())
            if (card["type"] is JsonValue type && type.TryGetValue<string>(out var word) && word == "?")
                card.Remove("type");
    }

    private static void SortDrawPile(JsonObject state)
    {
        if (state["draw_pile"] is not JsonArray pile) return;
        // Known positions (GH #1710) are sent where the player believes they
        // are: draw_pile_top's cards first, draw_pile_bottom's last, the
        // unknown middle sorted. The known cards are found in the pile by
        // content, not position: after a random insert (GH #1797) they need
        // not sit physically at the ends, and their indices are rewritten to
        // the believed places, so the view never tells where the insert went.
        var cards = pile.Select(card => card?.ToJsonString() ?? "").ToList();
        var topCards = KnownCards(state["draw_pile_top"] as JsonArray);
        var bottomCards = KnownCards(state["draw_pile_bottom"] as JsonArray);
        var rest = new List<string>(cards);
        bool TakeAll(List<string> known) => known.All(rest.Remove);
        if (!TakeAll(topCards) || !TakeAll(bottomCards))
        {
            rest = cards;
            topCards = new List<string>();
            bottomCards = new List<string>();
            state.Remove("draw_pile_top");
            state.Remove("draw_pile_bottom");
        }
        var bottomUp = Enumerable.Reverse(bottomCards);
        var sorted = topCards.Concat(rest.OrderBy(x => x, StringComparer.Ordinal)).Concat(bottomUp).ToList();
        var replacement = new JsonArray();
        foreach (var card in sorted) replacement.Add(JsonNode.Parse(card));
        state["draw_pile"] = replacement;
        Reindex(state["draw_pile_top"] as JsonArray, i => i);
        Reindex(state["draw_pile_bottom"] as JsonArray, i => sorted.Count - 1 - i);
    }

    /// <summary>A known-end list's cards as the pile holds them (no index).</summary>
    private static List<string> KnownCards(JsonArray? known)
    {
        var list = new List<string>();
        foreach (var card in known ?? new JsonArray())
        {
            if (card?.DeepClone() is not JsonObject c) continue;
            c.Remove("index");
            list.Add(c.ToJsonString());
        }
        return list;
    }

    private static void Reindex(JsonArray? known, Func<int, int> place)
    {
        if (known == null) return;
        for (var i = 0; i < known.Count; i++)
            if (known[i] is JsonObject c) c["index"] = place(i);
    }

    public static string[] UntypedFields() => Untyped.ToArray();

    /// <summary>
    /// The allow-list. Each entry is <c>name:type</c>: the type is one or
    /// more of <c>i</c> (integer), <c>n</c> (any number), <c>s</c> (string),
    /// <c>b</c> (boolean) joined by <c>|</c>, or the name of an enum in
    /// <see cref="Enums"/> (a string that is one of its members). A trailing
    /// <c>?</c> marks a value that may be absent while its parent is there.
    /// </summary>
    private static Dictionary<string, Field> BuildAllow()
    {
        var allow = new Dictionary<string, Field>();
        void Add(string prefix, string fields)
        {
            foreach (var token in fields.Split(' ', StringSplitOptions.RemoveEmptyEntries))
            {
                int colon = token.IndexOf(':');
                string name = colon < 0 ? token : token[..colon];
                string path = prefix.Length == 0 ? name : prefix + "." + name;
                if (colon < 0)
                {
                    Untyped.Add(path);
                    allow[path] = new Field("insb", null, true);
                    continue;
                }
                string type = token[(colon + 1)..];
                bool optional = type.EndsWith('?');
                if (optional) type = type[..^1];
                allow[path] = char.IsUpper(type[0])
                    ? new Field("s", type, optional)
                    : new Field(type.Replace("|", ""), null, optional);
            }
        }

        // Everything printed on a card, in any pile or offer. The offers
        // differ in what they print, so only the card's identity is always
        // there. cost is -1 for an X cost and for a card with none. A shop
        // slot whose card was bought has no type (DropSoldCardType).
        const string card =
            "id:s name:s type:CardType? rarity:CardRarity? cost:i base_cost:i? card_cost:i? star_cost:i? " +
            "description:s keywords[]:s upgraded:b? index:i? can_play:b? target_type:TargetType? " +
            "affliction:s? affliction_id:s? affliction_amount:i? will_retain:b? " +
            "enchantment:s? enchantment_id:s? enchantment_amount:i? base_replay_count:i? " +
            "persistent_cost:i? persistent_star_cost:i? played_cost:i? stable_cost:i? sly_this_turn:b? dampened:i? played_this_turn:b? last_attack_played_this_turn:b? " +
            "tinker_time_rider:s? is_stocked:b? on_sale:b? stats.*:n " +
            "after_upgrade.cost:i after_upgrade.description:s after_upgrade.stats.*:n " +
            "after_upgrade.added_keywords[]:s after_upgrade.removed_keywords[]:s";
        foreach (var pile in new[]
                 {
                     "hand[]", "draw_pile[]", "discard_pile[]", "exhaust_pile[]", "play_pile[]",
                     // Known positions (GH #1710): top first, bottom first.
                     "draw_pile_top[]", "draw_pile_bottom[]",
                     "cards[]", "player.deck[]", "bundles[].cards[]",
                 })
            Add(pile, card);

        const string power = "id:s name:s amount:i display_amount:i description:s? vars.*:n";
        // Which live enemy applied it, and Dampen's casters (GH #2185).
        const string source = " applied_by:i? casters[]:i";
        Add("player_powers[]", power + source);
        Add("enemies[].powers[]", power + source);
        Add("dead_enemies[].powers[]", power);

        // Top level: which of these an observation has depends on its
        // decision (DecisionFields), so each is optional here.
        Add("", "type:s decision:Decision");
        Add("", "act:i? act_name:s? act_id:s? ascension:i? floor:i? victory:b? abandoned:b? round:i? encounter_id:s? " +
                "energy:i? max_energy:i? stars:i? " +
                "orb_slots:i? draw_pile_count:i? discard_pile_count:i? exhaust_pile_count:i? " +
                "can_leave:b? can_skip:b? cancelable:b? from_event:b? gold_earned:i? card_removal_cost:i? " +
                "min_select:i? max_select:i? prompt_key:s? source:s? source_model:s? enchantment_amount:i? " +
                "description:s? event_name:s? event_id:s? potion:s?");
        Add("context", "act:i act_name:s act_id:s ascension:i floor:i total_floor:i room_type:s boss.id:s boss.name:s");
        Add("player", "name:s character:s hp:i max_hp:i block:i gold:i deck_size:i potion_slots:i cards_played_this_turn[]:i");
        // Combat history a player watched happen (GH #1712, the mod's #989 keys).
        Add("player", "bound_card_played_this_turn:b? hp_lost_this_turn:b? unblocked_hits_this_combat:i?"
            + " cards_exhausted_this_combat:i? cards_exhausted_this_turn:i? card_block_gains_this_turn:i?"
            + " extra_turns_taken_this_combat:i? cards_drawn_this_combat:i? cards_generated_this_combat:i?"
            + " discards_this_turn:i? card_plays_finished_this_combat:i?");
        // The rest of what a card reads from the fight's history, each left
        // out when zero (GH #2176).
        Add("player", "osty_attacks_this_turn:i? stars_gained_this_turn:i? doom_applied_this_turn:b?"
            + " lightning_channeled_this_combat:i? energy_spent_this_turn:i?");
        Add("player.powered_hits_this_turn[]", "enemy:i hits:i");
        // The same, by combat_id, a creature the hit took off the board included.
        Add("player.powered_hits_by_combat_id[]", "combat_id:i hits:i");
        Add("player.potions[]", "entry:s name:s description:s index:i slot:i target_type:TargetType vars.*:n");
        Add("player.relics[]", "id:s name:s description:s counter:i? is_wax:b is_melted:b status:RelicStatus vars.*:n");
        Add("enemies[]", "id:s name:s index:i combat_id:i slot:i? hp:i max_hp:i block:i intends_attack:b");
        // The card a thief holds, shown on it in the game (GH #1693).
        Add("enemies[].stolen_cards[]", "id:s upgraded:b");
        const string intent = "type:IntentType damage:i? hits:i? base_damage:i? card_count:i?";
        Add("enemies[].intents[]", intent);
        Add("dead_enemies[]", "id:s name:s combat_id:i slot:i? hp:i max_hp:i block:i is_dead:b");
        Add("dead_enemies[].intents[]", intent);
        // Enemies a player watched die and leave the board (GH #1716).
        Add("removed_enemies[]", "id:s name:s combat_id:i slot:i? hp:i max_hp:i block:i is_dead:b");
        Add("removed_enemies[].intents[]", intent);
        Add("removed_enemies[].powers[]", power);
#if GAME_V0113
        // The Fool's arrows (GH #2177): the slots in the order the player got
        // them, and on an enemy the slots whose arrows are stuck in it, the
        // one that comes out first at the front.
        Add("arrows[]", "index:i status:ArrowStatus");
        Add("enemies[]", "arrows[]:i");
        // This turn's plays of a melody card, each by its notes.
        Add("player", "melody_plays_this_turn[]:Melody");
#endif
        Add("orbs[]", "name:s type:s index:i passive:i evoke:i");
        Add("osty", "name:s alive:b hp:i max_hp:i block:i");
        Add("choices[]", "col:i row:i type:MapPointType");
        // Event options, rest-site options and potion-swap options share the list.
        Add("options[]", "index:i title:s? name:s? option_id:s? text_key:s? description:s? is_locked:b? " +
                         "is_enabled:b? will_kill_player:b? discard_slot:i? label:s? vars.*:n");
        // What an event option's title and description substitute, as data
        // (TextVars): a number or flag as it is, a model or enum by id.
        foreach (var vars in new[] { "options[].title_vars", "options[].description_vars" })
        {
            Add(vars, "*:n|b");
            Add(vars + ".*", "model:s? enum:s? value:s? text:s? unresolved:b?");
        }
        Add("bundles[]", "index:i");
        Add("relics[]", "id:s name:s description:s index:i cost:i is_stocked:b vars.*:n");
        Add("potions[]", "id:s name:s description:s index:i cost:i is_stocked:b vars.*:n");
        // The reward screen (GH #1282): what each reward button shows.
        Add("rewards[]", "index:i type:RewardType amount:i? id:s? name:s? description:s? extra:b?");
        // A card reward's extra buttons (GH #1296, #1315): Reroll, Sacrifice.
        Add("alternatives[]", "index:i id:s name:s");

        // The act map as the map screen shows it (attached to every decision).
        // quests: the quest icon on a node (Fur Coat's marked fights, NNormalMapPoint._questIcon).
        Add("map.rows[][]", "col:i row:i type:MapPointType visited:b current:b quests[]:s");
        Add("map.rows[][].children[]", "col:i row:i");
        Add("map.boss", "col:i row:i type:MapPointType id:s? name:s?");
        // The game shows the second boss from act entry (top bar and map,
        // NTopBarBossIcon.RefreshBossIcon / NBossMapPoint._Ready; GH #1662).
        Add("map.second_boss", "col:i row:i type:MapPointType id:s? name:s?");
        Add("map.current_coord", "col:i row:i");

        // The Crystal Sphere grid. The host fills `item` only for cleared cells.
        Add("", "divinations_left:i? divinations_total:i?");
        Add("grid", "width:i height:i");
        Add("cells[]", "x:i y:i hidden:b");
        Add("cells[].item", "kind:s part_x:i part_y:i width:i height:i");

        // A mid-combat card selection embeds the combat state.
        Add("combat", "type:s decision:Decision");
        return allow;
    }

    private static Dictionary<string, List<string>> BuildRequired(Dictionary<string, Field> allow)
    {
        var required = new Dictionary<string, List<string>>();
        foreach (var (path, field) in allow)
        {
            // A member of an object: "enemies[].hp", not a list element
            // ("keywords[]"), a map value ("stats.*") or a top-level field,
            // which depends on the decision.
            int dot = path.LastIndexOf('.');
            if (field.Optional || dot < 0 || path.EndsWith("[]") || path.EndsWith(".*")) continue;
            string parent = path[..dot], name = path[(dot + 1)..];
            if (!required.TryGetValue(parent, out var names)) required[parent] = names = new List<string>();
            names.Add(name);
        }
        return required;
    }

    private static HashSet<string> BuildPrefixes(IEnumerable<string> allow)
    {
        var prefixes = new HashSet<string>();
        foreach (var pattern in allow)
        {
            for (int i = 0; i < pattern.Length; i++)
            {
                if (pattern[i] == '.') prefixes.Add(pattern[..i]);
                else if (pattern[i] == '[' ) { prefixes.Add(pattern[..i]); prefixes.Add(pattern[..(i + 2)]); }
            }
        }
        return prefixes;
    }
}
