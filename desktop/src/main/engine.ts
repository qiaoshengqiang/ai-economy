import { EventEmitter } from "node:events";
import { spawn, type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as net from "node:net";
import * as path from "node:path";
import * as http from "node:http";
import { resolvePythonExecutable } from "./project-root";

export type EngineStatus =
  | "stopped"
  | "starting"
  | "running"
  | "restarting"
  | "stopping"
  | "failed";

export interface EngineSnapshot {
  status: EngineStatus;
  port: number | null;
  pid: number | null;
  managed: boolean;
  projectRoot: string;
  logPath: string;
  error: string | null;
  startedAt: string | null;
}

export interface EngineManagerOptions {
  projectRoot: string;
  healthTimeoutMs?: number;
  logPath?: string;
  attachPort?: number | null;
}

interface HealthResult {
  ok: boolean;
  body?: unknown;
}

function httpGetJson(
  url: string,
  timeoutMs: number,
): Promise<HealthResult> {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result: HealthResult) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    const request = http.get(
      url,
      { timeout: timeoutMs },
      (response) => {
        const chunks: Buffer[] = [];
        response.on("data", (chunk: Buffer) => chunks.push(chunk));
        response.on("end", () => {
          const statusCode = response.statusCode || 0;
          if (statusCode < 200 || statusCode >= 300) {
            finish({ ok: false });
            return;
          }
          try {
            const raw = Buffer.concat(chunks).toString("utf8");
            finish({ ok: true, body: JSON.parse(raw) });
          } catch (_error) {
            finish({ ok: false });
          }
        });
      },
    );
    request.on("timeout", () => {
      request.destroy();
      finish({ ok: false });
    });
    request.on("error", () => finish({ ok: false }));
  });
}

function isAieosState(value: unknown): boolean {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return (
    Array.isArray(obj.agents)
    && Array.isArray(obj.tasks)
    && typeof obj.front_agent === "string"
    && typeof obj.settings === "object"
    && obj.settings !== null
  );
}

function findFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address
        ? address.port
        : 0;
      server.close((error) => {
        if (error) reject(error);
        else resolve(port);
      });
    });
  });
}

function waitForExit(child: ChildProcess, timeoutMs: number): Promise<boolean> {
  if (child.exitCode !== null || child.signalCode !== null) {
    return Promise.resolve(true);
  }
  return new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      resolve(false);
    }, timeoutMs);
    child.once("exit", () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(true);
    });
  });
}

export class EngineManager extends EventEmitter {
  readonly projectRoot: string;
  readonly logPath: string;
  private readonly healthTimeoutMs: number;
  private readonly attachPort: number | null;

  private child: ChildProcess | null = null;
  private logStream: fs.WriteStream | null = null;
  private _status: EngineStatus = "stopped";
  private _port: number | null = null;
  private _error: string | null = null;
  private _startedAt: string | null = null;
  private _managed = true;
  private _stopping = false;
  private lastOutput: string[] = [];
  private startingPromise: Promise<void> | null = null;

  constructor(options: EngineManagerOptions) {
    super();
    this.projectRoot = options.projectRoot;
    this.healthTimeoutMs = options.healthTimeoutMs ?? 90_000;
    this.logPath = options.logPath
      || path.join(options.projectRoot, "runs", "ui", "desktop-engine.log");
    const envPort = Number(process.env.AIEOS_ENGINE_PORT || "");
    this.attachPort = options.attachPort ?? (
      Number.isFinite(envPort) && envPort > 0 ? envPort : null
    );
  }

  snapshot(): EngineSnapshot {
    return {
      status: this._status,
      port: this._port,
      pid: this.child?.pid ?? null,
      managed: this._managed,
      projectRoot: this.projectRoot,
      logPath: this.logPath,
      error: this._error,
      startedAt: this._startedAt,
    };
  }

  get baseUrl(): string | null {
    if (!this._port) return null;
    return `http://127.0.0.1:${this._port}`;
  }

  get status(): EngineStatus {
    return this._status;
  }

  private setStatus(
    status: EngineStatus,
    patch: Partial<EngineSnapshot> = {},
  ): void {
    this._status = status;
    if (patch.error !== undefined) this._error = patch.error;
    if (patch.port !== undefined) this._port = patch.port;
    if (patch.startedAt !== undefined) this._startedAt = patch.startedAt;
    if (patch.managed !== undefined) this._managed = patch.managed;
    this.emit("status", this.snapshot());
  }

