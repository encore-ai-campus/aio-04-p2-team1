export function EnabledSwitch({ enabled, disabled, onToggle, label }: {
  enabled: boolean;
  disabled?: boolean;
  onToggle: () => void;
  label: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      aria-label={label}
      disabled={disabled}
      onClick={(e) => { e.stopPropagation(); onToggle(); }}
      className={`skill-switch${enabled ? " on" : ""}`}
    >
      <span className="skill-switch-track" aria-hidden="true"><span className="skill-switch-knob" /></span>
    </button>
  );
}
