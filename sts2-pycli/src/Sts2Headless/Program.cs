using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Sts2Headless;

class Program
{
    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        WriteIndented = false,
    };

    [System.Runtime.InteropServices.DllImport("winmm.dll", EntryPoint = "timeBeginPeriod")]
    private static extern uint TimeBeginPeriod(uint milliseconds);

    static void Main(string[] args)
    {
        // Prevent unhandled exceptions from crashing the process
        AppDomain.CurrentDomain.UnhandledException += (_, e) =>
        {
            Console.Error.WriteLine($"[FATAL] Unhandled: {e.ExceptionObject}");
        };
        TaskScheduler.UnobservedTaskException += (_, e) =>
        {
            Console.Error.WriteLine($"[WARN] Unobserved task exception: {e.Exception?.Message}");
            e.SetObserved();
        };

        // The host polls the game with Thread.Sleep(1) (WaitForActionExecutor waits
        // for 5 idle pumps after every action). Windows rounds a sleep up to the
        // timer tick, 15.6 ms unless the process asks for less, so each action
        // cost ~120 ms there against a few ms on Linux. Ask for 1 ms.
        if (OperatingSystem.IsWindows())
            _ = TimeBeginPeriod(1);

        // Set up assembly resolution to find game DLLs: lib/<GameVersion>/, the
        // build this binary was compiled against (see HeadlessPaths).
        string libDir = HeadlessPaths.LibDir;

        AssemblyLoadContext.Default.Resolving += (ctx, name) =>
        {
            var path = Path.Combine(libDir, name.Name + ".dll");
            if (File.Exists(path))
                return ctx.LoadFromAssemblyPath(Path.GetFullPath(path));

            // Also check game directory (via STS2_GAME_DIR env var)
            var gameDir = Environment.GetEnvironmentVariable("STS2_GAME_DIR") ?? "";
            if (!string.IsNullOrEmpty(gameDir))
            {
                path = Path.Combine(gameDir, name.Name + ".dll");
                if (File.Exists(path))
                    return ctx.LoadFromAssemblyPath(path);
            }

            return null;
        };

        // Referee mode (STS2_REFEREE=1): keyed RNG, installed before any game
        // code can draw. See RefereeRng.
        if (Referee.Keyed)
            RefereeRng.Install();
        // GH #2125 diagnostic: STS2_RNG_LOG=<dir> logs every draw.
        RngLog.Install();

        // GH #1283: count every error the game swallows (all modes).
        HostFaults.InstallGameHooks();

        // GH #1710: which draw-pile positions a player knows (all modes).
        KnownDrawOrder.Install();
        ShopRemovalUsed.Install();

        var sim = new RunSimulator();
        WriteLine(new Dictionary<string, object?>
        {
            ["type"] = "ready",
            ["referee"] = Referee.Mode,
            ["keyed_rng"] = Referee.Keyed,
            ["version"] = "0.2.0",
            // The game build this oracle links against (GH #789); the Python
            // client checks it against the version it asked for.
            ["game_version"] = HeadlessPaths.GameVersion,
            // The version of the referee's view contract (RefereeView).
            ["view_version"] = RefereeView.ViewVersion,
            // The .NET runtime replies are serialized by. Spire Bench 0.3
            // receipts hash reply bytes, so a transcript records it.
            ["runtime"] = System.Environment.Version.ToString(),
        });

        string? line;
        while ((line = Console.ReadLine()) != null)
        {
            line = line.Trim();
            if (string.IsNullOrEmpty(line)) continue;

            Dictionary<string, object?>? result;
            try
            {
                var cmd = JsonSerializer.Deserialize<JsonElement>(line);
                if (RngLog.On && cmd.TryGetProperty("cmd", out var cn) && cn.GetString() == "start_run")
                    RngLog.Mark(cmd.TryGetProperty("seed", out var sd) ? sd.GetString() : null, Referee.Keyed);
                result = HandleCommand(sim, cmd);
                RngLog.Flush();
            }
            catch (JsonException ex)
            {
                result = new Dictionary<string, object?> { ["type"] = "error", ["message"] = $"Invalid JSON: {ex.Message}" };
                if (Referee.Mode) result["code"] = "bad_request";
            }
            catch (Exception ex)
            {
                result = new Dictionary<string, object?> { ["type"] = "error", ["message"] = $"{ex.GetType().Name}: {ex.Message}" };
                if (Referee.Mode) result["code"] = "internal";
            }

            if (Referee.Keyed && RefereeRng.Audit() is string fault)
            {
                WriteLine(new Dictionary<string, object?> { ["type"] = "referee_fault", ["message"] = fault });
                Environment.Exit(3);
            }

            // GH #1283: a run that went through a swallowed error, a
            // force-finished event or a world error is void, not scored.
            if (Referee.Mode && HostFaults.TakePending() is string swallowed)
            {
                Console.Error.WriteLine($"[REFEREE] host fault: {swallowed}");
                WriteLine(new Dictionary<string, object?>
                {
                    ["type"] = "referee_fault",
                    ["message"] = Referee.Diagnostics ? $"host fault: {swallowed}" : "host fault",
                });
                Environment.Exit(3);
            }

            if (result != null)
            {
                if (Referee.Mode)
                {
                    // The player can open the act map at any time, so every
                    // decision carries it; the map decision alone lists only
                    // the reachable nodes.
                    result.TryGetValue("decision", out var kind);
                    if (kind is string k && k != "game_over")
                    {
                        var map = sim.GetFullMap();
                        if (map.TryGetValue("type", out var mapType) && mapType as string == "map")
                            result["map"] = map;
                    }
                    // Card playability and potion usability are game rules.
                    if (kind as string == "combat_play")
                    {
                        var combatLegal = sim.LegalActions();
                        if (combatLegal.TryGetValue("type", out var legalType) && legalType as string == "ok")
                            result[RefereeView.CombatLegalKey] = combatLegal;
                    }
                    // GH #1282: the potion belt is clickable on these screens too.
                    else if (kind is string screen && RefereeView.PotionScreens.Contains(screen))
                    {
                        var belt = sim.PotionBelt();
                        if (belt.TryGetValue("type", out var beltType) && beltType as string == "ok")
                            result[RefereeView.PotionBeltKey] = belt;
                    }
                    Console.Out.WriteLine(RefereeView.Render(result, JsonOpts));
                    Console.Out.Flush();
                }
                else
                {
                    WriteLine(result);
                }
                if (result.TryGetValue("type", out var resultTypeObj) &&
                    string.Equals(resultTypeObj as string, "quit_result", StringComparison.Ordinal))
                {
                    break;
                }
            }
        }
    }

    static Dictionary<string, object?> StartRunCmd(RunSimulator sim, JsonElement cmd) =>
        sim.StartRun(
                    cmd.TryGetProperty("character", out var ch) ? ch.GetString() ?? "Ironclad" : "Ironclad",
                    cmd.TryGetProperty("ascension", out var asc) ? asc.GetInt32() : 0,
                    cmd.TryGetProperty("seed", out var s) ? s.GetString() : null,
                    cmd.TryGetProperty("lang", out var lang) ? lang.GetString() ?? "en" : "en",
                    cmd.TryGetProperty("played_save", out var ps) && ps.GetBoolean(),
                    // "overgrowth" | "underdocks" | "roll". Omit for the historical
                    // default (GetDefaultList => Overgrowth). See RunSimulator.
                    cmd.TryGetProperty("act1", out var a1) ? a1.GetString() : (Referee.Keyed ? "roll" : null),
                    // GH #1069: surface a `potion_swap` decision when a potion
                    // reward finds a full belt, instead of dropping it.
                    // Referee runs always surface it: a silent drop is not the game.
                    Referee.Keyed || (cmd.TryGetProperty("interactive_potion_swap", out var ips) && ips.GetBoolean()),
                    // GH #1346: "standard" (default) | "dread" (v0.113.0+).
                    // GH #1347: | "blitz" (v0.113.0+; ascension = Blitz level 0..5).
                    cmd.TryGetProperty("game_mode", out var gmode) ? gmode.GetString() : null,
                    // GH #1286: the player's unlocks, for replaying recorded runs.
                    cmd.TryGetProperty("profile", out var prof) && prof.ValueKind == JsonValueKind.Object ? ParseProfile(prof) : null
                );

    static Dictionary<string, object?>? HandleCommand(RunSimulator sim, JsonElement cmd)
    {
        var cmdType = cmd.GetProperty("cmd").GetString() ?? "";
        if (Referee.Mode)
        {
            // Everything else can read or set hidden state (set_draw_order,
            // rng_probe, dump_*, load_save, ...).
            if (cmdType.StartsWith("referee_", StringComparison.Ordinal) && !Referee.Diagnostics)
                return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "not_available", ["message"] = $"'{cmdType}' needs STS2_REFEREE_DIAG=1" };
            if (cmdType == "referee_project")
            {
                // Diagnostic: the view of a payload the caller supplies. It
                // touches no game state, so it cannot reveal any. It leaves
                // the legal-action list of the real observation alone unless
                // the caller asks for `record` (tests of the legality check).
                var payload = System.Text.Json.Nodes.JsonNode.Parse(cmd.GetProperty("payload").GetRawText())
                    as System.Text.Json.Nodes.JsonObject;
                bool record = cmd.TryGetProperty("record", out var rec) && rec.ValueKind == JsonValueKind.True;
                return new Dictionary<string, object?>
                {
                    ["type"] = "referee_projection",
                    ["view"] = payload == null ? null : RefereeView.Render(payload, JsonOpts, record),
                };
            }
            if (cmdType == "referee_chaotic")
            {
                // Diagnostic: draws from Rng.Chaotic, the game's cosmetic
                // generator. They must depend on the episode key alone, never
                // on the wall clock or on how many draws came before.
                int n = cmd.TryGetProperty("count", out var c) ? c.GetInt32() : 3;
                var draws = new List<int>();
                for (int i = 0; i < n; i++)
                    draws.Add(MegaCrit.Sts2.Core.Random.Rng.Chaotic.NextInt(101, 999));
                return new Dictionary<string, object?> { ["type"] = "referee_chaotic", ["draws"] = draws };
            }
            if (cmdType == "host_faults" && !Referee.Diagnostics)
                return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "not_available", ["message"] = "'host_faults' needs STS2_REFEREE_DIAG=1" };
            if (cmdType is not ("start_run" or "action" or "quit" or "referee_stats" or "referee_selftest" or "referee_chaotic" or "host_faults"))
                return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "not_available", ["message"] = $"'{cmdType}' is not available in referee mode" };
            if (cmdType == "action")
            {
                // Only an action listed in the last observation reaches the game.
                var name = cmd.TryGetProperty("action", out var an) ? an.GetString() ?? "" : "";
                var given = cmd.TryGetProperty("args", out var ga) && ga.ValueKind == JsonValueKind.Object
                    ? System.Text.Json.Nodes.JsonNode.Parse(ga.GetRawText()) as System.Text.Json.Nodes.JsonObject
                    : null;
                if (!RefereeView.IsLegal(name, given))
                    return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "illegal_action", ["message"] = $"not a legal action: {name}" };
            }
            if (cmdType == "referee_stats")
            {
                var stats = RefereeRng.Stats();
                stats["unclassified_fields"] = RefereeView.UnclassifiedFields();
                // The view contract's other two checks (paths only), and the
                // text variables no rule turned into data.
                stats["mistyped_fields"] = RefereeView.MistypedFields();
                stats["missing_fields"] = RefereeView.MissingFields();
                stats["text_only_vars"] = TextVars.Unresolved();
                return stats;
            }
            if (cmdType == "start_run" && ExperimentHooks.Vanilla)
            {
                // Experiment-only control arm (docs/experiments/2026-11-30-sv-spire-bench):
                // the game's own RNG, seeded by the seed string; the key is ignored.
            }
            else if (cmdType is "start_run" or "referee_selftest")
            {
                var keyHex = cmd.TryGetProperty("rng_key", out var rk) ? rk.GetString() : null;
                if (keyHex == null || keyHex.Length != 64)
                    return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "bad_request", ["message"] = $"referee mode needs {cmdType}.rng_key (64 hex chars)" };
                RefereeRng.Arm(Convert.FromHexString(keyHex));
            }
            if (cmdType == "referee_selftest")
                return RefereeRng.SelfTest(cmd.TryGetProperty("samples", out var sm) ? sm.GetInt32() : 100000);
        }
        else if (Referee.Keyed && cmdType == "start_run")
        {
            // STS2_KEYED_RNG: the referee's dice behind the full view.
            var keyHex = cmd.TryGetProperty("rng_key", out var rk) ? rk.GetString() : null;
            if (keyHex == null || keyHex.Length != 64)
                return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "bad_request", ["message"] = "STS2_KEYED_RNG needs start_run.rng_key (64 hex chars)" };
            RefereeRng.Arm(Convert.FromHexString(keyHex));
        }
        if (cmdType == "start_run" && ExperimentHooks.HasTransplants)
        {
            var started = StartRunCmd(sim, cmd);
            var seedStr = cmd.TryGetProperty("seed", out var ts) ? ts.GetString() : null;
            if (started.TryGetValue("type", out var st) && st as string != "error"
                && seedStr != null && ExperimentHooks.TransplantFor(seedStr) is { } tp)
                return sim.Transplant(tp.act, tp.player);
            return started;
        }
        switch (cmdType)
        {
            case "start_run":
                return StartRunCmd(sim, cmd);


            case "epochs":
                return sim.Epochs();

            case "probe_profiles":
            {
                var specs = new List<RunSimulator.ProfileSpec>();
                if (cmd.TryGetProperty("profiles", out var pl) && pl.ValueKind == JsonValueKind.Array)
                    foreach (var pe in pl.EnumerateArray())
                        specs.Add(ParseProfile(pe));
                return sim.ProbeProfiles(
                    cmd.TryGetProperty("character", out var pch) ? pch.GetString() ?? "Ironclad" : "Ironclad",
                    cmd.TryGetProperty("ascension", out var pasc) ? pasc.GetInt32() : 0,
                    cmd.TryGetProperty("seed", out var pseed) ? pseed.GetString() : null,
                    specs,
                    cmd.TryGetProperty("up_front", out var puf) && puf.ValueKind == JsonValueKind.Number ? puf.GetInt32() : null
                );
            }

            case "roll_acts":
                return sim.RollActs(
                    cmd.TryGetProperty("seed", out var rs) ? rs.GetString() : null,
                    cmd.TryGetProperty("played_save", out var rps) && rps.GetBoolean()
                );

            case "rng_probe":
            {
                var names = new List<string>();
                if (cmd.TryGetProperty("names", out var nm) && nm.ValueKind == JsonValueKind.Array)
                    foreach (var n in nm.EnumerateArray())
                        names.Add(n.GetString() ?? "");
                return sim.RngProbe(
                    cmd.TryGetProperty("seed", out var ps2) ? ps2.GetString() : null,
                    names,
                    cmd.TryGetProperty("draws", out var dr) ? dr.GetInt32() : 4
                );
            }

            case "action":
            {
                var action = cmd.GetProperty("action").GetString() ?? "";
                Dictionary<string, object?>? actionArgs = null;
                if (cmd.TryGetProperty("args", out var argsElem))
                {
                    actionArgs = new Dictionary<string, object?>();
                    foreach (var prop in argsElem.EnumerateObject())
                    {
                        actionArgs[prop.Name] = prop.Value.ValueKind switch
                        {
                            JsonValueKind.Number => prop.Value.GetInt32(),
                            JsonValueKind.String => prop.Value.GetString(),
                            JsonValueKind.True => true,
                            JsonValueKind.False => false,
                            // "None" (a potion_swap decline): stringified it
                            // was "", which no int argument parses (GH #1682).
                            JsonValueKind.Null => null,
                            _ => prop.Value.ToString(),
                        };
                    }
                }
                StateTrace.BeginAction(action, actionArgs);
                return sim.ExecuteAction(action, actionArgs);
            }

            case "load_save":
            {
                var savePath = cmd.TryGetProperty("path", out var sp) ? sp.GetString() : null;
                var saveJson = cmd.TryGetProperty("json", out var sj) ? sj.GetString() : null;
                if (saveJson == null && savePath != null)
                {
                    if (!File.Exists(savePath))
                        return new Dictionary<string, object?> { ["type"] = "error", ["message"] = $"Save file not found: {savePath}" };
                    saveJson = File.ReadAllText(savePath);
                }
                if (saveJson == null)
                    return new Dictionary<string, object?> { ["type"] = "error", ["message"] = "Provide 'path' or 'json' for load_save" };
                return sim.LoadSave(saveJson);
            }
            case "get_map":
                return sim.GetFullMap();

            case "dump_rooms":
                return sim.DumpRooms();

            case "dump_maps":
                return sim.DumpMaps();

            case "dump_card_reward":
            {
                var count = cmd.TryGetProperty("count", out var cnt) ? cnt.GetInt32() : 3;
                var rt = cmd.TryGetProperty("room_type", out var rtp) ? (rtp.GetString() ?? "Monster") : "Monster";
                return sim.DumpCardReward(count, rt);
            }

            case "dump_relic_reward":
            {
                var count = cmd.TryGetProperty("count", out var cnt) ? cnt.GetInt32() : 1;
                return sim.DumpRelicReward(count);
            }

            case "dump_shop":
                return sim.DumpShop();

            case "dump_content":
                return sim.DumpContent();

            case "dump_events":
                return sim.DumpEvents();

            case "dump_text_vars":
                return sim.DumpTextVars();

            case "dump_view_schema":
                return new Dictionary<string, object?>
                {
                    ["type"] = "view_schema",
                    ["schema"] = RefereeView.Schema(HeadlessPaths.GameVersion),
                    ["untyped"] = RefereeView.UntypedFields(),
                };

            case "set_player":
            {
                var args = new Dictionary<string, JsonElement>();
                foreach (var prop in cmd.EnumerateObject())
                    if (prop.Name != "cmd") args[prop.Name] = prop.Value;
                return sim.SetPlayer(args);
            }

            case "enter_room":
            {
                var roomType = cmd.TryGetProperty("type", out var rt) ? rt.GetString() ?? "" : "";
                var encounter = cmd.TryGetProperty("encounter", out var enc) ? enc.GetString() : null;
                var eventId = cmd.TryGetProperty("event", out var ev) ? ev.GetString() : null;
                return sim.EnterRoom(roomType, encounter, eventId);
            }

            case "load_public_state":
            {
                // The Spire Bench reference loader (PublicStateLoader.cs).
                if (!cmd.TryGetProperty("observation", out var observation) || observation.ValueKind != JsonValueKind.Object)
                    return new Dictionary<string, object?> { ["type"] = "error", ["message"] = "load_public_state needs an observation" };
                long fillSeed = cmd.TryGetProperty("fill_seed", out var fs) ? fs.GetInt64() : 0;
                return sim.LoadPublicState(observation, fillSeed);
            }

            case "set_draw_order":
            {
                var cards = new List<string>();
                if (cmd.TryGetProperty("cards", out var cardsArr))
                    foreach (var c in cardsArr.EnumerateArray())
                        cards.Add(c.GetString() ?? "");
                return sim.SetDrawOrder(cards);
            }

            case "legal_actions":
                return sim.LegalActions();

            // GH #1610: the potion popup's Use/Discard per held slot (what a
            // referee observation appends as use_potion / discard_potion), for
            // the agent-mode parity lane. Read-only.
            case "potion_belt":
                return sim.PotionBelt();

            // Experiment-only: hidden values for a full-information arm
            // (TruthProbe.cs). Never in referee mode.
            case "truth_probe":
                if (Referee.Mode)
                    return new Dictionary<string, object?> { ["type"] = "error", ["code"] = "not_available", ["message"] = "truth_probe is not available in referee mode" };
                return sim.TruthProbe();

            // GH #1299: hash every game method a host prefix can skip.
            case "override_fingerprints":
                return OverrideFingerprints.Collect(cmd.TryGetProperty("dump", out var dmp) && dmp.GetBoolean());

            case "get_state":
                return sim.GetState();

            // GH #2211: the shipped mod (STS2_MOD_DLL) hosted: its bridge on
            // a loopback port, its runtime mode, its timers; its board alone.
            case "mod_board":
                return sim.ModBoard();
            case "mod_host":
                return sim.ModHost(cmd.TryGetProperty("port", out var mp) ? mp.GetInt32() : 0);
            case "mod_mode":
                return sim.ModMode(cmd.TryGetProperty("mode", out var mm) ? mm.GetString() ?? "Off" : "Off");
            case "mod_pump":
                return sim.ModPump();

            // GH #1088 state-mutation trace (see StateTrace).
            case "trace":
            {
                StateTrace.RngStreams = sim.RngStreamMap;
                return StateTrace.SetEnabled(!cmd.TryGetProperty("on", out var on) || on.GetBoolean());
            }

            case "get_trace":
                return StateTrace.GetTrace(cmd.TryGetProperty("since", out var since) ? since.GetInt32() : 0);

            case "write_continue_save":
            {
                var outputPath = cmd.TryGetProperty("path", out var op) ? op.GetString() : null;
                return sim.SaveCheckpoint(outputPath);
            }

            case "host_faults":
                return HostFaults.Census();

            case "quit":
            {
                var outputPath = cmd.TryGetProperty("path", out var op) ? op.GetString() : null;
                if (!string.IsNullOrEmpty(outputPath))
                {
                    var saveResult = sim.SaveCheckpoint(outputPath);
                    bool saveOk = saveResult.TryGetValue("success", out var sObj) && sObj is bool b && b;
                    if (!saveOk)
                    {
                        // Save failed — do NOT clean up so the caller can retry with a different path.
                        return new Dictionary<string, object?>
                        {
                            ["type"] = "save_error",
                            ["save"] = saveResult,
                        };
                    }
                    sim.CleanUp();
                    return new Dictionary<string, object?>
                    {
                        ["type"] = "quit_result",
                        ["success"] = true,
                        ["save"] = saveResult,
                    };
                }
                sim.CleanUp();
                return new Dictionary<string, object?>
                {
                    ["type"] = "quit_result",
                    ["success"] = true,
                    ["save"] = null,
                };
            }

            default:
                return new Dictionary<string, object?> { ["type"] = "error", ["message"] = $"Unknown command: {cmdType}" };
        }
    }

    static RunSimulator.ProfileSpec ParseProfile(JsonElement prof)
    {
        var spec = new RunSimulator.ProfileSpec();
        void Fill(string key, HashSet<string> into)
        {
            if (prof.TryGetProperty(key, out var arr) && arr.ValueKind == JsonValueKind.Array)
                foreach (var e in arr.EnumerateArray())
                    if (e.GetString() is { } id)
                        into.Add(id);
        }
        Fill("locked_epochs", spec.LockedEpochs);
        Fill("unseen_encounters", spec.UnseenEncounters);
        Fill("undiscovered_acts", spec.UndiscoveredActs);
        if (prof.TryGetProperty("number_of_runs", out var n) && n.ValueKind == JsonValueKind.Number)
            spec.NumberOfRuns = n.GetInt32();
        return spec;
    }

    static void WriteLine(Dictionary<string, object?> data)
    {
        Console.Out.WriteLine(JsonSerializer.Serialize(data, JsonOpts));
        Console.Out.Flush();
    }
}

