/**
 * The author's own thread around the matched post, shown in the card's
 * "Original Post" box: the author's earlier posts above the post, their
 * follow-ups below it, so the founder sees what the reply responds to. The
 * plan and the draft were written with the same posts as context.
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

/** A short label for a card in the queue: "2 before, 1 after" (empty without a thread). */
export function threadSummary(thread: AuthorThread | null | undefined): string {
  const { earlier, later } = threadPostCount(thread);
  if (earlier + later === 0) {
    return '';
  }
  const parts = [];
  if (earlier) parts.push(`${earlier} before`);
  if (later) parts.push(`${later} after`);
  return `In the author's thread: ${parts.join(', ')}`;
}

interface ThreadPostsProps {
  thread: AuthorThread | null | undefined;
  position: 'earlier' | 'later';
}

/** The author's posts before (or after) the matched post, oldest first. */
export function AuthorThreadPosts({ thread, position }: ThreadPostsProps) {
  const { earlier, later } = threadPostCount(thread);
  if (!thread || (position === 'earlier' ? earlier : later) === 0) {
    return null;
  }
  const posts: ThreadPost[] = position === 'earlier' ? thread.earlier : thread.later;
  const incomplete = position === 'earlier' ? thread.earlier_complete === false : thread.later_complete === false;
  const label = position === 'earlier' ? 'Earlier in the thread' : 'Later in the thread';
  return (
    <div className={`rq-thread rq-thread--${position}`} data-slot={`thread-${position}`}>
      <div className="app-label">{label}</div>
      {position === 'earlier' && incomplete && (
        <div className="ev-note">Earlier posts of the thread were not read.</div>
      )}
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
      {position === 'later' && incomplete && (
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
      The author's thread around this post was not read{reason}: the plan and draft saw this post alone.
    </div>
  );
}
