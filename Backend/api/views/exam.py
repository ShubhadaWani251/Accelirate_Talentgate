"""Candidate-facing exam-taking portal - everything behind the /t/<token> link.

Deliberately separate authentication/permission story from the rest of the API: candidates
aren't api.User rows at all, so the fully-public endpoints below (token landing, email
verification, identity capture) explicitly clear authentication_classes rather than relying on
the global CustomJWTAuthentication default, and every endpoint from identity capture onward
authenticates via CandidateAttemptAuthentication (api/authentication.py) instead.
"""

import logging

from django.conf import settings
from django.db import connections
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.http import Http404, HttpResponse
from django_ratelimit.decorators import ratelimit
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.authentication import CandidateAttemptAuthentication
from api.models import ExamAnswer, ExamAttempt, Invitation, ProctoringEvent
from api.serializers.exam import AnswerSerializer, EmailVerifySerializer, TerminateSerializer
from api.services import aadhaar, blob_storage, exam_session, seb
from api.services.image_validation import InvalidImageUpload, validate_identity_photo
from api.services.exam_session import TerminationReason
from api.services.question_selection import InsufficientQuestionsError, batch_sections
from api.services.tokens import issue_attempt_token
from api.utils.net import get_client_ip, ratelimit_attempt_key, ratelimit_token_key

logger = logging.getLogger(__name__)


def _get_invitation(token):
    try:
        return Invitation.objects.select_related('batch', 'candidate').get(unique_link_token=token)
    except Invitation.DoesNotExist:
        return None


def _cancelled_batch_error(invitation):
    """A 403 when this invitation's batch has been deactivated, or None to carry on.

    403 rather than 400: the link is valid and the candidate is who they say they are - what
    has changed is that the organisation called the drive off. A 400 "invalid or expired link"
    would send them to the recruitment team convinced their invitation was broken.

    Called from EVERY token-scoped entry point rather than folded into _get_invitation, so the
    refusal can carry its own message instead of being flattened into "no such link". The
    attempt-authenticated half of the exam is covered separately, in
    authentication.CandidateAttemptAuthentication - between them nothing reaches a view.
    """
    if exam_session.batch_is_cancelled(invitation.batch):
        return Response({'detail': exam_session.CANCELLED_BATCH_MESSAGE},
                         status=status.HTTP_403_FORBIDDEN)
    return None


