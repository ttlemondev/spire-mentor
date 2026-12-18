/**
 * Which game build a run plays (GH #801).
 *
 * The engine runs the stable v0.107.1 content or a later beta (v0.111.0,
 * v0.113.0 — the build that adds the Fool, v0.114.0 — its rework,
 * v0.115.0 — its melodies). The
 * server advertises what it can run in `GET /api/capabilities`
 * (`game_versions` / `default_game_version`); the launcher sends the pick as
 * `game_version` on start / start-faithful / import-state.
 *
 * Two different builds answer "which one, when none is named":
 * - A stored payload (save, persist, run log, position) with no key is
 *   `LEGACY_GAME_VERSION`: writers used to omit the key for v0.107.1. They
 *   always write it now. The legacy build's static tables also sit unprefixed
 *   under `public/`.
 * - A new run starts on the server's `default_game_version` (v0.111.0 since
 *   2026-11-14) until the user picks one. Requests always name their build.
 */

import { getLang, t, type Lang } from "./i18n";

export const LEGACY_GAME_VERSION = "v0.107.1";

/** The stored launcher pick meaning "no pick yet": follow the server default. */
export const NO_VERSION_PICK = "";

/** Launcher labels for the versions we know; an unknown one shows as-is. */
const LABELS: Record<string, string> = {
  "v0.107.1": t("v0.107.1 (previous stable)"),
  "v0.111.0": t("v0.111 (stable)"),
  "v0.113.0": t("v0.113.0 (beta, + the Fool)"),
  "v0.114.0": t("v0.114.0 (beta, Fool rework)"),
  "v0.115.0": t("v0.115.0 (beta, Fool melodies)"),
};

/** Builds the version pickers no longer offer (GH #1572): Steam stopped
 *  serving v0.107.1 once v0.111.1 went stable. The engine still plays it, so a
 *  stored pick, an imported position or the C# engine (which plays only that
 *  build) keeps working; the picker just shows it while it is the one in use. */
const RETIRED_FROM_PICKER = new Set(["v0.107.1"]);

/** The builds a picker lists: the server's, minus retired ones unless `current` is one. */
export function pickerVersions(versions: readonly string[], current: string): string[] {
  return versions.filter((v) => !RETIRED_FROM_PICKER.has(v) || v === current);
}

export function gameVersionLabel(v: string): string {
  return LABELS[v] ?? v;
}

/** The `game_version` a payload declares; null when it declares none.
 *
 *  Looks where each writer puts it: inside `state` for a live / replay `Step`
 *  (both backends write the key onto the game-state dict they serve as
 *  `Step.state`), at the top level for `export_persist` and saves, and in
 *  `meta`. */
export function declaredGameVersion(p: unknown): string | null {
  if (p && typeof p === "object") {
    const o = p as {
      game_version?: unknown;
      state?: { game_version?: unknown } | null;
      meta?: { game_version?: unknown } | null;
    };
    const s = o.state && typeof o.state === "object" ? o.state.game_version : undefined;
    for (const v of [s, o.game_version, o.meta?.game_version]) {
      if (typeof v === "string" && v) return v;
    }
  }
  return null;
}

/** The `game_version` a JSONL run log's head `meta` record declares
 *  (`{"type":"meta","data":{"game_version":...}}`); null when the log has no
 *  meta record or the record names no version. */
export function runLogGameVersion(text: string | null | undefined): string | null {
  if (!text) return null;
  for (const line of text.split("\n")) {
    const t = line.trim();
    if (!t) continue;
    let rec: unknown;
    try {
      rec = JSON.parse(t);
    } catch {
      continue;
    }
    const r = rec as { type?: unknown; data?: { game_version?: unknown } | null } | null;
    if (r && typeof r === "object" && r.type === "meta") {
      const v = r.data?.game_version;
      return typeof v === "string" && v ? v : null;
    }
  }
  return null;
}

/** The `game_version` a payload carries, or the default when it carries none. */
export function payloadGameVersion(p: unknown): string {
  return declaredGameVersion(p) ?? LEGACY_GAME_VERSION;
}

/** The version to actually send: the remembered pick when this server can run
 *  it, else the server's default. The pick itself is left alone, so a visit to
 *  an older (single-version) server does not overwrite the preference. */
export function effectiveGameVersion(
  pick: string, available: readonly string[], serverDefault: string = LEGACY_GAME_VERSION,
): string {
  if (available.includes(pick)) return pick;
  return available.includes(serverDefault) ? serverDefault : (available[0] ?? LEGACY_GAME_VERSION);
}

/** The URL of a per-build static table under `public/` (GH #877): the
 *  default build's at `/<file>` (where it always was), every other build's at
 *  `/<ver>/<file>` — `sfx_map.json`, `card_text.json`. */
export function versionedPublicPath(file: string, v: string | null | undefined): string {
  return v && v !== LEGACY_GAME_VERSION ? `/${v}/${file}` : `/${file}`;
}

/** `versionedPublicPath` in the page's language: a table of game TEXT
 *  (`glossary.json`, `card_text.json`) has a Simplified Chinese twin under
 *  `public/zh/` (`--lang zhs` of its generator), read when the page runs in
 *  Chinese. English reads exactly `versionedPublicPath`'s URL. Callers fall
 *  back to that URL when the zh file is missing (a build without one). */
export function localizedPublicPath(
  file: string, v: string | null | undefined, lang: Lang = getLang(),
): string {
  const path = versionedPublicPath(file, v);
  return lang === "zh" ? `/zh${path}` : path;
}

/** The request-body fragment for `v`: every request names its build. Empty
 *  only when there is none to name (the C# backend runs its process's one). */
export function gameVersionBody(v: string | null | undefined): { game_version?: string } {
  return v ? { game_version: v } : {};
}

/** Whether build `v` ("vMAJOR.MINOR.PATCH") is `min` or later. A string that
 *  is no build is never. */
export function gameVersionAtLeast(v: string, min: string): boolean {
  const parse = (s: string) => /^v(\d+)\.(\d+)\.(\d+)$/.exec(s)?.slice(1).map(Number) ?? null;
  const a = parse(v);
  const b = parse(min);
  if (!a || !b) return false;
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] > b[i];
  return true;
}
