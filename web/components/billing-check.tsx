"use client";

import { FileDown, ReceiptText } from "lucide-react";
import { useState } from "react";
import { Badge, Button, Card, CardBody, CardHeader, DataState, EmptyState, TableSkeleton, type Tone } from "@/components/ui";
import { downloadBillingCheck, useBillingCheck, type FindingStrength } from "@/lib/api";
import { providerLabel } from "@/lib/colors";
import { usd } from "@/lib/format";

const STRENGTH: Record<FindingStrength, { label: string; tone: Tone }> = {
  strong: { label: "Worth claiming", tone: "bad" },
  ask: { label: "Worth asking about", tone: "warn" },
  check_first: { label: "Check your own logs first", tone: "neutral" },
};

/** Where a bill looks too high, how strong the evidence is, and a report to send to the provider. */
export function BillingCheck({ days }: { days: number }) {
  const q = useBillingCheck(days);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async (format: "md" | "csv") => {
    setBusy(true);
    setError(null);
    try {
      await downloadBillingCheck(days, format);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Download failed");
    } finally {
      setBusy(false);
    }
  };
  const d = q.data;
  return (
    <Card className="mb-6">
      <CardHeader
        className="flex-wrap sm:flex-nowrap"
        title="Billing check"
        description={
          d?.findings.length
            ? `${usd(d.claim_usd)} worth claiming, ${usd(d.ask_usd)} worth asking about, ${usd(d.check_first_usd)} to check in your own logs first`
            : "Charges that are higher than your logged calls at list price"
        }
        actions={
          d?.findings.length ? (
            <>
              {error ? <span className="text-xs text-bad">{error}</span> : null}
              <Button size="sm" onClick={() => void save("csv")} disabled={busy}>
                Daily figures (CSV)
              </Button>
              <Button size="sm" variant="primary" onClick={() => void save("md")} disabled={busy}>
                <FileDown className="size-3.5" aria-hidden /> Download report
              </Button>
            </>
          ) : null
        }
      />
      <CardBody>
        <DataState
          query={q}
          loading={<TableSkeleton rows={3} cols={3} />}
          isEmpty={(r) => r.findings.length === 0}
          empty={
            <EmptyState
              icon={<ReceiptText className="size-5" aria-hidden />}
              title={d?.providers.length ? "Nothing looks too high" : "No bills to check yet"}
              description={d?.providers.length ? "Every itemized charge fits the calls you logged." : "Load a provider's itemized bill to check it."}
            />
          }
        >
          {(r) => (
            <>
              <ul className="divide-y divide-border">
                {r.findings.map((f) => (
                  <li key={f.id} className="flex items-start justify-between gap-4 py-3 first:pt-0">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-fg">
                          {providerLabel(f.provider)} <span className="font-mono text-[12px]">{f.model}</span>
                        </span>
                        <Badge tone={STRENGTH[f.strength].tone}>{STRENGTH[f.strength].label}</Badge>
                      </div>
                      <p className="mt-1 text-sm text-fg-2">{f.explanation}</p>
                      <p className="mt-1 text-xs text-muted">Rule out first: {f.rule_out}</p>
                    </div>
                    <p className="tnum shrink-0 text-sm font-semibold text-fg">{usd(f.amount_usd)}</p>
                  </li>
                ))}
              </ul>
              <p className="mt-3 border-t border-border pt-3 text-xs text-subtle">
                {r.note} The report has the daily figures and a draft message to the provider.
              </p>
            </>
          )}
        </DataState>
      </CardBody>
    </Card>
  );
}