def _open_invitation_or_error(token):
    """The identical 3-check preamble both identity-capture views need (valid, unexpired
    invitation whose assessment window has opened). Returns (invitation, None) on success or
    (None, error_response) on failure - identity capture always happens before the clock starts
    (begin_exam is the exam screen's own first move, after this), so unlike the landing/
    verify-email checks there's no in-progress-with-started_at case to carve out here.
    """
    invitation = _get_invitation(token)
    if invitation is None or invitation.link_expired_at < timezone.now():
        return None, Response({'detail': 'This assessment link is invalid or has expired.'},
                               status=status.HTTP_400_BAD_REQUEST)

    cancelled = _cancelled_batch_error(invitation)
    if cancelled is not None:
        return None, cancelled

    if exam_session.link_not_yet_open(invitation):
        opens_at = exam_session.invitation_opens_at(invitation).isoformat()
        return None, Response(
            {'detail': f'This assessment is not open yet. It becomes available at '
                        f'{opens_at}.',
             'opens_at': opens_at},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return invitation, None


def _instructions_payload(invitation):
    batch = invitation.batch
    sections = [
        {
            'key': bs.section.section_key,
            'label': bs.section.section_name,
            'question_count': bs.question_count,
            'cutoff': float(bs.cutoff),
        }
        for bs in batch_sections(batch)
        if bs.question_count > 0
    ]
    return {
        'batch_name': batch.batch_name,
        'candidate_name': invitation.candidate.full_name,
        'exam_duration_minutes': batch.exam_duration_minutes,
        'total_questions': sum(s['question_count'] for s in sections),
        'sections': sections,
    }


def _result_payload(attempt):
    """The candidate's own end-of-exam screen (ExamResult.jsx): section label and "score/total"
    only, no pass/fail and no cutoff - see that component for why.

    `score` and `total` are both MARKS, read off the attempt's own AttemptSectionScore rows
    rather than the batch's configured question counts. Those two only agree while every
    question is worth 1 mark; a marks-weighted section would otherwise show a candidate
    something like "12/10".
    """
    batch = attempt.invitation.batch
    cutoff_by_section = {bs.section_id: float(bs.cutoff) for bs in batch_sections(batch)}
    sections = [
        {
            'key': row.section.section_key,
            'label': row.section.section_name,
            'score': row.score,
            'total': row.total_marks,
            # 0.0 for a section since removed from the batch - the score still shown, with no
            # cutoff to claim it was judged against one that no longer exists.
            'cutoff': cutoff_by_section.get(row.section_id, 0.0),
            'cleared': row.cleared,
        }
        for row in attempt.section_scores.select_related('section').all()
    ]
    return {
        'result': attempt.candidate.result,
        'total_correct': attempt.total_correct,
        'total_answered': attempt.total_answered,
        'total_marks_earned': attempt.total_marks_earned,
        'total_marks': attempt.total_marks,
        # Still a COUNT of questions, off the batch config - not `sum(s['total'])`, which is
        # a marks figure.
        'total_questions': sum(bs.question_count for bs in batch_sections(batch)),
        'sections': sections,
    }


@method_decorator(ratelimit(key=ratelimit_token_key, rate='10/m', method='GET', block=False), name='get')
class ExamTokenLandingView(APIView):
    """GET /api/exam/token/<token>/ - screen c-verify's initial load. Never reveals the
    candidate's identity off a bare token; that only happens once the email is confirmed
    (ExamVerifyEmailView).
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'reason': 'invalid'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        invitation = _get_invitation(token)
        if invitation is None:
            return Response({'reason': 'invalid'})

        if not invitation.link_clicked_at:
            invitation.link_clicked_at = timezone.now()
            invitation.save(update_fields=['link_clicked_at'])

        # Reported like the other landing outcomes (a `reason`, not a `detail`), so the exam
        # portal's own screen can say what happened rather than falling through to a generic
        # error. Checked before the window, because a cancelled drive is cancelled whether or
        # not its dates have come round.
        if exam_session.batch_is_cancelled(invitation.batch):
            return Response({'reason': 'cancelled',
                             'detail': exam_session.CANCELLED_BATCH_MESSAGE})

        if invitation.link_expired_at < timezone.now():
            opens_at = exam_session.invitation_opens_at(invitation)
            return Response({
                'reason': 'expired',
                'link_valid_from': opens_at.isoformat() if opens_at else None,
                'link_valid_until': invitation.link_expired_at.isoformat(),
            })

        attempt = ExamAttempt.objects.filter(invitation=invitation).first()

        # Checked before the clock has ever run for this attempt - once started_at is set the
        # window was open at the time it started (begin_exam enforces that), so this can never
        # block a genuinely in-progress exam, only a candidate arriving before it opens.
        if (attempt is None or attempt.started_at is None) and exam_session.link_not_yet_open(
            invitation
        ):
            return Response({
                'reason': 'not_yet_open',
                'opens_at': exam_session.invitation_opens_at(invitation).isoformat(),
            })

        # An attempt can now exist from an Aadhaar-only capture the candidate never finished (see
        # identity_capture_complete's own docstring) - treat that exactly like no attempt at all,
        # not something to resume into.
        if attempt is None or not exam_session.identity_capture_complete(attempt):
            return Response({'reason': 'ok', 'resume': False})

        if attempt.status == ExamAttempt.Status.IN_PROGRESS and exam_session.is_expired(attempt):
            exam_session.finalize_attempt(attempt, outcome='submitted')
            attempt.refresh_from_db()

        # The clock has genuinely started (started_at is set) but we're back on the PUBLIC
        # landing page rather than the exam itself - the only legitimate way to still be
        # in-progress and reach this view is a lost session (tab closed and reopened, a
        # different browser/device, or cleared storage), since an ordinary same-tab reload of
        # the exam page never touches this view at all (see ExamAttemptPage's own
        # restoreAttemptToken, which resumes straight from GET /api/exam/session/). That gap is
        # exactly what let a candidate close the tab after reading every question, look up the
        # answers elsewhere, then reopen this same link with the timer and any already-marked
        # answers untouched - so treat it as abandonment, zero-tolerance, same as a deliberate
        # devtools/screenshot attempt.
        if attempt.status == ExamAttempt.Status.IN_PROGRESS and attempt.started_at is not None:
            exam_session.record_violation(attempt, TerminationReason.LINK_REOPENED)
            attempt.refresh_from_db()

        if attempt.status != ExamAttempt.Status.IN_PROGRESS:
            return Response({'reason': 'completed'})
        return Response({'reason': 'ok', 'resume': True})


@method_decorator(ratelimit(key=ratelimit_token_key, rate='10/m', method='POST', block=False), name='post')
class ExamVerifyEmailView(APIView):
    """POST /api/exam/token/<token>/verify-email/ - screen c-verify's "Continue". Matching
    email proceeds to Instructions (fresh start) or straight back into an in-progress attempt
    (resume, see plan §8) with a freshly-minted attempt JWT.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many attempts. Please try again shortly.'},
                             status=status.HTTP_429_TOO_MANY_REQUESTS)

        serializer = EmailVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email'].strip().lower()

        invitation = _get_invitation(token)
        if invitation is None or invitation.link_expired_at < timezone.now():
            return Response({'detail': 'This assessment link is invalid or has expired.'},
                             status=status.HTTP_400_BAD_REQUEST)

        cancelled = _cancelled_batch_error(invitation)
        if cancelled is not None:
            return cancelled

        if invitation.candidate.email.strip().lower() != email:
            return Response(
                {'detail': 'That email does not match the address this assessment link was sent to.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        attempt = (
            ExamAttempt.objects.select_related('invitation', 'invitation__batch', 'candidate')
            .filter(invitation=invitation)
            .first()
        )

        # Belt and braces alongside ExamTokenLandingView's identical check - the frontend never
        # shows this form until landing has already confirmed the window is open, but this
        # endpoint is reachable directly, and started_at can never be set before the window
        # opened (begin_exam enforces that), so this never blocks a real in-progress exam.
        if (attempt is None or attempt.started_at is None) and exam_session.link_not_yet_open(
            invitation
        ):
            opens_at = exam_session.invitation_opens_at(invitation).isoformat()
            return Response(
                {'detail': f'This assessment is not open yet. It becomes available at '
                            f'{opens_at}.',
                 'opens_at': opens_at},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if attempt and attempt.status == ExamAttempt.Status.IN_PROGRESS:
            if exam_session.is_expired(attempt):
                exam_session.finalize_attempt(attempt, outcome='submitted')
                return Response({'detail': 'This assessment has already ended.'},
                                 status=status.HTTP_400_BAD_REQUEST)
            # Same gap as ExamTokenLandingView (see its comment): the clock is running but we're
            # back on the public verify-email step rather than the exam itself, which only
            # happens when the original session is gone. End it rather than resuming.
            if attempt.started_at is not None:
                exam_session.record_violation(attempt, TerminationReason.LINK_REOPENED)
                return Response({'detail': 'This assessment has already been completed.'},
                                 status=status.HTTP_400_BAD_REQUEST)
            if exam_session.identity_capture_complete(attempt):
                return Response({
                    'resume': True,
                    'attempt_token': issue_attempt_token(attempt),
                    **exam_session.build_session_state(attempt),
                })
            # Else: an Aadhaar-only capture was abandoned before ever reaching face-photo capture
            # - fall through to the fresh-start response below. start_or_resume_attempt (hit next
            # via the Aadhaar capture endpoint) finds and reuses this same row, so their
            # aadhaar_verification_attempts count is preserved, not reset.
        elif attempt:  # SUBMITTED or TERMINATED
            return Response({'detail': 'This assessment has already been completed.'},
                             status=status.HTTP_400_BAD_REQUEST)

        return Response({'resume': False, **_instructions_payload(invitation)})


@method_decorator(ratelimit(key=ratelimit_token_key, rate='5/m', method='POST', block=False), name='post')
class ExamIdentityAadhaarCaptureView(APIView):
    """POST /api/exam/token/<token>/identity/aadhaar/ - screen c-idverify's FIRST step, the
    Aadhaar Card photo. Split out from what is now ExamIdentityCaptureView (face photo, below) so
    a candidate can get a real, synchronous verification verdict and retry - as many times as it
    takes - BEFORE ever reaching face-photo capture or starting the exam - the old one-shot
    combined endpoint had no way to support that. By policy there is no attempt cap: the exam
    cannot begin without a confirmed match (see ExamIdentityCaptureView below), so retries are
    unlimited. A resubmit after a MATCH just returns the frozen verdict rather than re-verifying
    anything (see aadhaar.can_retry).
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser]

    def post(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many attempts. Please try again shortly.'},
                             status=status.HTTP_429_TOO_MANY_REQUESTS)

        invitation, error = _open_invitation_or_error(token)
        if error:
            return error

        id_photo = request.FILES.get('id_photo')
        if not id_photo:
            return Response({'detail': 'An Aadhaar Card photo is required.'},
                             status=status.HTTP_400_BAD_REQUEST)
        try:
            # JPEG/PNG only. The PDF path was removed on request: the front side of the card,
            # photographed or screenshotted, is what verification reads, and accepting a second
            # format doubled the ways a capture could arrive unreadable. This is the line that
            # actually enforces it - the file picker's `accept` attribute is advisory, since
            # every OS picker offers an "All Files" escape.
            validate_identity_photo(id_photo, 'Aadhaar Card photo')
        except InvalidImageUpload as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            attempt, _created = exam_session.start_or_resume_attempt(
                invitation.pk, get_client_ip(request), request.META.get('HTTP_USER_AGENT', ''),
            )
        except InsufficientQuestionsError as exc:
            logger.error('Cannot start attempt for invitation_id=%s: %s', invitation.pk, exc)
            return Response(
                {'detail': 'This assessment cannot be started right now. Please contact support.'},
                status=status.HTTP_409_CONFLICT,
            )

        if attempt.status != ExamAttempt.Status.IN_PROGRESS:
            return Response({'detail': 'This assessment has already been completed.'},
                             status=status.HTTP_400_BAD_REQUEST)

        if not aadhaar.can_retry(attempt):
            return Response(aadhaar.capture_response(attempt))

        # Read once and reused below for QR/OCR verification - id_photo is an uploaded file
        # stream, and a second .read() after the first would return nothing. Same content-type
        # caveat as the face photo (see ExamIdentityCaptureView) - validate_identity_photo is what
        # actually guards against a malicious declared type.
        id_photo_bytes = id_photo.read()
        id_photo_content_type = id_photo.content_type

        # A PDF used to be rendered to a PNG here before anything was stored. That branch is gone
        # with the format itself - validate_identity_photo above now rejects a PDF outright, so
        # nothing could reach this point to convert. services/aadhaar_pdf.py is left in place and
        # still tested: re-enabling is `allow_pdf=True` above plus restoring this block, rather
        # than rewriting the UIDAI password derivation from scratch.
        try:
            attempt.aadhaar_capture_url = blob_storage.upload_photo(
                attempt.attempt_id, 'id_photo', id_photo_bytes, id_photo_content_type,
            )
        except Exception:
            logger.exception(
                'Aadhaar photo upload failed for attempt_id=%s (invitation_id=%s)',
                attempt.attempt_id, invitation.pk,
            )
            return Response(
                {'detail': 'Photo upload failed - evidence storage is unavailable right now. '
                           'Please try again in a moment.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        update_fields = ['aadhaar_capture_url']
        # Purely informational (how many tries it took, visible to a TA) - retries are unlimited
        # either way, so nothing reads this count to decide whether to keep allowing them. Only
        # counted while the feature is on, which it is by default in every environment.
        if settings.AADHAAR_VERIFICATION_ENABLED:
            attempt.aadhaar_verification_attempts += 1
            update_fields.append('aadhaar_verification_attempts')
        attempt.save(update_fields=update_fields)

        # Fast path (QR + Verhoeff) first; only tries OCR if that didn't just confirm a match -
        # most current cards use the newer Secure QR format this doesn't decode, so this is the
        # common case, not a rare fallback. Checked against MATCH, not PENDING: this line is only
        # ever reached when the candidate is retrying (can_retry already refused a resubmit once
        # MATCH is reached, above), and a previous attempt may have left the attempt's stored
        # status at MISMATCH rather than PENDING - gating on PENDING here would then skip OCR on
        # every subsequent retry forever, since verify_identity_photo (no QR on this photo) never
        # touches an existing MISMATCH back to PENDING. A fresh photo always deserves a fresh OCR
        # pass. Neither call raises, blocks, or forces a verdict - both degrade to leaving the
        # attempt exactly as it was on any failure.
        aadhaar.verify_identity_photo(attempt, id_photo_bytes)
        if attempt.aadhaar_verification_status != ExamAttempt.AadhaarVerificationStatus.MATCH:
            aadhaar.try_ocr_inline(attempt, id_photo_bytes)

        return Response(aadhaar.capture_response(attempt))


@method_decorator(ratelimit(key=ratelimit_token_key, rate='5/m', method='POST', block=False), name='post')
class ExamIdentityCaptureView(APIView):
    """POST /api/exam/token/<token>/identity/ - screen c-idverify's SECOND step, the face photo.
    The Aadhaar photo is captured separately first (ExamIdentityAadhaarCaptureView above), since
    it needs its own real-time verify-and-retry loop before this point. By policy, this is the
    hard gate: while AADHAAR_VERIFICATION_ENABLED is on, this endpoint refuses to proceed (and so
    the exam cannot start) until that Aadhaar photo has actually been confirmed as a MATCH - a
    mismatch, unreadable card, or a photo never submitted at all are all refused here, not waved
    through. When the feature is off (today's default), this check is a no-op and behaves exactly
    as it always has.
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser]

    def post(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many attempts. Please try again shortly.'},
                             status=status.HTTP_429_TOO_MANY_REQUESTS)

        invitation, error = _open_invitation_or_error(token)
        if error:
            return error

        face_photo = request.FILES.get('face_photo')
        if not face_photo:
            return Response({'detail': 'A face photo is required.'},
                             status=status.HTTP_400_BAD_REQUEST)

        # The declared content type on a multipart file is whatever the CLIENT asserts, not a
        # property of the bytes. Unvalidated, it was stored verbatim on the blob and later
        # rendered by a TA's browser (Candidate Details opens the evidence URL directly,
        # target="_blank", no `download` attribute) - so a malicious upload declaring
        # image/svg+xml or text/html with embedded script would have executed in the storage
        # origin the moment staff opened it as "evidence". This endpoint is unauthenticated by
        # necessity (a candidate hasn't started their exam yet), so the only gate is a valid
        # invitation token - not a meaningful barrier to a candidate targeting their own link.
        try:
            validate_identity_photo(face_photo, 'Face photo')
        except InvalidImageUpload as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            attempt, _created = exam_session.start_or_resume_attempt(
                invitation.pk, get_client_ip(request), request.META.get('HTTP_USER_AGENT', ''),
            )
        except InsufficientQuestionsError as exc:
            logger.error('Cannot start attempt for invitation_id=%s: %s', invitation.pk, exc)
            return Response(
                {'detail': 'This assessment cannot be started right now. Please contact support.'},
                status=status.HTTP_409_CONFLICT,
            )

        if attempt.status != ExamAttempt.Status.IN_PROGRESS:
            return Response({'detail': 'This assessment has already been completed.'},
                             status=status.HTTP_400_BAD_REQUEST)

        if not attempt.aadhaar_capture_url:
            return Response({'detail': 'Please capture your Aadhaar Card photo first.'},
                             status=status.HTTP_400_BAD_REQUEST)

        # The real enforcement point for the hard-block policy: a candidate who bypassed the
        # frontend entirely (calling this endpoint directly) is still refused here, not just
        # nudged away in the UI. Only checked while the feature is on - which it is by default
        # in every environment, so this gate is live unless someone has explicitly disabled it.
        if (settings.AADHAAR_VERIFICATION_ENABLED
                and attempt.aadhaar_verification_status != ExamAttempt.AadhaarVerificationStatus.MATCH):
            return Response(
                {'detail': 'Your Aadhaar Card could not be verified. Please go back and retake '
                           'the photo - the assessment cannot start until it is verified.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A second person seen on camera during identity verification. Recorded, never blocking:
        # capture is already disabled while an extra face is visible (see useLiveFaceCheck), so
        # by the time this request exists the candidate is alone again - but a tester sat through
        # the whole step with someone beside them and correctly reported that nothing anywhere
        # showed it afterwards, because proctoring events only begin once the exam does.
        #
        # Not a violation and not warnable: it costs nothing from the warning pool and cannot end
        # an attempt. It is evidence for a TA reading the attempt later, which is the gap. The
        # client asserts this, like any other field here, so it can be suppressed by someone
        # bypassing the frontend - it is a record for honest review, not an enforcement point.
        if str(request.data.get('extra_face_seen', '')).lower() == 'true':
            ProctoringEvent.objects.create(
                attempt=attempt,
                event_type='extra_person_detected',
                event_details={'stage': 'identity_verification', 'outcome': 'recorded'},
                is_violation=False,
                severity=ProctoringEvent.Severity.INFO,
            )

        if not attempt.id_verified_at:
            try:
                attempt.face_photo_url = blob_storage.upload_photo(
                    attempt.attempt_id, 'face_photo', face_photo.read(), face_photo.content_type,
                )
                attempt.id_verified_at = timezone.now()
                attempt.session_recording_url = blob_storage.start_recording_blob(attempt.attempt_id)
            except Exception:
                # A storage failure here (misconfigured/unreachable Azure) must not surface as an
                # unhandled 500 with no JSON body - the frontend can only show a specific message
                # if there's a `detail` to read.
                logger.exception(
                    'Evidence upload failed for attempt_id=%s (invitation_id=%s)',
                    attempt.attempt_id, invitation.pk,
                )
                return Response(
                    {'detail': 'Photo upload failed - evidence storage is unavailable right now. '
                               'Please try again in a moment.'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            attempt.save(update_fields=[
                'face_photo_url', 'id_verified_at', 'session_recording_url',
            ])

        # Opportunistic - see services.seb.record_seb_usage. If the candidate chose Safe Exam
        # Browser at the earlier choice screen, SEB has been the active browser since the very
        # first landing hit, so this is often the earliest point that can credit it; if not,
        # this is a silent no-op and identity capture proceeds exactly as it does today.
        seb.record_seb_usage(attempt, request, invitation)

        return Response({
            'attempt_token': issue_attempt_token(attempt),
            **exam_session.build_session_state(attempt),
        })


@method_decorator(ratelimit(key=ratelimit_token_key, rate='10/m', method='GET', block=False), name='get')
class ExamSebConfigView(APIView):
    """GET /api/exam/token/<token>/seb-config/ - the .seb file offered on the choice screen the
    candidate sees right after email verification, before camera permission. Public and
    unauthenticated for the same reason as the other token-scoped views above: a candidate
    reaches this before they have anything else to authenticate with.

    Deliberately GET, not POST: this is meant to be reachable both as a plain download link and
    via a seb:// launch URL, and a browser/OS following a custom URL scheme only ever issues a
    GET.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many attempts. Please try again shortly.'},
                             status=status.HTTP_429_TOO_MANY_REQUESTS)

        invitation = _get_invitation(token)
        if invitation is None or invitation.link_expired_at < timezone.now():
            return Response({'detail': 'This assessment link is invalid or has expired.'},
                             status=status.HTTP_400_BAD_REQUEST)

        cancelled = _cancelled_batch_error(invitation)
        if cancelled is not None:
            return cancelled

        response = HttpResponse(seb.build_config(invitation), content_type='application/octet-stream')
        # A fixed, generic filename rather than anything derived from the candidate/batch - the
        # file's contents are what matters, and there's no benefit to personalizing a name that
        # would need sanitizing.
        response['Content-Disposition'] = 'attachment; filename="accelieval-assessment.seb"'
        return response


@method_decorator(ratelimit(key=ratelimit_token_key, rate='10/m', method='GET', block=False), name='get')
class ExamSebConfigZipView(APIView):
    """GET /api/exam/token/<token>/seb-config.zip/ - the same .seb file as ExamSebConfigView,
    zipped - see services.seb.build_config_zip for why this exists: a client-side policy on some
    candidates' machines hard-blocks the raw .seb download outright, and .zip is about the most
    universally-unblocked download format there is. A plain alternative link, not a replacement -
    ExamSebChoice.jsx offers both, since most candidates never need this one at all.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many attempts. Please try again shortly.'},
                             status=status.HTTP_429_TOO_MANY_REQUESTS)

        invitation = _get_invitation(token)
        if invitation is None or invitation.link_expired_at < timezone.now():
            return Response({'detail': 'This assessment link is invalid or has expired.'},
                             status=status.HTTP_400_BAD_REQUEST)

        cancelled = _cancelled_batch_error(invitation)
        if cancelled is not None:
            return cancelled

        response = HttpResponse(seb.build_config_zip(invitation), content_type='application/zip')
        response['Content-Disposition'] = 'attachment; filename="accelieval-assessment.zip"'
        return response


class ExamBeginView(APIView):
    """POST /api/exam/begin/ - starts the clock, called once the candidate is actually looking at
    the exam window (not at identity capture). Idempotent: a reload/resume keeps the original
    started_at rather than handing out a fresh full duration.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            attempt = exam_session.begin_exam(request.user)
        except exam_session.ExamNotYetOpenError as exc:
            return Response(
                {'detail': f'This assessment is not open yet. It becomes available at '
                            f'{exc.opens_at.isoformat()}.',
                 'opens_at': exc.opens_at.isoformat()},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Called on every mount of the exam screen, including a mid-exam reload (see
        # ExamAttemptPage's begin-exam effect) - the more authoritative, repeated checkpoint to
        # pair with identity capture's earlier, one-shot opportunity. See
        # services.seb.record_seb_usage for why calling this from two places is safe.
        seb.record_seb_usage(attempt, request, attempt.invitation)
        return Response(exam_session.build_session_state(attempt))


class ExamHeartbeatView(APIView):
    """POST /api/exam/heartbeat/ - "I am still here", and nothing else.

    WHY THIS EXISTS. terminate_stale_attempts ends an attempt that has gone silent, and silence
    is measured by ExamAttempt.last_activity_at, which CandidateAttemptAuthentication stamps on
    any authenticated request. Until this endpoint, nothing in the exam screen called the server
    on a timer EXCEPT the recording chunk upload - so liveness rode on the single heaviest
    request the system makes, a multi-megabyte video POST. Anything that interrupted recording
    (storage unreachable, CORS misconfigured on the storage account, a camera glitch, a slow
    network) therefore ended the exams of candidates who were sitting there working.

    That is backwards: the cheapest possible request should be the one that proves someone is
    present. This is that request. It carries no body, touches no other table, and exists purely
    so the authentication layer above it can write one timestamp.

    Deliberately NOT merged into /exam/session/: that returns the whole session state and is
    called on mount, not on a timer. A liveness signal has to be something safe to send every
    few seconds forever.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # The stamp has already happened in CandidateAttemptAuthentication by the time this runs
        # (see HEARTBEAT_RESOLUTION there). Returning the status lets the client notice an
        # attempt that was closed out from under it - by the sweep, by the deadline, or by a
        # proctoring termination in another tab - without polling anything heavier.
        return Response({'status': request.user.status})


class ExamSessionView(APIView):
    """GET /api/exam/session/ - full render/resume state for screen c-exam.

    Deliberately does NOT start the clock - only ExamBeginView does, so merely reading state can
    never begin the exam.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(exam_session.build_session_state(request.user))


class ExamAnswerView(APIView):
    """PATCH /api/exam/answers/<question_id>/ - autosave, one question at a time."""
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def patch(self, request, question_id):
        serializer = AnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            answer = exam_session.save_answer(
                request.user, question_id,
                serializer.validated_data.get('selected_option'),
                serializer.validated_data.get('time_spent_seconds'),
                serializer.validated_data.get('marked_for_review'),
            )
        except ExamAnswer.DoesNotExist:
            raise Http404
        return Response({
            'question_id': question_id,
            'selected_option': answer.selected_option,
            'marked_for_review': answer.marked_for_review,
        })


# Bounded because this mints a credential, however narrow. One honest client needs about five an
# hour (see RECORDING_UPLOAD_TTL_SECONDS); this leaves generous room for retries and reloads
# while refusing to be a token fountain.
@method_decorator(ratelimit(key=ratelimit_attempt_key, rate='20/h', method='GET', block=False),
                  name='get')
class ExamRecordingUploadUrlView(APIView):
    """GET /api/exam/recording/upload-url/ - a short-lived, append-only URL for THIS attempt's
    recording blob, so the browser can send chunks straight to storage.

    The point is capacity, not speed. ExamRecordingChunkView below holds a gunicorn thread for
    the whole of a chunk's journey - the candidate's upload and then the server's - and staging
    has four threads in total across the deployment. On 2026-10-05 chunk uploads ran to a median
    of 1.6s and a maximum of 36s, in-flight requests touched the ceiling of 4, and ten requests
    were failed by the platform without ever reaching Django. Video was consuming the slots the
    exam itself needed.

    Returns {'url': null} rather than an error when a direct upload cannot be offered (local
    fallback, no storage configured, signing failure). The client treats that as "keep using the
    server path", which is still there and unchanged.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if getattr(request, 'limited', False):
            # Not an error the candidate should see: the client falls back to the server upload
            # path on anything other than a usable url, which is the correct behaviour here too.
            return Response({'url': None, 'ttl_seconds': 0})
        url = blob_storage.recording_append_url(request.user.attempt_id)
        return Response({
            'url': url,
            # The client refreshes on its own clock rather than waiting for a 403 from storage,
            # because a failed chunk is a hole in the evidence, not something to retry into.
            'ttl_seconds': blob_storage.RECORDING_UPLOAD_TTL_SECONDS if url else 0,
        })


@method_decorator(ratelimit(key=ratelimit_attempt_key, rate='30/m', method='POST', block=False), name='post')
class ExamRecordingChunkView(APIView):
    """POST /api/exam/recording/chunk/ - raw binary body, one ~10s MediaRecorder chunk,
    appended to the attempt's Azure append-blob. Body is read via request.body (Django's raw
    bytes) rather than any DRF parser, since the content isn't JSON/form/multipart.

    Keyed per-attempt rather than per-IP (see ratelimit_attempt_key): many candidates recording
    concurrently from one physical test center share an IP, and each one legitimately uploads a
    chunk every ~10s for the whole exam - an IP-wide cap collapses all of them into one shared
    budget instead of bounding any single attempt's own upload rate.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if getattr(request, 'limited', False):
            return Response({'detail': 'Too many chunks.'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        # Hand the database connection back BEFORE reading the body.
        #
        # Everything needing the database has already happened: CandidateAttemptAuthentication
        # looked the attempt up and wrote its heartbeat. Nothing below this line touches it. But
        # ReleaseDbConnectionMiddleware only closes connections once the response is finished,
        # so without this the connection opened by authentication is held for the whole upload -
        # and staging logs for 2026-10-05 show those running to a median of 1.6s and a worst
        # case of 36s. A connection sat idle inside the shared Postgres server's 15-slot role
        # limit for 36 seconds, for a request that had stopped needing it in the first few
        # milliseconds.
        #
        # This is also what makes raising WEB_THREADS safe (see api/checks.py's api.W005): the
        # cap exists because every thread could hold a connection, and a thread parked on a slow
        # candidate uplink is exactly the one that should not be.
        #
        # attempt_id is read first because request.user is lazy and resolving it after the close
        # would simply open another connection.
        attempt_id = request.user.attempt_id
        connections.close_all()

        if not request.body:
            return Response({'detail': 'Empty chunk.'}, status=status.HTTP_400_BAD_REQUEST)
        blob_storage.append_recording_chunk(attempt_id, request.body)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ExamViolationView(APIView):
    """POST /api/exam/violation/ - the candidate's browser calls this the instant any proctoring
    trigger fires (tab switch, window blur, full-screen exit, a devtools/view-source/screenshot
    key, or camera/mic loss - see the frontend's proctoring hooks).

    The SERVER decides whether that ends the attempt. Leaving the exam window earns one warning
    first; a deliberate keypress or a lost camera still ends it on the first occurrence. See
    exam_session.record_violation for the split and why. The browser is told what happened via
    `action` ('warned' | 'terminated' | 'already_closed') and must not decide for itself - the
    warning count lives in the database precisely so a reload can't reset it.

    Idempotent: a duplicate call for an already-finalized attempt reports the termination that
    already happened rather than issuing a fresh warning. `reason` drives both the stored
    ProctoringEvent and the specific message returned - never one generic message for every cause.
    """
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = TerminateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reason_code = serializer.validated_data.get('reason', TerminationReason.TAB_SWITCH)
        extra_details = {
            key: serializer.validated_data[key]
            for key in ('detected_object', 'confidence', 'similarity')
            if key in serializer.validated_data
        }
        return Response(exam_session.record_violation(request.user, reason_code, extra_details or None))


class ExamSubmitView(APIView):
    """POST /api/exam/submit/ - screen c-submit's confirmed submit, and also what a
    time-expiry auto-finalize (see CandidateAttemptAuthentication) effectively performs."""
    authentication_classes = [CandidateAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        attempt = exam_session.finalize_attempt(request.user, outcome='submitted')
        return Response(_result_payload(attempt))
