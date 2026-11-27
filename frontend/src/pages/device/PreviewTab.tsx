import { Badge, Card, Group, Loader, ScrollArea, Stack, Text, Title } from "@mantine/core";
import { useId, useState } from "react";
import { useSegments, useSlots } from "@/api/hooks";
import type { FireflySegment, FireflySlot } from "@/api/types";
import { ErrorAlert } from "@/components/ErrorAlert";

type Detail = { title: string; description: string };
const span = (s: FireflySegment) => Math.abs(s.last_led_index - s.first_led_index) + 1;
const column = 424;
const pitch = 116;
const ink = "#e4edf7";
const muted = "#aec0d4";
const mainColors = ["#19738a", "#23657f", "#305779"];
const altColors = ["#76569a", "#614a88", "#745c91"];

function Hotspot({ detail, inspect, children }: {
  detail: Detail; inspect: (d: Detail) => void; children: React.ReactNode;
}) {
  return <g tabIndex={0} role="button" aria-label={`${detail.title}. ${detail.description}`}
    style={{ cursor: "pointer" }} onMouseEnter={() => inspect(detail)} onFocus={() => inspect(detail)}
    onClick={() => inspect(detail)} onKeyDown={e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); inspect(detail); }
    }}>
    <title>{detail.title} · {detail.description}</title>
    {children}
  </g>;
}

