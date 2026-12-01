/**
 * The author's own thread around the matched post, shown in the card's
 * "Original Post" box: the author's earlier posts above the post, their
 * follow-ups below it, so the founder sees what the reply responds to. The
 * plan and a written draft were given the same posts as context (an
 * assembled draft is not: it sees only the plan).
 */

import type { AuthorThread, ThreadPost } from '../api/client';

/** A thread post's link, only as an https link to X (the card's own rule for its post link). */
function threadPostUrl(url?: string): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    const host = parsed.hostname.toLowerCase();
    return parsed.protocol === 'https:' && (host === 'x.com' || host === 'twitter.com') ? parsed.href : null;
  } catch {
    return null;
  }
}

export function threadPostCount(thread: AuthorThread | null | undefined): { earlier: number; later: number } {
  if (!thread || thread.status !== 'read') {
    return { earlier: 0, later: 0 };
  }
  return { earlier: thread.earlier?.length ?? 0, later: thread.later?.length ?? 0 };
}

function incomplete(thread: AuthorThread | null | undefined, position: 'earlier' | 'later'): boolean {
  if (!thread || thread.status !== 'read') return false;
  return position === 'earlier' ? thread.earlier_complete === false : thread.later_complete === false;
}

/** Whether the post is shown as part of the author's thread: posts around
 * it were kept, or a side of the thread could not be read in full. */
export function threadShown(thread: AuthorThread | null | undefined): boolean {
  const { earlier, later } = threadPostCount(thread);
  return earlier + later > 0 || incomplete(thread, 'earlier') || incomplete(thread, 'later');
}

/** A short label for a card in the queue: "2 before, 1 after" (empty without a thread). */
export function threadSummary(thread: AuthorThread | null | undefined): string {
  if (!threadShown(thread)) {
    return '';
  }
  const { earlier, later } = threadPostCount(thread);
  const parts = [];
  if (earlier) parts.push(`${earlier} before`);
  if (later) parts.push(`${later} after`);
  if (incomplete(thread, 'earlier') || incomplete(thread, 'later')) parts.push('not all of it read');
  return `In the author's thread: ${parts.join(', ')}`;
}

interface ThreadPostsProps {
  thread: AuthorThread | null | undefined;
  position: 'earlier' | 'later';
}

/** The author's posts before (or after) the matched post, oldest first. */
export function AuthorThreadPosts({ thread, position }: ThreadPostsProps) {
  const { earlier, later } = threadPostCount(thread);
  const missing = incomplete(thread, position);
  if (!thread || ((position === 'earlier' ? earlier : later) === 0 && !missing)) {
    return null;
  }
  const posts: ThreadPost[] = (position === 'earlier' ? thread.earlier : thread.later) ?? [];
  const label = position === 'earlier' ? 'Earlier in the thread' : 'Later in the thread';
  return (
    <div className={`rq-thread rq-thread--${position}`} data-slot={`thread-${position}`}>
      <div className="app-label">{label}</div>
      {position === 'earlier' && missing && (
        <div className="ev-note">Earlier posts of the thread were not all read.</div>
      )}
      {posts.length > 0 && (
        <ol className="rq-thread__list">
          {posts.map((post) => (
            <li key={post.id} className="rq-thread__post">
              <div className="rq-post__text">{post.text}</div>
              {threadPostUrl(post.url) && (
                <a
                  href={threadPostUrl(post.url) ?? undefined}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="app-link rq-thread__link"
                >
                  View on X →
                </a>
              )}
            </li>
          ))}
        </ol>
      )}
      {position === 'later' && missing && (
        <div className="ev-note">Later posts of the thread may not all be shown.</div>
      )}
    </div>
  );
}

/** Why no thread is shown when one was looked for and could not be read. */
export function AuthorThreadNote({ thread }: { thread: AuthorThread | null | undefined }) {
  if (!thread || thread.status !== 'not_read') {
    return null;
  }
  const reason = thread.not_read_reason ? ` (${thread.not_read_reason})` : '';
  return (
    <div role="note" className="ev-note">
      The author's thread around this post was not read{reason}: the plan and draft were written without it.
    </div>
  );
}
