import { EventEmitter } from "node:events";
import * as http from "node:http";

export interface EngineIncomingEvent {
  event: string;
  data: unknown;
}

/**
 * 连接 Python 引擎的 SSE `/api/events`。
 * 断线自动重连；只连接本地回环地址。
 */
export class EngineEventStream extends EventEmitter {
  private request: http.ClientRequest | null = null;
  private response: http.IncomingMessage | null = null;
  private retryTimer: NodeJS.Timeout | null = null;
  private baseUrl: string | null = null;
  private stopped = true;
  private retryDelayMs = 1000;
  private buffer = "";
  private eventName = "";
  private dataLines: string[] = [];
  private generation = 0;

  connect(baseUrl: string): void {
    if (!baseUrl) return;
    if (this.baseUrl === baseUrl && this.request && !this.stopped) {
      return;
    }
    this.disconnect();
    this.baseUrl = baseUrl;
    this.stopped = false;
    this.retryDelayMs = 1000;
    this.open();
  }

  disconnect(): void {
    this.stopped = true;
    this.generation += 1;
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    this.request?.destroy();
    this.request = null;
    this.response?.destroy();
    this.response = null;
    this.baseUrl = null;
    this.buffer = "";
    this.eventName = "";
    this.dataLines = [];
  }

  private open(): void {
    if (this.stopped || !this.baseUrl) return;
    const generation = ++this.generation;
    const isCurrent = () =>
      !this.stopped && generation === this.generation;
    let target: URL;
    try {
      target = new URL("/api/events", this.baseUrl);
    } catch (_error) {
      this.scheduleReconnect();
      return;
    }
    this.buffer = "";
    this.eventName = "";
    this.dataLines = [];

    const request = http.get(
      target,
      {
        headers: {
          Accept: "text/event-stream",
          "Cache-Control": "no-cache",
        },
      },
      (response) => {
        if (!isCurrent()) {
          response.resume();
          return;
        }
        if (response.statusCode !== 200) {
          response.resume();
          this.scheduleReconnect();
          return;
        }
        this.response = response;
        this.retryDelayMs = 1000;
        response.setEncoding("utf8");
        response.on("data", (chunk: string) => {
          if (isCurrent()) this.consume(chunk);
        });
        response.on("end", () => {
          if (isCurrent()) this.scheduleReconnect();
        });
        response.on("error", () => {
          if (isCurrent()) this.scheduleReconnect();
        });
      },
    );
    request.on("error", () => {
      if (isCurrent()) this.scheduleReconnect();
    });
    this.request = request;
  }

  private scheduleReconnect(): void {
    if (this.stopped) return;
    this.request = null;
    this.response = null;
    if (this.retryTimer) return;
    const delay = this.retryDelayMs;
    this.retryDelayMs = Math.min(this.retryDelayMs * 2, 5000);
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.open();
    }, delay);
  }

  private consume(chunk: string): void {
    const lines = (this.buffer + chunk).split("\n");
    this.buffer = lines.pop() ?? "";
    for (const rawLine of lines) {
      const line = rawLine.endsWith("\r")
        ? rawLine.slice(0, -1)
        : rawLine;
      this.handleLine(line);
    }
  }

  private handleLine(line: string): void {
    if (line === "") {
      this.dispatch();
      return;
    }
    if (line.startsWith(":")) return;
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") {
      this.eventName = value;
    } else if (field === "data") {
      this.dataLines.push(value);
    }
  }

  private dispatch(): void {
    if (!this.dataLines.length && !this.eventName) return;
    const event = this.eventName || "message";
    const raw = this.dataLines.join("\n");
    let data: unknown = raw;
    try {
      data = JSON.parse(raw || "{}");
    } catch (_error) {
      data = raw;
    }
    this.eventName = "";
    this.dataLines = [];
    this.emit("event", { event, data } as EngineIncomingEvent);
  }
}