export function PreviewTab({ deviceId, name }: { deviceId: number; name: string }) {
  const segmentsQ = useSegments(deviceId);
  const slotsQ = useSlots(deviceId);
  const [detail, inspect] = useState<Detail | null>(null);
  const grid = useId().replace(/:/g, "");
  if (segmentsQ.error || slotsQ.error) return <ErrorAlert error={segmentsQ.error || slotsQ.error} />;
  if (!segmentsQ.data || !slotsQ.data) return <Loader aria-label="Loading wiring preview" />;
  const segments = segmentsQ.data;
  const slots = slotsQ.data;
  if (!segments.length) return <Card withBorder><Title order={5}>No segments to preview</Title>
    <Text c="dimmed" size="sm">Configure a segment on the Segments tab to see where its strip connects.</Text></Card>;

  const channels = [...new Set([1, 2, ...segments.map(s => s.channel_num)])].sort((a, b) => a - b);
  const levels = channels.map(ch => segments.filter(s => s.channel_num === ch)
    .sort((a, b) => a.segment_num_in_channel - b.segment_num_in_channel));
  const slotsBySegment = new Map<number, FireflySlot[]>();
  for (const slot of slots) {
    const group = slotsBySegment.get(slot.segment_id);
    if (group) group.push(slot); else slotsBySegment.set(slot.segment_id, [slot]);
  }
  const maxLeds = segments.reduce((m, s) => Math.max(m, span(s)), 1);
  const scale = 320 / maxLeds;
  const width = column * channels.length;
  const bottom = 82 + (Math.max(...levels.map(rows => rows.length)) - 1) * pitch;
  const controllerY = bottom + 106;
  const height = controllerY + 70;

  return <Card withBorder radius="md" padding="lg"><Stack gap="sm">
    <Group justify="space-between">
      <div><Title order={4}>Wiring preview</Title><Text size="sm" c="dimmed">
        Physical wiring and logical slot order. Hover, tap or focus a level or slot to inspect it.
      </Text></div>
      <Badge variant="light" color="gray">Configuration · not live output</Badge>
    </Group>
    <Group gap="xs">
      <Badge color="cyan" variant="light">Main slots</Badge>
      <Badge color="grape" variant="light">Alternative slots</Badge>
      <Text size="xs" c="dimmed">Strip lengths share one LED scale. Unfilled lanes are unassigned.</Text>
    </Group>
    <ScrollArea type="auto" style={{ borderRadius: 10, background: "#101c2a" }}>
      <svg role="group" aria-label={`Wiring schematic for ${name}`} viewBox={`0 0 ${width} ${height}`}
        style={{ display: "block", width: "100%", minWidth: channels.length * 350, maxHeight: "none" }}>
        <defs><pattern id={grid} width="16" height="16" patternUnits="userSpaceOnUse">
          <circle cx="1" cy="1" r=".8" fill="#384b60" />
        </pattern></defs>
        <rect width={width} height={height} fill={`url(#${grid})`} />
        {channels.map((ch, ci) => {
          const origin = ci * column;
          const left = origin + 50;
          const rows = levels[ci];
          const color = ci % 2 ? "#f7b975" : "#6bddcb";
          const port = width / 2 + (ci - (channels.length - 1) / 2) * 48;
          return <g key={ch}>
            <text x={origin + 24} y="28" fill={color} fontSize="13" fontWeight="700" letterSpacing="1.4">CHANNEL {ch}</text>
            {!rows.length && <text x={left} y={bottom} fill={muted} fontSize="13">No strips configured</text>}
            {rows.map((s, i) => {
              const y = bottom - i * pitch;
              const length = span(s);
              const w = length * scale;
              const forward = s.last_led_index >= s.first_led_index;
              const entry = left + (forward ? 0 : w);
              const exit = left + (forward ? w : 0);
              const rowSlots = slotsBySegment.get(s.id) ?? [];
              const info = { title: `Channel ${ch} · Segment ${s.segment_num_in_channel}`,
                description: `${s.mode} · ${length} LEDs · left LED ${s.first_led_index}, right LED ${s.last_led_index} · ${
                  length === 1 ? "single LED" : `wire enters from the ${forward ? "left" : "right"}`}` };
              const lower = rows[i - 1];
              const lowerExit = lower && (left + (lower.last_led_index >= lower.first_led_index ? span(lower) * scale : 0));
              const outside = entry + (forward ? -14 : 14);
              const lowerOutside = lower && lowerExit + (lower.last_led_index >= lower.first_led_index ? 14 : -14);
              // Route in the gutter, even when consecutive strips enter on the same side.
              const wire = lower
                ? `M${lowerExit},${y + pitch} H${lowerOutside} V${y + 62} H${outside} V${y} H${entry}`
                : `M${port},${controllerY} V${y + 75} H${outside} V${y} H${entry}`;
              return <g key={s.id}>
                <path d={wire} fill="none" stroke={color} strokeWidth="2" strokeLinejoin="round" opacity=".8" />
                <Hotspot detail={info} inspect={inspect}>
                  <rect x={left - 3} y={y - 31} width={Math.max(w, 200)} height="27" fill="transparent" />
                  <text x={left} y={y - 14} fill={ink} fontSize="13" fontWeight="650">S{s.segment_num_in_channel}
                    <tspan dx="10" fill={muted} fontSize="11">{length} LEDs · {s.mode} · {length === 1 ? "single LED" : forward ? "wire →" : "wire ←"}</tspan>
                  </text>
                  <rect x={left} y={y - 4} width={w} height="8" rx="2" fill={color} />
                  <circle cx={exit} cy={y} r="2.4" fill="#182b3b" />
                  <circle cx={entry} cy={y} r="4.2" fill="#101c2a" stroke={color} strokeWidth="2" />
                </Hotspot>
                {(["main", "alt"] as const).map((layout, lane) => {
                  const top = y + 9 + lane * 19;
                  const ordered = rowSlots.filter(t => t.layout === layout)
                    .sort((a, b) => a.segment_position - b.segment_position);
                  let offset = 0;
                  return <g key={layout}>
                    <rect x={left} y={top} width={w} height="16" rx="2" fill="#253444" />
                    {ordered.map((slot, j) => {
                      const x = left + offset * scale;
                      const first = s.first_led_index + (forward ? offset : -offset);
                      offset += slot.num_leds;
                      const last = first + (forward ? 1 : -1) * (slot.num_leds - 1);
                      const sw = slot.num_leds * scale;
                      const label = slot.external_slot_id;
                      const d = { title: `${label} · ${layout} #${slot.slot_index}`,
                        description: `${info.title} · position ${slot.segment_position} · LEDs ${first} to ${last} (${slot.num_leds})${slot.label && slot.label !== label ? ` · ${slot.label}` : ""}` };
                      return <Hotspot key={slot.id} detail={d} inspect={inspect}>
                        <rect x={x} y={top} width={sw} height="16" rx="2" fill={(lane ? altColors : mainColors)[j % 3]} stroke="#101c2a" strokeWidth=".65" />
                        {sw > 22 && <text x={x + sw / 2} y={top + 12} fill="#fff" fontSize="10" textAnchor="middle">
                          {label.length * 7 + 8 <= sw ? label : `#${slot.slot_index}`}
                        </text>}
                      </Hotspot>;
                    })}
                  </g>;
                })}
              </g>;
            })}
            <text x={port} y={controllerY - 5} fill={color} textAnchor="middle" fontSize="10">CH {ch}</text>
          </g>;
        })}
        <rect x={width / 2 - Math.max(105, channels.length * 24)} y={controllerY}
          width={Math.max(210, channels.length * 48)} height="48" rx="8" fill="#223447" stroke="#688199" />
        <text x={width / 2} y={controllerY + 17} fill={muted} textAnchor="middle" fontSize="9" letterSpacing="2">FIREFLY CONTROLLER</text>
        <text x={width / 2} y={controllerY + 35} fill={ink} textAnchor="middle" fontSize="14" fontWeight="700">{name}</text>
      </svg>
    </ScrollArea>
    <div aria-live="polite"><Text size="sm" fw={600}>{detail?.title ?? "Diagram guide"}</Text>
      <Text size="sm" c="dimmed">{detail?.description ?? "The ring marks the wire input. Levels run bottom to top; both slot lanes are always laid out left to right."}</Text>
    </div>
  </Stack></Card>;
}
