"""Start/resume, timer authority, autosave, and scoring for one candidate's exam attempt.

Working on plain values/model instances rather than requests, same as
services/candidate_validation.py - lets the auth layer, the session-state view, and the
management-command safety net all share exactly one finalize path (see finalize_attempt).
"""

from decimal import ROUND_CEILING, Decimal
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from api.models import (
    AttemptSectionScore, Batch, Candidate, ExamAnswer, ExamAttempt, Invitation,
)
from api.services.question_selection import (
    batch_sections, select_questions_for_attempt,
)


class ExamNotYetOpenError(Exception):
    """Raised by begin_exam() when the candidate has reached the exam screen before the batch's
    own link_valid_from - e.g. invites sent today for a window that opens tomorrow, and a
    candidate opens the link early out of curiosity. Carries the open time so the caller can
    tell them exactly when to come back.
    """

    def __init__(self, opens_at):
        self.opens_at = opens_at
        super().__init__(f'Exam opens at {opens_at.isoformat()}')


def invitation_opens_at(invitation):
    """The effective 'valid from' for one invitation - its own override if a re-invite was
    given one (see models.Invitation.link_valid_from), else the batch's. Single source of
    truth so link_not_yet_open and the candidate-facing 'opens at' messages in views/exam.py
    can never disagree about which value is the real one.
    """
    return invitation.link_valid_from or invitation.batch.link_valid_from


# Shown to a candidate whose drive was called off. Deliberately says the assessment was
# cancelled rather than that their link is invalid: the link is perfectly good and they did
# nothing wrong, so "invalid or expired" would send them to the recruitment team convinced the
# system had lost their invitation.
CANCELLED_BATCH_MESSAGE = (
    'This assessment has been cancelled. Please contact the recruitment team if you were '
    'expecting to sit it.'
)


def batch_is_cancelled(batch):
    """Whether this batch has been deactivated, and so must not let anybody sit its exam.

    Deactivating a batch used to stop only the sending of NEW invites (see
    views.batches.BatchDeactivateView) - every link already in a candidate's inbox went on
    working, so a cancelled drive could still be sat and scored. This is the single predicate
    that closes that, and both enforcement points read it: the token-scoped exam views, and
    CandidateAttemptAuthentication for everything after identity capture.

    Takes the batch rather than the invitation or attempt so that both callers can pass what
    they already have in hand without a second query.
    """
    return batch.status == Batch.Status.CANCELLED


def link_not_yet_open(invitation, now=None):
    """True if this invitation's assessment window hasn't started yet. The effective
    link_valid_from (see invitation_opens_at) is frozen once a batch leaves Draft
    (BatchDetailView.EDITABLE_AFTER_DRAFT) and a re-invite's own override is fixed at creation,
    so this is stable for the whole life of a sent invitation - never a moving target
    underneath an in-progress attempt.
    """
    now = now or timezone.now()
    opens_at = invitation_opens_at(invitation)
    return bool(opens_at) and now < opens_at


class TerminationReason:
    """Every way an attempt can be ended early, one per distinct candidate-facing message -
    a single generic "you did something wrong" message was explicitly rejected in favor of
    telling the candidate exactly what triggered it.
    """
    TAB_SWITCH = 'tab_switch'
    WINDOW_BLUR = 'window_blur'
    FULLSCREEN_EXIT = 'fullscreen_exit'
    DEVTOOLS_ATTEMPT = 'devtools_attempt'
    VIEW_SOURCE_ATTEMPT = 'view_source_attempt'
    SCREENSHOT_ATTEMPT = 'screenshot_attempt'
    CAMERA_OFF = 'camera_off'
    SYSTEM_ISSUE = 'system_issue'
    LINK_REOPENED = 'link_reopened'
    FULLSCREEN_NOT_ENTERED = 'fullscreen_not_entered'
    WARNING_NOT_ACKNOWLEDGED = 'warning_not_acknowledged'
    WINDOW_CLOSED = 'window_closed'
    FACE_NOT_VISIBLE = 'face_not_visible'
    # Distinct from FACE_NOT_VISIBLE on purpose. "Not visible" is ambiguous - the candidate may
    # be looking down at their desk, which is what taking an aptitude test looks like - so it is
    # treated leniently. This one is the unambiguous case: the face IS detected and is turned
    # away from the screen, which nothing about answering a question requires.
    LOOKING_AWAY = 'looking_away'
    EXTRA_PERSON_DETECTED = 'extra_person_detected'
    FORBIDDEN_OBJECT_DETECTED = 'forbidden_object_detected'
    VOICE_DETECTED = 'voice_detected'
    FACE_MISMATCH = 'face_mismatch'