  private ensureLogStream(): void {
    if (this.logStream) return;
    fs.mkdirSync(path.dirname(this.logPath), { recursive: true });
    this.logStream = fs.createWriteStream(this.logPath, {
      flags: "a",
      encoding: "utf8",
    });
  }

  private appendLog(line: string): void {
    const stamp = new Date().toISOString();
    this.ensureLogStream();
    this.logStream?.write(`[${stamp}] ${line}\n`);
    this.lastOutput.push(line);
    if (this.lastOutput.length > 80) {
      this.lastOutput.splice(0, this.lastOutput.length - 80);
    }
  }

  private closeLogStream(): void {
    if (!this.logStream) return;
    const stream = this.logStream;
    this.logStream = null;
    stream.end();
  }

  /**
   * 尝试连接已有 AIEOS 引擎。
   * 目的：避免用户已经运行 ./aieos 时，桌面端在同一个 DB 上再起一套
   * 调度与闹钟线程。
   */
  private async attachExisting(): Promise<boolean> {
    const probeUrl = String(process.env.AIEOS_ENGINE_URL || "").trim();
    let port = this.attachPort;
    if (probeUrl) {
      try {
        const url = new URL(probeUrl);
        if (url.port) port = Number(url.port);
        else if (url.protocol === "http:") port = 80;
        else if (url.protocol === "https:") port = 443;
      } catch (_error) {
        return false;
      }
    } else {
      // 默认只探测本地常用端口；不会主动连公网。
      port = port ?? 8000;
    }
    if (!port) return false;

    const health = await httpGetJson(
      `http://127.0.0.1:${port}/api/health`, 900,
    );
    if (!health.ok) return false;
    const state = await httpGetJson(
      `http://127.0.0.1:${port}/api/state`, 1200,
    );
    if (!state.ok || !isAieosState(state.body)) return false;

    this._managed = false;
    this._port = port;
    this._startedAt = new Date().toISOString();
    this.setStatus("running", {
      error: null,
      managed: false,
      port,
      startedAt: this._startedAt,
    });
    return true;
  }

  async start(): Promise<void> {
    if (this._status === "running" && this._port) return;
    if (this.startingPromise) return this.startingPromise;
    this.startingPromise = this.doStart().finally(() => {
      this.startingPromise = null;
    });
    return this.startingPromise;
  }

