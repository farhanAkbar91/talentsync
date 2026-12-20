import axios from "axios";
import { API_V1_BASE } from "./api/client";

export interface HealthReadyResponse {
  status: string;
  database: string;
  pgvector: boolean;
}

export type ProbeOutcome =
  | { kind: "ready" }
  | { kind: "cold_start"; reason: string }
  | { kind: "transient_error"; reason: string; status: number }
  | { kind: "fatal"; reason: string };

const RETRYABLE_HTTP_STATUSES = new Set([429, 502, 503, 504]);

export function isHealthReadyPayload(data: unknown): data is HealthReadyResponse {
  if (!data || typeof data !== "object") return false;
  const record = data as Record<string, unknown>;
  return record.status === "ok" && record.database === "ok" && record.pgvector === true;
}

/**
 * Memeriksa kesiapan backend melalui GET /api/v1/health/ready.
 * Membedakan kondisi cold start / layanan belum siap (network error, timeout, 502/503/504)
 * dari error HTTP lain (mis. 404 salah endpoint atau 500) agar tidak retry membabi buta.
 */
export async function probeBackendReady(
  signal: AbortSignal,
  timeoutMs = 10_000,
): Promise<ProbeOutcome> {
  try {
    const response = await axios.get<unknown>(`${API_V1_BASE}/health/ready`, {
      signal,
      timeout: timeoutMs,
      headers: { Accept: "application/json" },
    });
    if (response.status === 200 && isHealthReadyPayload(response.data)) {
      return { kind: "ready" };
    }
    return {
      kind: "fatal",
      reason: "Server merespons dengan format status yang tidak dikenali.",
    };
  } catch (err) {
    if (axios.isCancel(err) || signal.aborted) {
      return { kind: "cold_start", reason: "cancelled" };
    }
    if (axios.isAxiosError(err)) {
      if (!err.response) {
        return {
          kind: "cold_start",
          reason: "Menghubungkan ke server TalentSync...",
        };
      }
      const status = err.response.status;
      if (RETRYABLE_HTTP_STATUSES.has(status)) {
        return {
          kind: "cold_start",
          reason: `Server sedang memulai layanan (HTTP ${status}).`,
        };
      }
      if (status === 500) {
        return {
          kind: "transient_error",
          status,
          reason: "Server mengalami gangguan sementara (HTTP 500).",
        };
      }
      return {
        kind: "fatal",
        reason: `Server mengembalikan status tak terduga (HTTP ${status}).`,
      };
    }
    return {
      kind: "cold_start",
      reason: "Menghubungkan ke server TalentSync...",
    };
  }
}
