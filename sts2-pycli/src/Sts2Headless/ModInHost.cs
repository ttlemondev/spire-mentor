using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Debug;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;

namespace Sts2Headless;

/// <summary>
/// GH #2211: the Spire Mentor mod, as it ships, inside the host.
///
/// The host loads a built <c>SpireMentor.dll</c> (path in <c>STS2_MOD_DLL</c>,
/// with BaseLib or its compile stub next to it) and runs the mod's own advisor
/// session against the host's game: the mod's BridgeServer on a loopback port,
/// its <c>SimAdvisor</c> in Advisor mode, its board builder, its combat log,
/// its <c>human_action</c> reports. A test connects to the bridge as the
/// advisor would and receives exactly what the mod sends. No mod source is
/// copied: the DLL under test is the one that ships.
///
/// What the host supplies, because the game supplies it in a real session:
/// <list type="bullet">
/// <item>time: the mod's debounce and retries are
///   <c>CreateTimer(t).Connect(Timeout, …)</c>; the stubs queue those
///   callables (<c>SceneTree.DeferConnectedTimeouts</c>) and
///   <see cref="Pump"/> runs them as if their time had passed;</item>
/// <item>the game build: the mod reads <c>ReleaseInfoManager</c>, which the
///   game fills from its install's release_info.json;</item>
/// <item>picks: the host answers card picks with its own selector, so the
///   game's choice screens never open. The mod's own capture patches on
///   <c>CardSelectCmd</c> are applied, the pick is announced as the UI path
///   announces it (<see cref="AnnounceChoice"/>), and while it is open the
///   mod's screen describer is given the card list the screen would show
///   (<see cref="DescribePostfix"/>), so the mod sends its own
///   <c>card_select</c> request with its embedded board.</item>
/// </list>
/// Not modelled: frame timing, and every other screen (map, rewards, shop).
/// Recorded real sessions cover those (GH #2214).
/// </summary>
internal static class ModInHost
{
    private static Assembly? _mod;
    private static string? _loadError;
    private static bool _hosting;
    private static uint _choiceId;

    /// <summary>The pick the host's selector has open, while one is.</summary>
    private static (List<CardModel> Options, int Min, int Max, string? Source, int Serial)? _openPick;
    private static int _pickSerial;

    /// <summary>True while the host runs the mod's advisor (<see cref="Host"/>).</summary>
    internal static bool Hosting => _hosting;

