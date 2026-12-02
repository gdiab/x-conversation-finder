import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { WatchList } from './WatchList';
import { listWatches } from '../api/client';
import type { Watch, WatchList as WatchListType } from '../api/client';

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>();
  return { ...actual, listWatches: vi.fn() };
});

const listMock = vi.mocked(listWatches);

function watch(overrides: Partial<Watch> = {}): Watch {
  return {
    workflow_id: 'watch:founder:agents',
    account: 'founder',
    topic: 'agents',
    state: 'running',
    started_at: '2026-12-01T10:00:00+00:00',
    closed_at: null,
    status: {
      iteration: 2,
      poll_interval_hours: 3,
      consecutive_search_failures: 0,
      last_search_error: null,
      last_search_error_at: null,
      budget_paused_at: null,
      budget_pause_reason: null,
      stop_requested: false,
    },
    status_error: null,
    search_warning: false,
    budget_paused: false,
    ...overrides,
  };
}

function failing(failures: number, warning: boolean): Watch {
  return watch({
    workflow_id: 'watch:founder:flaky',
    topic: 'flaky',
    search_warning: warning,
    status: {
      iteration: 1,
      poll_interval_hours: 3,
      consecutive_search_failures: failures,
      last_search_error: 'ConnectError: [Errno 8] nodename nor servname provided',
      last_search_error_at: '2026-12-02T16:36:19+00:00',
      budget_paused_at: null,
      budget_pause_reason: null,
      stop_requested: false,
    },
  });
}

const listOf = (...watches: Watch[]): WatchListType => ({ watches, search_failure_warning_threshold: 3 });

beforeEach(() => {
  vi.clearAllMocks();
});

const row = async (name: RegExp) => screen.findByRole('listitem', { name });

describe('WatchList', () => {
  it('shows a healthy watch as running, with no warning', async () => {
    listMock.mockResolvedValue(listOf(watch()));
    render(<WatchList />);

    const item = await row(/agents \(founder\)/);
    expect(within(item).getByText('Running')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Watches \(1\)/ })).toBeInTheDocument();
  });

  it('warns about a watch whose searches failed the threshold number of times in a row', async () => {
    listMock.mockResolvedValue(listOf(watch(), failing(3, true)));
    render(<WatchList />);

    const item = await row(/flaky \(founder\)/);
    expect(within(item).getByText('Searches failing')).toBeInTheDocument();
    expect(within(item).getByText(/The last 3 searches failed \(at least 3 in a row\)/)).toBeInTheDocument();
    expect(within(item).getByText(/ConnectError: \[Errno 8\]/)).toBeInTheDocument();
    expect(within(item).getByText(/keeps searching at each poll/)).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /1 need attention/ })).toBeInTheDocument();
  });

  it('notes a failure below the threshold without the warning', async () => {
    listMock.mockResolvedValue(listOf(failing(1, false)));
    render(<WatchList />);

    const item = await row(/flaky \(founder\)/);
    expect(within(item).getByText('Running')).toBeInTheDocument();
    expect(within(item).getByText(/The last search failed \(1 in a row\)/)).toBeInTheDocument();
    expect(within(item).queryByText(/keeps searching at each poll/)).not.toBeInTheDocument();
    expect(screen.queryByText(/need attention/)).not.toBeInTheDocument();
  });

  it('shows a failed watch and how to restart it', async () => {
    listMock.mockResolvedValue(listOf(watch({ state: 'failed', status: null, closed_at: '2026-12-02T16:36:19+00:00' })));
    render(<WatchList />);

    const item = await row(/agents \(founder\)/);
    expect(within(item).getByText('Failed')).toBeInTheDocument();
    expect(within(item).getByText(/start the\s+watch again from the form/)).toBeInTheDocument();
  });

  it('says when a running watch could not report its health', async () => {
    listMock.mockResolvedValue(listOf(watch({ status: null, status_error: 'The watch did not answer in time. Is the worker running?' })));
    render(<WatchList />);

    const item = await row(/agents \(founder\)/);
    expect(within(item).getByText(/Search health unknown: The watch did not answer in time/)).toBeInTheDocument();
    // not shown as healthy: it may not be searching
    expect(within(item).getByText('Health unknown')).toBeInTheDocument();
    expect(within(item).queryByText('Running')).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: /1 need attention/ })).toBeInTheDocument();
  });

  it('shows a load error and loads again on Refresh', async () => {
    const user = userEvent.setup();
    listMock.mockRejectedValueOnce(new Error('Failed to load watches: Temporal client not connected'));
    listMock.mockResolvedValueOnce(listOf());
    render(<WatchList />);

    expect(await screen.findByText(/Temporal client not connected/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Refresh watches' }));
    expect(await screen.findByText('No watches are running.')).toBeInTheDocument();
    expect(screen.queryByText(/Temporal client not connected/)).not.toBeInTheDocument();
  });

  it('loads again when a watch is started (refreshKey changes)', async () => {
    listMock.mockResolvedValueOnce(listOf());
    listMock.mockResolvedValueOnce(listOf(watch()));
    const { rerender } = render(<WatchList refreshKey={0} />);
    expect(await screen.findByText('No watches are running.')).toBeInTheDocument();

    rerender(<WatchList refreshKey={1} />);
    expect(await row(/agents \(founder\)/)).toBeInTheDocument();
    expect(listMock).toHaveBeenCalledTimes(2);
  });

  it('keeps the newest answer when an older one arrives late', async () => {
    let finishStale: (value: WatchListType) => void = () => {};
    listMock.mockReturnValueOnce(new Promise((resolve) => { finishStale = resolve; }));
    listMock.mockResolvedValueOnce(listOf(failing(4, true)));
    const { rerender } = render(<WatchList refreshKey={0} />);

    rerender(<WatchList refreshKey={1} />);
    expect(await row(/flaky \(founder\)/)).toBeInTheDocument();
    await act(async () => finishStale(listOf()));
    expect(screen.getByRole('listitem', { name: /flaky \(founder\)/ })).toBeInTheDocument();
    expect(screen.queryByText('No watches are running.')).not.toBeInTheDocument();
  });

  it('loads again when the tab becomes visible', async () => {
    listMock.mockResolvedValueOnce(listOf(watch()));
    listMock.mockResolvedValueOnce(listOf(watch(), failing(3, true)));
    render(<WatchList />);
    expect(await row(/agents \(founder\)/)).toBeInTheDocument();

    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(await row(/flaky \(founder\)/)).toBeInTheDocument();
    expect(listMock).toHaveBeenCalledTimes(2);
  });

  it('shows a budget pause without counting it as a failed search', async () => {
    const base = watch();
    listMock.mockResolvedValue(listOf(watch({
      budget_paused: true,
      status: {
        ...base.status!,
        budget_paused_at: '2026-12-02T15:00:00+00:00',
        budget_pause_reason: 'BudgetExceeded: Budget kill switch enabled in database',
      },
    })));
    render(<WatchList />);

    const item = await row(/agents \(founder\)/);
    expect(within(item).getByText('Budget refused')).toBeInTheDocument();
    // the reason, and no promise that a kill switch resets by itself
    expect(within(item).getByText(/Budget kill switch enabled in database/)).toBeInTheDocument();
    expect(within(item).getByText(/the kill switch stays on until it is turned off/)).toBeInTheDocument();
    expect(within(item).queryByText(/searches failed/)).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: /1 need attention/ })).toBeInTheDocument();
  });
});
