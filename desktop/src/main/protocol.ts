import { protocol, net } from "electron";
import * as fs from "node:fs";
import * as path from "node:path";

const SCHEME = "aieos";
const HOST = "app";

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
  ".txt": "text/plain; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
};

export interface ProtocolOptions {
  staticDir: string;
  getEngineBaseUrl: () => string | null;
}

/**
 * 必须在 app ready 之前调用。
 */
export function registerSchemePrivileges(): void {
  protocol.registerSchemesAsPrivileged([
    {
      scheme: SCHEME,
      privileges: {
        standard: true,
        secure: true,
        supportFetchAPI: true,
        corsEnabled: true,
        stream: true,
      },
    },
  ]);
}

function resolveStaticFile(
  staticDir: string,
  pathname: string,
): string | null {
  let decoded: string;
  try {
    decoded = decodeURIComponent(pathname);
  } catch (_error) {
    return null;
  }
  if (decoded === "/" || decoded === "/index.html") {
    return path.join(staticDir, "index.html");
  }
  if (decoded === "/task" || decoded === "/task.html") {
    return path.join(staticDir, "task.html");
  }
  if (!decoded.startsWith("/static/")) return null;
  const relative = decoded.slice("/static/".length);
  if (!relative || relative.includes("\0")) return null;
  const root = path.resolve(staticDir);
  const target = path.resolve(root, relative);
  if (target !== root && !target.startsWith(root + path.sep)) return null;
  return target;
}

function errorResponse(
  message: string,
  status = 500,
  contentType = "application/json; charset=utf-8",
): Response {
  if (contentType.startsWith("application/json")) {
    return new Response(
      JSON.stringify({ ok: false, error: message }),
      {
        status,
        headers: { "content-type": contentType, "cache-control": "no-store" },
      },
    );
  }
  return new Response(message, {
    status,
    headers: { "content-type": contentType, "cache-control": "no-store" },
  });
}

async function proxyApi(
  request: Request,
  url: URL,
  engineBaseUrl: string,
): Promise<Response> {
  const target = new URL(url.pathname + url.search, engineBaseUrl);
  const headers = new Headers(request.headers);
  for (const name of [
    "host",
    "origin",
    "referer",
    "connection",
    "content-length",
    "accept-encoding",
  ]) {
    headers.delete(name);
  }
  const init: RequestInit = {
    method: request.method,
    headers,
    redirect: "manual",
  };
  if (request.method !== "GET" && request.method !== "HEAD") {
    const body = await request.arrayBuffer();
    init.body = body;
  }
  try {
    return await net.fetch(target.toString(), init);
  } catch (error) {
    return errorResponse(`引擎请求失败：${String(error)}`, 502);
  }
}

export function installProtocolHandler(options: ProtocolOptions): void {
  const staticDir = path.resolve(options.staticDir);
  protocol.handle(SCHEME, async (request) => {
    let url: URL;
    try {
      url = new URL(request.url);
    } catch (_error) {
      return errorResponse("bad request", 400, "text/plain; charset=utf-8");
    }
    if (url.hostname !== HOST) {
      return errorResponse("not found", 404, "text/plain; charset=utf-8");
    }

    if (
      url.pathname.startsWith("/api/")
      || url.pathname === "/api"
    ) {
      const baseUrl = options.getEngineBaseUrl();
      if (!baseUrl) {
        return errorResponse("AIEOS 引擎尚未就绪", 503);
      }
      return proxyApi(request, url, baseUrl);
    }

    const file = resolveStaticFile(staticDir, url.pathname);
    if (!file) {
      return errorResponse("not found", 404, "text/plain; charset=utf-8");
    }
    try {
      const data = await fs.promises.readFile(file);
      const contentType = MIME_TYPES[path.extname(file).toLowerCase()]
        || "application/octet-stream";
      return new Response(data, {
        status: 200,
        headers: {
          "content-type": contentType,
          "cache-control": "no-store",
        },
      });
    } catch (_error) {
      return errorResponse("not found", 404, "text/plain; charset=utf-8");
    }
  });
}

export const AIEOS_SCHEME = SCHEME;
export const AIEOS_HOST = HOST;
export const AIEOS_APP_URL = `${SCHEME}://${HOST}/`;