TERMINATION_MESSAGES = {
    TerminationReason.TAB_SWITCH:
        'Your assessment was ended because you switched to a different browser tab, or the exam '
        'tab was hidden or minimized.',
    TerminationReason.WINDOW_BLUR:
        'Your assessment was ended because the exam window lost focus - for example by pressing '
        'Alt+Tab, clicking another window or the taskbar, or opening another application.',
    TerminationReason.FULLSCREEN_EXIT:
        'Your assessment was ended because you exited full-screen mode.',
    TerminationReason.DEVTOOLS_ATTEMPT:
        'Your assessment was ended because you attempted to open developer tools.',
    TerminationReason.VIEW_SOURCE_ATTEMPT:
        'Your assessment was ended because you attempted to view the page source.',
    TerminationReason.SCREENSHOT_ATTEMPT:
        'Your assessment was ended because a screenshot attempt (Print Screen) was detected.',
    TerminationReason.CAMERA_OFF:
        'Your assessment was ended because your camera was switched off or blocked. Continuous '
        'video is required for the whole assessment.',
    TerminationReason.SYSTEM_ISSUE:
        'Your assessment was ended because of a technical issue - camera/microphone access was lost.',
    TerminationReason.LINK_REOPENED:
        'Your assessment was ended because the assessment link was opened again after you had '
        'already started. Once your assessment begins, it must be completed in that same '
        'browser tab without closing it.',
    TerminationReason.FULLSCREEN_NOT_ENTERED:
        'Your assessment was ended because full-screen mode was not entered within 30 seconds '
        'of reaching this step.',
    # Legacy - no longer produced by any code path (the acknowledgment deadline was removed; see
    # the comment above _WARNING_CAUSES). Retained so attempts terminated under the old rule
    # still show the reason they were actually ended for.
    TerminationReason.WARNING_NOT_ACKNOWLEDGED:
        'Your assessment was ended because you did not return to the assessment within 10 '
        'seconds of a warning being shown.',
    TerminationReason.WINDOW_CLOSED:
        'Your assessment was ended because Safe Exam Browser (or the assessment window) was '
        'closed before you submitted.',
    TerminationReason.FACE_NOT_VISIBLE:
        'Your assessment was ended because your face was not visible to the camera for an '
        'extended period. You must stay clearly visible on camera for the whole assessment.',
    TerminationReason.LOOKING_AWAY:
        'Your assessment was ended because you were repeatedly turned away from the screen. '
        'You must face the screen for the whole assessment - looking down at your own rough '
        'work is fine.',
    TerminationReason.EXTRA_PERSON_DETECTED:
        'Your assessment was ended because more than one face was detected in the camera '
        'frame. Only you may be visible on camera during the assessment.',
    # Names only what is actually detected (visionModels.FORBIDDEN_OBJECT_CATEGORIES: phone,
    # remote). It used to say "phone, laptop or TV", which sent candidates looking for a laptop
    # that was never the cause - and those two were removed from detection entirely because the
    # model cannot tell the screen running the exam from an extra one.
    TerminationReason.FORBIDDEN_OBJECT_DETECTED:
        'Your assessment was ended because a phone or remote was detected in view of the camera.',
    TerminationReason.VOICE_DETECTED:
        'Your assessment was ended because sustained talking was detected during the '
        'assessment. The room must remain quiet other than brief background noise.',
    TerminationReason.FACE_MISMATCH:
        'Your assessment was ended because the face visible to the camera no longer matched '
        'the person verified at the start of the assessment. The same person must remain in '
        'view for the whole assessment.',
}

# Short staff-facing labels for the same codes, used wherever a TA/Admin reads a candidate's
# history. The candidate-facing sentences above are too long for a table cell, but the raw code
# ('window_blur') is not something a TA should ever be shown either.
TERMINATION_LABELS = {
    TerminationReason.TAB_SWITCH: 'Switched tab / tab hidden',
    TerminationReason.WINDOW_BLUR: 'Left the exam window (Alt+Tab or another app)',
    TerminationReason.FULLSCREEN_EXIT: 'Exited full-screen',
    TerminationReason.DEVTOOLS_ATTEMPT: 'Tried to open developer tools',
    TerminationReason.VIEW_SOURCE_ATTEMPT: 'Tried to view page source',
    TerminationReason.SCREENSHOT_ATTEMPT: 'Screenshot attempt (Print Screen)',
    TerminationReason.CAMERA_OFF: 'Camera switched off or blocked during the exam',
    TerminationReason.SYSTEM_ISSUE: 'Technical issue - camera/microphone lost',
    TerminationReason.LINK_REOPENED: 'Assessment link reopened after starting (closed tab/lost session)',
    TerminationReason.FULLSCREEN_NOT_ENTERED: 'Did not enter full-screen within 30 seconds',
    # Legacy - see TERMINATION_MESSAGES above.
    TerminationReason.WARNING_NOT_ACKNOWLEDGED: 'Did not return within 10 seconds of a warning',
    TerminationReason.WINDOW_CLOSED: 'Safe Exam Browser / assessment window closed mid-exam',
    TerminationReason.FACE_NOT_VISIBLE: 'Face not visible to camera for an extended period',
    TerminationReason.LOOKING_AWAY: 'Turned away from the screen (head turned left/right)',
    TerminationReason.EXTRA_PERSON_DETECTED: 'More than one face detected in camera frame',
    # 'book' had already been out of detection for some time when this was last read, and
    # laptop/TV went with it - a TA judging an attempt should see the signal that actually fired.
    TerminationReason.FORBIDDEN_OBJECT_DETECTED:
        'Phone or remote detected in camera frame',
    TerminationReason.VOICE_DETECTED: 'Sustained talking detected during assessment',
    TerminationReason.FACE_MISMATCH: 'Face no longer matched the verified candidate',
}


def termination_label(reason_code):
    """Human-readable label for a stored termination_reason.

    Falls back to the raw value so a reason stored before this map existed (or by a future code
    path that forgets to register one) still shows *something* rather than blanking the cell.
    """
    if not reason_code:
        return 'No reason recorded'
    return TERMINATION_LABELS.get(reason_code, reason_code)


# Reasons not attributable to anything the candidate chose to do - the attempt still ends (an
# exam can't safely continue once the camera/mic feed is gone), but it shouldn't be flagged as a
# proctoring violation on their record the way a deliberate tab-switch or devtools attempt is.
_NON_VIOLATION_REASONS = {TerminationReason.SYSTEM_ISSUE}


def is_violation_reason(reason_code):
    return reason_code not in _NON_VIOLATION_REASONS


