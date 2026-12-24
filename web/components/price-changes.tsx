"use client";

import { CalendarClock } from "lucide-react";
import { Card, CardBody, CardHeader, DataState, Dot, EmptyState, Table, TableSkeleton, Td, Th } from "@/components/ui";
import { usePriceChanges, type ModelRates, type PriceChange } from "@/lib/api";
import { providerColor } from "@/lib/colors";
import { dayLong, pct, usd, usdPrice } from "@/lib/format";

const RATES: { key: keyof ModelRates; label: string }[] = [
  { key: "input_per_mtok", label: "input" },
  { key: "cached_input_per_mtok", label: "cached input" },
  { key: "cache_write_per_mtok", label: "cache writes" },
  { key: "output_per_mtok", label: "output" },
];

/** "input $0.75 → $1.50, output $3.75 → $7.50": only the rates that change. Unlisted cache rates cost the same as input. */
function rateChanges(c: PriceChange): string {
  const rate = (r: ModelRates, k: keyof ModelRates) => r[k] ?? r.input_per_mtok;
  return RATES.filter(({ key }) => c.new_price[key] !== null && rate(c.current_price, key) !== rate(c.new_price, key))
    .map(({ key, label }) => `${label} ${usdPrice(rate(c.current_price, key))} → ${usdPrice(rate(c.new_price, key))}`)
    .join(", ");
}

const signed = (n: number) => `${n > 0 ? "+" : ""}${usd(n)}`;

/** Announced price changes, in money: the last 30 days of usage at the old and the new price. */
export function PriceChanges() {
  const q = usePriceChanges();
  const total = q.data?.total_delta_monthly_usd ?? 0;
  return (
    <Card className="mb-6">
      <CardHeader
        title="Announced price changes"
        description={
          q.data?.items.length
            ? `The same usage as your last 30 days will cost ${usd(Math.abs(total))} ${total >= 0 ? "more" : "less"} a month`
            : "What price changes that are already announced will do to your bill"
        }
      />
      <CardBody>
        <DataState
          query={q}
          loading={<TableSkeleton rows={2} cols={5} />}
          isEmpty={(d) => d.items.length === 0}
          empty={
            <EmptyState
              icon={<CalendarClock className="size-5" aria-hidden />}
              title="No changes ahead for the models you use"
              description={`Nothing on the price list changes in the next ${q.data?.horizon_days ?? 90} days for models you used in the last 30.`}
            />
          }
        >
          {(d) => (
            <Table>
              <thead>
                <tr>
                  <Th>Starts</Th>
                  <Th>Model</Th>
                  <Th className="hidden lg:table-cell">Per 1M tokens</Th>
                  <Th align="right" className="hidden sm:table-cell">Now / month</Th>
                  <Th align="right" className="hidden sm:table-cell">Then / month</Th>
                  <Th align="right">Change</Th>
                </tr>
              </thead>
              <tbody>
                {d.items.map((c) => (
                  <tr key={`${c.provider}/${c.model}/${c.effective_from}`} className="align-top hover:bg-surface-2/50">
                    <Td className="text-fg-2">
                      {dayLong(c.effective_from)}
                      <span className="block text-xs text-subtle">in {c.days_until} day{c.days_until === 1 ? "" : "s"}</span>
                    </Td>
                    <Td>
                      <span className="flex items-center gap-2">
                        <Dot color={providerColor(c.provider)} />
                        <span className="font-mono text-[12px] text-fg">{c.model}</span>
                      </span>
                      {c.workloads[0] ? <span className="mt-0.5 block text-xs text-subtle">mostly {c.workloads[0].scope}</span> : null}
                    </Td>
                    <Td className="hidden whitespace-normal! text-xs text-muted lg:table-cell">{rateChanges(c)}</Td>
                    <Td align="right" className="hidden text-fg-2 sm:table-cell">{usd(c.current_monthly_usd)}</Td>
                    <Td align="right" className="hidden text-fg-2 sm:table-cell">{usd(c.new_monthly_usd)}</Td>
                    <Td align="right" className={c.delta_monthly_usd > 0 ? "font-medium text-bad" : "font-medium text-ok"}>
                      {signed(c.delta_monthly_usd)}
                      <span className="block text-xs font-normal text-muted">{pct(c.change_pct, 0)}</span>
                    </Td>
                  </tr>
                ))}
              </tbody>
            </Table>
          )}
        </DataState>
      </CardBody>
    </Card>
  );
}
