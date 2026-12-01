import { useState } from "react";
import { useTranslations } from "use-intl";
import StatusPill from "@/components/ui/StatusPill";
import { useToast } from "@/components/ui/Toast";
import { triggerSchedule } from "@/lib/api";
import type { ScheduleSummary } from "@/lib/types";
import { formatDelta, KNOWN_RUN_STATUSES, recentRunsUnavailable, toMs, type RunRow } from "./data";

export function ScheduleLastRun({
  run,
  nowMs,
  schedule,
  className = "flex flex-col gap-0.5",
}: {
  run: RunRow | undefined;
  nowMs: number;
  schedule: ScheduleSummary;
  className?: string;
}) {
  const t = useTranslations("schedules");
  const tError = useTranslations("schedules.error");
  const tStatus = useTranslations("history.status");

  if (recentRunsUnavailable(schedule)) {
    return <span className="text-meta text-status-warning">{t("recentRunsUnavailable")}</span>;
  }
  if (!run) return <span className="text-meta text-content-muted">{t("table.neverRun")}</span>;

  const label = KNOWN_RUN_STATUSES.has(run.status)
    ? tStatus(run.status as Parameters<typeof tStatus>[0])
    : undefined;
  const errorLine =
    run.status === "failed" && run.error_class
      ? tError(run.error_class as Parameters<typeof tError>[0])
      : null;

  return (
    <div className={className}>
      <div className="flex items-center gap-1.5">
        <StatusPill value={run.status} taxonomy="session" label={label} />
        <span className="text-meta text-content-muted">
          {formatDelta(nowMs - toMs(run.fired_at))}
          {t("detail.ago")}
        </span>
      </div>
      {errorLine && (
        <span className="truncate text-meta text-status-error" title={errorLine}>
          {errorLine}
        </span>
      )}
    </div>
  );
}

export function RunScheduleButton({
  scheduleId,
  onChanged,
}: {
  scheduleId: string;
  onChanged: () => void;
}) {
  const t = useTranslations("schedules");
  const { toast } = useToast();
  const [triggering, setTriggering] = useState(false);

  async function handleTrigger(e: React.MouseEvent) {
    e.stopPropagation();
    setTriggering(true);
    try {
      const res = await triggerSchedule(scheduleId);
      toast(t("card.runStarted", { id: res.run_id.slice(0, 8) }), "success");
      onChanged();
    } catch {
      toast(t("card.triggerFailed"), "error");
    } finally {
      setTriggering(false);
    }
  }

  return (
    <button
      type="button"
      disabled={triggering}
      onClick={(e) => void handleTrigger(e)}
      className="shrink-0 rounded border border-edge px-2 py-0.5 text-meta text-content-secondary transition-colors duration-100 hover:border-edge-strong hover:text-content-primary disabled:opacity-50"
    >
      {triggering ? t("card.triggering") : t("card.runNow")}
    </button>
  );
}