# ---------------------------------------------------------------- warning tier
#
# Leaving the exam window gets up to MAX_WARNINGS warnings before the attempt is ended. Only
# this family of reasons is warnable, and deliberately so:
#
#   - They can genuinely happen by accident. A notification stealing focus, a stray Alt+Tab, a
#     misplaced Esc - none of those is proof of cheating, and termination is irreversible.
#   - fullscreen_exit has to be in here even though the request was specifically about tabs:
#     on Chrome/Windows, switching away from a full-screen tab ALSO drops full-screen, so the
#     two arrive together. If fullscreen_exit stayed zero-tolerance it would win the reason
#     ranking and terminate on the very first tab switch, and the warning would never be seen.
#
# Everything else stays first-strike. A devtools/view-source/Print-Screen keypress is a
# deliberate act nobody performs by accident, and system_issue means the camera/mic feed is
# gone - the exam cannot continue at all, so "warning, don't do it again" would be nonsense.
#
# window_closed (see terminate_stale_attempts) belongs in that same first-strike group for a
# different, structural reason: by the time this reason fires, the candidate's browser process
# is already gone, so there is nobody left to show a warning modal to. Marking it warnable would
# just silently spend a warning slot with no visible effect - not a meaningful "second chance" at
# all, just a confusing one.
WARNABLE_REASONS = {
    TerminationReason.TAB_SWITCH,
    TerminationReason.WINDOW_BLUR,
    TerminationReason.FULLSCREEN_EXIT,
    # The camera going off is warnable for a different reason than the window ones: it is often
    # recoverable. A privacy shutter, the OS camera toggle, or another application grabbing the
    # device all look identical to deliberately covering the lens, and the honest response to an
    # ambiguous signal is to say so and give the candidate a chance to put it right - which
    # terminating cannot. The second occurrence ends the attempt, so this is not a free pass.
    #
    # Note this is still a VIOLATION (it is not in _NON_VIOLATION_REASONS): the candidate was
    # told the camera must stay on, so it belongs on their record either way. system_issue stays
    # separate and non-violation for the case where the whole feed dies, which is not
    # recoverable and not something a warning can help with.
    TerminationReason.CAMERA_OFF,
    # The five AI-detected reasons below are warnable for the same reason as camera_off, not the
    # window-focus reasons above: each one is a best-guess from a live video/audio feed, not a
    # deterministic browser event. A face briefly out of frame while stretching, a family member
    # walking past in the background, a phone glimpsed on the desk without being picked up, or a
    # single loud word - all look identical to the real thing for a few seconds, and the honest
    # response to an ambiguous ML signal is the same one already used for camera_off: say so and
    # give the candidate a chance to correct it. Sustained/debounced detection (see the frontend
    # guards) already filters the genuinely momentary cases before this is ever called; this is
    # the second, independent layer of leniency on top of that, not a substitute for it.
    #
    # face_mismatch especially so: it is a brand-new face-matching model with no production
    # track record, expected to have a HIGHER false-positive rate than the other four at launch
    # (lighting changes, glasses on/off, camera angle drift over an hour) - exactly the scenario
    # this warn-first tier exists to absorb, rather than wrongly ending an honest candidate's
    # exam on the new signal's first bad day.
    TerminationReason.FACE_NOT_VISIBLE,
    TerminationReason.LOOKING_AWAY,
    TerminationReason.EXTRA_PERSON_DETECTED,
    TerminationReason.FORBIDDEN_OBJECT_DETECTED,
    TerminationReason.VOICE_DETECTED,
    TerminationReason.FACE_MISMATCH,
}

# Three warnings, then out on the fourth. Counted server-side (see record_violation) rather than
# in the browser, so reloading the page - or clearing storage - cannot hand out a fresh warning.
MAX_WARNINGS = 3

# There is deliberately NO deadline for acknowledging a warning. An earlier version gave the
# candidate 10 seconds to dismiss the modal and ended the attempt automatically otherwise, on the
# reasoning that an unacknowledged modal is as exploitable as ignoring the warning outright. That
# was removed: the warning text is several sentences long and names a specific cause, remedy and
# consequence, and 10 seconds is not enough to READ it - a candidate who paused to understand
# what they had done wrong lost their assessment for doing exactly the right thing. The exam
# timer keeps running while the modal is open, which is the real cost of lingering, and the three
# warnings above remain the actual deterrent.
#
# TerminationReason.WARNING_NOT_ACKNOWLEDGED is kept (not deleted) so historical attempts already
# terminated under the old rule still render a meaningful reason on the TA's screen. Nothing
# reports it any more.

_WARNING_CAUSES = {
    TerminationReason.TAB_SWITCH:
        'you switched to a different browser tab, or the exam tab was hidden or minimized',
    TerminationReason.WINDOW_BLUR:
        'the exam window lost focus - for example Alt+Tab, clicking another window or the '
        'taskbar, or opening another application',
    TerminationReason.FULLSCREEN_EXIT:
        'the assessment left full-screen mode',
    TerminationReason.CAMERA_OFF:
        'your camera stopped sending video - it may be switched off, covered, blocked by a '
        'privacy shutter, or in use by another application',
    TerminationReason.FACE_NOT_VISIBLE:
        'your face was not visible to the camera for an extended period',
    TerminationReason.LOOKING_AWAY:
        'you were turned away from the screen',
    TerminationReason.EXTRA_PERSON_DETECTED:
        'more than one face was detected in your camera frame',
    TerminationReason.FORBIDDEN_OBJECT_DETECTED:
        'a phone or remote was detected in view of your camera',
    TerminationReason.VOICE_DETECTED:
        'sustained talking was detected in the room',
    TerminationReason.FACE_MISMATCH:
        'the face visible to the camera did not match the person verified at the start of the '
        'assessment',
}


