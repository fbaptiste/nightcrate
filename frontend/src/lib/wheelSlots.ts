import type { RigFilterSlotIn } from "@/api/rigs";

export function fitWheelSlots(slots: RigFilterSlotIn[], numPositions: number) {
  const removed = slots
    .filter(slot => slot.slot_number > numPositions)
    .map(slot => slot.slot_number)
    .sort((a, b) => a - b);
  return { slots: slots.filter(slot => slot.slot_number <= numPositions), removed };
}
