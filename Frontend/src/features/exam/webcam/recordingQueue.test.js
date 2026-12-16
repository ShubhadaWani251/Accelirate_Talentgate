import {
  afterEach, beforeEach, describe, expect, it, vi,
} from 'vitest';

import { enqueueChunk, flushQueue, queueStats, resetQueue } from './recordingQueue';
import { uploadRecordingChunk } from '../../../api/examApi';

// The queue's whole job is to not lose a chunk, so the uploader is the one thing mocked - every
// test here is about what the queue does with success and failure, not about HTTP.
vi.mock('../../../api/examApi', () => ({ uploadRecordingChunk: vi.fn() }));

// Blobs stand in as plain objects carrying a size and an identity. The queue only ever checks
// `size` and passes the value through, so nothing here needs a real Blob - and jsdom's is not
// available in a bare node environment anyway.
const chunk = (id) => ({ id, size: 1000 });
const idsSentTo = (mock) => mock.mock.calls.map(([blob]) => blob.id);

/** Lets queued microtasks and any due timers run, repeatedly, so a drain can finish. */
async function settle(times = 12) {
  for (let i = 0; i < times; i += 1) {
    await vi.advanceTimersByTimeAsync(0);
    await Promise.resolve();
  }
}

describe('the recording queue', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetQueue();
    uploadRecordingChunk.mockReset();
  });

  afterEach(() => {
    resetQueue();
    vi.useRealTimers();
  });

  describe('when uploads are working', () => {
    it('sends each chunk and keeps nothing', async () => {
      uploadRecordingChunk.mockResolvedValue(true);

      enqueueChunk(chunk('a'));
      enqueueChunk(chunk('b'));
      await settle();

      expect(idsSentTo(uploadRecordingChunk)).toEqual(['a', 'b']);
      expect(queueStats().pending).toBe(0);
    });

    it('never offers the server fallback during the exam', async () => {
      // Pushing video through Django is what starved the exam of request slots. A chunk that
      // cannot reach storage waits; it does not get handed to the server mid-exam.
      uploadRecordingChunk.mockResolvedValue(true);

      enqueueChunk(chunk('a'));
      await settle();

      const [, options] = uploadRecordingChunk.mock.calls[0];
      expect(options?.allowServerFallback ?? false).toBe(false);
    });
  });

  describe('when an upload fails', () => {
    it('keeps the chunk instead of dropping it', async () => {
      // The bug this replaces: a failure was logged to the console and the chunk thrown away,
      // so the recording arrived with a silent gap and nothing said so.
      uploadRecordingChunk.mockResolvedValue(false);

      enqueueChunk(chunk('a'));
      await settle();

      expect(queueStats().pending).toBe(1);
    });

    it('retries after a backoff and the chunk lands', async () => {
      uploadRecordingChunk.mockResolvedValueOnce(false).mockResolvedValue(true);

      enqueueChunk(chunk('a'));
      await settle();
      expect(queueStats().pending).toBe(1);

      await vi.advanceTimersByTimeAsync(2000);
      await settle();

      expect(queueStats().pending).toBe(0);
      expect(idsSentTo(uploadRecordingChunk)).toEqual(['a', 'a']);
    });

    it('holds later chunks behind the failed one', async () => {
      // Order is not cosmetic: these are blocks of ONE append blob, so sending 'b' while 'a' is
      // still failing writes the exam's footage out of sequence - worse than a gap, because
      // nothing about the resulting file looks wrong.
      uploadRecordingChunk.mockResolvedValue(false);

      enqueueChunk(chunk('a'));
      await settle();
      enqueueChunk(chunk('b'));
      await settle();

      expect(idsSentTo(uploadRecordingChunk).every((id) => id === 'a')).toBe(true);
      expect(queueStats().pending).toBe(2);
    });

    it('lets the backoff grow instead of restarting on every new chunk', async () => {
      // A bug found by review before this test existed: enqueueChunk called drain()
      // unconditionally, so each arriving chunk cancelled the wait and the backoff never grew
      // past one chunk interval.
      uploadRecordingChunk.mockResolvedValue(false);

      enqueueChunk(chunk('a'));
      await settle();
      const afterFirst = uploadRecordingChunk.mock.calls.length;

      enqueueChunk(chunk('b'));
      await settle();

      expect(uploadRecordingChunk.mock.calls.length).toBe(afterFirst);
    });

    it('drops the OLDEST once the buffer is full, never the newest', async () => {
      // A cap is unavoidable - an exam whose uploads never land would otherwise hold the whole
      // recording in memory until the tab is killed, losing everything. Dropping the oldest
      // keeps the end of the exam, which is the part most likely to be disputed.
      uploadRecordingChunk.mockResolvedValue(false);
      vi.spyOn(console, 'warn').mockImplementation(() => {});

      for (let i = 0; i < 45; i += 1) {
        enqueueChunk(chunk(`c${i}`));
      }
      await settle();

      expect(queueStats().pending).toBe(40);
      expect(queueStats().dropped).toBe(5);
    });
  });

  describe('the flush after submit', () => {
    it('allows the server fallback, because the exam is over', async () => {
      // The one moment Django may carry video: nothing is left to starve, and a chunk that never
      // reaches storage is evidence lost for good.
      uploadRecordingChunk.mockResolvedValue(false);
      enqueueChunk(chunk('a'));
      await settle();

      uploadRecordingChunk.mockResolvedValue(true);
      const flushing = flushQueue(5000);
      await settle();
      await flushing;

      const last = uploadRecordingChunk.mock.calls.at(-1);
      expect(last[1]).toEqual({ allowServerFallback: true });
      expect(queueStats().pending).toBe(0);
    });

    it('gives up at the timeout rather than holding the candidate', async () => {
      uploadRecordingChunk.mockResolvedValue(false);
      enqueueChunk(chunk('a'));
      await settle();

      const flushing = flushQueue(3000);
      await vi.advanceTimersByTimeAsync(4000);
      const stats = await flushing;

      // Still held, not silently discarded - but the candidate was not made to wait for it.
      expect(stats.pending).toBe(1);
    });

    it('does not send a chunk twice when a retry is already in flight', async () => {
      // The second bug found by review: flush and drain both send pending[0] and only shift on
      // success, so running together appended the same seconds of footage twice.
      let resolveUpload;
      uploadRecordingChunk.mockImplementation(
        () => new Promise((resolve) => { resolveUpload = resolve; }),
      );

      enqueueChunk(chunk('a'));
      await settle();
      expect(uploadRecordingChunk.mock.calls.length).toBe(1);

      const flushing = flushQueue(5000);
      await settle();

      // The flush must be waiting on the in-flight attempt, not starting a second one.
      expect(uploadRecordingChunk.mock.calls.length).toBe(1);

      resolveUpload(true);
      await settle();
      await vi.advanceTimersByTimeAsync(200);
      await flushing;

      expect(idsSentTo(uploadRecordingChunk)).toEqual(['a']);
      expect(queueStats().pending).toBe(0);
    });
  });
});