    private static Assembly Mod()
    {
        if (_mod != null) return _mod;
        if (_loadError != null) throw new InvalidOperationException(_loadError);
        string? path = Environment.GetEnvironmentVariable("STS2_MOD_DLL");
        if (string.IsNullOrEmpty(path) || !File.Exists(path))
        {
            _loadError = $"STS2_MOD_DLL is unset or names no file: '{path}'";
            throw new InvalidOperationException(_loadError);
        }
        string dir = Path.GetDirectoryName(Path.GetFullPath(path))!;
        AssemblyLoadContext.Default.Resolving += (ctx, name) =>
        {
            string p = Path.Combine(dir, name.Name + ".dll");
            return File.Exists(p) ? ctx.LoadFromAssemblyPath(p) : null;
        };
        try
        {
            _mod = AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.GetFullPath(path));
        }
        catch (Exception ex)
        {
            _loadError = $"cannot load {path}: {ex.GetType().Name}: {ex.Message}";
            throw new InvalidOperationException(_loadError);
        }
        return _mod;
    }

    private static Type ModType(string name) => Mod().GetType(name, throwOnError: true)!;

    private const BindingFlags AnyStatic = BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic;
    private const BindingFlags AnyInstance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;

    private static object? Static(string type, string member)
    {
        Type t = ModType(type);
        FieldInfo? f = t.GetField(member, AnyStatic);
        if (f != null) return f.GetValue(null);
        PropertyInfo? p = t.GetProperty(member, AnyStatic);
        if (p != null) return p.GetValue(null);
        throw new MissingMemberException(type, member);
    }

    private static object? Call(object? target, string type, string method, params object?[] args)
    {
        Type t = ModType(type);
        MethodInfo m = t.GetMethod(method, target == null ? AnyStatic : AnyInstance)
            ?? throw new MissingMethodException(type, method);
        try
        {
            return m.Invoke(target, args);
        }
        catch (TargetInvocationException tie) when (tie.InnerException != null)
        {
            throw tie.InnerException;
        }
    }

    private static Dictionary<string, object?> Guarded(string what, Func<Dictionary<string, object?>> body)
    {
        try
        {
            return body();
        }
        catch (Exception ex)
        {
            return new Dictionary<string, object?>
            {
                ["type"] = "error",
                ["code"] = what,
                ["message"] = $"{ex.GetType().Name}: {ex.Message}\n{ex.StackTrace}",
            };
        }
    }

    /// <summary>
    /// Host the mod: start its BridgeServer on <paramref name="port"/>
    /// (loopback), queue the timeouts it connects to, report the host's game
    /// build to it, and apply its card-select capture patches. Call once, then
    /// connect, then <see cref="SetMode"/>.
    /// </summary>
    internal static Dictionary<string, object?> Host(int port) => Guarded("mod_host", () =>
    {
        Mod();
        if (!_hosting)
        {
            Godot.SceneTree.DeferConnectedTimeouts = true;
            SetReleaseInfo();
            var harmony = new Harmony("sts2headless.mod-in-host");
            // The mod's own captures of each pick's context (MainFile.cs):
            // source, prompt, the model that opened it, its kind and target.
            foreach (string patch in new[]
                     { "SpireMentor.CardSelectContextPatch", "SpireMentor.CardSelectContextNoPrefsPatch" })
            {
                harmony.CreateClassProcessor(ModType(patch)).Patch();
            }
            harmony.Patch(
                ModType("SpireMentor.SimScreenAdvice").GetMethod("Describe", AnyStatic),
                postfix: new HarmonyMethod(typeof(ModInHost).GetMethod(nameof(DescribePostfix), AnyStatic)));
            _hosting = true;
        }
        object server = Static("SpireMentor.BridgeServer", "Instance")!;
        server.GetType().GetMethod("Start")!.Invoke(server, new object[] { port });
        return new Dictionary<string, object?> { ["type"] = "ok", ["port"] = port };
    });

    /// <summary>The game's version label and the mod's <c>game_version</c>
    /// come from release_info.json in the game's install, which the host does
    /// not have: without this the mod falls back to v0.107.1.</summary>
    private static void SetReleaseInfo()
    {
        var info = new ReleaseInfo
        {
            Commit = "headless",
            Version = HeadlessPaths.GameVersion,
            Date = DateTime.UnixEpoch,
            Branch = "headless",
            MainAssemblyHash = 0,
        };
        typeof(ReleaseInfoManager)
            .GetField("<ReleaseInfo>k__BackingField", AnyInstance)!
            .SetValue(ReleaseInfoManager.Instance, info);
    }

    /// <summary>Set the mod's runtime mode (<c>SimRuntime.Mode</c>, e.g.
    /// <c>Advisor</c>) through its own setter, so its listeners run.</summary>
    internal static Dictionary<string, object?> SetMode(string mode) => Guarded("mod_mode", () =>
    {
        object value = Enum.Parse(ModType("SpireMentor.SimMode"), mode, ignoreCase: true);
        // The advisor singleton subscribes to SimRuntime.Changed in its
        // constructor: create it first, or the flip has no listener.
        Static("SpireMentor.SimAdvisor", "Instance");
        ModType("SpireMentor.SimRuntime").GetProperty("Mode", AnyStatic)!.SetValue(null, value);
        return new Dictionary<string, object?> { ["type"] = "ok", ["ran"] = Godot.SceneTree.RunPendingTimeouts() };
    });

    /// <summary>Run the timeouts the mod queued (its debounce and its
    /// retries) and the ones they queue, as if their time had passed.</summary>
    internal static Dictionary<string, object?> Pump() => Guarded("mod_pump", () =>
        new Dictionary<string, object?> { ["type"] = "ok", ["ran"] = Godot.SceneTree.RunPendingTimeouts() });

    /// <summary>The mod's combat board for <paramref name="player"/> and the
    /// combat-log rows since the last drain, as the JSON the mod would send.
    /// A diagnostic: a hosted session sends both itself.</summary>
    internal static Dictionary<string, object?> Board(Player player) => Guarded("mod_board", () =>
    {
        object? board = Call(null, "SpireMentor.SimCombatHandler", "BuildCombatState", player);
        object? rows = Call(null, "SpireMentor.SimCombatLog", "Drain");
        return new Dictionary<string, object?>
        {
            ["type"] = "mod_board",
            ["board_json"] = board == null ? null : JsonSerializer.Serialize(board),
            ["combat_log_json"] = rows == null ? null : JsonSerializer.Serialize(rows),
        };
    });

    /// <summary>
    /// The host's selector opened a pick: remember it for the mod's screen
    /// describer and ask the mod for advice, as the game's screen opening
    /// does (<c>ActiveScreenContext.Updated</c>). The request goes out on the
    /// next <see cref="Pump"/>.
    /// </summary>
    internal static void PickOpened(List<CardModel> options, int min, int max, string? source)
    {
        _openPick = (options, min, max, source, ++_pickSerial);
        try
        {
            Call(Static("SpireMentor.SimAdvisor", "Instance"), "SpireMentor.SimAdvisor", "ScheduleAdvice");
        }
        catch (Exception ex)
        {
            HostFaults.Swallowed(ex);
        }
    }

    /// <summary>
    /// The mod's screen describer finds no screen in the host (it walks the
    /// scene tree). While a pick is open, describe it the way the mod's hand
    /// describer does (<c>SimScreenAdvice.cs</c>, the <c>NPlayerHand</c>
    /// state), with the mod's own serializers, its captured pick context and
    /// its embedded board. Only the card list and the counts come from the
    /// host, as they come from the screen in the game.
    /// </summary>
    private static void DescribePostfix(ref object? __result)
    {
        if (__result != null || _openPick is not { } pick) return;
        try
        {
            RunState? runState = RunManager.Instance.DebugOnlyGetState();
            Player? me = runState?.Players.FirstOrDefault();
            string ctx = "SpireMentor.SimCardSelectContext";
            var cards = new List<Dictionary<string, object?>>();
            for (int i = 0; i < pick.Options.Count; i++)
            {
                var data = (Dictionary<string, object?>)Call(
                    null, "SpireMentor.SimStateExtractor", "SerializeCard", pick.Options[i], false)!;
                data["index"] = i;
                cards.Add(data);
            }
            object? cancelable = Static(ctx, "Cancelable");
            var state = new Dictionary<string, object>
            {
                ["type"] = "card_select",
                ["cards"] = cards,
                ["min_select"] = pick.Min,
                ["max_select"] = pick.Max,
                ["min_count"] = pick.Min,
                ["max_count"] = pick.Max,
                ["cancelable"] = cancelable ?? pick.Min <= 0,
                ["prompt_key"] = Static(ctx, "PromptKey")!,
                ["source"] = Static(ctx, "Source")!,
                ["source_model"] = Static(ctx, "SourceModel")!,
                ["source_kind"] = Static(ctx, "SourceKind")!,
                ["source_target_index"] = Static(ctx, "SourceTargetIndex")!,
                ["source_upgraded"] = Static(ctx, "SourceUpgraded")!,
                ["screen"] = ScreenOf(pick.Source),
                ["combat"] = Call(null, "SpireMentor.SimCombatHandler", "BuildEmbeddedCombatState", me)!,
            };
            Call(null, "SpireMentor.SimStateExtractor", "ApplyEnvelope", state, runState, me);
            object decision = Activator.CreateInstance(ModType("SpireMentor.SimScreenDecision"), nonPublic: true)!;
            Type d = decision.GetType();
            d.GetField("AdviceFor")!.SetValue(decision, "card_select");
            d.GetField("State")!.SetValue(decision, state);
            d.GetField("OptionCount")!.SetValue(decision, pick.Options.Count);
            d.GetField("OptionLabels")!.SetValue(decision, pick.Options.Select(c => c.Title).ToList());
            d.GetField("Signature")!.SetValue(decision, $"host-pick:{pick.Serial}");
            __result = decision;
        }
        catch (Exception ex)
        {
            HostFaults.Swallowed(ex);
        }
    }

    /// <summary>The screen the game opens for each entry point
    /// (<c>CardSelectCmd.cs</c>).</summary>
    private static string ScreenOf(string? source) => source switch
    {
        "FromHand" or "FromHandForDiscard" or "FromHandForUpgrade" => "NPlayerHand",
        "FromCombatPile" => "NCombatPileCardSelectScreen",
        "FromChooseACardScreen" => "NChooseACardSelectionScreen",
        _ => "NCardGridSelectionScreen",
    };

    /// <summary>
    /// The game announces a local pick through
    /// <c>PlayerChoiceSynchronizer.SyncLocalChoice</c>, which raises
    /// <c>PlayerChoiceReceived</c>, only on its UI path: with a test
    /// <c>CardSelectCmd.Selector</c> installed, which is how the host answers
    /// picks, it reserves no id and syncs nothing. The mod learns of a pick
    /// from that event (its combat log's <c>player_choice</c> rows), so while
    /// it is hosted the host raises it for each pick it answers, with the
    /// result kind the UI path sends (<c>CardSelectCmd.cs</c>: combat cards
    /// for a hand or combat-pile pick, an index for choose-a-card, indexes for
    /// a grid, deck cards for a deck pick).
    /// </summary>
    internal static async Task<IEnumerable<CardModel>> AnnounceChoice(
        Task<IEnumerable<CardModel>> pick, List<CardModel> options, string? source)
    {
        List<CardModel> picked = (await pick).ToList();
        _openPick = null;
        try
        {
            Player? player = RunManager.Instance.DebugOnlyGetState()?.Players.FirstOrDefault();
            PlayerChoiceSynchronizer? sync = RunManager.Instance.PlayerChoiceSynchronizer;
            if (player != null && sync != null)
            {
                PlayerChoiceResult result = source switch
                {
                    "FromChooseACardScreen" => PlayerChoiceResult.FromIndex(
                        picked.Count == 0 ? null : options.IndexOf(picked[0])),
                    "FromSimpleGrid" or "FromSimpleGridForRewards" => PlayerChoiceResult.FromIndexes(
                        picked.Select(c => options.IndexOf(c)).ToList()),
                    _ when source?.StartsWith("FromDeck", StringComparison.Ordinal) == true =>
                        PlayerChoiceResult.FromMutableDeckCards(picked),
                    _ => PlayerChoiceResult.FromMutableCombatCards(picked),
                };
                var handler = typeof(PlayerChoiceSynchronizer)
                    .GetField("PlayerChoiceReceived", AnyInstance)?
                    .GetValue(sync) as Action<Player, uint, NetPlayerChoiceResult>;
                handler?.Invoke(player, _choiceId++, result.ToNetData());
            }
        }
        catch (Exception ex)
        {
            HostFaults.Swallowed(ex);
        }
        return picked;
    }
}
