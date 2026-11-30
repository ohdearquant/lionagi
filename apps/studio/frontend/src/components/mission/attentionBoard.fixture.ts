import type { AttentionBoardSample } from "@/lib/api";

type SampleOverrides = Partial<Omit<AttentionBoardSample, "sources">> & {
  sources?: Partial<AttentionBoardSample["sources"]>;
};

export function attentionBoardSample(overrides: SampleOverrides = {}): AttentionBoardSample {
  const { now = 1_000_000, sources, ...board } = overrides;
  const fresh = () => ({
    state: "fresh" as const,
    sampled_at: now,
    error_class: null,
    truncated: false,
  });
  return {
    now,
    active: [],
    discharged: [],
    unacknowledged_count: 0,
    system_empty: true,
    runs: [],
    invocations: [],
    ...board,
    sources: {
      runs: fresh(),
      invocations: fresh(),
      schedules: fresh(),
      gated_plays: fresh(),
      dispositions: fresh(),
      ...sources,
    },
  };
}
