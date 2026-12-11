'use client';

import type { ArticleSuggestion } from '@/lib/api';

const money = (value: number, currency = 'USD') =>
  value.toLocaleString('en-US', { style: 'currency', currency });

interface CatalogAlternativesProps {
  alternatives: ArticleSuggestion[];
  /** "requester": warning while filling the form; "approver": review on the request page. */
  audience: 'requester' | 'approver';
  onDismiss?: () => void;
}

/**
 * Catalog articles with negotiated prices that match an order line.
 *
 * Advisory only: the requested line is never changed. Requesters are warned
 * that buying off-catalog may be rejected; approvers see the alternatives
 * next to the quoted line and decide.
 */
export function CatalogAlternatives({ alternatives, audience, onDismiss }: CatalogAlternativesProps) {
  if (alternatives.length === 0) return null;
  const onlySimilar = alternatives.every((s) => s.fit === 'similar');

  return (
    <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50/70 p-3">
      <div className="mb-2 flex items-start justify-between gap-4">
        <p className="text-sm text-amber-900">
          <span className="font-medium">
            {onlySimilar
              ? 'A similar product is in your catalog at a negotiated price.'
              : 'This product is in your catalog at a negotiated price.'}
          </span>{' '}
          {audience === 'requester'
            ? 'Requests that don’t use negotiated prices may be rejected at approval.'
            : 'Consider rejecting and asking the requester to order from the catalog.'}
        </p>
        {onDismiss && (
          <button
            type="button"
            onClick={onDismiss}
            className="shrink-0 text-xs text-gray-500 hover:text-gray-700"
          >
            Hide
          </button>
        )}
      </div>
      <ul className="space-y-1.5">
        {alternatives.map((s) => (
          <li
            key={s.articleId}
            className="flex flex-col gap-1 rounded-md bg-white px-3 py-2 sm:flex-row sm:items-center sm:justify-between"
          >
            <div className="min-w-0">
              <p className="text-sm font-medium text-ink">
                {s.description}
                {s.fit === 'similar' && (
                  <span className="ml-2 rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium text-gray-600">
                    Similar item
                  </span>
                )}
              </p>
              <p className="mt-0.5 text-xs text-gray-600">
                {s.supplierName ?? 'Unknown supplier'} · #{s.articleNumber} ·{' '}
                <span className="font-medium text-ink">
                  {money(s.unitPrice, s.currency)} / {s.unit}
                </span>
                {s.minQuantity > 1 && (
                  <span className={s.meetsMinQuantity ? '' : 'text-amber-700'}>
                    {' '}· min. order {s.minQuantity} {s.unit}
                  </span>
                )}
              </p>
            </div>
            {s.totalSavings !== null && s.totalSavings > 0 && (
              <span className="shrink-0 self-start rounded-full bg-green-100 px-2 py-0.5 text-xs font-semibold text-green-800 sm:self-center">
                {money(s.totalSavings, s.currency)} cheaper
              </span>
            )}
            {s.totalSavings !== null && s.totalSavings < 0 && (
              <span className="shrink-0 self-start rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-600 sm:self-center">
                {money(-s.totalSavings, s.currency)} more than quoted
              </span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Lines with catalog alternatives and the best saving per line, for summaries. */
export function summarizeCatalogMatches(lines: (ArticleSuggestion[] | null | undefined)[]) {
  const matched = lines.filter((m): m is ArticleSuggestion[] => !!m && m.length > 0);
  const savings = matched.reduce(
    (sum, m) => sum + Math.max(0, ...m.map((s) => s.totalSavings ?? 0)),
    0
  );
  return { lines: matched.length, savings };
}
