/**
 * Watches: each watch's search health.
 *
 * A watch keeps polling when a search fails for a reason that can pass (the
 * network is down, X is unavailable or rate limits). After
 * `search_failure_warning_threshold` such failures in a row it finds nothing,
 * so it is flagged here. A watch that failed for good (X refused the request,
 * or an unexpected error) is listed as failed until it is restarted.
 */

import { Banner, Button, Section, Tag } from '@outpost/ds';
import { useEffect, useRef, useState } from 'react';
import { listWatches } from '../api/client';
import type { Watch, WatchList as WatchListType } from '../api/client';

const REFRESH_MS = 60000;

function when(iso: string | null): string {
  if (!iso) return 'unknown time';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

function WatchRow({ watch, threshold }: { watch: Watch; threshold: number }) {
  const failures = watch.status?.consecutive_search_failures ?? 0;
  const label = `${watch.topic} (${watch.account})`;
  return (
    <li className="wl__item" aria-label={label}>
      <div className="wl__head">
        <span className="wl__topic">{watch.topic}</span>
        <span className="app-muted">@{watch.account}</span>
        {watch.state === 'failed' ? (
          <Tag accent="oxide">Failed</Tag>
        ) : watch.search_warning ? (
          <Tag accent="caution">Searches failing</Tag>
        ) : watch.budget_paused ? (
          <Tag accent="caution">Budget refused</Tag>
        ) : watch.status_error ? (
          <Tag accent="caution">Health unknown</Tag>
        ) : (
          <Tag accent="moss">Running</Tag>
        )}
      </div>

      {watch.state === 'failed' && (
        <Banner tone="critical">
          This watch stopped at {when(watch.closed_at)} after an error it cannot recover from (for example
          X refused the request). It finds no new posts. Check the error in the Temporal UI, then start the
          watch again from the form.
        </Banner>
      )}

      {watch.state === 'running' && watch.search_warning && (
        <Banner tone="warning">
          The last {failures} searches failed (at least {threshold} in a row), so this watch has found no
          new posts since then. It keeps searching at each poll. Last error at{' '}
          {when(watch.status?.last_search_error_at ?? null)}: {watch.status?.last_search_error}
        </Banner>
      )}

      {watch.state === 'running' && !watch.search_warning && failures > 0 && (
        <p className="app-muted">
          The last search failed ({failures} in a row): {watch.status?.last_search_error}. It searches
          again at the next poll.
        </p>
      )}

      {watch.state === 'running' && watch.budget_paused && (
        <Banner tone="warning">
          The X budget refused this watch's last search at {when(watch.status?.budget_paused_at ?? null)}:{' '}
          {watch.status?.budget_pause_reason}. It tries again at each poll. A daily cap resets at midnight
          UTC; the kill switch stays on until it is turned off.
        </Banner>
      )}

      {watch.state === 'running' && watch.status_error && (
        <p className="app-muted">Search health unknown: {watch.status_error}</p>
      )}
    </li>
  );
}

/** `refreshKey`: the list loads again when it changes (a watch was started). */
export function WatchList({ refreshKey = 0 }: { refreshKey?: number }) {
  const [list, setList] = useState<WatchListType | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  // only the latest request may set the list (a slow answer must not
  // replace a newer one)
  const latest = useRef(0);

  const load = async () => {
    const request = ++latest.current;
    setLoading(true);
    try {
      const result = await listWatches();
      if (request !== latest.current) return;
      setList(result);
      setError(null);
    } catch (err) {
      if (request !== latest.current) return;
      setError(err instanceof Error ? err.message : 'Failed to load watches');
    } finally {
      if (request === latest.current) setLoading(false);
    }
  };

  useEffect(() => {
    load();
    const interval = setInterval(() => {
      if (document.visibilityState !== 'hidden') load();
    }, REFRESH_MS);
    // back on the tab: show the current health, not the one from before
    const onVisible = () => {
      if (document.visibilityState !== 'hidden') load();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(interval);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);

  useEffect(() => {
    if (refreshKey > 0) load();
  }, [refreshKey]);

  const watches = list?.watches ?? [];
  // a running watch whose health could not be read may not be searching
  const flagged = watches.filter(
    (w) => w.state === 'failed' || w.search_warning || w.budget_paused || (w.state === 'running' && w.status_error),
  ).length;

  return (
    <Section intensity="instrument" className="op-panel wl" aria-labelledby="wl-title">
      <div className="op-panel-head wl__bar">
        <h2 id="wl-title" className="app-section-title" style={{ fontSize: '22px' }}>
          Watches{list ? ` (${watches.length})` : ''}
          {flagged > 0 && <span className="wl__flagged"> · {flagged} need attention</span>}
        </h2>
        <Button variant="ghost" size="sm" onClick={load} disabled={loading}>
          Refresh watches
        </Button>
      </div>

      <div className="op-panel__body">
        {error && <Banner tone="critical">{error}</Banner>}
        {list === null ? (
          !error && <p className="app-muted">Loading watches...</p>
        ) : watches.length === 0 ? (
          <p className="app-muted">No watches are running.</p>
        ) : (
          <ul aria-label="Watches" className="wl__list">
            {watches.map((watch) => (
              <WatchRow
                key={`${watch.workflow_id}:${watch.state}`}
                watch={watch}
                threshold={list.search_failure_warning_threshold}
              />
            ))}
          </ul>
        )}
      </div>
    </Section>
  );
}