/// <summary>
/// Where this oracle build finds its game DLLs and its localization (GH #789).
///
/// The game build is baked in at compile time (<c>-p:GameVersion=…</c> becomes
/// <c>[AssemblyMetadata("GameVersion", …)]</c>), so a binary only ever loads the
/// DLLs it was compiled against: <c>bin/v0.111.0/…</c> resolves
/// <c>lib/v0.111.0/</c>. Neither lookup assumes a fixed depth below the
/// sts2-pycli root — both walk up from the binary, so <c>bin/&lt;ver&gt;/Debug/net9.0/</c>,
/// a flat <c>-o</c> directory and the old <c>bin/Debug/net9.0/</c> all work.
/// </summary>
internal static class HeadlessPaths
{
    public const string DefaultGameVersion = "v0.107.1";

    public static string GameVersion { get; } =
        typeof(HeadlessPaths).Assembly
            .GetCustomAttributes<AssemblyMetadataAttribute>()
            .FirstOrDefault(a => a.Key == "GameVersion")?.Value
        ?? DefaultGameVersion;

    private static string? _libDir;

    /// <summary>
    /// The game-DLL directory. In order: <c>&lt;binary dir&gt;/lib</c> (a
    /// self-contained <c>-o</c> layout that carries its DLLs along), the nearest
    /// ancestor's <c>lib/&lt;GameVersion&gt;/</c>, then — v0.107.1 only — a legacy
    /// flat <c>lib/</c> (pre-#789 checkouts; warns on stderr). Otherwise
    /// <c>&lt;binary dir&gt;/lib</c>, leaving the <c>STS2_GAME_DIR</c> fallback to
    /// the assembly resolver.
    /// </summary>
    public static string LibDir => _libDir ??= ResolveLibDir();

