import * as fs from "node:fs";
import * as path from "node:path";

export interface ResolveRootOptions {
  env?: NodeJS.ProcessEnv;
  resourcesPath?: string;
  moduleDir?: string;
  cwd?: string;
}

/**
 * 判断某个目录是否是 AIEOS 项目根目录。
 * 判定条件保持保守：既要有 Python 引擎，也要有现有 Web UI。
 */
export function isProjectRoot(candidate: string): boolean {
  try {
    const root = path.resolve(candidate);
    return (
      fs.existsSync(path.join(root, "ui", "server.py")) &&
      fs.existsSync(path.join(root, "ui", "static", "index.html"))
    );
  } catch (_error) {
    return false;
  }
}

/**
 * 解析 AIEOS 项目根目录。
 *
 * 优先级：
 * 1. AIEOS_PROJECT_ROOT 环境变量
 * 2. 打包后 App 内资源目录 resources/aieos-project
 * 3. 开发目录：desktop/dist/main -> 仓库根
 * 4. 当前工作目录及上一级目录
 */
export function resolveProjectRoot(
  options: ResolveRootOptions = {},
): string {
  const env = options.env || process.env;
  const candidates: string[] = [];

  const explicit = String(env.AIEOS_PROJECT_ROOT || "").trim();
  if (explicit) {
    candidates.push(path.resolve(explicit));
  }
  if (options.resourcesPath) {
    candidates.push(path.join(options.resourcesPath, "aieos-project"));
  }
  if (options.moduleDir) {
    // desktop/dist/main/main.js -> desktop/dist -> desktop -> 仓库根
    candidates.push(path.resolve(options.moduleDir, "..", "..", ".."));
  }
  const cwd = options.cwd || process.cwd();
  candidates.push(path.resolve(cwd));
  candidates.push(path.resolve(cwd, ".."));

  for (const candidate of candidates) {
    if (isProjectRoot(candidate)) {
      return candidate;
    }
  }
  throw new Error(
    "找不到 AIEOS 项目根目录。请设置 AIEOS_PROJECT_ROOT 指向包含 ui/server.py 的仓库根目录。",
  );
}

/**
 * 解析运行 Python 引擎的解释器。
 * 优先 AIEOS_PYTHON，其次项目 .venv/bin/python，最后回退 python3。
 */
export function resolvePythonExecutable(
  root: string,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const explicit = String(env.AIEOS_PYTHON || "").trim();
  if (explicit) {
    return explicit;
  }
  const venvPython = path.join(root, ".venv", "bin", "python");
  if (fs.existsSync(venvPython)) {
    return venvPython;
  }
  return "python3";
}
