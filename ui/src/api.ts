const TOKEN_HEADER = "X-Litman-Token";

export function getToken(): string {
  const meta = document.querySelector('meta[name="litman-token"]');
  return meta?.getAttribute("content") ?? "";
}

export class ApiError extends Error {
  code: string;
  status: number;

  constructor(code: string, message: string, status: number) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { [TOKEN_HEADER]: getToken() };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "omit",
    cache: "no-store",
  });
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const record = (payload ?? {}) as Record<string, unknown>;
    throw new ApiError(
      String(record.error ?? "E_HTTP"),
      String(record.detail ?? record.error ?? `HTTP ${response.status}`),
      response.status,
    );
  }
  return payload as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  remove: <T>(path: string) => request<T>("DELETE", path),
  /** multipart upload: the browser sets Content-Type (with its boundary) itself. */
  upload: async <T>(path: string, form: FormData): Promise<T> => {
    const response = await fetch(path, {
      method: "POST",
      headers: { [TOKEN_HEADER]: getToken() },
      body: form,
      credentials: "omit",
      cache: "no-store",
    });
    let payload: unknown = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const record = (payload ?? {}) as Record<string, unknown>;
      throw new ApiError(
        String(record.error ?? "E_HTTP"),
        String(record.detail ?? record.error ?? `HTTP ${response.status}`),
        response.status,
      );
    }
    return payload as T;
  },
};

export function wsUrl(path: string): string {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const separator = path.includes("?") ? "&" : "?";
  return `${scheme}://${location.host}${path}${separator}token=${encodeURIComponent(getToken())}`;
}
