// SimGameVersion.cs -- which game build is running, for the bridge envelope.
//
// The advisor builds its engine for the build the mod reports
// (`game_version`, PROTOCOL.md section 1). The running build is read from the
// game's own release_info.json through ReleaseInfoManager, the same source the
// game's version label and Sentry tags use: `ReleaseInfoManager.Instance
// .ReleaseInfo?.Version` is `"v0.107.1"` / `"v0.111.0"`, identical API in both
// decomps (Core.Debug/ReleaseInfoManager.cs, ReleaseInfo.cs).
//
// One DLL runs on every build in Supported: the sts2 members that changed
// signature between them are reached through SimGameApi, and
// tests/compile/build_mod.sh checks the DLL binds against each build's
// sts2.dll. A game build outside the list plays on the newest listed build
// that is not above it (GameVersionFormat.EngineBuild): a hotfix on its base
// build (v0.113.1 on v0.113.0), a new beta on the newest build. The mod never
// refuses a newer game; a member a new build moved fails where it is used
// and is logged there. Either way the wire carries the running build.

using System;
using MegaCrit.Sts2.Core.Debug;

namespace SpireMentor;

internal static class SimGameVersion
{
    /// <summary>The game builds this DLL is checked against.</summary>
    public static readonly string[] Supported = { "v0.107.1", "v0.111.0", "v0.113.0", "v0.114.0", "v0.115.0" };

    /// <summary>What the protocol assumes when the build is unknown (PROTOCOL.md s1).</summary>
    private const string Fallback = "v0.107.1";

    private static string? _wire;

    /// <summary>
    /// The running game's build in wire form (<c>"v0.111.0"</c>), resolved
    /// once. Falls back to <see cref="Fallback"/> when release_info.json is
    /// missing or unreadable (a dev build of the game).
    /// </summary>
    public static string Wire => _wire ??= Resolve();

    /// <summary>Resolve and log the version (MainFile.Initialize, main thread).</summary>
    public static void LogAtStartup()
    {
        Logger.Log($"Game version: {Wire} (mod supports {string.Join(", ", Supported)})");
    }

    private static string Resolve()
    {
        string? raw = null;
        try
        {
            raw = ReleaseInfoManager.Instance.ReleaseInfo?.Version;
        }
        catch (Exception ex)
        {
            Logger.Log($"[SimGameVersion] Could not read the game's release info: {ex.Message}");
        }
        string? running = GameVersionFormat.Normalize(raw);
        if (running == null)
        {
            Logger.Log($"[SimGameVersion] release_info.json has no version; reporting {Fallback}.");
            return Fallback;
        }
        string? engine = GameVersionFormat.EngineBuild(running, Supported);
        if (engine != null && engine != running)
        {
            // A hotfix (v0.113.1 on v0.113.0) or a build newer than the mod
            // knows: reported as it is, and the advisor plays it on that
            // build's engine.
            Logger.Log(
                $"[SimGameVersion] game {running} is not a build this Spire Mentor was checked against; " +
                $"it plays as {engine}. Advice is approximate where the update changed the rules.");
        }
        else if (engine == null)
        {
            Logger.Log(
                $"[SimGameVersion] WARNING: game {running} is older than every build this Spire Mentor " +
                $"supports ({string.Join(", ", Supported)}). Parts of the mod may fail on it.");
        }
        return running;
    }
}
