import { useEffect, useState, useCallback } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api } from '../api';
import { Button } from '../components/ui/Button';
import { Card } from '../components/ui/Card';
import { useNotify } from '../context/NotificationContext';
import { useLoading } from '../context/LoadingContext';

function formatDt(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export default function LeadDetail() {
  const { id } = useParams();
  const notify = useNotify();
  const loading = useLoading();
  const [lead, setLead] = useState(null);
  const [error, setError] = useState(null);
  const [expandedEvents, setExpandedEvents] = useState(() => new Set());

  const toggleEvent = (index) => {
    setExpandedEvents((prev) => {
      const next = new Set(prev);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  const load = useCallback(async () => {
    loading.start();
    setError(null);
    try {
      const l = await api.get(`/leads/${id}`);
      setLead(l);
    } catch (e) {
      setError(e.message || 'Failed to load lead');
      notify({ type: 'error', message: 'Could not load lead' });
    } finally {
      loading.stop();
    }
  }, [id, loading, notify]);

  useEffect(() => {
    load();
  }, [load]);

  if (error && !lead) {
    return (
      <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-8">
        <h1 className="text-2xl font-semibold mb-4">Lead</h1>
        <p className="text-red-600">{error}</p>
        <Button as={Link} to="/leads" variant="outline">Back to Leads</Button>
      </div>
    );
  }

  if (!lead) {
    return (
      <div className="min-h-0 flex-1 overflow-y-auto p-8">
        <p className="text-gray-500">Loading…</p>
      </div>
    );
  }

  const customEntries = Object.entries(lead.custom_data || {});

  return (
    <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-8">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="text-sm text-gray-500 mb-1">
            <Link to="/leads" className="text-teal-500 hover:underline">Leads</Link>
            <span className="mx-2">/</span>
            <span className="font-mono text-xs">#{lead.id}</span>
          </div>
          <h1 className="text-2xl font-semibold">{lead.name || lead.email}</h1>
          <p className="text-gray-600 mt-1 font-mono text-sm">{lead.email}</p>
        </div>
      </div>

      <div className="flex flex-wrap gap-2 text-sm">
        {lead.email_verification_status && (
          <span className="bg-gray-200 dark:bg-gray-600 text-gray-800 dark:text-gray-100 rounded-full px-2 py-0.5">
            verify: {lead.email_verification_status}
          </span>
        )}
        {lead.provider && (
          <span className="bg-slate-100 text-slate-700 rounded-full px-2 py-0.5 text-xs">
            {lead.provider}
          </span>
        )}
      </div>

      <Card className="p-4">
        <h2 className="text-lg font-semibold mb-3 border-b border-gray-200 dark:border-gray-700 pb-2">
          Campaigns
        </h2>
        {lead.campaigns?.length ? (
          <ul className="space-y-3">
            {lead.campaigns.map((c) => (
              <li
                key={c.campaign_id}
                className="flex flex-col sm:flex-row sm:flex-wrap sm:items-baseline sm:justify-between gap-2 border-b border-gray-100 dark:border-gray-700 pb-2 last:border-0"
              >
                <div>
                  <Link
                    to={`/campaigns/${c.campaign_id}#leads`}
                    className="text-teal-600 hover:underline font-medium"
                  >
                    {c.campaign_name}
                  </Link>
                  <span className="text-xs text-gray-400 font-mono ml-2">{c.campaign_public_id}</span>
                </div>
                <div className="text-xs text-gray-600 flex flex-wrap gap-2">
                  <span className="rounded-full bg-gray-100 px-2 py-0.5">status: {c.status || 'active'}</span>
                  {c.interest && (
                    <span className="rounded-full bg-violet-50 text-violet-800 px-2 py-0.5">
                      interest: {c.interest}
                    </span>
                  )}
                  <span className="rounded-full bg-gray-50 px-2 py-0.5">
                    opened {c.opened ? 'yes' : 'no'} · clicked {c.clicked ? 'yes' : 'no'} · replied{' '}
                    {c.replied ? 'yes' : 'no'}
                  </span>
                  {c.sending_paused && (
                    <span className="rounded-full bg-amber-100 text-amber-900 px-2 py-0.5">paused</span>
                  )}
                </div>
                <span className="text-sm text-gray-500">enrolled {formatDt(c.enrolled_at)}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-gray-500 text-sm">Not enrolled in any campaign.</p>
        )}
      </Card>

      <Card className="p-4">
        <h2 className="text-lg font-semibold mb-3 border-b border-gray-200 dark:border-gray-700 pb-2">
          Custom data
        </h2>
        {customEntries.length ? (
          <table className="w-full table-auto border-collapse text-sm">
            <tbody>
              {customEntries.map(([k, v]) => (
                <tr key={k} className="even:bg-gray-50 dark:even:bg-gray-800/50">
                  <td className="border border-gray-200 dark:border-gray-600 px-2 py-1 font-medium text-gray-700 dark:text-gray-300">
                    {k}
                  </td>
                  <td className="border border-gray-200 dark:border-gray-600 px-2 py-1 font-mono text-xs break-all">
                    {typeof v === 'object' ? JSON.stringify(v) : String(v)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="text-gray-500 text-sm">No custom fields.</p>
        )}
      </Card>

      <Card className="p-4 overflow-auto">
        <h2 className="text-lg font-semibold mb-3 border-b border-gray-200 dark:border-gray-700 pb-2">
          Interactions
        </h2>
        <p className="text-xs text-gray-500 mb-3">
          Outbound sends and inbound messages associated with this lead's address (mirrored mail, mailbox sends and reply markers). Full threads: Unibox.
        </p>
        {lead.interactions?.length ? (
          <ul className="space-y-2 text-sm">
            {lead.interactions.map((row, i) => {
              const open = expandedEvents.has(i);
              const label =
                row.kind === 'sent_external'
                  ? 'Sent from mailbox'
                  : row.kind === 'reply_marker'
                    ? 'Reply'
                    : row.direction === 'outbound'
                      ? 'Sent'
                      : 'Received';
              const thread = row.thread_id
                ? `/unibox?thread=${encodeURIComponent(row.thread_id)}${row.inbox_id ? `&inbox=${row.inbox_id}` : ''}`
                : null;
              return (
                <li
                  key={`${row.at}-${row.kind}-${i}`}
                  className={`rounded-md border border-l-2 border-gray-200 dark:border-gray-700 ${
                    row.direction === 'outbound' ? 'border-l-teal-400' : 'border-l-violet-400'
                  }`}
                >
                  <div className="flex items-start gap-2">
                    <button
                      type="button"
                      onClick={() => toggleEvent(i)}
                      aria-expanded={open}
                      className="flex min-w-0 flex-1 items-start gap-2 rounded-md px-3 py-2.5 text-left hover:bg-gray-50 dark:hover:bg-gray-800/50"
                    >
                      <svg
                        viewBox="0 0 20 20"
                        fill="currentColor"
                        aria-hidden="true"
                        className={`mt-0.5 h-4 w-4 shrink-0 text-gray-400 transition-transform ${open ? 'rotate-90' : ''}`}
                      >
                        <path d="M7.5 5.5 12 10l-4.5 4.5-1-1L10 10 6.5 6.5z" />
                      </svg>
                      <span className="min-w-0 flex-1">
                        <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                          <span className="font-medium">{label}</span>
                          {row.subject && (
                            <span className="truncate text-gray-600 dark:text-gray-300">{row.subject}</span>
                          )}
                        </span>
                        <span className="mt-0.5 block text-xs text-gray-500">
                          {row.campaign_name ? `${row.campaign_name} · ` : ''}
                          {formatDt(row.at)}
                        </span>
                      </span>
                    </button>
                    {thread && (
                      <Link
                        to={thread}
                        className="mr-3 mt-2.5 shrink-0 whitespace-nowrap text-xs font-medium text-teal-600 hover:underline"
                      >
                        Unibox ↗
                      </Link>
                    )}
                  </div>
                  {open && (
                    <div className="border-t border-gray-100 px-3 py-2.5 dark:border-gray-800">
                      <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-gray-500 sm:grid-cols-4">
                        <div>
                          <dt>Channel</dt>
                          <dd className="text-gray-700 dark:text-gray-200">{row.channel || 'Quickly'}</dd>
                        </div>
                        <div>
                          <dt>Campaign</dt>
                          <dd className="text-gray-700 dark:text-gray-200">{row.campaign_name || '—'}</dd>
                        </div>
                        <div>
                          <dt>When</dt>
                          <dd className="text-gray-700 dark:text-gray-200">{formatDt(row.at)}</dd>
                        </div>
                        <div className="col-span-2 sm:col-span-1">
                          <dt>Message</dt>
                          <dd className="truncate font-mono" title={row.message_id || ''}>
                            {row.message_id || '—'}
                          </dd>
                        </div>
                      </dl>
                      {row.snippet && (
                        <p className="mt-2 whitespace-pre-wrap text-xs text-gray-600 dark:text-gray-300">
                          {row.snippet}
                        </p>
                      )}
                      {thread && (
                        <Link to={thread} className="mt-2 inline-block text-xs font-medium text-teal-600 hover:underline">
                          Open in Unibox →
                        </Link>
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="text-gray-500 text-sm">No interaction history yet.</p>
        )}
      </Card>
    </div>
  );
}
