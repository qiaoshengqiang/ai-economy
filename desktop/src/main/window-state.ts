import * as fs from "node:fs";
import * as path from "node:path";

export interface PersistedWindowState {
  x?: number;
  y?: number;
  width: number;
  height: number;
  maximized: boolean;
}

function finiteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

export function loadWindowState(filePath: string): PersistedWindowState | null {
  try {
    const raw = fs.readFileSync(filePath, "utf8");
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (!parsed || typeof parsed !== "object") return null;
    const width = Number(parsed.width);
    const height = Number(parsed.height);
    if (!finiteNumber(width) || !finiteNumber(height)) return null;
    if (width < 300 || height < 200) return null;
    const state: PersistedWindowState = {
      width,
      height,
      maximized: parsed.maximized === true,
    };
    if (finiteNumber(parsed.x)) state.x = parsed.x;
    if (finiteNumber(parsed.y)) state.y = parsed.y;
    return state;
  } catch (_error) {
    return null;
  }
}

export function saveWindowState(
  filePath: string,
  state: PersistedWindowState,
): void {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const temp = `${filePath}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(state, null, 2), "utf8");
  fs.renameSync(temp, filePath);
}
