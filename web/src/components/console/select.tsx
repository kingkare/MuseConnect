import { useId } from "react";
import { Check, ChevronDown, ChevronUp } from "lucide-react";
import { Select } from "radix-ui";

interface ConsoleSelectProps<T extends string> {
  id?: string;
  name?: string;
  label: string;
  value: T;
  options: readonly (readonly [value: T, label: string])[];
  onChange: (value: T) => void;
  disabled?: boolean;
  invalid?: boolean;
  describedBy?: string;
}

export function ConsoleSelect<T extends string>({
  id, name, label, value, options, onChange, disabled, invalid, describedBy,
}: ConsoleSelectProps<T>) {
  const generatedId = useId();
  const triggerId = id ?? generatedId;
  const selected = options.find(([key]) => key === value);

  return <div className="select-field">
    <label htmlFor={triggerId}>{label}</label>
    <Select.Root name={name} value={value} disabled={disabled} onValueChange={(next) => {
      const option = options.find(([key]) => key === next);
      if (option) onChange(option[0]);
    }}>
      <Select.Trigger id={triggerId} className="select-trigger" aria-invalid={invalid || undefined}
        aria-describedby={describedBy} title={selected?.[1]}>
        <span className="select-value"><Select.Value /></span>
        <Select.Icon asChild><ChevronDown className="select-chevron" size={16} aria-hidden="true" /></Select.Icon>
      </Select.Trigger>
      <Select.Portal>
        <Select.Content className="select-content menu-surface" position="popper" align="start"
          sideOffset={6} collisionPadding={10} aria-label={label}>
          <Select.ScrollUpButton className="select-scroll"><ChevronUp size={16} aria-hidden="true" /></Select.ScrollUpButton>
          <Select.Viewport className="select-viewport">
            {options.map(([key, text]) => <Select.Item key={key} className="select-item" value={key} textValue={text}>
              <Select.ItemText>{text}</Select.ItemText>
              <Select.ItemIndicator><Check size={16} strokeWidth={2.5} aria-hidden="true" /></Select.ItemIndicator>
            </Select.Item>)}
          </Select.Viewport>
          <Select.ScrollDownButton className="select-scroll"><ChevronDown size={16} aria-hidden="true" /></Select.ScrollDownButton>
        </Select.Content>
      </Select.Portal>
    </Select.Root>
  </div>;
}
