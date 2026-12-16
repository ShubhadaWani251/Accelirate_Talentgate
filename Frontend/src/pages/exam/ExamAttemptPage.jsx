import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import * as examApi from '../../api/examApi';
import { useExamSession } from '../../features/exam/examSessionContext';
import useExamTimer from '../../features/exam/timer/useExamTimer';
import useTabSwitchGuard from '../../features/exam/proctoring/useTabSwitchGuard';
import useFullscreenGuard from '../../features/exam/proctoring/useFullscreenGuard';
import useExamLockdown from '../../features/exam/proctoring/useExamLockdown';
import useDisplayGuard from '../../features/exam/proctoring/useDisplayGuard';
import useCameraGuard from '../../features/exam/proctoring/useCameraGuard';
import useVisionProctoringGuard from '../../features/exam/proctoring/useVisionProctoringGuard';
import useVoiceActivityGuard from '../../features/exam/proctoring/useVoiceActivityGuard';
import useFaceIdentityGuard from '../../features/exam/proctoring/useFaceIdentityGuard';
import useSessionRecorder from '../../features/exam/webcam/useSessionRecorder';
import { flushQueue } from '../../features/exam/webcam/recordingQueue';
import useExamHeartbeat from '../../features/exam/useExamHeartbeat';
import useCameraStream from '../../features/exam/webcam/useCameraStream';
import { checkCameraNotBlocked } from '../../features/exam/webcam/frameCheck';
import {
  FULLSCREEN_SUPPORTED, enterFullscreen, exitFullscreen, isFullscreen,
} from '../../features/exam/proctoring/fullscreen';
import { ButtonSpinner } from '../../components/loading/Spinner';
import {
  REASON_SETTLE_MS, moreSpecificReason,
} from '../../features/exam/proctoring/violationReasons';
import BrandHeader from '../../components/layout/BrandHeader';
// No BrandFooter on this page, deliberately. Its Privacy Policy link is a plain <a>, so a
// mid-exam click would navigate the candidate clean out of their attempt - losing the in-memory
// session and tripping the window guards on the way. Nothing in that footer is worth that risk
// while the clock is running; the pre-exam screens still carry it.
import ExamResult from './ExamResult';
import ExamTerminated from './ExamTerminated';

const OPTIONS = ['A', 'B', 'C', 'D'];
const OPTION_LABEL_KEY = { A: 'option_a', B: 'option_b', C: 'option_c', D: 'option_d' };
function flattenAnswers(sections) {
  const answers = {};
  sections.forEach((section) => {
    section.questions.forEach((q) => {
      answers[q.question_id] = q.selected_option || '';
    });
  });
  return answers;
}

function flattenMarks(sections) {
  const marks = {};
  sections.forEach((section) => {
    section.questions.forEach((q) => {
      marks[q.question_id] = Boolean(q.marked_for_review);
    });
  });
  return marks;
}