    private static string ResolveLibDir()
    {
        string local = Path.Combine(AppContext.BaseDirectory, "lib");
        if (File.Exists(Path.Combine(local, "sts2.dll")))
            return local;

        string? legacy = null;
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
        {
            var versioned = Path.Combine(dir.FullName, "lib", GameVersion);
            if (File.Exists(Path.Combine(versioned, "sts2.dll")))
                return versioned;
            var flat = Path.Combine(dir.FullName, "lib");
            if (legacy == null && GameVersion == DefaultGameVersion && File.Exists(Path.Combine(flat, "sts2.dll")))
                legacy = flat;
        }
        if (legacy != null)
        {
            Console.Error.WriteLine(
                $"[WARN] using the legacy flat game-DLL layout {legacy}; move the DLLs to lib/{GameVersion}/ (GH #789)");
            return legacy;
        }
        return local;
    }

    private static string? _locDir;

    /// <summary>
    /// The English localization directory the game's <c>LocManager</c> and the
    /// display-name lookup read. In order: <c>STS2_LOCALIZATION_DIR</c>, a
    /// per-version <c>&lt;LibDir&gt;/localization_eng/</c> (staged by
    /// <c>setup_oracle.py</c> for a build whose text differs from the vendored
    /// tree), then the nearest ancestor's <c>localization_eng/</c> — the vendored
    /// sts2-pycli tree every v0.107.1 build has always read.
    /// </summary>
    public static string LocalizationDir => _locDir ??= ResolveLocalizationDir();

