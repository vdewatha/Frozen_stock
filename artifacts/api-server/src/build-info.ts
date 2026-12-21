// The release identity the build wrote next to the bundle. A missing or
// damaged file must never stop the gateway from starting.
import { readFileSync } from "node:fs";

export type BuildInfo = { build_id?: string; commit?: string; built_at?: string };

export function readBuildInfo(path: string): BuildInfo {
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;
    const text = (value: unknown): string | undefined =>
      typeof value === "string" && value.trim() ? value.trim() : undefined;
    return { build_id: text(parsed.build_id), commit: text(parsed.commit), built_at: text(parsed.built_at) };
  } catch {
    return {};
  }
}