# What the candidate should actually DO about it, which is not the same for every cause. Telling
# someone whose camera was switched off to "stay in the assessment window" is useless advice at
# the one moment they are relying on it.
_WARNING_REMEDIES = {
    TerminationReason.CAMERA_OFF:
        'Turn your camera back on now and leave it on until you submit',
    TerminationReason.FACE_NOT_VISIBLE:
        'Position yourself so your face is clearly visible to the camera',
    TerminationReason.LOOKING_AWAY:
        'Face the screen. Looking down at your own rough work is fine',
    TerminationReason.EXTRA_PERSON_DETECTED:
        'Make sure no one else is visible in your camera frame',
    TerminationReason.FORBIDDEN_OBJECT_DETECTED:
        'Move the device out of view of your camera. Paper and pens for rough work are fine',
    TerminationReason.VOICE_DETECTED:
        'Remain quiet - brief background noise is fine, but do not talk during the assessment',
    TerminationReason.FACE_MISMATCH:
        'Make sure your own face is clearly visible and well-lit, with no one else in your seat',
}
_DEFAULT_WARNING_REMEDY = 'Stay in the assessment window until you submit'


def warning_message(reason_code, warning_number, max_warnings):
    """The candidate-facing warning text - names the specific cause, what to do, then the
    consequence.

    Same principle as TERMINATION_MESSAGES: never one generic "you did something wrong" for
    every cause. The consequence is stated in full because this is the only notice they get.

    `warning_number` is this warning's own 1-based position (the value record_violation just
    wrote); `max_warnings` is MAX_WARNINGS, passed in rather than read from the module global so
    a test can exercise any combination without monkeypatching module state.
    """
    cause = _WARNING_CAUSES.get(reason_code, 'the assessment window was left')
    remedy = _WARNING_REMEDIES.get(reason_code, _DEFAULT_WARNING_REMEDY)
    remaining = max_warnings - warning_number
    if remaining > 0:
        consequence = (
            f'You have {remaining} warning{"s" if remaining != 1 else ""} left after this one - '
            f'a further violation will end your assessment immediately.'
        )
    else:
        consequence = (
            'This was your final warning - the next violation will end your assessment '
            'immediately.'
        )
    return f'Warning {warning_number} of {max_warnings}: {cause}. {remedy}. {consequence}'


def warnings_used(attempt):
    """How many warnings this attempt has already been given.

    Read from the ProctoringEvent stream rather than a counter column: the events are already
    recorded for the TA's evidence view, so there is no second source of truth to keep in step,
    and no migration needed.
    """
    from api.models import ProctoringEvent
    return ProctoringEvent.objects.filter(
        attempt=attempt, severity=ProctoringEvent.Severity.WARNING, is_violation=True,
    ).count()


def record_violation(attempt, reason_code, extra_details=None):
    """Decide what a proctoring violation does: warn once, or end the attempt.

    Returns {'action', 'detail', 'reason', 'warnings_used', 'warnings_allowed'} where action is
    'warned', 'terminated', or 'already_closed'.

    The whole decision runs under a row lock on the attempt so two violations arriving together
    can't both read "0 warnings used" and both let the candidate off. The browser collapses
    simultaneous triggers into one call already (see the frontend's settle window), but that is
    a convenience, not a guarantee - this is the check that actually holds.

    `extra_details`, when given, is merged into the stored ProctoringEvent.event_details - e.g.
    forbidden_object_detected sends {'detected_object': 'cell phone', 'confidence': 0.82}.
    Spread FIRST so nothing caller-supplied can ever overwrite this function's own 'outcome'/
    'warning_number'/'warnings_used' bookkeeping keys below.
    """
    from api.models import ProctoringEvent

    with transaction.atomic():
        locked = (ExamAttempt.objects
                  .select_for_update()
                  .select_related('invitation__batch', 'candidate')
                  .get(pk=attempt.pk))

        if locked.status != ExamAttempt.Status.IN_PROGRESS:
            # Already finalized - a late duplicate call. Report the termination message rather
            # than pretending this was a fresh warning.
            return {
                'action': 'already_closed',
                'reason': locked.termination_reason or reason_code,
                'detail': TERMINATION_MESSAGES.get(
                    locked.termination_reason or reason_code,
                    TERMINATION_MESSAGES[TerminationReason.TAB_SWITCH],
                ),
                'warnings_used': warnings_used(locked),
                'warnings_allowed': MAX_WARNINGS,
            }

        used = warnings_used(locked)
        if reason_code in WARNABLE_REASONS and used < MAX_WARNINGS:
            ProctoringEvent.objects.create(
                attempt=locked, event_type=reason_code,
                event_details={**(extra_details or {}), 'outcome': 'warned', 'warning_number': used + 1},
                is_violation=True,
                severity=ProctoringEvent.Severity.WARNING,
            )
            return {
                'action': 'warned',
                'reason': reason_code,
                'detail': warning_message(reason_code, used + 1, MAX_WARNINGS),
                'warnings_used': used + 1,
                'warnings_allowed': MAX_WARNINGS,
            }

        ProctoringEvent.objects.create(
            attempt=locked, event_type=reason_code,
            event_details={**(extra_details or {}), 'outcome': 'terminated', 'warnings_used': used},
            is_violation=is_violation_reason(reason_code),
            severity=ProctoringEvent.Severity.CRITICAL,
        )
        finalize_attempt(locked, outcome='terminated', reason=reason_code)
        return {
            'action': 'terminated',
            'reason': reason_code,
            'detail': TERMINATION_MESSAGES[reason_code],
            'warnings_used': used,
            'warnings_allowed': MAX_WARNINGS,
        }


