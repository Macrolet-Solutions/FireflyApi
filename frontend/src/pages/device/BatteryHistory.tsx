import { Button, Card, Group, Loader, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";
import { useBatteryHistory } from "@/api/hooks";
import type { BatteryWindow } from "@/api/types";
import { ErrorAlert } from "@/components/ErrorAlert";
import { fmtAbs } from "@/lib/format";

type Metric = "battSoc" | "battV";
const DAY = 24 * 60 * 60 * 1000;

function BatteryPlot({ data, metric }: { data: BatteryWindow; metric: Metric }) {
  const start = Date.parse(data.startAt);
  const end = Date.parse(data.endAt);
  const values = data.samples.flatMap(s => s[metric] == null ? [] : [s[metric]]);
  if (!values.length) return <Text c="dimmed">No readings for this metric in this period.</Text>;

  const percent = metric === "battSoc";
  const low = percent ? 0 : Math.floor(values.reduce((a, b) => Math.min(a, b)));
  const high = percent ? 100 : Math.max(low + 1, Math.ceil(values.reduce((a, b) => Math.max(a, b))));
  const unit = percent ? "%" : "V";
  const segments: string[][] = [];
  let previous: number | null = null;
  for (const sample of data.samples) {
    const value = sample[metric];
    if (value === null) {
      previous = null;
      continue;
    }
    const time = Date.parse(sample.receivedAt);
    // Do not interpolate across missing keepalives (nominal cadence: two minutes).
    if (previous === null || time - previous > 6 * 60_000) segments.push([]);
    const x = 70 + 650 * (time - start) / (end - start);
    const y = 172 - 148 * (value - low) / (high - low);
    segments[segments.length - 1].push(`${x.toFixed(2)},${y.toFixed(2)}`);
    previous = time;
  }
  return (
    <svg viewBox="0 0 760 208" style={{ width: "100%" }} role="img"
      aria-label={`Battery ${percent ? "charge (%)" : "voltage (V)"} by reception time`}>
      {[0, 0.5, 1].map(f => (
        <g key={f}>
          <line x1="70" x2="720" y1={172 - 148 * f} y2={172 - 148 * f} stroke="currentColor" opacity=".2" />
          <text x="60" y={176 - 148 * f} textAnchor="end" fill="currentColor" fontSize="12">
            {low + (high - low) * f} {unit}
          </text>
        </g>
      ))}
      {segments.map((points, i) => points.length === 1 ? (
        <circle key={i} cx={points[0].split(",")[0]} cy={points[0].split(",")[1]} r="2" fill="var(--mantine-color-blue-6)" />
      ) : (
        <polyline key={i} points={points.join(" ")} fill="none" stroke="var(--mantine-color-blue-6)" strokeWidth="2" />
      ))}
      {[0, 0.25, 0.5, 0.75, 1].map(f => (
        <text key={f} x={70 + 650 * f} y="198" textAnchor="middle" fill="currentColor" fontSize="12">
          {new Date(start + f * (end - start)).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
        </text>
      ))}
    </svg>
  );
}

export function BatteryHistory({ deviceId }: { deviceId: number }) {
  const [metric, setMetric] = useState<Metric>("battSoc");
  const [endAt, setEndAt] = useState<string | null>(null);
  const query = useBatteryHistory(deviceId, endAt);
  const data = query.data;
  return (
    <Card withBorder><Stack>
      <Group justify="space-between">
        <Title order={4}>Battery history</Title>
        <SegmentedControl aria-label="Battery metric" value={metric}
          onChange={v => setMetric(v === "battV" ? "battV" : "battSoc")}
          data={[{ value: "battSoc", label: "Charge (%)" }, { value: "battV", label: "Voltage (V)" }]} />
      </Group>
      <Group>
        <Button size="xs" variant="default" disabled={!data} onClick={() => data && setEndAt(data.startAt)}>Previous 24 h</Button>
        <Button size="xs" variant="default" disabled={!endAt} onClick={() => {
          if (!endAt) return;
          const next = Date.parse(endAt) + DAY;
          setEndAt(next >= Date.now() - 60_000 ? null : new Date(next).toISOString());
        }}>Next 24 h</Button>
        <Button size="xs" variant="subtle" disabled={!endAt} onClick={() => setEndAt(null)}>Latest</Button>
      </Group>
      {query.error && <ErrorAlert error={query.error} />}
      {query.isLoading && <Loader />}
      {data && <>
        <Text size="sm" c="dimmed">Received {fmtAbs(data.startAt)} – {fmtAbs(data.endAt)} (local time)</Text>
        <BatteryPlot data={data} metric={metric} />
      </>}
    </Stack></Card>
  );
}