  private async doStart(): Promise<void> {
    this._stopping = false;
    this.lastOutput = [];
    this.setStatus("starting", {
      error: null,
      port: null,
      startedAt: null,
    });

    const attachExisting = String(
      process.env.AIEOS_ATTACH_EXISTING || "1",
    ) !== "0";
    if (attachExisting && await this.attachExisting()) {
      return;
    }

    let port: number;
    try {
      port = await findFreePort();
    } catch (error) {
      const message = `无法分配本地端口：${String(error)}`;
      this.setStatus("failed", { error: message, port: null });
      throw new Error(message);
    }

    const python = resolvePythonExecutable(this.projectRoot);
    const args = [
      "-m", "ui.server",
      "--host", "127.0.0.1",
      "--port", String(port),
    ];
    this._managed = true;
    this._port = port;
    this._error = null;

    fs.mkdirSync(path.dirname(this.logPath), { recursive: true });
    this.appendLog(
      `starting engine: ${python} ${args.join(" ")} (cwd=${this.projectRoot})`,
    );

    let child: ChildProcess;
    try {
      child = spawn(python, args, {
        cwd: this.projectRoot,
        env: {
          ...process.env,
          PYTHONUNBUFFERED: "1",
          AIEOS_DESKTOP: "1",
        },
        stdio: ["ignore", "pipe", "pipe"],
      });
    } catch (error) {
      const message = `启动 Python 引擎失败：${String(error)}`;
      this.setStatus("failed", { error: message, port: null });
      throw new Error(message);
    }
    this.child = child;

    const pipeLine = (
      stream: NodeJS.ReadableStream | null,
      prefix: string,
    ) => {
      if (!stream) return;
      let buffer = "";
      stream.setEncoding("utf8");
      stream.on("data", (chunk: string) => {
        buffer += chunk;
        const lines = buffer.split(/\r?\n/);
        buffer = lines.pop() ?? "";
        for (const line of lines) {
          if (line.trim()) this.appendLog(`${prefix}${line}`);
        }
      });
      stream.on("end", () => {
        if (buffer.trim()) this.appendLog(`${prefix}${buffer}`);
      });
    };
    pipeLine(child.stdout, "");
    pipeLine(child.stderr, "[stderr] ");

    const earlyExit: {
      value: {
        code: number | null;
        signal: NodeJS.Signals | null;
      } | null;
    } = { value: null };
    child.once("error", (error) => {
      this.appendLog(`[spawn-error] ${String(error)}`);
      earlyExit.value = { code: -1, signal: null };
    });
    child.once("exit", (code, signal) => {
      if (this.child === child) {
        this.child = null;
      }
      earlyExit.value = { code, signal };
      if (this._stopping) {
        this._port = null;
        this.setStatus("stopped", { port: null, error: null });
        return;
      }
      if (this._status === "starting" || this._status === "restarting") {
        // startup loop 会读取 earlyExit 并设置失败信息。
        return;
      }
      if (this._status === "running") {
        const detail = code === null ? `signal=${signal}` : `code=${code}`;
        const message = `AIEOS 引擎意外退出（${detail}）`;
        this.appendLog(message);
        this._port = null;
        this.setStatus("failed", { port: null, error: message });
      }
    });

    const startedAt = Date.now();
    const healthUrl = `http://127.0.0.1:${port}/api/health`;
    while (true) {
      const exited = earlyExit.value;
      if (exited) {
        const detail = exited.code === null
          ? `signal=${exited.signal}`
          : `code=${exited.code}`;
        const tail = this.lastOutput.slice(-8).join(" | ");
        const message = `AIEOS 引擎启动失败（${detail}）${tail ? `：${tail}` : ""}`;
        this.appendLog(message);
        this._port = null;
        this.setStatus("failed", { error: message, port: null });
        throw new Error(message);
      }
      const health = await httpGetJson(healthUrl, 800);
      if (health.ok) break;
      if (Date.now() - startedAt > this.healthTimeoutMs) {
        const message = `AIEOS 引擎启动超时（${Math.round(this.healthTimeoutMs / 1000)}s），日志：${this.logPath}`;
        this.appendLog(message);
        await this.killChild(child);
        this._port = null;
        this.setStatus("failed", { error: message, port: null });
        throw new Error(message);
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }

    this._startedAt = new Date().toISOString();
    this.appendLog(`engine ready on http://127.0.0.1:${port}`);
    this.setStatus("running", {
      port,
      error: null,
      startedAt: this._startedAt,
      managed: true,
    });
  }

  private async killChild(child: ChildProcess): Promise<void> {
    if (!child || child.exitCode !== null || child.signalCode !== null) return;
    // SIGINT 让 Python 的 KeyboardInterrupt 分支执行 controller.close()。
    child.kill("SIGINT");
    if (await waitForExit(child, 5000)) return;
    this.appendLog("engine did not exit after SIGINT; sending SIGTERM");
    child.kill("SIGTERM");
    if (await waitForExit(child, 1500)) return;
    this.appendLog("engine did not exit after SIGTERM; sending SIGKILL");
    child.kill("SIGKILL");
    await waitForExit(child, 1000);
  }

  async stop(preserveStatus = false): Promise<void> {
    const child = this.child;
    if (!child) {
      this._port = null;
      if (!preserveStatus) {
        this.setStatus("stopped", { port: null, error: null, managed: true });
      }
      this.closeLogStream();
      return;
    }
    this._stopping = true;
    if (!preserveStatus) {
      this.setStatus("stopping", { error: null });
    }
    try {
      await this.killChild(child);
    } finally {
      if (this.child === child) this.child = null;
      this._port = null;
      this._managed = true;
      this._stopping = false;
      this.closeLogStream();
      if (!preserveStatus) {
        this.setStatus("stopped", { port: null, error: null, managed: true });
      }
    }
  }

  async restart(): Promise<void> {
    if (!this._managed && this._status === "running") {
      throw new Error(
        "当前连接的是外部启动的 AIEOS 引擎，请在启动它的终端中重启；关闭外部引擎后可重启桌面 App。",
      );
    }
    this.setStatus("restarting", { error: null });
    await this.stop(true);
    await this.start();
  }
}