def remaining_seconds(attempt):
    """Server-authoritative countdown - the only clock that matters. A tampered client-side
    timer can't extend an attempt past this, since every write endpoint checks it via
    CandidateAttemptAuthentication before doing anything else.

    `started_at` is null until the candidate actually opens the exam window (see begin_exam), so
    before that the full duration is still ahead. Returning the full duration rather than 0 here
    matters: 0 would make the client render an already-expired countdown on the identity screen.
    """
    duration_minutes = attempt.invitation.batch.exam_duration_minutes
    if not attempt.started_at:
        return duration_minutes * 60
    deadline = attempt.started_at + timedelta(minutes=duration_minutes)
    return max(0, int((deadline - timezone.now()).total_seconds()))


def is_expired(attempt):
    """An attempt that hasn't begun can never be expired - its clock hasn't started."""
    return attempt.started_at is not None and remaining_seconds(attempt) <= 0


def identity_capture_complete(attempt):
    """Whether this attempt has been through the FULL identity-capture flow (Aadhaar photo, then
    face photo), not just started it.

    Needed because an ExamAttempt row can now exist from an Aadhaar-only capture the candidate
    never finished (closed the tab before ever reaching face-photo capture, which is what actually
    sets id_verified_at) - without this check, reopening the link would resume straight into the
    exam with no face photo, no SEB setup, no camera permission. The resume branches in
    ExamVerifyEmailView and ExamTokenLandingView gate on this rather than on `attempt is not None`.
    """
    return attempt.id_verified_at is not None


def begin_exam(attempt):
    """Start the clock. Called once, when the candidate actually reaches the exam window - NOT at
    identity capture, so time spent capturing photos or reading instructions is never charged
    against the exam duration.

    Idempotent: a reload/resume re-hits this and keeps the original started_at rather than
    granting a fresh full duration (which would otherwise be a trivial way to get unlimited time).

    Raises ExamNotYetOpenError if the assessment window hasn't opened yet - e.g. invites sent
    today for tomorrow's window, and a candidate opens the link early. This is the authoritative
    gate:
    the landing screen and email-verify step both also check this earlier, for a cleaner
    candidate-facing message before they've gone through camera/identity capture, but every path
    into an exam ends up here, so this is what actually stops the clock from starting regardless
    of how those earlier checks are reached or bypassed.
    """
    if attempt.started_at is None:
        invitation = attempt.invitation
        if link_not_yet_open(invitation):
            raise ExamNotYetOpenError(invitation_opens_at(invitation))
        attempt.started_at = timezone.now()
        attempt.save(update_fields=['started_at'])
        # The link is consumed at exactly this moment - the candidate is now in the exam
        # window and the clock has started. Doing it here rather than at identity capture
        # means an abandoned photo step doesn't burn the invitation. Guarded by the same
        # started_at check so a reload/resume doesn't rewrite it.
        if not invitation.is_link_used:
            invitation.is_link_used = True
            invitation.save(update_fields=['is_link_used'])
    return attempt


def _assign_questions(attempt, batch):
    questions_by_section = select_questions_for_attempt(batch)
    # Iterated through batch_sections, not over the dict, because insertion order IS the order
    # the candidate sits the sections in - build_session_state groups by ExamAnswer.answer_id.
    answers = [
        ExamAnswer(attempt=attempt, question=question)
        for batch_section in batch_sections(batch)
        for question in questions_by_section[batch_section.section.section_key]
    ]
    ExamAnswer.objects.bulk_create(answers)


@transaction.atomic
def start_or_resume_attempt(invitation_id, ip_address, user_agent):
    """Creates the ExamAttempt (+ its randomized question set) on first call, or returns the
    existing one on a retried/duplicate identity-capture submit.

    Locks the Invitation row (not the not-yet-existing ExamAttempt row) so two concurrent
    identity-capture requests for the same invitation can't both pass the "does an attempt
    already exist" check and each create a full question set - the second request blocks on
    this lock until the first commits, then sees the attempt the first one created.

    Returns (attempt, created).
    """
    invitation = (
        Invitation.objects.select_for_update()
        .select_related('batch', 'candidate')
        .get(pk=invitation_id)
    )
    try:
        return ExamAttempt.objects.select_related('invitation', 'invitation__batch').get(
            invitation=invitation
        ), False
    except ExamAttempt.DoesNotExist:
        pass

    attempt = ExamAttempt.objects.create(
        candidate=invitation.candidate,
        invitation=invitation,
        # started_at stays null here on purpose - the clock starts only when the candidate opens
        # the exam window (begin_exam), so identity capture and reading the instructions don't
        # eat into their exam time.
        status=ExamAttempt.Status.IN_PROGRESS,
        ip_address=ip_address,
        user_agent=(user_agent or '')[:255],
    )
    _assign_questions(attempt, invitation.batch)
    # is_link_used is NOT set here. Identity capture is not the point of no return - a
    # candidate whose browser dies while taking their ID photo must still be able to reopen
    # the link and resume. The link is spent when they actually enter the exam window; see
    # begin_exam, which is the one place that flips it.
    return attempt, True


