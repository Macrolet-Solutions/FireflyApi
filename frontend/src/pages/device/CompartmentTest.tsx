import { Button, Card, Group, NumberInput, Select, Stack, Text, TextInput } from "@mantine/core";
import { useForm } from "@mantine/form";
import { useMutation } from "@tanstack/react-query";
import { slotControl } from "@/api/slotControl";
import type { CommandResponse, FireflySlot } from "@/api/types";

interface Props {
  deviceName: string;
  slots: FireflySlot[];
  stateName: string | null;
  pattern: string;
  patternValue: number;
  timeoutMs?: number;
  onAck: (res: CommandResponse, message: string) => void;
  onFailure: (error: unknown) => void;
}

export function CompartmentTest({
  deviceName, slots, stateName, pattern, patternValue, timeoutMs, onAck, onFailure,
}: Props) {
  const rgb = (v: string) => /^0x[0-9A-Fa-f]{6}$/.test(v) ? null : "Use 0xRRGGBB.";
  const form = useForm({
    initialValues: {
      bottomExternalSlotId: "", barcode: "", backgroundRgb: "0x000000", subslotRgb: "0x00FF00",
      bottomInit: 1, bottomNumLeds: 1, topInit: 0, topNumLeds: 0,
    },
    validate: (v) => {
      const box = slots.find(s => s.layout === "main" && s.external_slot_id === v.bottomExternalSlotId);
      function range(start: number, count: number) {
        return Number.isInteger(start) && Number.isInteger(count) && start >= 0 && count >= 0 &&
          (start === 0 || (count >= 1 && start + count - 1 <= (box?.num_leds ?? 0)))
          ? null : "Use a range inside the box (or start at 0 to disable).";
      }
      return {
        bottomExternalSlotId: box ? null : "Select a main slot.",
        backgroundRgb: rgb(v.backgroundRgb), subslotRgb: rgb(v.subslotRgb),
        bottomNumLeds: range(v.bottomInit, v.bottomNumLeds),
        topNumLeds: range(v.topInit, v.topNumLeds),
        barcode: v.barcode && !stateName ? "Choose an LED state above for the barcode." : null,
      };
    },
  });
  const test = useMutation({
    mutationFn: (v: typeof form.values) => slotControl.updateSubslot(deviceName, {
      slot: {
        bottomExternalSlotId: v.bottomExternalSlotId,
        backgroundRgb: v.backgroundRgb, subslotRgb: v.subslotRgb,
        bottomInit: v.bottomInit, bottomNumLeds: v.bottomInit === 0 ? 0 : v.bottomNumLeds,
        topInit: v.topInit, topNumLeds: v.topInit === 0 ? 0 : v.topNumLeds,
      },
      altSlot: v.barcode && stateName ? { externalSlotId: v.barcode, stateName, pattern, patternValue } : undefined,
      timeoutMs,
    }),
    onSuccess: res => onAck(res, "Compartment highlighted."),
    onError: onFailure,
  });
  return (
    <Card withBorder radius="md" padding="lg">
      <form onSubmit={form.onSubmit(values => test.mutate(values))}>
        <Stack>
          <Text fw={600}>Compartment test</Text>
          <Text size="sm">The upper level is the next aligned segment on the same channel.
            Start positions are 1-based; use 0 to disable that level.</Text>
          <Group grow>
            <Select label="Bottom box (main)" searchable data={slots.filter(s => s.layout === "main").map(s => s.external_slot_id)}
              {...form.getInputProps("bottomExternalSlotId")} />
            <Select label="Barcode (alt, optional)" description="Uses the LED state and pattern above."
              clearable searchable data={slots.filter(s => s.layout === "alt").map(s => s.external_slot_id)}
              {...form.getInputProps("barcode")} />
          </Group>
          <Group grow>
            <TextInput label="Background RGB" {...form.getInputProps("backgroundRgb")} />
            <TextInput label="Compartment RGB" {...form.getInputProps("subslotRgb")} />
          </Group>
          {(["bottom", "top"] as const).map(level => (
            <Group grow key={level}>
              <NumberInput label={`${level} start`} min={0} allowDecimal={false} {...form.getInputProps(`${level}Init`)} />
              <NumberInput label={`${level} LED count`} min={0} allowDecimal={false} {...form.getInputProps(`${level}NumLeds`)} />
            </Group>
          ))}
          <Group justify="flex-end">
            <Button type="submit" loading={test.isPending}>Test compartment</Button>
          </Group>
        </Stack>
      </form>
    </Card>
  );
}
