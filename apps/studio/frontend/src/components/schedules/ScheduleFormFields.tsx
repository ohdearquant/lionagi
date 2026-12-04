import { useTranslations } from "use-intl";
import { FieldLabel, Input, Select, TextArea } from "@/components/ui/Field";
import SectionLabel from "@/components/ui/SectionLabel";
import type { ScheduleSummary } from "@/lib/types";
import TemplateVarChips from "./TemplateVarChips";

export interface ScheduleForm {
  name: string;
  description: string;
  trigger_type: ScheduleSummary["trigger_type"];
  cron_expr: string;
  interval_sec: string;
  github_repo: string;
  poll_interval_sec: string;
  github_event: "pr_merged" | "pr_opened" | "pr_updated" | "pr_closed";
  github_base: string;
  action_kind: ScheduleSummary["action_kind"];
  action_model: string;
  action_prompt: string;
  action_agent: string;
  action_playbook: string;
  action_project: string;
  missed_fire_policy: string;
  overlap_policy: string;
  on_success_json: string;
  on_fail_json: string;
}

const PR_TEMPLATE_VARS = [
  "{{pr_number}}",
  "{{pr_title}}",
  "{{pr_url}}",
  "{{pr_author}}",
  "{{pr_state}}",
  "{{pr_merged_at}}",
  "{{repo}}",
];

interface FieldProps {
  form: ScheduleForm;
  set: (key: keyof ScheduleForm, value: string) => void;
  mode: "create" | "detail";
}

export function ScheduleTriggerActionFields({ form, set, mode }: FieldProps) {
  const t = useTranslations(`schedules.${mode}`);
  return (
    <>
      <SectionLabel className="mt-1 border-t border-edge pt-3">{t("sectionTrigger")}</SectionLabel>

      <FieldLabel label={t("triggerType")}>
        <Select value={form.trigger_type} onChange={(e) => set("trigger_type", e.target.value)}>
          <option value="cron">{t("triggerCron")}</option>
          <option value="interval">{t("triggerInterval")}</option>
          <option value="github_poll">{t("triggerGithub")}</option>
        </Select>
      </FieldLabel>

      {form.trigger_type === "cron" && (
        <FieldLabel label={t("cronExpr")} hint={t("cronHint")}>
          <Input
            type="text"
            value={form.cron_expr}
            onChange={(e) => set("cron_expr", e.target.value)}
            placeholder="0 * * * *"
            mono
          />
        </FieldLabel>
      )}

      {form.trigger_type === "interval" && (
        <FieldLabel label={t("intervalSec")}>
          <Input
            type="number"
            min={1}
            value={form.interval_sec}
            onChange={(e) => set("interval_sec", e.target.value)}
            placeholder="3600"
          />
        </FieldLabel>
      )}

      {form.trigger_type === "github_poll" && (
        <>
          <FieldLabel label={t("githubRepo")}>
            <Input
              type="text"
              value={form.github_repo}
              onChange={(e) => set("github_repo", e.target.value)}
              placeholder="owner/repo"
              mono
            />
          </FieldLabel>

          <FieldLabel label={t("githubEvent")}>
            <Select value={form.github_event} onChange={(e) => set("github_event", e.target.value)}>
              <option value="pr_merged">{t("githubEventPrMerged")}</option>
              <option value="pr_opened">{t("githubEventPrOpened")}</option>
              <option value="pr_updated">{t("githubEventPrUpdated")}</option>
              <option value="pr_closed">{t("githubEventPrClosed")}</option>
            </Select>
          </FieldLabel>

          <FieldLabel label={t("githubBase")} hint={t("githubBaseHint")}>
            <Input
              type="text"
              value={form.github_base}
              onChange={(e) => set("github_base", e.target.value)}
              placeholder="main"
              mono
            />
          </FieldLabel>

          <FieldLabel label={t("pollIntervalSec")}>
            <Input
              type="number"
              min={60}
              value={form.poll_interval_sec}
              onChange={(e) => set("poll_interval_sec", e.target.value)}
              placeholder="300"
            />
          </FieldLabel>
        </>
      )}

      <SectionLabel className="mt-1 border-t border-edge pt-3">{t("sectionAction")}</SectionLabel>

      <FieldLabel label={t("actionKind")}>
        <Select value={form.action_kind} onChange={(e) => set("action_kind", e.target.value)}>
          <option value="agent">{t("kindAgent")}</option>
          <option value="flow">{t("kindFlow")}</option>
          <option value="fanout">{t("kindFanout")}</option>
          <option value="play">{t("kindPlay")}</option>
        </Select>
      </FieldLabel>

      <FieldLabel label={t("model")} hint={t("modelHint")}>
        <Input
          type="text"
          value={form.action_model}
          onChange={(e) => set("action_model", e.target.value)}
          placeholder="e.g. claude_code/sonnet"
        />
      </FieldLabel>

      {(form.action_kind === "agent" || form.action_kind === "flow") && (
        <FieldLabel label={t("agentName")}>
          <Input
            type="text"
            value={form.action_agent}
            onChange={(e) => set("action_agent", e.target.value)}
            placeholder="my-agent"
          />
        </FieldLabel>
      )}

      {form.action_kind === "play" && (
        <FieldLabel label={t("playbookName")}>
          <Input
            type="text"
            value={form.action_playbook}
            onChange={(e) => set("action_playbook", e.target.value)}
            placeholder="my-playbook"
          />
        </FieldLabel>
      )}

      <FieldLabel label={t("prompt")}>
        <TextArea
          value={form.action_prompt}
          onChange={(e) => set("action_prompt", e.target.value)}
          rows={mode === "detail" ? 6 : 3}
          className={mode === "detail" ? "font-data" : undefined}
          placeholder={t("promptPlaceholder")}
        />
      </FieldLabel>

      {form.trigger_type === "github_poll" && (
        <TemplateVarChips vars={PR_TEMPLATE_VARS} hint={t("githubVarsHint")} />
      )}

      <FieldLabel label={t("project")}>
        <Input
          type="text"
          value={form.action_project}
          onChange={(e) => set("action_project", e.target.value)}
          placeholder="project-name"
        />
      </FieldLabel>
    </>
  );
}

export function ScheduleCallbackFields({ form, set, mode }: FieldProps) {
  const t = useTranslations(`schedules.${mode}`);
  return (
    <>
      <SectionLabel className="mt-1 border-t border-edge pt-3">{t("sectionAdvanced")}</SectionLabel>

      <FieldLabel label="on_success (JSON)">
        <TextArea
          value={form.on_success_json}
          onChange={(e) => set("on_success_json", e.target.value)}
          rows={2}
          placeholder='{"notify": "slack"}'
          mono
        />
      </FieldLabel>

      <FieldLabel label="on_fail (JSON)">
        <TextArea
          value={form.on_fail_json}
          onChange={(e) => set("on_fail_json", e.target.value)}
          rows={2}
          placeholder='{"notify": "pagerduty"}'
          mono
        />
      </FieldLabel>
    </>
  );
}