def save_answer(attempt, question_id, selected_option, time_spent_seconds=None,
                marked_for_review=None):
    """Idempotent UPDATE, never an insert - the question must already be one of this attempt's
    assigned ExamAnswer rows (created at start time). Raises ExamAnswer.DoesNotExist if not,
    which the view translates to a 404.

    `marked_for_review=None` means "leave it as-is" (the caller didn't send the field at all -
    see AnswerSerializer) - selecting an option must not silently clear an existing review flag.
    """
    answer = attempt.examanswer_set.get(question_id=question_id)
    answer.selected_option = selected_option or None
    answer.answered_at = timezone.now() if selected_option else None
    update_fields = ['selected_option', 'answered_at']
    if time_spent_seconds is not None:
        answer.time_spent_seconds = time_spent_seconds
        update_fields.append('time_spent_seconds')
    if marked_for_review is not None:
        answer.marked_for_review = marked_for_review
        update_fields.append('marked_for_review')
    answer.save(update_fields=update_fields)
    return answer


def build_session_state(attempt):
    """Render payload for GET /api/exam/session/ - never includes correct_option."""
    answers = list(
        attempt.examanswer_set.select_related('question', 'question__section')
        .order_by('answer_id')
    )
    # Built from the batch's own sections, in their configured order - not from a fixed list.
    ordered_keys = [bs.section.section_key for bs in batch_sections(attempt.invitation.batch)]
    sections = {
        bs.section.section_key: {
            'key': bs.section.section_key, 'label': bs.section.section_name, 'questions': [],
        }
        for bs in batch_sections(attempt.invitation.batch)
    }
    for answer in answers:
        question = answer.question
        # A section removed from the batch after this paper was drawn would have no bucket.
        # Keeping the answer visible matters more than the tidy grouping: the candidate was
        # assigned that question and must still be able to answer it.
        if question.section.section_key not in sections:
            sections[question.section.section_key] = {
                'key': question.section.section_key,
                'label': question.section.section_name, 'questions': [],
            }
            ordered_keys.append(question.section.section_key)
        sections[question.section.section_key]['questions'].append({
            'question_id': question.question_id,
            'question_text': question.question_text,
            'option_a': question.option_a,
            'option_b': question.option_b,
            'option_c': question.option_c,
            'option_d': question.option_d,
            'selected_option': answer.selected_option,
            'marked_for_review': answer.marked_for_review,
        })
    return {
        'remaining_seconds': remaining_seconds(attempt),
        'sections': [sections[key] for key in ordered_keys if sections[key]['questions']],
        # Single choke point this flag rides from Batch to the frontend guards - see
        # ExamAttemptPage.jsx, which ANDs this into useVisionProctoringGuard/
        # useVoiceActivityGuard's own `active` argument.
        'ai_proctoring_enabled': attempt.invitation.batch.ai_proctoring_enabled,
        # So the candidate's on-screen warning counter survives a reload. The violation response
        # carries these too, but that only exists at the moment a warning fires - a candidate who
        # reloads, or whose browser crashes mid-exam, would otherwise come back to a counter
        # reading zero while the server still holds two against them. Read from the same
        # ProctoringEvent stream record_violation writes, so the screen and the decision to
        # terminate can never be counting different things.
        'warnings_used': warnings_used(attempt),
        'warnings_allowed': MAX_WARNINGS,
    }


def _load_answers(attempt):
    return list(
        attempt.examanswer_set.select_related('question', 'question__section')
        .order_by('answer_id')
    )


# Attempt-level fields _grade_sections writes, for a targeted save() on re-grade. The
# per-section values are AttemptSectionScore rows, which _grade_sections rewrites itself.
GRADED_FIELDS = ['total_correct', 'total_marks_earned', 'total_marks', 'overall_score']


def _section_score_snapshot(attempt):
    """Comparable value for this attempt's section rows, for regrade_attempt's change detection.

    A set of tuples rather than the model instances: the rows are deleted and recreated on every
    grade, so their primary keys always differ and comparing objects would report a change every
    single time.
    """
    return {
        (s.section_id, s.score, s.total_marks, s.cleared)
        for s in AttemptSectionScore.objects.filter(attempt=attempt)
    }


def section_marks(answers):
    """{section_key: (marks_earned, marks_available)} over a loaded answer list.

    The denominator is the marks on THIS attempt's own paper, never the batch's configured
    question count: with weighted marks those are different numbers, and a stratified random
    draw can give two candidates in one batch papers worth different totals. Shared with the
    read paths (views/exam._result_payload, serializers/candidates) so a score and the total it
    is shown over can't be computed two different ways.
    """
    totals = {}
    for answer in answers:
        key = answer.question.section.section_key
        earned, available = totals.get(key, (0, 0))
        marks = answer.question.marks
        totals[key] = (earned + (marks if answer.is_correct else 0), available + marks)
    return totals


def section_marks_for_attempt(attempt):
    """section_marks() for a caller that doesn't already hold the attempt's answers - one
    query, so it belongs on a detail/result view rather than inside a list loop.
    """
    return section_marks(_load_answers(attempt))


def marks_needed_to_clear(available, cutoff):
    """The fewest marks that clear `cutoff` percent of `available` - the smallest whole m where
    m / available * 100 >= cutoff.

    Exactly equivalent to comparing the percentage directly, and _grade_sections derives BOTH
    "cleared" and "how many marks short" from this one number specifically so the two can never
    disagree. Computing them separately would have let a rounding difference declare a section
    failed and simultaneously zero marks short.

    Decimal with ROUND_CEILING, not float: cutoffs are stored as Decimal, and a percentage like
    33.33 against a 3-mark section is precisely where binary floating point rounds the wrong way
    at the boundary.
    """
    return int((Decimal(cutoff) * available / 100).to_integral_value(rounding=ROUND_CEILING))


