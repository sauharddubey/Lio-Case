'use client';

import { useEffect, useState } from 'react';

const DEFAULT_LIMIT = 2000;

interface MemberAutoApprovalProps {
  limit: number | null;
  disabled?: boolean;
  /** Persist the new limit; null turns auto-approval off for this member. */
  onSave: (limit: number | null) => Promise<void>;
}

/** Per-member switch: "Auto-approve under $X" (off = always needs a buyer). */
export function MemberAutoApproval({ limit, disabled, onSave }: MemberAutoApprovalProps) {
  const [value, setValue] = useState(String(limit ?? DEFAULT_LIMIT));
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setValue(String(limit ?? DEFAULT_LIMIT));
  }, [limit]);

  const save = async (next: number | null) => {
    setSaving(true);
    try {
      await onSave(next);
    } finally {
      setSaving(false);
    }
  };

  const saveAmount = () => {
    const amount = Number(value);
    if (!Number.isFinite(amount) || amount <= 0) {
      setValue(String(limit ?? DEFAULT_LIMIT));
      return;
    }
    if (amount !== limit) void save(amount);
  };

  const enabled = limit !== null;
  return (
    <div className="flex items-center gap-2 text-sm text-ink">
      <label className="flex items-center gap-2 cursor-pointer">
        <input
          type="checkbox"
          checked={enabled}
          disabled={disabled || saving}
          onChange={(e) => save(e.target.checked ? Number(value) || DEFAULT_LIMIT : null)}
          className="h-4 w-4 accent-accent-deep"
        />
        <span>Auto-approve under $</span>
      </label>
      <input
        type="number"
        min="1"
        step="1"
        aria-label="Auto-approval limit"
        value={value}
        disabled={!enabled || disabled || saving}
        onChange={(e) => setValue(e.target.value)}
        onBlur={saveAmount}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            saveAmount();
          }
        }}
        className="w-24 rounded-lg border border-gray-300 px-2 py-1 text-sm text-gray-900 disabled:opacity-50"
      />
    </div>
  );
}
