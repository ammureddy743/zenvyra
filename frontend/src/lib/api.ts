export const API_BASE =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://localhost:8000";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForBackendHealth(attempts = 6, intervalMs = 3000): Promise<boolean> {
  for (let i = 0; i < attempts; i++) {
    const ok = await fetch(`${API_BASE}/health`)
      .then((res) => res.ok)
      .catch(() => false);
    if (ok) return true;
    if (i < attempts - 1) await sleep(intervalMs);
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
  const url = `${API_BASE}${path}`;
  let response = await fetch(url, init).catch(() => null);

  if (!response || response.status === 502 || response.status === 503) {
    await waitForBackendHealth();
    response = await fetch(url, init).catch(() => null);
  }

  if (!response) {
    const serverUp = await waitForBackendHealth(1, 0);
    if (serverUp) {
      throw new Error(
        "The cloud AI server timed out or restarted while processing this image. Please try again or switch to Quick Draft (Fastest)."
      );
    }
    throw new Error(
      `Cannot connect to the AI backend at ${API_BASE}. Make sure the FastAPI server is running.`
    );
  }

  return response;
}