# A candidate who missed the cutoff by a hair, having genuinely cleared most of the paper, is
# put in front of a human instead of being failed outright - see Candidate.Result.BORDERLINE.
#
# Three conditions, ALL required:
#   1. At least 2 sections actually CLEARED. This is the one that keeps the queue meaningful:
#      without it, someone scoring 1/10, 2/10, 0/10, 0/10 against a 30% cutoff is "within a
#      mark" in one section and technically near-missing in the rest, which is not a near miss
#      at all - they did not demonstrate competence anywhere.
#   2. EVERY missed section within 1 mark. Being 1 short in two sections and 4 short in a third
#      is a clear fail; the 4-mark gap is not something a TA should be asked to wave through.
#   3. At most 3 sections missed. Redundant while there are exactly 4 sections (clearing 2
#      leaves at most 2 missed), kept explicit so the rule stays correct if that ever changes.
BORDERLINE_MAX_SHORTFALL = 1
BORDERLINE_MAX_SECTIONS = 3
BORDERLINE_MIN_CLEARED = 2


def is_borderline(missed_by, cleared_count):
    """Whether {section_key: marks short} plus the number of sections cleared is a borderline
    miss.

    False for an empty `missed_by` - a candidate who missed nothing passed outright and never
    needs a human decision.
    """
    if not missed_by or len(missed_by) > BORDERLINE_MAX_SECTIONS:
        return False
    if cleared_count < BORDERLINE_MIN_CLEARED:
        return False
    return all(short <= BORDERLINE_MAX_SHORTFALL for short in missed_by.values())


def _grade_sections(attempt, answers, batch):
    """Recompute per-section scores/cleared and the overall totals from already-marked answers,
    against the batch's CURRENT cutoffs. Returns
    (all_cleared, {section_key: marks short}, number of sections cleared).

    Split out of finalize_attempt so re-grading after a cutoff change (see regrade_batch) runs
    exactly the same arithmetic rather than a second, drifting copy of it.

    Scoring is MARKS-WEIGHTED: a question worth 2 contributes twice what a question worth 1
    does, both to the section score and to the percentage the cutoff is applied to. It used to
    count correct answers instead, which made Question.marks a field a TA could set on import
    with no effect whatsoever on any result - the number was collected, validated, displayed in
    the question bank, and then silently ignored. Every question in the bank is currently worth
    1 mark, so this changes no existing result by a single point; it makes the field mean what
    it says from the next weighted question onwards.

    NOTE on units: `<section>_score` and `total_marks_earned` are MARKS, `total_correct` is a
    QUESTION COUNT (deliberately kept, it answers a different question - "how many did they get
    right"), and `overall_score` is a PERCENTAGE. Mixing those up is what previously made a
    2-out-of-40 result render as "5/40" in the UI.
    """
    marks_earned = marks_available = 0
    all_cleared = True
    missed_by = {}
    cleared_count = 0
    marks_by_section = section_marks(answers)
    score_rows = []
    for batch_section in batch_sections(batch):
        section_key = batch_section.section.section_key
        earned, available = marks_by_section.get(section_key, (0, 0))
        marks_earned += earned
        marks_available += available

        if available == 0:
            # The candidate's paper carried nothing for this section - counts as neither
            # cleared nor missed, since there was nothing to sit.
            cleared = None
        else:
            needed = marks_needed_to_clear(available, batch_section.cutoff)
            cleared = earned >= needed
            if cleared:
                cleared_count += 1
            else:
                all_cleared = False
                missed_by[section_key] = needed - earned

        score_rows.append(AttemptSectionScore(
            attempt=attempt, section_id=batch_section.section_id,
            score=earned, total_marks=available, cleared=cleared,
        ))

    # Replaced wholesale rather than updated in place: a re-grade after a section was added to
    # or removed from the batch must leave exactly the batch's CURRENT sections behind, with no
    # stale row for one that is no longer part of it.
    AttemptSectionScore.objects.filter(attempt=attempt).delete()
    AttemptSectionScore.objects.bulk_create(score_rows)

    attempt.total_correct = sum(1 for a in answers if a.is_correct)
    attempt.total_marks_earned = marks_earned
    attempt.total_marks = marks_available
    attempt.overall_score = (
        round(Decimal(marks_earned) / Decimal(marks_available) * 100, 2)
        if marks_available else Decimal('0.00')
    )
    return all_cleared, missed_by, cleared_count


def _write_candidate_result(candidate, result):
    """finalize_attempt and regrade_attempt are the only writers of Candidate.result."""
    candidate.result = result
    candidate.save(update_fields=['result', 'overall_score'])


def graded_result(all_cleared, missed_by, cleared_count):
    """The Candidate.Result a set of section outcomes earns, before any human decision."""
    if all_cleared:
        return Candidate.Result.PASS
    return (
        Candidate.Result.BORDERLINE if is_borderline(missed_by, cleared_count)
        else Candidate.Result.FAIL
    )


