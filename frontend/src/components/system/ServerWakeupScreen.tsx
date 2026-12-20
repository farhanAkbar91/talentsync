import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { probeBackendReady } from "../../lib/health";

const MAX_WAIT_MS = 120_000;
const ATTEMPT_TIMEOUT_MS = 10_000;
const REVEAL_DELAY_MS = 350;
const BASE_BACKOFF_MS = 1_500;
const MAX_BACKOFF_MS = 10_000;
const MAX_TRANSIENT_500_RETRIES = 2;

type GateStatus = "checking" | "waking" | "ready" | "failed";

function computeBackoffMs(attempt: number): number {
  const raw = Math.round(BASE_BACKOFF_MS * Math.pow(1.6, attempt));
  return Math.min(raw, MAX_BACKOFF_MS);
}

export function ServerWakeupScreen({
  status,
  statusHint,
  attempt,
  onRetry,
}: {
  status: "waking" | "failed";
  statusHint: string;
  attempt: number;
  onRetry: () => void;
}) {
  const isFailed = status === "failed";

  return (
    <div
      className="min-h-screen bg-surface flex flex-col items-center justify-center px-4 py-10"
      role="status"
      aria-live="polite"
    >
      <div className="w-full max-w-md bg-surface-container-lowest border border-slate-200 rounded-2xl shadow-sm p-6 sm:p-8 flex flex-col items-center text-center gap-6">
        {/* Branding TalentSync */}
        <div className="flex items-center gap-2.5">
          <img
            src="/assets/talentsync-logo.png"
            alt="TalentSync Logo"
            className="h-9 w-auto object-contain"
          />
          <span className="text-xl font-semibold tracking-tight text-on-surface">
            TalentSync<span className="text-primary-container">.AI</span>
          </span>
        </div>

        {/* Status Icon / Indicator */}
        {!isFailed ? (
          <div className="relative flex items-center justify-center w-14 h-14 rounded-2xl bg-primary-fixed text-primary">
            <span className="material-symbols-outlined text-[28px]">dns</span>
            <span
              aria-hidden="true"
              className="absolute -top-1 -right-1 flex h-3.5 w-3.5"
            >
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-primary-container opacity-75" />
              <span className="relative inline-flex rounded-full h-3.5 w-3.5 bg-primary-container border-2 border-surface-container-lowest" />
            </span>
          </div>
        ) : (
          <div className="flex items-center justify-center w-14 h-14 rounded-2xl bg-error-container text-on-error-container">
            <span className="material-symbols-outlined text-[28px]">cloud_off</span>
          </div>
        )}

        {/* Heading & Supporting Copy */}
        <div className="space-y-2">
          <h1 className="text-xl font-semibold tracking-tight text-on-surface">
            {isFailed ? "Unable to reach TalentSync server" : "Preparing your workspace"}
          </h1>
          <p className="text-sm text-secondary leading-relaxed">
            {isFailed
              ? statusHint ||
                "Server membutuhkan waktu lebih lama dari biasanya atau sedang tidak dapat dihubungi."
              : "Waking up TalentSync server..."}
          </p>
        </div>

        {/* Indeterminate Progress Bar (no fake percentage) */}
        {!isFailed ? (
          <div className="w-full space-y-2.5">
            <div className="w-full h-1.5 bg-surface-container rounded-full overflow-hidden">
              <div className="h-full w-2/3 bg-primary-container rounded-full animate-ts-indeterminate" />
            </div>
            <p className="text-xs text-secondary">
              {attempt > 1
                ? `${statusHint} (percobaan ke-${attempt})`
                : "Menyiapkan layanan dan koneksi database..."}
            </p>
          </div>
        ) : (
          <div className="w-full pt-1">
            <button
              type="button"
              onClick={onRetry}
              className="w-full inline-flex items-center justify-center gap-2 rounded-xl bg-primary-container px-5 py-2.5 text-sm font-semibold text-on-primary shadow-sm transition hover:bg-primary focus:outline-none focus:ring-2 focus:ring-primary-container/40 cursor-pointer"
            >
              <span className="material-symbols-outlined text-[18px]">refresh</span>
              Retry
            </button>
          </div>
        )}
      </div>

      <p className="mt-6 text-xs text-secondary text-center max-w-sm">
        {!isFailed
          ? "Server yang sedang idle memerlukan beberapa detik untuk aktif kembali."
          : "Pastikan koneksi internet Anda stabil lalu coba kembali."}
      </p>
    </div>
  );
}

