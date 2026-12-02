import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { AuthorThread } from '../api/client';
import { AuthorThreadNote, AuthorThreadPosts, threadShown, threadSummary } from './AuthorThread';
import { ReviewCard } from './ReviewCard';
import { makeCard, makeEvidence } from '../test/fixtures';

// Synthetic thread posts around the card's post
function makeThread(overrides: Partial<AuthorThread> = {}): AuthorThread {
  return {
    status: 'read',
    earlier: [
      { id: '3001', text: 'Synthetic thread part one.', url: 'https://x.com/synthetic_writer/status/3001' },
      { id: '3002', text: 'Synthetic thread part two.', url: 'https://x.com/synthetic_writer/status/3002' },
    ],
    later: [{ id: '3004', text: 'Synthetic thread part four.', url: 'https://x.com/synthetic_writer/status/3004' }],
    earlier_complete: true,
    later_complete: true,
    ...overrides,
  };
}

function openCard(thread: AuthorThread | null, postOverrides = {}) {
  const card = makeCard({ evidence: makeEvidence({ author_thread: thread }) });
  render(<ReviewCard card={{ ...card, post: { ...card.post, ...postOverrides } }} onUpdate={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: /^Review/ }));
  return within(screen.getByRole('dialog'));
}

describe('AuthorThread', () => {
  it('shows the earlier posts above the post and the follow-ups below it, oldest first', () => {
    const dialog = openCard(makeThread());
    const earlier = dialog.getByText('Earlier in the thread').parentElement!;
    const later = dialog.getByText('Later in the thread').parentElement!;
    expect(within(earlier).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      expect.stringContaining('Synthetic thread part one.'),
      expect.stringContaining('Synthetic thread part two.'),
    ]);
    expect(within(later).getByText('Synthetic thread part four.')).toBeInTheDocument();
    const matched = dialog.getByText('The post this reply answers').parentElement!;
    // Document order: earlier, the post, later
    expect(earlier.compareDocumentPosition(matched) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(matched.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('says in the queue that the post is part of a thread', () => {
    render(<ReviewCard card={makeCard({ evidence: makeEvidence({ author_thread: makeThread() }) })} onUpdate={vi.fn()} />);
    expect(screen.getByText(/In the author's thread: 2 before, 1 after/)).toBeInTheDocument();
  });

  it.each([
    ['no thread', null],
    ['not in a thread', { status: 'not_in_thread', earlier: [], later: [] }],
    ['a thread with no other posts', { status: 'read', earlier: [], later: [] }],
  ])('shows the post alone for %s', (_name, thread) => {
    const dialog = openCard(thread as AuthorThread | null);
    expect(dialog.queryByText('Earlier in the thread')).toBeNull();
    expect(dialog.queryByText('Later in the thread')).toBeNull();
    expect(dialog.queryByText('The post this reply answers')).toBeNull();
    expect(threadSummary(thread as AuthorThread | null)).toBe('');
  });

  it('marks a thread read only in part', () => {
    render(
      <>
        <AuthorThreadPosts thread={makeThread({ earlier_complete: false })} position="earlier" />
        <AuthorThreadPosts thread={makeThread({ later_complete: false })} position="later" />
      </>,
    );
    expect(screen.getByText('Earlier posts of the thread were not all read.')).toBeInTheDocument();
    expect(screen.getByText('Later posts of the thread may not all be shown.')).toBeInTheDocument();
  });

  it.each([
    ['earlier', { earlier: [], earlier_complete: false }, 'Earlier posts of the thread were not all read.'],
    ['later', { later: [], later_complete: false }, 'Later posts of the thread may not all be shown.'],
  ])('says a side was not read in full even when it kept no post (%s)', (_side, overrides, note) => {
    const thread = makeThread({ earlier: [], later: [], ...overrides });
    const dialog = openCard(thread);
    expect(dialog.getByText(note)).toBeInTheDocument();
    expect(dialog.getByText('The post this reply answers')).toBeInTheDocument();
    expect(threadSummary(thread)).toBe("In the author's thread: not all of it read");
  });

  it('says when the thread could not be read', () => {
    render(<AuthorThreadNote thread={{ status: 'not_read', earlier: [], later: [], not_read_reason: 'BudgetExceeded' }} />);
    expect(screen.getByRole('note')).toHaveTextContent(
      "The author's thread around this post was not read (BudgetExceeded): the plan and draft were written without it.",
    );
  });

  it('shows nothing when the thread step is turned off', () => {
    const off = { status: 'off', earlier: [], later: [] };
    const { container } = render(<AuthorThreadNote thread={off} />);
    expect(container).toBeEmptyDOMElement();
    expect(threadShown(off)).toBe(false);
    expect(threadSummary(off)).toBe('');
  });

  it('links a thread post only to X over https', () => {
    render(
      <AuthorThreadPosts
        thread={makeThread({
          earlier: [
            { id: '1', text: 'Linked.', url: 'https://x.com/synthetic_writer/status/1' },
            { id: '2', text: 'Not linked.', url: 'javascript:alert(1)' },
            { id: '3', text: 'Not linked either.', url: 'https://example.com/status/3' },
          ],
        })}
        position="earlier"
      />,
    );
    const links = screen.getAllByRole('link');
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute('href', 'https://x.com/synthetic_writer/status/1');
  });

  it('shows no thread once the post is removed, even from a stale card', () => {
    const dialog = openCard(makeThread(), { text_removed: true, text: '[removed - post deleted]' });
    expect(dialog.queryByText('Synthetic thread part one.')).toBeNull();
    expect(dialog.queryByText('Earlier in the thread')).toBeNull();
  });
});