def regrade_attempt(attempt, batch=None):
    """Re-evaluate an already-graded attempt against the batch's current cutoffs.

    IN_PROGRESS attempts are skipped - they have no scores yet.

    A TERMINATED attempt has its section scores and Cleared flags recomputed, but its RESULT
    stays FAIL: it failed on proctoring grounds, and lowering a cutoff must not resurrect it.
    Those flags used to be skipped entirely, which made Candidate Details read as a
    contradiction - the Section-wise Result table renders each section's CURRENT cutoff next to
    a Cleared flag stored at submit time, so after a cutoff change it showed "2/10, cutoff 20%,
    Not Cleared" and looked exactly like lowering the cutoff had done nothing at all.

    Deliberately does NOT re-mark ExamAnswer.is_correct - the answers and the answer key are not
    what changed. Only the verdict derived from them is recomputed.

    A result a TA or Admin decided by hand (Candidate.result_decided_by, only ever set for a
    BORDERLINE candidate) is left alone - the attempt's own scores and section flags are still
    recomputed and saved, but the human's call is not overwritten by the machine's. Without this,
    revising a cutoff would silently undo every borderline decision already made on that batch.
    They can always decide again from Candidate Details.

    Returns True if anything actually changed.
    """
    if attempt.status not in (ExamAttempt.Status.SUBMITTED, ExamAttempt.Status.TERMINATED):
        return False

    batch = batch or attempt.invitation.batch
    before = [getattr(attempt, f) for f in GRADED_FIELDS]
    # Section rows are compared too, not just the attempt-level totals. A cutoff change flips
    # `cleared` while leaving every total identical, so comparing GRADED_FIELDS alone would
    # report "nothing changed" for precisely the edit this function exists to apply - and
    # regrade_batch's count, which is what the TA is shown, would say 0 candidates affected.
    before_sections = _section_score_snapshot(attempt)
    all_cleared, missed_by, cleared_count = _grade_sections(
        attempt, _load_answers(attempt), batch,
    )
    changed = (
        before != [getattr(attempt, f) for f in GRADED_FIELDS]
        or before_sections != _section_score_snapshot(attempt)
    )

    candidate = attempt.candidate
    decided_by_hand = candidate.result_decided_by_id is not None
    terminated = attempt.status == ExamAttempt.Status.TERMINATED
    if decided_by_hand:
        new_result = candidate.result
    elif terminated:
        new_result = Candidate.Result.FAIL
    else:
        new_result = graded_result(all_cleared, missed_by, cleared_count)

    # Only the LATEST attempt may set the candidate's result. An older one's section scores are
    # still recomputed above - they are that attempt's own record and Candidate Details renders
    # them - but its verdict is superseded and must not be written back.
    #
    # Without this, re-grading a batch walked every attempt and let whichever it touched last
    # win. A candidate with an earlier TERMINATED attempt and a later clean pass was flipped to
    # FAIL, because the terminated one pins FAIL unconditionally - so simply revising a cutoff
    # silently failed somebody who had passed. Found on batch 443: one terminated 10/40, one
    # submitted 34/40 with every section cleared, stored as pass, regraded to fail.
    #
    # -attempt_id matches serializers/candidates._latest_attempt, which is what every screen
    # reads, so the result now follows the attempt the app actually shows.
    is_latest = not (
        ExamAttempt.objects
        .filter(candidate_id=candidate.pk, attempt_id__gt=attempt.attempt_id)
        .exists()
    )
    result_changed = is_latest and (
        candidate.result != new_result or candidate.overall_score != attempt.overall_score
    )

    if changed:
        attempt.save(update_fields=GRADED_FIELDS)
    if result_changed:
        candidate.overall_score = attempt.overall_score
        _write_candidate_result(candidate, new_result)
    return changed or result_changed


def regrade_batch(batch):
    """Re-grade every finished attempt in a batch - called when its cutoffs change, so the
    pass/fail shown on Batch Details and Candidate Details reflects the new cutoffs immediately
    instead of the values stored at submit time. Returns the number of attempts affected.

    Terminated attempts are included so their Section-wise Result table stops contradicting the
    cutoff printed beside it (see regrade_attempt); their RESULT is still pinned to FAIL there.
    """
    attempts = ExamAttempt.objects.select_related('candidate', 'invitation__batch').filter(
        invitation__batch=batch,
        status__in=(ExamAttempt.Status.SUBMITTED, ExamAttempt.Status.TERMINATED),
    )
    return sum(1 for attempt in attempts if regrade_attempt(attempt, batch))


def finalize_attempt(attempt, outcome, reason=None):
    """Score the attempt and close it out. Idempotent - a no-op if it isn't IN_PROGRESS
    anymore, which is what lets auto-finalize-on-expired-auth, an explicit submit, and the
    tab-switch terminate endpoint all call this without racing each other.

    `outcome` is 'submitted' (manual submit AND time-expiry - a candidate who ran out of time
    did nothing wrong, so it's scored like a normal submission) or 'terminated' (the tab-switch/
    window-blur proctoring violation).
    """
    if attempt.status != ExamAttempt.Status.IN_PROGRESS:
        return attempt

    answers = _load_answers(attempt)
    answered = [a for a in answers if a.selected_option]
    for answer in answered:
        answer.is_correct = (answer.selected_option == answer.question.correct_option)
    if answered:
        ExamAnswer.objects.bulk_update(answered, ['is_correct'])

    batch = attempt.invitation.batch
    all_cleared, missed_by, cleared_count = _grade_sections(attempt, answers, batch)
    attempt.total_answered = len(answered)

    now = timezone.now()
    if outcome == 'submitted':
        attempt.status = ExamAttempt.Status.SUBMITTED
        attempt.submitted_at = now
    else:
        attempt.status = ExamAttempt.Status.TERMINATED
        attempt.terminated_at = now
        attempt.termination_reason = reason
    attempt.save()

    # First writer of these two fields anywhere in the codebase - Candidate.result has never
    # been set before this (services/invites.py only ever moves candidate.status). A terminated
    # attempt fails outright, matching the wireframe's zero-tolerance framing - and is never
    # BORDERLINE however close the marks were, because what failed it was the proctoring
    # violation, not the score.
    candidate = attempt.candidate
    candidate.overall_score = attempt.overall_score
    _write_candidate_result(
        candidate,
        graded_result(all_cleared, missed_by, cleared_count) if outcome == 'submitted'
        else Candidate.Result.FAIL,
    )

    return attempt