export default function ExamAttemptPage() {
  const { token } = useParams();
  const navigate = useNavigate();
  const {
    sessionState, setSessionState, restoreAttemptToken, mediaStreamRef, faceEmbeddingRef,
  } = useExamSession();

  const [view, setView] = useState('loading'); // loading | exam | result | terminated
  const [answers, setAnswers] = useState({});
  const [markedForReview, setMarkedForReview] = useState({});
  // Which section page is showing. Sections stay freely revisitable - this is plain navigation
  // state, not a progress lock, and not tied to any per-section timer (there isn't one - only
  // the overall exam countdown below governs timing).
  const [activeSectionIndex, setActiveSectionIndex] = useState(0);
  const [showConfirm, setShowConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState(null);
  const [terminationMessage, setTerminationMessage] = useState('');
  // A warning the candidate gets for leaving the exam window: { detail, used, allowed }, or
  // null. Purely for display - the authoritative count lives on the server, so this is not what
  // stops a further warning being issued.
  const [warning, setWarning] = useState(null);
  // How many of the shared allowance this attempt has spent, shown on screen throughout rather
  // than only inside the warning modal. A candidate who dismissed a warning ten minutes ago had
  // no way to tell whether they were on their first or their second.
  //
  // Seeded from the session (so it survives a reload - the server counts these, not the browser)
  // and updated from each violation response, which is authoritative at the moment it arrives.
  const [warningsUsed, setWarningsUsed] = useState(0);
  // Re-arm counters for the guards' once-only latches. Two of them, because the window guards
  // and the full-screen guard have to come back at different moments - see onViolation and
  // acknowledgeWarning.
  const [windowGuardGen, setWindowGuardGen] = useState(0);
  const [fullscreenGuardGen, setFullscreenGuardGen] = useState(0);
  // Gates the actual question content behind a full-screen entry click - requestFullscreen()
  // needs a real user gesture, so it can't fire automatically on page load. Already true if the
  // candidate is arriving from the earlier ExamFullscreenGate screen (the normal path) - this
  // gate is really only reached on a refresh/resume, since a page reload always exits
  // full-screen. A browser with no Fullscreen API support (rare) skips the gate entirely.
  const [fullscreenReady, setFullscreenReady] = useState(
    !FULLSCREEN_SUPPORTED || isFullscreen()
  );
  // A page reload always drops both full-screen AND the getUserMedia stream (a MediaStream
  // can't survive a reload) - fullscreenReady above already re-gates on the former, this
  // re-gates on the latter. Without it, a candidate who reloaded mid-exam kept answering with
  // no camera stream at all: useCameraGuard/useSessionRecorder silently do nothing when there's
  // no stream to check, so proctoring went dark for the rest of the attempt with no error and
  // nothing for the candidate to even notice. Starts true on the normal first-time path (camera
  // was just granted on ExamCameraPermission and handed off via mediaStreamRef), so this only
  // ever gates a resume.
  const [cameraAcquired, setCameraAcquired] = useState(Boolean(mediaStreamRef.current));
  const [cameraRequesting, setCameraRequesting] = useState(false);
  const [cameraBlocked, setCameraBlocked] = useState(false);
  const { requestStream, error: cameraError } = useCameraStream();
  // Seconds left to enter full-screen before the attempt is ended for it - ticks only while
  // this specific gate (camera already reacquired, full-screen not yet) is showing.
  const [fullscreenSecondsLeft, setFullscreenSecondsLeft] = useState(30);
  // The clock is started by the server on POST /exam/begin/, which only happens once the
  // candidate is genuinely in the exam window (full-screen satisfied). Questions and the
  // countdown are withheld until that call returns, so the timer can never be shown - or run -
  // before the server considers the exam started.
  const [begun, setBegun] = useState(false);
  // Set only for the one error worth telling the candidate about (the window hasn't opened
  // yet) - a plain network blip stays silent and just retries, per the existing catch below.
  const [beginError, setBeginError] = useState(null);
  const beginRequestedRef = useRef(false);
  // A question to jump to once its section becomes active - set by scrollToQuestion when the
  // target lives in a DIFFERENT section than the one currently rendered, since that question's
  // .q-card doesn't exist in the DOM yet to scroll to until after the section switch re-renders.
  const pendingScrollIdRef = useRef(null);
  // The scrollable question column itself - goToSection resets its scroll position, since
  // .exam-main is the only element that actually scrolls in this layout (see exam-shell/
  // exam-body/exam-main in theme.css).
  const mainRef = useRef(null);

  useEffect(() => {
    if (sessionState) {
      setAnswers(flattenAnswers(sessionState.sections));
      setMarkedForReview(flattenMarks(sessionState.sections));
      setView('exam');
      return;
    }
    // Refresh/crash recovery: the attempt JWT survives in sessionStorage even though the
    // in-memory sessionState context does not.
    const restored = restoreAttemptToken(token);
    if (!restored) {
      navigate(`/t/${token}`, { replace: true });
      return;
    }
    examApi
      .getSession()
      .then((data) => {
        setSessionState(data);
        setAnswers(flattenAnswers(data.sections));
        setMarkedForReview(flattenMarks(data.sections));
        setWarningsUsed(data.warnings_used ?? 0);
        setView('exam');
      })
      .catch(() => navigate(`/t/${token}`, { replace: true }));
  }, [sessionState, restoreAttemptToken, setSessionState, navigate, token]);

  const finishExam = useCallback(async () => {
    setSubmitting(true);
    try {
      const data = await examApi.submitExam();
      setResult(data);
      setView('result');
    } catch {
      // The attempt is server-finalized regardless (time-expiry auto-finalizes on the next
      // authenticated call) - show the terminal state either way rather than leaving the
      // candidate stuck on a dead countdown.
      setView('result');
      setResult({ result: 'pending', total_correct: 0, total_answered: 0, sections: [] });
    } finally {
      setSubmitting(false);
      // Push whatever footage is still queued, now that the exam is over. Not awaited before the
      // result screen renders: the submission is already safe, and a candidate must never be held
      // on a finished exam waiting for video. Bounded internally, and the only place the server
      // upload path is permitted - see recordingQueue.flushQueue.
      flushQueue().catch(() => {});
    }
  }, []);

  // Single latch shared by ALL guards. Each guard hook has its own internal one, but that isn't
  // enough on its own: one real action commonly trips two different guards (F12 fires the key
  // handler AND blurs the window), which previously sent two terminate calls - the second hitting
  // a 401 "already closed" and overwriting the correct message with a false camera/mic error.
  const violationRef = useRef({ fired: false, reason: null, extra: null, timer: null });

  const onViolation = useCallback((reason, extra) => {
    const state = violationRef.current;
    if (state.fired) return;

    // Keep the most specific reason seen during the settle window rather than whichever arrived
    // first - see violationReasons.js for why the vaguest cause tends to arrive first. extra
    // (currently only forbidden_object_detected's detected_object/confidence) travels with
    // whichever reason actually wins, so evidence is never attributed to the wrong one.
    const nextReason = moreSpecificReason(state.reason, reason);
    if (nextReason === reason) state.extra = extra;
    state.reason = nextReason;
    if (state.timer) return;

    state.timer = setTimeout(() => {
      state.fired = true;
      examApi
        .reportViolation(state.reason, state.extra)
        .then((data) => {
          // The SERVER decides warn-vs-terminate; this only renders the outcome. Leaving the
          // exam window earns a warning from a shared budget of three, counted in the database
          // so a reload can't earn another - see exam_session.record_violation.
          if (data.action === 'warned') {
            setWarning({ detail: data.detail, used: data.warnings_used,
                         allowed: data.warnings_allowed });
            setWarningsUsed(data.warnings_used);
            // The latch stays HELD until the candidate acknowledges: while a warning is on
            // screen, no further violation is reported. See acknowledgeWarning, which releases
            // it and re-arms the guards.
            //
            // This used to release here instead, so that a candidate could not take a warning
            // and then read notes in another window while the modal sat open. That cost more
            // than it bought. Warnings are counted server-side and the modal is replaced in
            // place, so a condition that flickers - which is exactly what a false positive
            // looks like - reported again every second or two, each one silently overwriting
            // the last. Candidates saw "Warning 3 of 3" having never read 1 or 2, and were
            // terminated roughly six seconds after the first spurious detection, for devices
            // that were not in the room. Reported by several testers on 2026-10-05.
            //
            // Holding it means each warning is seen, and a persistent condition costs one
            // warning per acknowledgement rather than one per second. The candidate does not
            // escape anything: if the cause is still there when they dismiss, the guards
            // re-arm onto it and the next warning follows immediately.
            //
            // The trade-off is deliberate and narrower than it looks: parking the modal buys
            // unwatched time only AFTER a warning has already been earned, and every violation
            // that led there is still on the attempt's ProctoringEvent record for the TA.
            state.reason = null;
            state.extra = null;
            state.timer = null;
            return;
          }
          setTerminationMessage(data.detail);
          setView('terminated');
        })
        .catch((err) => {
          // A 401 here is not a failure to report - it means the attempt was ALREADY closed,
          // and this request lost the race with the one that closed it. The server sends the
          // real termination message with that 401 (see authentication.py), so show it. Three
          // candidates on 2026-10-05 were told their exam "could not be reported to the server"
          // and to contact the Staffing team, when in fact it had been reported, recorded and
          // terminated for a named reason.
          const closed = err?.response?.status === 401
            && err.response.data?.code === 'attempt_closed';
          if (closed && err.response.data?.detail) {
            setTerminationMessage(err.response.data.detail);
            setView('terminated');
            return;
          }
          // Anything else: the call itself failed, so the real outcome is unknown. Ending the
          // attempt is the safe default - treating an unreachable server as "warning granted"
          // would let a dropped connection buy unlimited tab switches. Deliberately
          // cause-agnostic: it must NOT claim a specific cause (it previously asserted
          // camera/mic loss, which was simply wrong for e.g. a devtools attempt).
          setTerminationMessage(
            'Your assessment was ended and could not be reported to the server. '
            + 'Please contact the Staffing team.'
          );
          setView('terminated');
        });
    }, REASON_SETTLE_MS);
  }, []);

  // Acknowledging the warning puts the candidate back in full-screen and re-arms the
  // full-screen guard. A tab switch usually drops full-screen on its way out (Chrome releases
  // it when the tab is backgrounded), so without re-entering here the candidate would sit
  // outside full-screen and be terminated for it moments later. requestFullscreen needs a real
  // user gesture - this button click is that gesture, which is why the warning is a dismissible
  // modal rather than a toast that fades on its own.
  const acknowledgeWarning = useCallback(async () => {
    const state = violationRef.current;
    // Held across the transition as well: entering full-screen can itself produce a transient
    // focus event, so releasing before that settles could terminate the candidate for the act
    // of complying.
    state.fired = true;
    if (state.timer) {
      clearTimeout(state.timer);
      state.timer = null;
    }
    setWarning(null);
    // try/finally because this is now the ONLY thing that releases the latch - the warning
    // modal has one button and no dismiss-by-overlay or Escape. If this returned early the
    // candidate would finish the exam entirely unproctored, with every violation swallowed.
    // enterFullscreen is bounded and resolves rather than rejecting (see fullscreen.js), so
    // this should be unreachable; the cost of being wrong is too high to rely on that.
    try {
      if (FULLSCREEN_SUPPORTED && !isFullscreen()) await enterFullscreen();
    } finally {
      state.fired = false;
      state.reason = null;
      state.extra = null;
      // Both guard families re-arm here now, because the latch is held for as long as the
      // warning is on screen (see onViolation). The window guards used to re-arm the moment
      // the warning arrived; they wait for the acknowledgement along with everything else.
      //
      // Full-screen is re-armed LAST and only once full-screen is actually back: re-arming it
      // earlier fires it immediately on the very state the warning was just given for.
      setWindowGuardGen((g) => g + 1);
      setFullscreenGuardGen((g) => g + 1);
    }
  }, []);

  // There is deliberately no countdown on the warning modal. It used to end the attempt
  // automatically if the candidate didn't dismiss it within 10 seconds, which is less time than
  // it takes to read the warning - a candidate who stopped to understand what they had done
  // wrong lost their assessment for it. The exam timer keeps running while the modal is open,
  // so lingering already has a cost, and the three-warning budget is the real deterrent.
  // See the matching comment in Backend/api/services/exam_session.py.

  const examActive = view === 'exam' && fullscreenReady && begun;

  // Start the server-side clock exactly once, the moment the candidate is really in the exam
  // window (loaded + full-screen satisfied). Kept out of the identity/instructions screens
  // entirely so no time is charged for reading them.
  useEffect(() => {
    if (view !== 'exam' || !fullscreenReady || beginRequestedRef.current) return;
    beginRequestedRef.current = true;
    examApi
      .beginExam()
      .then((data) => {
        // The response carries the authoritative remaining_seconds; the countdown is seeded from
        // it rather than from anything computed before this point.
        setSessionState(data);
        setAnswers(flattenAnswers(data.sections));
        setBegun(true);
      })
      .catch((err) => {
        // The one error worth telling the candidate about rather than silently retrying: the
        // batch's window hasn't opened yet. Reachable here only if the earlier gates (landing,
        // email-verify, identity-capture) were somehow bypassed, since none of them let a
        // candidate reach this screen before the window opens - kept as the authoritative
        // last-line check regardless. Every other failure (already-closed/expired attempts 401
        // here; auth-layer handling covers those, or a transient network blip) keeps retrying
        // rather than latching into a dead end.
        if (err.response?.data?.opens_at) {
          setBeginError(err.response.data.detail);
          return;
        }
        beginRequestedRef.current = false;
      });
  }, [view, fullscreenReady, setSessionState]);

  // Only counts down once the server has actually started the exam - the `begun` gate also stops
  // it from ticking 0 -> onExpire and auto-submitting a blank paper before the exam starts.
  const timer = useExamTimer(sessionState?.remaining_seconds ?? 0, finishExam, begun);
  // Gated on fullscreenReady, not just view === 'exam': without this, a candidate sitting on
  // the camera-recheck or "Enter Full-Screen" gate (reached on a resume, see below) could be
  // terminated for a tab switch/window blur before the exam has functionally resumed at all -
  // nothing should end the attempt on those gates except the 30-second fullscreen timer itself.
  useTabSwitchGuard(view === 'exam' && fullscreenReady, onViolation, windowGuardGen);
  useFullscreenGuard(examActive, onViolation, fullscreenGuardGen);
  useExamLockdown(examActive, onViolation, windowGuardGen);
  useSessionRecorder(mediaStreamRef.current, examActive);
  // Same `examActive` gate as the recorder, but no stream dependency: liveness has to
  // keep being reported even when there is no camera to record from.
  useExamHeartbeat(examActive);

  // A second display appearing mid-exam is treated the same way as leaving the window: it earns
  // a warning from the shared budget. It rides on the existing violation pipeline rather than
  // having its own path, so the warning count is shared - a candidate cannot spend one warning
  // on a tab switch and another on a monitor.
  //
  // Reported as window_blur because that is the closest existing reason code, and the candidate
  // is shown the extraDisplay banner below explaining the real cause. A dedicated reason code
  // would need a matching TERMINATION_MESSAGES entry on the server to avoid a KeyError.
  const { extended: extraDisplay } = useDisplayGuard(examActive);
  useEffect(() => {
    if (examActive && extraDisplay) onViolation('window_blur');
  }, [examActive, extraDisplay, onViolation]);

  // The camera going off mid-exam - switched off, covered by a privacy shutter, or taken by
  // another application. Warnable (see exam_session.WARNABLE_REASONS): the candidate gets one
  // chance to turn it back on, and the banner below tells them to. Video is handled here rather
  // than by the system_issue listener beneath because the two need different outcomes, and
  // because the signals differ - see useCameraGuard for why watching only `ended` missed this
  // entirely.
  const { cameraOff } = useCameraGuard(mediaStreamRef, examActive, onViolation);

  // Client-side AI proctoring: face count and forbidden objects from the same shared video feed
  // useCameraGuard already watches, plus sustained voice activity on the shared mic - all three
  // warnable for the same reason camera_off is (see exam_session.WARNABLE_REASONS), never a
  // second getUserMedia call.
  //
  // Defaults to true when absent (a session-state payload built before this field existed, or a
  // transient load gap) - the model's own default is on, and "silently skip proctoring" should
  // never be the fallback for a value that simply hasn't arrived yet.
  const aiProctoringEnabled = sessionState?.ai_proctoring_enabled ?? true;
  const {
    faceNotVisible, lookingAway, extraPersonDetected, forbiddenObjectDetected, forbiddenObjectType,
  } = useVisionProctoringGuard(mediaStreamRef, examActive && aiProctoringEnabled, onViolation);
  const { voiceDetected } = useVoiceActivityGuard(
    mediaStreamRef, examActive && aiProctoringEnabled, onViolation,
  );
  const { identityMismatch } = useFaceIdentityGuard(
    mediaStreamRef, faceEmbeddingRef, examActive && aiProctoringEnabled, onViolation,
  );

  // "System issue" - the MICROPHONE feed the recorder depends on disappearing mid-exam. Not the
  // candidate's fault, so finalize_attempt/is_violation_reason on the backend keeps this out of
  // their violation record even though the attempt still has to end: unlike the camera, there is
  // nothing a warning could ask them to do about it.
  //
  // Scoped to audio tracks only. It used to cover every track, which meant a camera switched off
  // hard enough to end its track was reported as a technical fault and terminated silently
  // instead of earning the warning it should.
  useEffect(() => {
    if (!examActive) return undefined;
    const stream = mediaStreamRef.current;
    if (!stream) return undefined;
    const tracks = stream.getAudioTracks();
    function handleEnded() {
      onViolation('system_issue');
    }
    tracks.forEach((t) => t.addEventListener('ended', handleEnded));
    return () => tracks.forEach((t) => t.removeEventListener('ended', handleEnded));
  }, [examActive, mediaStreamRef, onViolation]);

  // Release full-screen (and the camera/mic) once the attempt is over - the candidate is locked
  // into full-screen only while the exam is live. Safe to exit here without tripping
  // useFullscreenGuard: `view` has already changed, so React ran that effect's cleanup (removing
  // its fullscreenchange listener) before this effect fires.
  useEffect(() => {
    if (view !== 'result' && view !== 'terminated') return;
    exitFullscreen();
    const stream = mediaStreamRef.current;
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      mediaStreamRef.current = null;
    }
  }, [view, mediaStreamRef]);

  async function onEnterFullscreen() {
    // Bounded (see fullscreen.js) so a request that never settles can't strand the candidate on
    // this gate. Proceeding even if full-screen didn't take is deliberate - this gate is only
    // reached on a refresh/resume, where the clock is already running, so blocking here would
    // silently burn the candidate's remaining time.
    await enterFullscreen();
    setFullscreenReady(true);
  }

  async function onAllowCamera() {
    setCameraRequesting(true);
    setCameraBlocked(false);
    try {
      const { stream, noVideo } = await requestStream();
      if (!noVideo) {
        const { blocked } = await checkCameraNotBlocked(stream);
        if (blocked) {
          stream.getTracks().forEach((t) => t.stop());
          setCameraBlocked(true);
          return;
        }
      }
      mediaStreamRef.current = stream;
      setCameraAcquired(true);
    } catch {
      // cameraError below renders the failure state.
    } finally {
      setCameraRequesting(false);
    }
  }

  // 30-second grace period to re-enter full-screen, counted only once the candidate has a
  // camera stream again (so the two gates never race) and only while genuinely on this specific
  // step - a candidate who has already begun the exam and reloaded, camera reacquired, sitting
  // on the "Enter Full-Screen" button. Not entering it in time ends the attempt: zero-tolerance,
  // same as a deliberate devtools/screenshot attempt, since there is no legitimate reason to sit
  // on this screen at length once everything else is in place. Nothing terminates before this -
  // useTabSwitchGuard below is deliberately gated on fullscreenReady too, so it cannot fire
  // while still on this gate.
  useEffect(() => {
    if (view !== 'exam' || !cameraAcquired || fullscreenReady) return undefined;
    setFullscreenSecondsLeft(30);
    const interval = setInterval(() => {
      setFullscreenSecondsLeft((s) => Math.max(0, s - 1));
    }, 1000);
    const timeout = setTimeout(() => {
      examApi
        .reportViolation('fullscreen_not_entered')
        .then((data) => {
          setTerminationMessage(data.detail);
          setView('terminated');
        })
        .catch(() => {
          setTerminationMessage(
            'Your assessment was ended and could not be reported to the server. '
            + 'Please contact the Staffing team.'
          );
          setView('terminated');
        });
    }, 30000);
    return () => {
      clearInterval(interval);
      clearTimeout(timeout);
    };
  }, [view, cameraAcquired, fullscreenReady]);

  function onSelectOption(questionId, option) {
    setAnswers((prev) => ({ ...prev, [questionId]: option }));
    examApi.saveAnswer(questionId, option).catch(() => {});
  }

  function onToggleReview(questionId) {
    const next = !markedForReview[questionId];
    setMarkedForReview((prev) => ({ ...prev, [questionId]: next }));
    // Resends the current selection alongside the flag - selected_option has no "leave as-is"
    // sentinel server-side, so omitting it here would clear whatever the candidate had picked.
    examApi.setMarkedForReview(questionId, answers[questionId], next).catch(() => {});
  }

  const totalCount = Object.keys(answers).length;
  const unansweredCount = useMemo(
    () => Object.values(answers).filter((v) => !v).length,
    [answers]
  );
  const answeredCount = totalCount - unansweredCount;
  const markedCount = useMemo(
    () => Object.values(markedForReview).filter(Boolean).length,
    [markedForReview]
  );

  // Marked-for-review questions, grouped by their own section rather than one flat list -
  // question numbering restarts at 1 per section everywhere else on this page (each .q-card
  // shows "Question 1", "Question 2", ... within its own section), so a chip from Verbal and a
  // chip from Logical can share the same number. Grouping keeps each one unambiguous instead of
  // inventing a separate exam-wide numbering scheme just for this list.
  const markedBySection = useMemo(() => {
    if (!sessionState) return [];
    return sessionState.sections
      .map((section, sectionIndex) => ({
        section,
        sectionIndex,
        items: section.questions
          .map((q, i) => ({ questionId: q.question_id, num: i + 1 }))
          .filter(({ questionId }) => markedForReview[questionId]),
      }))
      .filter((group) => group.items.length > 0);
  }, [sessionState, markedForReview]);

  // Scrolls a question's card into view, switching to its section first if it isn't the one
  // currently rendered - see pendingScrollIdRef above for why that has to happen in two steps.
  const scrollToQuestion = useCallback((questionId, sectionIndex) => {
    if (sectionIndex !== undefined && sectionIndex !== activeSectionIndex) {
      pendingScrollIdRef.current = questionId;
      setActiveSectionIndex(sectionIndex);
      return;
    }
    document.getElementById(`exam-q-${questionId}`)
      ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, [activeSectionIndex]);

  // Previous/Next at the end of a section, for moving through the paper in order without
  // reaching back up to the sidebar. Unlike scrollToQuestion above (jumping to one specific
  // question, wherever it happens to sit on the new page), this always lands the candidate at
  // the TOP of the new section - they just finished reading the last one end to end, so picking
  // up mid-page in the next one would be disorienting rather than "smooth".
  const goToSection = useCallback((index) => {
    if (index < 0 || index >= sessionState.sections.length) return;
    setActiveSectionIndex(index);
    mainRef.current?.scrollTo({ top: 0, behavior: 'smooth' });
  }, [sessionState]);

  useEffect(() => {
    const questionId = pendingScrollIdRef.current;
    if (!questionId) return;
    pendingScrollIdRef.current = null;
    // The new section's questions render on this same pass; wait a frame so the card actually
    // exists before asking the browser to scroll to it.
    requestAnimationFrame(() => {
      document.getElementById(`exam-q-${questionId}`)
        ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  }, [activeSectionIndex]);

  // "Review Marked Questions" on the submit-confirmation dialog - jumps straight to the first
  // one instead of just closing the dialog and leaving the candidate to hunt for it themselves.
  function onReviewMarkedQuestions() {
    setShowConfirm(false);
    const firstGroup = markedBySection[0];
    if (firstGroup) scrollToQuestion(firstGroup.items[0].questionId, firstGroup.sectionIndex);
  }

  async function onConfirmSubmit() {
    setShowConfirm(false);
    await finishExam();
  }

  if (view === 'loading') return null;
  if (view === 'terminated') return <ExamTerminated message={terminationMessage} />;
  if (view === 'result') return <ExamResult result={result} />;

  // Only ever reached on a resume (see cameraAcquired's own comment) - the normal first-time
  // path already has a stream handed off from ExamCameraPermission before it ever reaches here.
  if (!cameraAcquired) {
    return (
      <div className="app-shell">
        <BrandHeader roleCode="candidate" />
        <div className="auth-shell">
          <div className="auth-card" style={{ textAlign: 'center' }}>
            <h3>Camera &amp; Microphone Access Required</h3>
            <div className="auth-sub">
              Your camera and microphone need to be re-enabled to continue this assessment -
              continuous video and audio is mandatory for the whole exam, including after a
              reload.
            </div>

            {cameraBlocked && (
              <div className="alert error" style={{ textAlign: 'left' }}>
                <b>Your camera appears to be covered.</b>
                <div style={{ marginTop: 6 }}>
                  Access was granted, but no image is coming through. Please open your camera's
                  privacy shutter (or remove any cover/tape over the lens) and try again.
                </div>
              </div>
            )}

            {cameraError && (
              <div className="alert error" style={{ fontFamily: 'monospace', fontSize: 11.5 }}>
                {cameraError.name}: {cameraError.message}
              </div>
            )}

            <button className="btn primary block" type="button" disabled={cameraRequesting}
                    onClick={onAllowCamera}>
              {cameraRequesting ? 'Checking camera…'
                : cameraBlocked ? 'Check Camera Again' : 'Allow Camera & Microphone Access'}
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (!fullscreenReady) {
    return (
      <div className="app-shell">
        <BrandHeader roleCode="candidate" />
        <div className="auth-shell">
          <div className="auth-card" style={{ textAlign: 'center' }}>
            <h3>Enter Full-Screen to Begin</h3>
            <div className="auth-sub">
              The assessment runs in full-screen mode. Exiting full-screen, switching tabs or
              leaving this window earns a warning — you get up to three, after which the next
              occurrence ends your attempt automatically. Every such event is logged — per the
              integrity rules shown earlier.
            </div>
            <div className="auth-sub" style={{ fontWeight: 600,
                         color: fullscreenSecondsLeft <= 10 ? 'var(--brand-red)' : undefined }}>
              Enter full-screen within {fullscreenSecondsLeft} second
              {fullscreenSecondsLeft === 1 ? '' : 's'}, or your assessment will be ended.
            </div>
            <button className="btn primary block" type="button" onClick={onEnterFullscreen}>
              Enter Full-Screen &amp; Begin
            </button>
          </div>
        </div>
      </div>
    );
  }

  // Questions are withheld until the server has started the clock, so a candidate can never see
  // the paper while the timer is still at zero.
  if (!begun) {
    return (
      <div className="app-shell">
        <BrandHeader roleCode="candidate" />
        <div className="auth-shell">
          <div className="auth-card" style={{ textAlign: 'center' }}>
            {beginError ? (
              <>
                <h3>Assessment Not Open Yet</h3>
                <div className="auth-sub">{beginError}</div>
              </>
            ) : (
              <>
                <h3>Starting your assessment…</h3>
                <div className="auth-sub">Your timer begins now. Please don't close this window.</div>
              </>
            )}
          </div>
        </div>
      </div>
    );
  }

  const lowTime = timer.remaining <= 300; // last 5 minutes
  // From the server rather than hardcoded to 3, so the badge cannot disagree with
  // exam_session.MAX_WARNINGS about how many the candidate actually gets.
  const warningsAllowed = sessionState?.warnings_allowed ?? 3;
  const sections = sessionState.sections;
  const activeSection = sections[activeSectionIndex] || sections[0];

  return (
    <div className="app-shell exam-shell">
      {/* Truly fixed chrome, not just "sticky while scrolling": the outer shell locks to the
          viewport height (.exam-shell) so nothing outside the question column ever scrolls at
          all. The timer and Submit both live here because both matter regardless of which
          question is on screen - the timer is what actually governs the exam (see
          remaining_seconds; a tampered client clock changes nothing), and Submit needs to be
          reachable without hunting back down through however many questions remain. */}
      <div style={{ flexShrink: 0 }}>
        <BrandHeader roleCode="candidate" />
        <div className="exam-topbar">
          <div className="exam-topbar-inner">
            <h3 style={{ margin: 0 }}>Assessment</h3>
            <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
              {/* Shown only once a warning has actually been given. A permanent "0 of 3" on an
                  exam screen is a standing accusation against someone doing nothing wrong, and
                  the allowance is already stated on the instructions page - there is nothing to
                  track until there is something to track. From the first warning onward it
                  answers the question the modal cannot once it has been dismissed: am I on my
                  first or my second?

                  aria-live so it is announced when it changes rather than only found by someone
                  who thinks to go looking. */}
              {warningsUsed > 0 && (
                <div
                  className={`warning-badge${warningsUsed >= warningsAllowed ? ' final' : ''}`}
                  role="status"
                  aria-live="polite"
                >
                  {warningsUsed >= warningsAllowed
                    ? '⚠ Final warning — the next one ends your assessment'
                    : `⚠ ${warningsUsed} of ${warningsAllowed} warnings used`}
                </div>
              )}
              <div className={`timer-badge${lowTime ? ' low-time' : ''}`}>⏱ {timer.formatted} remaining</div>
              <button className="btn danger" type="button" onClick={() => setShowConfirm(true)}>
                Submit Exam
              </button>
            </div>
          </div>
        </div>
      </div>

      <div className="exam-body">
        <aside className="exam-sidebar">
          <div style={{ fontSize: 12.5, color: 'var(--muted)' }}>
            Answered <b style={{ color: 'var(--text)' }}>{answeredCount}</b> / {totalCount}
            <br />
            Remaining <b style={{ color: 'var(--text)' }}>{unansweredCount}</b>
          </div>

          {/* One page per section, switched via a picker doubling as each section's own
              progress readout - clickable any time (sections stay freely revisitable, no lock
              on leaving one, no per-section timer). */}
          <div className="exam-sidebar-label">Sections</div>
          {sections.map((section, idx) => {
            const attempted = section.questions.filter((q) => answers[q.question_id]).length;
            return (
              <button
                key={section.key}
                type="button"
                className={`exam-section-btn ${idx === activeSectionIndex ? 'active' : ''}`}
                onClick={() => setActiveSectionIndex(idx)}
              >
                {section.label}
                <span className="count">{attempted}/{section.questions.length}</span>
              </button>
            );
          })}

          <div className="exam-sidebar-label">Marked for Review{markedCount > 0 ? ` (${markedCount})` : ''}</div>
          {markedBySection.length === 0 ? (
            <div className="exam-review-empty">None yet - use ☆ Mark for Review on a question to flag it here.</div>
          ) : (
            markedBySection.map(({ section, sectionIndex, items }) => (
              <div className="exam-review-group" key={section.key}>
                <div className="exam-review-group-label">{section.label}</div>
                <div className="exam-review-chips">
                  {items.map(({ questionId, num }) => (
                    <button
                      key={questionId}
                      type="button"
                      className="exam-review-chip"
                      title={`Jump to ${section.label} - Question ${num}`}
                      onClick={() => scrollToQuestion(questionId, sectionIndex)}
                    >
                      {num}
                    </button>
                  ))}
                </div>
              </div>
            ))
          )}
        </aside>

        <main className="exam-main" ref={mainRef}>
          {extraDisplay && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>More than one display detected.</b> The assessment must be taken on a single
              screen. Disconnect the additional display immediately.
            </div>
          )}

          {/* Stays visible for as long as the camera is off, unlike the warning modal which the
              candidate dismisses. That matters: the guard reports once per switch-off and will
              not nag, so without a persistent banner someone who dismissed the warning before
              fixing the camera would have nothing left telling them the exam is still
              unproctored. */}
          {cameraOff && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>Your camera is not sending video.</b> Turn it back on now - check for a privacy
              shutter, your camera switch, or another app (Teams, Zoom) using the camera. If it
              goes off again your assessment will be ended.
            </div>
          )}

          {faceNotVisible && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>Your face is not visible to the camera.</b> Position yourself so your face is
              clearly visible now.
            </div>
          )}

          {lookingAway && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>You appear to be turned away from the screen.</b> Please face the screen —
              looking down at your own rough work is fine.
            </div>
          )}

          {extraPersonDetected && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>More than one face detected.</b> Make sure no one else is visible in your camera
              frame.
            </div>
          )}

          {identityMismatch && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>Face does not match the verified candidate.</b> Make sure you are clearly visible
              and well-lit, with no one else in your seat.
            </div>
          )}

          {forbiddenObjectDetected && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>Electronic device detected{forbiddenObjectType ? ` (${forbiddenObjectType})` : ''}.</b>{' '}
              Move it out of view of your camera now. Paper and pens are fine.
            </div>
          )}

          {voiceDetected && (
            <div className="alert error" style={{ marginBottom: 10 }}>
              <b>Talking detected.</b> Please remain quiet for the rest of the assessment.
            </div>
          )}

          <div className="section-marker">
            {activeSection.label} ({activeSection.questions.length} question
            {activeSection.questions.length === 1 ? '' : 's'})
          </div>
          {activeSection.questions.map((q, idx) => (
            <div className="q-card" id={`exam-q-${q.question_id}`} key={q.question_id}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <div className="q-num">Question {idx + 1}</div>
                <button
                  type="button"
                  className={`btn small${markedForReview[q.question_id] ? ' primary' : ''}`}
                  onClick={() => onToggleReview(q.question_id)}
                >
                  {markedForReview[q.question_id] ? '★ Marked for Review' : '☆ Mark for Review'}
                </button>
              </div>
              <div className="q-text">{q.question_text}</div>
              {OPTIONS.filter((opt) => q[OPTION_LABEL_KEY[opt]]).map((opt) => (
                <label className="option-row" key={opt}>
                  <input
                    type="radio"
                    name={`q-${q.question_id}`}
                    checked={answers[q.question_id] === opt}
                    onChange={() => onSelectOption(q.question_id, opt)}
                  />
                  {q[OPTION_LABEL_KEY[opt]]}
                </label>
              ))}
            </div>
          ))}

          {sections.length > 1 && (
            <div className="exam-section-nav">
              <button
                className="btn"
                type="button"
                disabled={activeSectionIndex === 0}
                onClick={() => goToSection(activeSectionIndex - 1)}
              >
                ← Previous{sections[activeSectionIndex - 1]
                  ? `: ${sections[activeSectionIndex - 1].label}` : ''}
              </button>
              <button
                className="btn primary"
                type="button"
                disabled={activeSectionIndex === sections.length - 1}
                onClick={() => goToSection(activeSectionIndex + 1)}
              >
                Next{sections[activeSectionIndex + 1]
                  ? `: ${sections[activeSectionIndex + 1].label}` : ''} →
              </button>
            </div>
          )}

        </main>
      </div>

      {/* The single warning for leaving the exam window. Deliberately a blocking modal with one
          button, not a toast: dismissing it is the user gesture that lets requestFullscreen()
          put the candidate back in full-screen (see acknowledgeWarning), and a warning this
          consequential shouldn't be dismissible by being ignored. Rendered above the submit
          confirmation so the two can't be competing for attention. */}
      {warning && (
        <div className="modal-overlay">
          <div className="modal-box">
            <h4 style={{ color: 'var(--brand-red)' }}>⚠ Warning — Assessment Integrity</h4>
            <p>{warning.detail}</p>
            <p style={{ fontSize: 12.5, color: 'var(--muted)' }}>
              Warning {warning.used} of {warning.allowed}. This has been recorded and is visible
              to the Staffing team. Your timer has continued to run.
            </p>
            <p style={{ fontWeight: 600 }}>
              Read this carefully, then return to your assessment. Your timer is still running.
            </p>
            <div className="btn-row">
              <button className="btn primary block" type="button" onClick={acknowledgeWarning}>
                I understand — return to the assessment
              </button>
            </div>
          </div>
        </div>
      )}

      {showConfirm && !warning && (
        <div className="modal-overlay">
          <div className="modal-box">
            <h4>Submit Assessment?</h4>
            {markedCount > 0 ? (
              <p>
                You still have <b>{markedCount}</b> question{markedCount === 1 ? '' : 's'} marked
                for review{unansweredCount > 0 ? ` and ${unansweredCount} unanswered` : ''}. You
                can go back and resolve {markedCount === 1 ? 'it' : 'them'} first, or submit the
                exam as it stands now. This cannot be undone and you will not be able to resume.
              </p>
            ) : (
              <p>
                {unansweredCount > 0
                  ? `${unansweredCount} of ${totalCount} questions are still unanswered. `
                  : ''}
                Are you sure you want to submit the exam now? This cannot be undone and you will
                not be able to resume.
              </p>
            )}
            {/* A distinct full-width action above the usual pair, not a third button crammed
                into .btn-row - that class has no flex layout of its own at the modal's 380px
                width, so three real button labels degrade to one per line instead of a row. */}
            {markedCount > 0 && (
              <button className="btn block" type="button" style={{ marginBottom: 10 }}
                      onClick={onReviewMarkedQuestions}>
                Go Back &amp; Review Marked Questions
              </button>
            )}
            <div className="btn-row">
              <button className="btn" type="button" onClick={() => setShowConfirm(false)}>
                Cancel, Go Back
              </button>
              <button className="btn primary" type="button" disabled={submitting} onClick={onConfirmSubmit}>
                <ButtonSpinner loading={submitting}>Yes, Submit</ButtonSpinner>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
