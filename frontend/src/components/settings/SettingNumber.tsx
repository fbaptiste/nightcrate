import { useEffect, useRef, useState } from "react";
import TextField from "@mui/material/TextField";
import { settingNumber, type NumberLimits } from "@/lib/settingNumber";

type Props = NumberLimits & {
  value: number | null;
  step?: number;
  label?: string;
  placeholder?: string;
  width?: number;
  onSave: (value: number | null) => void | Promise<boolean>;
};

export function SettingNumber({ value, onSave, width = 120, step, label, placeholder, ...limits }: Props) {
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState("");

  // Leaving the page with Back removes the field without a blur event.
  const field = useRef<HTMLInputElement | null>(null);
  const unsaved = useRef<() => void>(() => {});
  useEffect(() => {
    unsaved.current = () => {
      if (draft === null || field.current?.validity.badInput) return;
      const parsed = settingNumber(draft, limits);
      if (typeof parsed !== "string" && parsed !== value) void onSave(parsed);
    };
  });
  useEffect(() => () => unsaved.current(), []);

  async function save(input: HTMLInputElement) {
    if (draft === null && !input.validity.badInput) return;
    const parsed = settingNumber(input.value, {
      ...limits,
      optional: limits.optional && !input.validity.badInput,
    });
    if (typeof parsed === "string") {
      setError(parsed);
      return;
    }
    setDraft(null);
    setError("");
    if (parsed !== value && await onSave(parsed) === false) {
      setError("Could not save this value. Check the other settings.");
    }
  }

  return (
    <TextField
      type="number"
      inputRef={(node: HTMLInputElement | null) => {
        if (node) field.current = node; // still needed once the field is removed
      }}
      size="small"
      label={label}
      placeholder={placeholder}
      value={draft ?? value ?? ""}
      onChange={(e) => {
        setDraft(e.target.value);
        setError("");
      }}
      onBlur={(e) => void save(e.target as HTMLInputElement)}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          (e.target as HTMLInputElement).blur();
        }
      }}
      error={Boolean(error)}
      helperText={error}
      inputProps={{ min: limits.min, max: limits.max, step }}
      sx={{ width }}
    />
  );
}