    private static string ResolveLocalizationDir()
    {
        var env = Environment.GetEnvironmentVariable("STS2_LOCALIZATION_DIR");
        if (!string.IsNullOrEmpty(env) && Directory.Exists(env))
            return env;
        var perVersion = Path.Combine(LibDir, "localization_eng");
        if (Directory.Exists(perVersion))
            return perVersion;
        // A non-default build's text is vendored as `localization_eng_<ver>/`
        // beside the default `localization_eng/` (scripts/import_game.py,
        // workbench/localization.py). Without this lookup the v0.111.0 oracle
        // fell through to the v0.107.1 text and showed stale relic descriptions
        // (SERE_TALON's `{Curses}`, DIAMOND_DIADEM's `{CardThreshold}`). A public
        // export ships without the per-version dir and keeps the fallback.
        var versioned = HeadlessPaths.GameVersion == HeadlessPaths.DefaultGameVersion
            ? null
            : $"localization_eng_{HeadlessPaths.GameVersion}";
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
        {
            if (versioned != null)
            {
                var own = Path.Combine(dir.FullName, versioned);
                if (Directory.Exists(own))
                    return own;
            }
            var candidate = Path.Combine(dir.FullName, "localization_eng");
            if (Directory.Exists(candidate))
                return candidate;
        }
        // Not found: the historical location (five levels above bin/Debug/net9.0),
        // which the callers then report as missing.
        return Path.Combine(AppContext.BaseDirectory, "..", "..", "..", "..", "..", "localization_eng");
    }
}