export function BackendReadyGate({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<GateStatus>("checking");
  const [statusHint, setStatusHint] = useState<string>("Waking up TalentSync server...");
  const [attempt, setAttempt] = useState<number>(1);
  const [runId, setRunId] = useState<number>(0);

  const retryTimerRef = useRef<number | undefined>(undefined);
  const revealTimerRef = useRef<number | undefined>(undefined);
  const abortRef = useRef<AbortController | null>(null);

  const handleRetry = useCallback(() => {
    setStatus("waking");
    setStatusHint("Menghubungkan kembali ke server TalentSync...");
    setAttempt(1);
    setRunId((prev) => prev + 1);
  }, []);

  useEffect(() => {
    let cancelled = false;
    const startedAt = Date.now();

    const clearTimers = () => {
      if (retryTimerRef.current !== undefined) {
        window.clearTimeout(retryTimerRef.current);
        retryTimerRef.current = undefined;
      }
      if (revealTimerRef.current !== undefined) {
        window.clearTimeout(revealTimerRef.current);
        revealTimerRef.current = undefined;
      }
    };

    // Hindari flash loading screen jika backend merespons cepat (<350ms).
    revealTimerRef.current = window.setTimeout(() => {
      if (!cancelled) {
        setStatus((prev) => (prev === "checking" ? "waking" : prev));
      }
    }, REVEAL_DELAY_MS);

    async function runProbe(currentAttempt: number, error500Count = 0) {
      if (cancelled) return;
      setAttempt(currentAttempt);

      const controller = new AbortController();
      abortRef.current = controller;

      const outcome = await probeBackendReady(controller.signal, ATTEMPT_TIMEOUT_MS);
      if (cancelled) return;

      if (outcome.kind === "ready") {
        clearTimers();
        setStatus("ready");
        return;
      }

      if (outcome.kind === "fatal") {
        clearTimers();
        setStatusHint(outcome.reason);
        setStatus("failed");
        return;
      }

      let next500Count = error500Count;
      if (outcome.kind === "transient_error") {
        next500Count += 1;
        if (next500Count > MAX_TRANSIENT_500_RETRIES) {
          clearTimers();
          setStatusHint(outcome.reason);
          setStatus("failed");
          return;
        }
      }

      // Cold start / transient unavailability
      setStatus("waking");
      setStatusHint(outcome.reason);

      const elapsed = Date.now() - startedAt;
      if (elapsed >= MAX_WAIT_MS) {
        clearTimers();
        setStatusHint("Server tidak merespons dalam batas waktu 120 detik.");
        setStatus("failed");
        return;
      }

      const remaining = MAX_WAIT_MS - elapsed;
      const delay = Math.min(computeBackoffMs(currentAttempt - 1), remaining);
      retryTimerRef.current = window.setTimeout(() => {
        void runProbe(currentAttempt + 1, next500Count);
      }, delay);
    }

    void runProbe(1);

    return () => {
      cancelled = true;
      clearTimers();
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [runId]);

  if (status === "ready") {
    return <>{children}</>;
  }

  if (status === "checking") {
    return null;
  }

  return (
    <ServerWakeupScreen
      status={status}
      statusHint={statusHint}
      attempt={attempt}
      onRetry={handleRetry}
    />
  );
}
