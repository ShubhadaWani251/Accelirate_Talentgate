import { uploadRecordingChunk } from '../../../api/examApi';

// A chunk that fails to upload used to be logged to the console and thrown away. The recording
// it belonged to then arrived with a silent gap - or, when storage was unreachable for a while,
// almost empty - and nothing anywhere said so. This queue is the fix: a failed chunk is kept and
// retried until it lands, in order, without the exam noticing.
//
// IN ORDER is not a nicety. These are blocks of one Append Blob; appending chunk 5 before chunk
// 4 produces a file whose video is out of sequence, which is worse than a gap because nothing
// about it looks wrong. So retries are strictly serial: nothing after a failed chunk is sent
// until that chunk lands.

// Backoff between attempts, in milliseconds, then steady at the last value. Starts well under
// the 30s chunk interval so a one-off blip is recovered before the next chunk even arrives, and
// tops out high enough that a storage account that is simply unreachable is not hammered for the
// length of an exam.
const BACKOFF_MS = [2000, 5000, 15000, 30000, 60000];

// About twenty minutes of footage at the configured bitrate. A cap is unavoidable: an exam whose
// uploads never succeed would otherwise hold the entire recording in memory, and a tab killed
// for memory loses EVERYTHING, which is strictly worse than losing the oldest minutes. Dropping
// the oldest rather than refusing the newest keeps the end of the exam - the part most likely to
// matter in a dispute.
const MAX_PENDING_CHUNKS = 40;

let pending = [];
let draining = false;
let attempt = 0;
let droppedChunks = 0;
let timer = null;

function backoffFor(n) {
  return BACKOFF_MS[Math.min(n, BACKOFF_MS.length - 1)];
}

/** Chunks waiting to upload, and how many were dropped for the cap. For reporting, not control. */
export function queueStats() {
  return { pending: pending.length, dropped: droppedChunks };
}

async function drain() {
  if (draining || pending.length === 0) return;
  draining = true;
  try {
    while (pending.length > 0) {
      // Peeked, not shifted: a chunk leaves the queue only once it has actually landed, so a
      // failure mid-flight cannot lose it.
      const ok = await uploadRecordingChunk(pending[0]);
      if (!ok) {
        const wait = backoffFor(attempt);
        attempt += 1;
        timer = setTimeout(() => { timer = null; drain(); }, wait);
        return;
      }
      pending.shift();
      attempt = 0;
    }
  } finally {
    draining = false;
  }
}

/**
 * Hands a chunk to the queue. Returns immediately - uploading is never on the recorder's path.
 *
 * Deliberately not awaited by the caller: MediaRecorder fires ondataavailable on its own
 * schedule and must not be made to wait on a network round trip, least of all a retrying one.
 */
export function enqueueChunk(blob) {
  if (!blob || blob.size === 0) return;
  if (pending.length >= MAX_PENDING_CHUNKS) {
    pending.shift();
    droppedChunks += 1;
    // Warned once per drop so the gap is visible in a support session rather than inferred later
    // from a recording that is mysteriously short.
    console.warn('[proctoring] recording buffer full - dropped the oldest pending chunk',
      queueStats());
  }
  pending.push(blob);
  // Only start a drain when no retry is already scheduled. Without this check the next chunk
  // (one every 30s) restarts draining immediately and the backoff never grows past a single
  // chunk interval - the pending timer already owns when the next attempt happens.
  if (!timer) drain();
}

/**
 * Pushes whatever is still queued, for the end of the exam.
 *
 * Resolves when the queue empties or `timeoutMs` passes, whichever comes first - a candidate must
 * never be held on a submitted exam waiting for footage to upload. Whatever has not gone by then
 * is lost, which is the trade this cap exists to bound: their submission is already safe, and the
 * recording is evidence about an exam that is now over.
 */
export async function flushQueue(timeoutMs = 20000) {
  if (timer) { clearTimeout(timer); timer = null; }
  attempt = 0;
  const deadline = Date.now() + timeoutMs;
  // Let any in-flight drain finish first. Both loops send pending[0] and only shift on success,
  // so running them at once would append the same chunk twice - and in an append blob that is
  // the same seconds of footage recorded twice over, which is worse than a gap because nothing
  // about the file looks wrong.
  while (draining && Date.now() < deadline) {
    await new Promise((resolve) => { setTimeout(resolve, 100); });
  }
  draining = true;
  try {
  while (pending.length > 0 && Date.now() < deadline) {
    // allowServerFallback: the exam has been submitted, so Django carrying a few
    // megabytes can no longer slow anybody's exam - and a chunk that never reaches
    // storage is evidence lost for good.
    const ok = await uploadRecordingChunk(pending[0], { allowServerFallback: true });
    if (ok) pending.shift();
    else await new Promise((resolve) => { setTimeout(resolve, 1000); });
  }
  } finally {
    draining = false;
  }
  return queueStats();
}

/** Clears everything. For a new attempt in the same tab - stale chunks belong to no recording. */
export function resetQueue() {
  if (timer) { clearTimeout(timer); timer = null; }
  pending = [];
  draining = false;
  attempt = 0;
  droppedChunks = 0;
}
