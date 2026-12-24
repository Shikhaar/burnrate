"use client";

import { Check, Undo2 } from "lucide-react";
import { useState } from "react";
import { Badge, Button, Card, CardBody, CardHeader, type Tone } from "@/components/ui";
import { markSavingDone, undoSaving, useSavings, type SavingsResult } from "@/lib/api";
import { day, num, share, usd, usdFine } from "@/lib/format";

const isoDay = (d: Date) => d.toISOString().slice(0, 10);

/** "I did this": records the day a tip went live, so its effect can be measured. */
export function MarkDone({ insightId, onDone }: { insightId: string; onDone: () => void }) {
  const [today] = useState(() => isoDay(new Date()));
  const [earliest] = useState(() => isoDay(new Date(Date.now() - 30 * 86_400_000)));
  const [open, setOpen] = useState(false);
  const [date, setDate] = useState(today);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!open)
    return (
      <Button size="sm" onClick={() => setOpen(true)}>
        <Check className="size-3.5" aria-hidden /> I did this
      </Button>
    );
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await markSavingDone(insightId, date);
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save");
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
      <label className="flex items-center gap-2">
        Live since
        <input
          type="date"
          value={date}
          min={earliest}
          max={today}
          onChange={(e) => setDate(e.target.value)}
          className="h-7 rounded-lg border border-border bg-surface px-2 text-xs text-fg focus-visible:outline-2 focus-visible:outline-accent"
        />
      </label>
      <Button size="sm" variant="primary" onClick={() => void submit()} disabled={busy || !date}>
        {busy ? "Saving…" : "Measure it"}
      </Button>
      <Button size="sm" variant="ghost" onClick={() => setOpen(false)} disabled={busy}>
        Cancel
      </Button>
      {error ? <span className="w-full text-bad">{error}</span> : null}
    </div>
  );
}

function verdict(s: SavingsResult): { label: string; tone: Tone } {
  if (s.status === "confirmed")
    return s.quality?.status === "dropped" ? { label: "Cheaper, but worse", tone: "warn" } : { label: "Saving confirmed", tone: "ok" };
  if (s.status === "cost_went_up") return { label: "Costs went up", tone: "bad" };
  if (s.status === "unclear") return { label: "Too close to call", tone: "warn" };
  if (s.status === "no_baseline") return { label: "Not enough history before it", tone: "neutral" };
  if (s.status === "no_traffic") return { label: "No calls since", tone: "neutral" };
  return s.final ? { label: "Too few calls to tell", tone: "neutral" } : { label: `Measuring: day ${s.days_measured} of ${s.days_needed}`, tone: "neutral" };
}

function Quality({ quality: q }: { quality: NonNullable<SavingsResult["quality"]> }) {
  if (q.status === "not_scored")
    return <>Quality not checked: it needs {num(q.needed_runs)} scored runs before and after ({num(q.runs_before)} and {num(q.runs_after)} so far).</>;
  const text = { held: "Quality held, within 5 points", dropped: "Quality dropped", unclear: "Quality is too close to call" }[q.status];
  return (
    <>
      {text}: {share(q.success_rate_before, 0)} of {num(q.runs_before)} scored runs succeeded before, {share(q.success_rate_after, 0)} of {num(q.runs_after)} after.
    </>
  );
}

/** Tips that were acted on, and whether the money was really saved. */
export function SavingsResults({ canEdit, onUndone }: { canEdit: boolean; onUndone: () => void }) {
  const q = useSavings();
  const [error, setError] = useState<string | null>(null);
  if (!q.data?.items.length) return null;
  const undo = async (id: number) => {
    setError(null);
    try {
      await undoSaving(id);
      await q.mutate();
      onUndone();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't undo");
    }
  };
  return (
    <Card className="mb-6">
      <CardHeader
        title="Did it work?"
        description={`${usd(q.data.confirmed_monthly_savings_usd)} a month confirmed. Cost per successful call before and after each change, at the same prices.`}
        actions={error ? <span className="text-xs text-bad">{error}</span> : null}
      />
      <CardBody>
        <ul className="divide-y divide-border">
          {q.data.items.map((s) => {
            const v = verdict(s);
            const measured = s.monthly_savings_usd !== null;
            return (
              <li key={s.id} className="flex items-start justify-between gap-4 py-3 first:pt-0 last:pb-0">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-fg">{s.title}</span>
                    <Badge tone={v.tone}>{v.label}</Badge>
                  </div>
                  <p className="mt-1 text-xs text-muted">
                    Live since {day(s.applied_on)}.
                    {measured ? (
                      <>
                        {" "}
                        {usdFine(s.cost_per_call_before_usd)} per call before, {usdFine(s.cost_per_call_after_usd)} after, over {num(s.calls_after)} calls.
                      </>
                    ) : null}
                  </p>
                  {s.quality ? (
                    <p className="mt-0.5 text-xs text-muted">
                      <Quality quality={s.quality} />
                    </p>
                  ) : null}
                  {s.overlaps.length ? (
                    <p className="mt-0.5 text-xs text-warn">Not added up: {s.overlaps.join(", ")} changed the same workload in the same weeks.</p>
                  ) : null}
                </div>
                <div className="shrink-0 text-right">
                  <p className={s.status === "confirmed" ? "tnum text-lg font-semibold text-ok" : "tnum text-lg font-semibold text-fg-2"}>
                    {measured ? usd(s.monthly_savings_usd) : "—"}
                  </p>
                  <p className="tnum text-[11px] text-subtle">
                    {measured ? `${usd(s.low_usd)} to ${usd(s.high_usd)} / month` : "per month"}
                  </p>
                  <p className="tnum text-[11px] text-subtle">estimated {usd(s.estimated_monthly_savings_usd)}</p>
                  {canEdit ? (
                    <Button size="sm" variant="ghost" className="mt-1" onClick={() => void undo(s.id)} title="Stop measuring this and put the tip back">
                      <Undo2 className="size-3.5" aria-hidden /> Undo
                    </Button>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      </CardBody>
    </Card>
  );
}
