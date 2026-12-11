'use client';

import { useState, useEffect } from 'react';
import * as api from '@/lib/api';
import { MemberAutoApproval } from './MemberAutoApproval';
import { Button, Input, Alert } from '@/components/base';
import type { OrganizationMemberWithProfile, OrganizationInvite } from '@/types/database';

type Tab = 'members' | 'settings';

const ROLE_BADGES: Record<string, string> = {
  admin: 'bg-ink text-white',
  buyer: 'bg-accent-soft/40 text-accent-deep',
  requester: 'bg-ink-800/[0.06] text-ink/70',
};

export default function OrganizationPage() {
  const [tab, setTab] = useState<Tab>('members');
  const [members, setMembers] = useState<OrganizationMemberWithProfile[]>([]);
  const [invites, setInvites] = useState<OrganizationInvite[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [inviteEmail, setInviteEmail] = useState('');
  const [inviteRole, setInviteRole] = useState<api.MemberRole>('requester');
  const [inviting, setInviting] = useState(false);
  const [organizationName, setOrganizationName] = useState<string>('');
  const [role, setRole] = useState<api.MemberRole | null>(null);
  const [requiredFields, setRequiredFields] = useState<api.ConfigurableRequiredField[]>([]);
  const [blockCatalogMatches, setBlockCatalogMatches] = useState(false);
  const [savingSettings, setSavingSettings] = useState(false);

  useEffect(() => {
    loadOrganization();
  }, []);

  const loadOrganization = async () => {
    setLoading(true);
    setError('');

    try {
      const org = await api.organizations.getMine();
      setOrganizationName(org.name);
      setRole(org.role);

      const [result, settings] = await Promise.all([
        api.organizations.getMembers(),
        api.organizations.getSettings(),
      ]);
      setMembers(result.members);
      setInvites(result.invites);
      setRequiredFields(settings.required_fields);
      applyApprovalSettings(settings);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load organization');
    }

    setLoading(false);
  };

  const handleInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');
    setInviting(true);

    if (!inviteEmail || !inviteEmail.includes('@')) {
      setError('Please enter a valid email address');
      setInviting(false);
      return;
    }

    try {
      await api.organizations.invite(inviteEmail, inviteRole);
      setSuccess(`Invitation sent to ${inviteEmail}`);
      setInviteEmail('');
      await loadOrganization(); // Reload to show new invite
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to send invitation');
    }

    setInviting(false);
  };

  const handleCancelInvite = async (inviteId: string) => {
    try {
      await api.organizations.cancelInvite(inviteId);
      setSuccess('Invitation cancelled');
      await loadOrganization();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to cancel invitation');
    }
  };

  const applyApprovalSettings = (settings: api.OrganizationSettings) => {
    setBlockCatalogMatches(settings.auto_approve_block_catalog_matches);
  };

  const [bulkLimit, setBulkLimit] = useState('2000');
  const [applyingAll, setApplyingAll] = useState(false);

  // Same limit for every current member (null = off for everyone).
  const applyLimitToAll = async (limit: number | null) => {
    if (limit !== null && (!Number.isFinite(limit) || limit <= 0)) {
      setError('The auto-approval limit must be a positive amount.');
      return;
    }
    const question =
      limit === null
        ? `Turn auto-approval off for all ${members.length} members?`
        : `Auto-approve requests under $${limit.toLocaleString('en-US')} for all ${members.length} members? ` +
          'This replaces their individual limits.';
    if (!window.confirm(question)) return;

    setApplyingAll(true);
    setError('');
    setSuccess('');
    try {
      const result = await api.organizations.updateAllMembers({ auto_approve_limit: limit });
      setMembers((current) =>
        current.map((m) => ({ ...m, auto_approve_limit: result.auto_approve_limit }))
      );
      setSuccess(
        limit === null
          ? `Auto-approval turned off for all ${result.updated} members`
          : `Requests under $${limit.toLocaleString('en-US')} are now auto-approved for all ${result.updated} members`
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update members');
    }
    setApplyingAll(false);
  };

  // Per member: who may auto-approve their own requests, and below what total.
  const saveMemberLimit = async (memberId: string, limit: number | null) => {
    setError('');
    setSuccess('');
    try {
      const updated = await api.organizations.updateMember(memberId, { auto_approve_limit: limit });
      setMembers((current) =>
        current.map((m) =>
          m.id === memberId ? { ...m, auto_approve_limit: updated.auto_approve_limit } : m
        )
      );
      setSuccess(
        limit === null
          ? 'Auto-approval turned off for this member'
          : `Requests by this member under $${limit.toLocaleString('en-US')} are now auto-approved`
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update member');
    }
  };

  // Saves only the approval settings sent; other settings are kept server-side.
  const saveApprovalSettings = async (changes: Partial<api.OrganizationSettings>) => {
    setSavingSettings(true);
    setError('');
    setSuccess('');
    try {
      const saved = await api.organizations.updateSettings(changes);
      applyApprovalSettings(saved);
      setSuccess('Settings updated');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update settings');
      await loadOrganization(); // revert to server state
    }
    setSavingSettings(false);
  };

  const REQUIRABLE_FIELDS: { key: api.ConfigurableRequiredField; label: string }[] = [
    { key: 'vat_id', label: 'Tax ID' },
    { key: 'department', label: 'Department' },
  ];

  const toggleRequiredField = async (field: api.ConfigurableRequiredField) => {
    const next = requiredFields.includes(field)
      ? requiredFields.filter((f) => f !== field)
      : [...requiredFields, field];
    setRequiredFields(next);
    setSavingSettings(true);
    setError('');
    setSuccess('');
    try {
      const saved = await api.organizations.updateSettings({ required_fields: next });
      setRequiredFields(saved.required_fields);
      setSuccess('Settings updated');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update settings');
      await loadOrganization(); // revert to server state
    }
    setSavingSettings(false);
  };

  if (loading) {
    return (
      <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
        <div className="flex items-center justify-center h-64">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-accent-deep"></div>
        </div>
      </div>
    );
  }

  // The whole page is for admins (the nav only shows it to them, but guard anyway).
  if (role !== null && role !== 'admin') {
    return (
      <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
        <Alert variant="info">
          Only organization admins can manage members and settings.
        </Alert>
      </div>
    );
  }

  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
      {/* Header */}
      <div className="mb-6">
        <h1 className="text-3xl font-semibold tracking-tight text-ink">{organizationName}</h1>
        <p className="text-ink/55 mt-1.5">
          Manage your organization&apos;s members and settings
        </p>
      </div>

      {/* Tabs */}
      <div className="flex gap-2 mb-6">
        {(
          [
            { key: 'members', label: 'Members' },
            { key: 'settings', label: 'Settings' },
          ] as { key: Tab; label: string }[]
        ).map((t) => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={`px-4 py-2 rounded-full text-sm font-medium transition-colors ${
              tab === t.key
                ? 'bg-ink text-white'
                : 'bg-white border border-line text-ink/70 hover:bg-ink-800/[0.03]'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {error && <Alert variant="error" className="mb-6">{error}</Alert>}
      {success && <Alert variant="success" className="mb-6">{success}</Alert>}

      {tab === 'members' && (
        <>
          {/* Invite Form */}
          <div className="lio-card p-6 mb-6">
            <h2 className="text-xl font-semibold tracking-tight text-ink mb-1">Invite New Member</h2>
            <p className="text-sm text-ink/50 mb-4">
              Invites are tracked in the app — no emails are sent.
            </p>
            <form onSubmit={handleInvite} className="flex flex-col sm:flex-row gap-3">
              <Input
                type="email"
                value={inviteEmail}
                onChange={(e) => setInviteEmail(e.target.value)}
                placeholder="colleague@example.com"
                className="flex-1"
                disabled={inviting}
              />
              <select
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value as api.MemberRole)}
                disabled={inviting}
                className="h-11 px-3.5 border border-line rounded-xl text-sm text-ink bg-white focus:outline-none focus:ring-2 focus:ring-accent-deep/60"
              >
                <option value="requester">Requester</option>
                <option value="buyer">Buyer</option>
                <option value="admin">Admin</option>
              </select>
              <Button type="submit" loading={inviting} disabled={inviting} className="min-w-[140px]">
                Send Invite
              </Button>
            </form>
          </div>

          {/* Current Members */}
          <div className="lio-card overflow-hidden mb-6">
            <div className="p-6 border-b border-line flex flex-wrap items-center justify-between gap-4">
              <h2 className="text-xl font-semibold tracking-tight text-ink">
                Members ({members.length})
              </h2>
              {members.length > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-sm text-ink">
                  <label htmlFor="bulk-auto-approve-limit">Auto-approve under $</label>
                  <input
                    id="bulk-auto-approve-limit"
                    type="number"
                    min="1"
                    step="1"
                    value={bulkLimit}
                    disabled={applyingAll}
                    onChange={(e) => setBulkLimit(e.target.value)}
                    className="w-24 rounded-lg border border-gray-300 px-2 py-1 text-sm text-gray-900"
                  />
                  <Button
                    type="button"
                    size="sm"
                    onClick={() => applyLimitToAll(Number(bulkLimit))}
                    disabled={applyingAll}
                  >
                    Apply to all
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => applyLimitToAll(null)}
                    disabled={applyingAll}
                  >
                    Turn off for all
                  </Button>
                </div>
              )}
            </div>
            <div className="divide-y divide-line">
              {members.length === 0 ? (
                <div className="p-6 text-center text-ink/50">No members found</div>
              ) : (
                members.map((member) => (
                  <div key={member.id} className="p-6 flex items-center justify-between">
                    <div>
                      <p className="text-sm font-medium text-ink">
                        {member.profiles?.full_name || 'Unknown User'}
                      </p>
                      <p className="text-sm text-ink/50">{member.profiles?.email}</p>
                    </div>
                    <div className="flex flex-wrap items-center justify-end gap-4">
                      <MemberAutoApproval
                        limit={member.auto_approve_limit ?? null}
                        onSave={(limit) => saveMemberLimit(member.id, limit)}
                      />
                      <span
                        className={`inline-flex px-3 py-1 text-xs font-semibold rounded-full ${
                          ROLE_BADGES[member.role] || ROLE_BADGES.requester
                        }`}
                      >
                        {member.role}
                      </span>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* Pending Invites */}
          {invites.length > 0 && (
            <div className="lio-card overflow-hidden">
              <div className="p-6 border-b border-line">
                <h2 className="text-xl font-semibold tracking-tight text-ink">
                  Pending Invites ({invites.length})
                </h2>
              </div>
              <div className="divide-y divide-line">
                {invites.map((invite) => (
                  <div key={invite.id} className="p-6 flex items-center justify-between gap-4">
                    <div className="min-w-0">
                      <p className="text-sm font-medium text-ink">{invite.email}</p>
                      <p className="text-sm text-ink/50">
                        Invited {new Date(invite.created_at).toLocaleDateString('en-US')} · as {invite.role}
                      </p>
                    </div>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => handleCancelInvite(invite.id)}
                    >
                      Cancel
                    </Button>
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}

      {tab === 'settings' && (
        <div className="lio-card p-6">
          <h2 className="text-xl font-semibold tracking-tight text-ink">Request Settings</h2>
          <p className="text-sm text-ink/55 mt-1 mb-4">
            Choose which optional fields are required when creating a request.
          </p>
          <div className="space-y-2">
            {REQUIRABLE_FIELDS.map((field) => {
              const checked = requiredFields.includes(field.key);
              return (
                <label
                  key={field.key}
                  className="flex items-center gap-3 rounded-xl border border-line px-4 py-3 cursor-pointer hover:bg-ink-800/[0.02]"
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={savingSettings}
                    onChange={() => toggleRequiredField(field.key)}
                    className="h-4 w-4 accent-accent-deep"
                  />
                  <span className="text-sm text-ink">Require {field.label}</span>
                </label>
              );
            })}
          </div>

          <h2 className="mt-8 text-xl font-semibold tracking-tight text-ink">Approvals</h2>
          <p className="text-sm text-ink/55 mt-1 mb-4">
            By default every request needs a buyer&apos;s approval. Who may auto-approve their own
            requests, and up to what total, is set per member under Members.
          </p>
          <label className="flex items-start gap-3 rounded-xl border border-line px-4 py-3 cursor-pointer hover:bg-ink-800/[0.02]">
            <input
              type="checkbox"
              checked={blockCatalogMatches}
              disabled={savingSettings}
              onChange={(e) =>
                saveApprovalSettings({ auto_approve_block_catalog_matches: e.target.checked })
              }
              className="mt-0.5 h-4 w-4 accent-accent-deep"
            />
            <span className="text-sm text-ink">
              No auto-approval when a negotiated price isn&apos;t used
              <span className="block text-ink/55">
                Applies to all members with auto-approval: a request still needs a buyer if an
                order line is available in your catalog at a negotiated price but the request
                doesn&apos;t use it.
              </span>
            </span>
          </label>
        </div>
      )}
    </div>
  );
}
