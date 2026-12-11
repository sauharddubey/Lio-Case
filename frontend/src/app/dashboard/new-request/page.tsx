'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import * as api from '@/lib/api';
import { useCommodityGroups } from '@/lib/hooks/useCommodityGroups';
import { Button, Input, Alert, Loader } from '@/components/base';
import type { ArticleSuggestion } from '@/lib/api';
import { CatalogAlternatives, summarizeCatalogMatches } from '@/components/CatalogAlternatives';

interface OrderLine {
  positionDescription: string;
  unitPrice: number;
  amount: number;
  unit: string;
  totalPrice: number;
  // UI only — not sent to the API (the server re-checks the catalog on submit).
  suggestions?: ArticleSuggestion[];
  suggestionsDismissed?: boolean;
}

const usd = (value: number) =>
  value.toLocaleString('en-US', { style: 'currency', currency: 'USD' });

export default function NewRequestPage() {
  const router = useRouter();
  const { data: commodityGroups } = useCommodityGroups();

  // Form state
  const [requestorName, setRequestorName] = useState('');
  const [title, setTitle] = useState('');
  const [vendorName, setVendorName] = useState('');
  const [vatId, setVatId] = useState('');
  const [department, setDepartment] = useState('');
  const [commodityGroupId, setCommodityGroupId] = useState<number | null>(null);
  const [orderLines, setOrderLines] = useState<OrderLine[]>([]);
  const [totalCost, setTotalCost] = useState<number>(0);

  // UI state
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [warnings, setWarnings] = useState<string[]>([]);
  const [extracting, setExtracting] = useState(false);
  const [checkingCatalog, setCheckingCatalog] = useState(false);
  const [catalogError, setCatalogError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // Derived from the current lines, so it stays right when lines are edited,
  // removed or their suggestions hidden.
  const catalogSummary = summarizeCatalogMatches(
    orderLines.map((line) => (line.suggestionsDismissed ? undefined : line.suggestions))
  );

  // Look up catalog articles with negotiated prices for the given lines and
  // show them as warnings. Advisory only: lines are never changed, and the
  // server re-runs the check on submit for the approver. Never blocks the form.
  const checkCatalog = async (lines: OrderLine[]) => {
    if (lines.length === 0) return;
    setCheckingCatalog(true);
    setCatalogError('');
    try {
      const result = await api.articles.suggest(
        lines.map((line) => ({
          description: line.positionDescription,
          quantity: line.amount,
          unit: line.unit,
          unitPrice: line.unitPrice,
        }))
      );
      setOrderLines((current) =>
        current.map((line, index) => {
          const match = result.lines.find((l) => l.lineIndex === index);
          // Ignore results for lines whose description changed meanwhile.
          if (!match || line.positionDescription !== lines[index]?.positionDescription) {
            return line;
          }
          return { ...line, suggestions: match.suggestions, suggestionsDismissed: false };
        })
      );
    } catch (err) {
      console.error('Catalog lookup failed:', err);
      setCatalogError('Could not check the catalog for negotiated prices.');
    } finally {
      setCheckingCatalog(false);
    }
  };

  // Handle file upload and extraction
  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const uploadedFile = e.target.files?.[0];
    if (!uploadedFile) return;

    // Some browsers report no MIME type for e.g. "Quote.Pdf": check the extension too.
    const isPdf =
      uploadedFile.type === 'application/pdf' || uploadedFile.name.toLowerCase().endsWith('.pdf');
    if (!isPdf) {
      setError('Please upload a PDF file');
      return;
    }

    setFile(uploadedFile);
    setError('');
    setSuccess('');
    setWarnings([]);
    setExtracting(true);

    try {
      // Upload the PDF: the backend reads its text (and, only if needed, the
      // page images), extracts the data and classifies the commodity group.
      const extractionResult = await api.extraction.extractPdf(uploadedFile);
      
      if (!extractionResult.success || !extractionResult.data) {
        throw new Error(extractionResult.error || 'Failed to extract data');
      }

      const extracted = extractionResult.data;

      // Auto-fill form (including commodity group from extraction)
      setTitle(extracted.title || '');
      setVendorName(extracted.vendorName || '');
      setVatId(extracted.vatId || '');
      setDepartment(extracted.department || '');
      const extractedLines: OrderLine[] = extracted.orderLines || [];
      setOrderLines(extractedLines);
      setTotalCost(extracted.totalCost || 0);
      
      // Set commodity group (now included in extraction)
      if (extracted.commodityGroupId) {
        setCommodityGroupId(extracted.commodityGroupId);
      }

      // Step 3 of the extraction: anything still missing or implausible is
      // flagged for the requester to review before submitting.
      const reviewItems: string[] = [];
      if (extractionResult.missingFields && extractionResult.missingFields.length > 0) {
        reviewItems.push(
          `Could not extract: ${extractionResult.missingFields.join(', ')}. Please fill in these fields manually.`
        );
      }
      reviewItems.push(...(extractionResult.warnings ?? []));
      setWarnings(reviewItems);

      setSuccess(
        reviewItems.length > 0
          ? '✓ PDF extracted. Please review the flagged points below before submitting.'
          : '✓ PDF extracted successfully! Review and submit.'
      );
      window.scrollTo({ top: 0, behavior: 'smooth' });

      // Suggest catalog articles with negotiated prices for the extracted lines.
      void checkCatalog(extractedLines);
    } catch (err) {
      console.error('Extraction error:', err);
      setError(err instanceof Error ? err.message : 'Failed to extract data from PDF');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } finally {
      setExtracting(false);
    }
  };

  // Add order line manually
  const addOrderLine = () => {
    setOrderLines([
      ...orderLines,
      {
        positionDescription: '',
        unitPrice: 0,
        amount: 1,
        unit: '',
        totalPrice: 0,
      },
    ]);
  };

  // Update order line
  const updateOrderLine = (index: number, field: keyof OrderLine, value: string | number) => {
    const updated = [...orderLines];
    updated[index] = { ...updated[index], [field]: value };
    // What, how many, at which price or in which unit changed: the earlier
    // catalog check (incl. its savings) is stale.
    if (field !== 'totalPrice') {
      updated[index].suggestions = undefined;
    }
    
    // Auto-calculate total price
    if (field === 'unitPrice' || field === 'amount') {
      updated[index].totalPrice = updated[index].unitPrice * updated[index].amount;
    }
    
    setOrderLines(updated);
    
    // Update total cost
    const newTotal = updated.reduce((sum, line) => sum + line.totalPrice, 0);
    setTotalCost(newTotal);
  };

  // Remove order line
  const removeOrderLine = (index: number) => {
    const updated = orderLines.filter((_, i) => i !== index);
    setOrderLines(updated);
    const newTotal = updated.reduce((sum, line) => sum + line.totalPrice, 0);
    setTotalCost(newTotal);
  };

  // Submit form
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');
    setWarnings([]);

    // Validation with scroll to top on error
    if (!commodityGroupId) {
      setError('Please select a commodity group');
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }

    if (orderLines.length === 0) {
      setError('Please add at least one order line');
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }

    setSubmitting(true);
    try {
      const created = await api.requests.create({
        requestorName,
        titleShortDescription: title,
        vendorName,
        vatId,
        commodityGroupId: commodityGroupId,
        totalCost,
        department,
        orderLines: orderLines.map(
          ({ suggestions: _suggestions, suggestionsDismissed: _dismissed, ...line }) => line
        ),
      });

      // Attach the original PDF (if one was uploaded) so it shows on the detail page.
      if (file) {
        try {
          await api.requests.uploadDocument(created.id, file);
        } catch {
          // Non-fatal — the request itself was created.
        }
      }

      setSuccess(
        created.approval_status === 'approved'
          ? 'Request created and auto-approved (under your auto-approval limit). Redirecting...'
          : 'Request created successfully! Redirecting...'
      );
      window.scrollTo({ top: 0, behavior: 'smooth' });
      setTimeout(() => {
        router.push('/dashboard/requests');
        router.refresh();
      }, 1500);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create request');
      window.scrollTo({ top: 0, behavior: 'smooth' });
      setSubmitting(false);
    }
  };

  return (
    <div className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
      {/* Header */}
      <div className="mb-8">
        <h1 className="text-3xl font-semibold tracking-tight text-ink">New Procurement Request</h1>
        <p className="text-gray-600 mt-2">
          Upload a vendor offer PDF or fill in the details manually
        </p>
      </div>

      {error && <Alert variant="error" className="mb-6">{error}</Alert>}
      {warnings.length > 0 && (
        <Alert variant="warning" className="mb-6">
          <p className="font-medium">Please review before submitting:</p>
          <ul className="mt-1 list-disc space-y-1 pl-5">
            {warnings.map((item, i) => (
              <li key={`${i}-${item}`}>{item}</li>
            ))}
          </ul>
        </Alert>
      )}
      {success && <Alert variant="success" className="mb-6">{success}</Alert>}

      <form onSubmit={handleSubmit} className="space-y-8">
        {/* PDF Upload Section */}
        <div className="lio-card p-6">
          <h2 className="text-xl font-semibold tracking-tight text-ink mb-4">Upload Vendor Offer (Optional)</h2>
          <p className="text-sm text-gray-600 mb-4">
            Upload a PDF to automatically extract vendor details and order items
          </p>

          <div className="border-2 border-dashed border-gray-300 rounded-lg p-8 text-center hover:border-accent-deep/50 transition-colors">
            <input
              type="file"
              accept=".pdf,application/pdf"
              onChange={handleFileChange}
              className="hidden"
              id="pdf-upload"
              disabled={extracting}
            />
            <label htmlFor="pdf-upload" className="cursor-pointer">
              {extracting ? (
                <div className="flex flex-col items-center">
                  <Loader size="lg" />
                  <p className="mt-4 text-sm text-gray-600">Extracting data from PDF...</p>
                </div>
              ) : file ? (
                <div>
                  <svg
                    className="mx-auto h-12 w-12 text-green-500"
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M5 13l4 4L19 7"
                    />
                  </svg>
                  <p className="mt-2 text-sm font-medium text-gray-900">{file.name}</p>
                  <p className="mt-1 text-xs text-gray-500">Click to upload a different file</p>
                </div>
              ) : (
                <div>
                  <svg
                    className="mx-auto h-12 w-12 text-gray-400"
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M7 16a4 4 0 01-.88-7.903A5 5 0 1115.9 6L16 6a5 5 0 011 9.9M15 13l-3-3m0 0l-3 3m3-3v12"
                    />
                  </svg>
                  <p className="mt-2 text-sm text-gray-600">
                    Click to upload or drag and drop
                  </p>
                  <p className="mt-1 text-xs text-gray-500">PDF up to 10MB</p>
                </div>
              )}
            </label>
          </div>
        </div>

        {/* Request Details */}
        <div className="lio-card p-6 space-y-4">
          <h2 className="text-xl font-semibold tracking-tight text-ink mb-4">Request Details</h2>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Input
              label="Requestor Name *"
              value={requestorName}
              onChange={(e) => setRequestorName(e.target.value)}
              required
              placeholder="John Doe"
            />

            <Input
              label="Department"
              value={department}
              onChange={(e) => setDepartment(e.target.value)}
              placeholder="IT Department"
            />
          </div>

          <Input
            label="Title / Short Description *"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            required
            placeholder="Adobe Creative Cloud Subscription"
          />
        </div>

        {/* Vendor Information */}
        <div className="lio-card p-6 space-y-4">
          <h2 className="text-xl font-semibold tracking-tight text-ink mb-4">Vendor Information</h2>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Input
              label="Vendor Name *"
              value={vendorName}
              onChange={(e) => setVendorName(e.target.value)}
              required
              placeholder="Adobe Systems"
            />

            <Input
              label="Tax ID"
              value={vatId}
              onChange={(e) => setVatId(e.target.value)}
              placeholder="12-3456789"
            />
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-700 mb-2">
              Commodity Group *
            </label>
            <select
              value={commodityGroupId || ''}
              onChange={(e) => setCommodityGroupId(Number(e.target.value))}
              required
              className="w-full px-3 py-2 border border-gray-300 rounded-lg text-gray-900 focus:ring-2 focus:ring-accent-deep/60 focus:border-accent-deep/40"
            >
              <option value="">
                {commodityGroups ? 'Select a commodity group' : 'Loading...'}
              </option>
              {commodityGroups?.map((group) => (
                <option key={group.id} value={group.id}>
                  {group.id} - {group.category} - {group.name}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Order Lines */}
        <div className="lio-card p-6">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-xl font-semibold tracking-tight text-ink">Order Lines *</h2>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                onClick={() => checkCatalog(orderLines)}
                variant="outline"
                size="sm"
                disabled={checkingCatalog || orderLines.length === 0}
              >
                {checkingCatalog ? 'Checking catalog…' : 'Check catalog prices'}
              </Button>
              <Button type="button" onClick={addOrderLine} variant="outline" size="sm">
                + Add Line
              </Button>
            </div>
          </div>

          {catalogError && (
            <Alert variant="error" className="mb-4">
              {catalogError}
            </Alert>
          )}
          {catalogSummary.lines > 0 && (
            <Alert variant="warning" className="mb-4">
              {catalogSummary.lines} line{catalogSummary.lines === 1 ? ' is' : 's are'} available
              in your catalog at negotiated prices
              {catalogSummary.savings > 0 ? ` (up to ${usd(catalogSummary.savings)} cheaper)` : ''}.
              Your approver will see this and may reject the request.
            </Alert>
          )}

          {orderLines.length === 0 ? (
            <div className="text-center py-8 text-gray-500">
              No order lines yet. Add one to get started.
            </div>
          ) : (
            <div className="space-y-4">
              {orderLines.map((line, index) => (
                <div key={index} className="border border-gray-200 rounded-lg p-4">
                  <div className="flex items-start justify-between mb-4">
                    <h3 className="text-sm font-medium text-gray-700">Line {index + 1}</h3>
                    <button
                      type="button"
                      onClick={() => removeOrderLine(index)}
                      className="text-red-600 hover:text-red-700 text-sm"
                    >
                      Remove
                    </button>
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-4">
                    <div className="lg:col-span-2">
                      <Input
                        label="Description"
                        value={line.positionDescription}
                        onChange={(e) =>
                          updateOrderLine(index, 'positionDescription', e.target.value)
                        }
                        required
                        placeholder="Item description"
                      />
                    </div>

                    <Input
                      label="Unit Price ($)"
                      type="number"
                      step="0.01"
                      value={line.unitPrice}
                      onChange={(e) =>
                        updateOrderLine(index, 'unitPrice', parseFloat(e.target.value) || 0)
                      }
                      required
                    />

                    <Input
                      label="Amount"
                      type="number"
                      step="0.01"
                      value={line.amount}
                      onChange={(e) =>
                        updateOrderLine(index, 'amount', parseFloat(e.target.value) || 1)
                      }
                      required
                    />

                    <Input
                      label="Unit"
                      value={line.unit}
                      onChange={(e) => updateOrderLine(index, 'unit', e.target.value)}
                      required
                      placeholder="pcs, licenses, etc."
                    />
                  </div>

                  <div className="mt-2 text-right">
                    <span className="text-sm text-gray-600">Total: </span>
                    <span className="text-lg font-semibold tracking-tight text-ink">
                      ${line.totalPrice.toFixed(2)}
                    </span>
                  </div>

                  {!line.suggestionsDismissed && line.suggestions && (
                    <CatalogAlternatives
                      alternatives={line.suggestions}
                      audience="requester"
                      onDismiss={() =>
                        setOrderLines((current) =>
                          current.map((l, i) => (i === index ? { ...l, suggestionsDismissed: true } : l))
                        )
                      }
                    />
                  )}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Total Cost */}
        <div className="bg-accent-soft/20 border-2 border-accent/40 rounded-lg p-6">
          <div className="flex items-center justify-between">
            <span className="text-lg font-medium text-gray-900">Total Cost</span>
            <span className="text-3xl font-bold text-accent-deep">
              ${totalCost.toFixed(2)}
            </span>
          </div>
        </div>

        {/* Submit */}
        <div className="flex items-center justify-end space-x-4">
          <Button
            type="button"
            variant="outline"
            onClick={() => router.back()}
          >
            Cancel
          </Button>
          <Button type="submit" size="lg" disabled={submitting}>
            {submitting ? 'Checking catalog and saving…' : 'Create Request'}
          </Button>
        </div>
      </form>
    </div>
  );
}

