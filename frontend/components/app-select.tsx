import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { cn } from "@/lib/utils";
import "./app-select.css";

type Option = { value: string; label: string };

export function AppSelect({ label, value, onChange, options, className, id, disabled }: {
  label: string; value: string; onChange: (value: string) => void; options: Option[];
  className?: string; id?: string; disabled?: boolean;
}) {
  // Internal keys allow empty "all" values without exposing Radix's reserved empty string.
  const index = options.findIndex(option => option.value === value);
  return <Select value={index < 0 ? "" : String(index)} onValueChange={key => {
    const option = options[Number(key)];
    if (option) onChange(option.value);
  }} disabled={disabled}>
    <SelectTrigger id={id} aria-label={label} className={cn("app-select-trigger", className)}><SelectValue placeholder={label} /></SelectTrigger>
    <SelectContent data-ui-surface="select" position="popper" align="start" collisionPadding={12} className="app-select-content">
      <SelectGroup>{options.map((option, i) => <SelectItem className="app-select-option" key={option.value} value={String(i)}>{option.label}</SelectItem>)}</SelectGroup>
    </SelectContent>
  </Select>;
}
