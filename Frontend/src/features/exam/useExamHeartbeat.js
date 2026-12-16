import { useEffect } from 'react';
import { sendHeartbeat } from '../../api/examApi';

// How often to tell the server the candidate is still here. The SERVER owns this number and
// hands it over with the page (Backend/config/spa.py), because it has to agree with two backend
// constants the browser cannot see: the write throttle in authentication.py and the sweep
// threshold in terminate_stale_attempts.py. A copy maintained here could drift out of step with
// them, which is exactly the bug this file exists to fix.
//
// The fallback covers the dev server, where Vite serves index.html and nothing injects config.
const FALLBACK_SECONDS = 15;

function intervalMs() {
  const seconds = Number(window.__APP_CONFIG__?.heartbeatSeconds) || FALLBACK_SECONDS;
  return seconds * 1000;
}

/**
 * Keeps the attempt alive while the exam is on screen.
 *
 * WHY THIS IS ITS OWN REQUEST. terminate_stale_attempts ends an attempt whose last_activity_at
 * has gone quiet, and that stamp is written by any authenticated request. Until this hook, the
 * only thing the exam screen sent on a timer was the recording chunk upload - a multi-megabyte
 * video POST every 30 seconds. Liveness therefore depended on recording working: when chunk
 * uploads slowed or failed (storage unreachable, CORS missing on the storage account, a camera
 * glitch, a congested server), candidates who were sitting there working had their exams ended
 * and were told their browser had closed.
 *
 * A liveness signal must not depend on anything else working, so this sends the smallest
 * request it can, on its own schedule, and ignores recording entirely.
 *
 * Failures are swallowed on purpose. A missed ping is not worth showing anyone - the threshold
 * tolerates several - and an error here must never interrupt an exam. The server-side sweep is
 * what decides a candidate has gone, and it is generous by design.
 */
export default function useExamHeartbeat(active) {
  useEffect(() => {
    if (!active) return undefined;

    // Sent immediately as well as on the interval: a candidate who reloads mid-exam would
    // otherwise go unheard for a full interval on top of however long the reload took, and the
    // reload itself is one of the pauses this is meant to cover.
    let stopped = false;
    const beat = () => { if (!stopped) sendHeartbeat().catch(() => {}); };
    beat();
    const id = setInterval(beat, intervalMs());

    return () => {
      stopped = true;
      clearInterval(id);
    };
  }, [active]);
}
