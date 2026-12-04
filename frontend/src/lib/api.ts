export const API_BASE =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://localhost:8000";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Fire-and-forget /health ping to wake sleeping backend instances early. */
export function warmBackendHealth(): void {
  if (
    typeof window !== "undefined" &&
    window.location.protocol === "https:" &&
    API_BASE.startsWith("http://")
  ) {
    return;
  }
  fetch(`${API_BASE}/health`, { cache: "no-store" }).catch(() => {});
}

async function checkBackendHealthOnce(timeoutMs = 5_000): Promise<boolean> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  return fetch(`${API_BASE}/health`, {
    cache: "no-store",
    signal: controller.signal,
  })
    .then((res) => res.ok)
    .catch(() => false)
    .finally(() => clearTimeout(timeout));
}

// Render's free instances can take close to a minute to wake. Poll for up to
// 90 seconds so a normal cold start doesn't look like a permanently broken API.
async function waitForBackendHealth(timeoutMs = 90_000): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  let delayMs = 2_000;

  while (Date.now() < deadline) {
    if (await checkBackendHealthOnce(5_000)) return true;
    await sleep(Math.min(delayMs, Math.max(0, deadline - Date.now())));
    delayMs = Math.min(Math.round(delayMs * 1.4), 6_000);
  }
  return false;
}

/**
 * Send a request to the FastAPI backend, waking up sleeping cloud instances on
 * cold starts (502/503/network error) before retrying once.
 */
export async function fetchWithBackendWakeup(
  path: string,
  init: RequestInit
): Promise<Response> {
  if (
    typeof window !== "undefined" &&
    window.location.protocol === "https:" &&
    API_BASE.startsWith("http://")
  ) {
    throw new Error(
      `Backend API URL (${API_BASE}) is not configured for HTTPS production. Set NEXT_PUBLIC_API_URL in Vercel and redeploy.`
    );
  }

  const isRetryableBusy503 = async (res: Response): Promise<boolean> => {
    if (
      res.status !== 503 ||
      !res.headers.get("content-type")?.includes("application/json")
    ) {
      return false;
    }
    try {
      const body = (await res.clone().json()) as { detail?: unknown; error?: unknown };
      const text = `${body?.detail ?? ""} ${body?.error ?? ""}`.toLowerCase();
      return text.includes("busy") || text.includes("queue");
    } catch {
      return false;
    }
  };

  const url = `${API_BASE}${path}`;
  let response = await fetch(url, init).catch(() => null);

  // Retry brief worker-busy/queue-full 503s before surfacing them to the UI.
  for (let retry = 0; retry < 2 && response && (await isRetryableBusy503(response)); retry++) {
    if (init?.signal?.aborted) break;
    await new Promise((resolve) => setTimeout(resolve, 2500));
    response = await fetch(url, init).catch(() => null);
  }

  // If our API returned JSON 503 (e.g. worker busy or low memory), pass it through directly.
  if (
    response?.status === 503 &&
    response.headers.get("content-type")?.includes("application/json")
  ) {
    return response;
  }

  if (!response || response.status === 502 || response.status === 503) {
    const alreadyAwake = await checkBackendHealthOnce(4_000);
    if (alreadyAwake) {
      if (!response) {
        throw new Error(
          "The AI server is online, but this request timed out or overloaded the worker. Please try a lighter mode (Standard or Proof) or a smaller image."
        );
      }
      throw new Error(
        "The AI server is busy or temporarily overloaded. Please wait a moment and try again."
      );
    }

    const serverUp = await waitForBackendHealth();
    if (serverUp) response = await fetch(url, init).catch(() => null);
  }

  if (!response) {
    throw new Error(
      `The AI service at ${API_BASE} is still unavailable after waiting for it to start. Please try again in a minute.`
    );
  }

  if (response.status === 502 || response.status === 503) {
    if (response.headers.get("content-type")?.includes("application/json")) {
      return response;
    }
    throw new Error(
      "The AI service is starting but is not ready yet. Please try again in a minute."
    );
  }

  return response;
}
