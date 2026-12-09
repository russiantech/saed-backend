"""Enrolment management for Post-Camp trainers (admins can act too).

A trainer sees everyone enrolled (or waiting to be confirmed) in their Post-Camp courses and can:
  * confirm  - a corps member's direct bank-transfer claim (after the money reached the trainer's own account);
  * reject   - decline a transfer claim that never arrived;
  * remove   - de-enrol a corps member.
Declining and removing DELETE the enrolment: the corps member goes back to "not enrolled" (progress and the
trainer connection are cleared too) and can enrol / pay again; nothing lingers on the trainer's list.
Removing a paid enrolment does NOT move money: refunds stay a conversation between trainer and learner (or an admin
decision), and the response says so.
"""
from django.db import transaction
from django.db.models import Case, IntegerField, Q, When
from django.utils.timezone import now
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Course, CourseEnrollment
from ..services import access
from ..services.notify import course_link, notify
from .base import HasRole, ensure_trainer_connection, paginate, role_for

MANAGE_ROLES = ("trainer", "saed_admin", "dunis_admin")


def _scope(user):
    """Enrolments this user may manage: a trainer's own Post-Camp courses; everything for admins."""
    qs = CourseEnrollment.objects.filter(course__course_type="post_camp").select_related(
        "student", "student__profile", "course")
    if role_for(user) == "trainer":
        qs = qs.filter(course__trainer=user)
    return qs


def _row(e):
    p = getattr(e.student, "profile", None)
    c = e.course
    return {
        "id": e.id,
        "status": e.status,
        "paymentMethod": e.payment_method,
        "amountPaid": str(e.amount_paid),
        "paymentReference": e.payment_reference,
        "note": e.note,
        "enrolledAt": e.enrolled_at.isoformat() if e.enrolled_at else None,
        "confirmedAt": e.confirmed_at.isoformat() if e.confirmed_at else None,
        "removedAt": e.removed_at.isoformat() if e.removed_at else None,
        "student": {"id": e.student_id, "fullName": e.student.get_full_name() or e.student.email,
                    "email": e.student.email, "phone": getattr(p, "phone", "") or ""},
        "course": {"id": str(c.public_id), "title": c.title, "price": str(c.price or 0), "isPaid": c.is_paid},
        "canConfirm": e.status == "pending",
        "canReject": e.status == "pending",
        "canRemove": e.status in ("confirmed", "pending"),
    }


class TrainerEnrollmentsView(APIView):
    """GET /api/trainer/enrollments/?courseId=&status=&q=&page=&pageSize="""
    permission_classes = [HasRole(*MANAGE_ROLES)]

    def get(self, request):
        base = _scope(request.user)
        qs = base
        course_id = (request.GET.get("courseId") or "").strip()
        if course_id:
            try:
                qs = qs.filter(course=access.resolve_course(course_id, Course.objects.all()))
            except (Course.DoesNotExist, ValueError):
                qs = qs.none()
        st = (request.GET.get("status") or "").strip()
        if st:
            qs = qs.filter(status=st)
        q = (request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(student__email__icontains=q) | Q(student__first_name__icontains=q)
                           | Q(student__last_name__icontains=q) | Q(course__title__icontains=q))
        # pending first (they need action), then newest
        qs = qs.annotate(_p=Case(When(status="pending", then=0), default=1, output_field=IntegerField())).order_by("_p", "-enrolled_at")
        items, pagination = paginate(request, qs, default_size=12, max_size=60)
        counts = {s: base.filter(status=s).count() for s in ("pending", "confirmed")}
        courses = Course.objects.filter(course_type="post_camp")
        if role_for(request.user) == "trainer":
            courses = courses.filter(trainer=request.user)
        return Response({
            "enrollments": [_row(e) for e in items],
            "pagination": pagination,
            "counts": counts,
            "courses": [{"id": str(c.public_id), "title": c.title} for c in courses.order_by("title")],
        })


def _load(request, enrollment_id):
    return _scope(request.user).select_for_update(of=("self",)).select_related("course__trainer").filter(pk=enrollment_id).first()


def _revert(e):
    """Delete the enrolment and everything it created, so the corps member is exactly as before enrolling."""
    from ..models import Connection, LessonProgress
    student, course = e.student, e.course
    LessonProgress.objects.filter(student=student, lesson__course=course).delete()
    e.delete()
    still = CourseEnrollment.objects.filter(student=student, course__trainer=course.trainer,
                                            status__in=("pending", "confirmed")).exists()
    if course.trainer and not still:
        Connection.objects.filter(corps_member=student, trainer=course.trainer).delete()


def _nf():
    return Response({"error": "Enrolment not found."}, status=status.HTTP_404_NOT_FOUND)


class _Action(APIView):
    permission_classes = [HasRole(*MANAGE_ROLES)]


class ConfirmEnrollmentView(_Action):
    """Pending bank-transfer claim → confirmed; also re-enrols a declined/removed corps member."""

    def post(self, request, enrollment_id):
        with transaction.atomic():
            e = _load(request, enrollment_id)
            if e is None:
                return _nf()
            if e.status == "confirmed":
                return Response({"error": "Already enrolled."}, status=status.HTTP_400_BAD_REQUEST)
            course = e.course
            if CourseEnrollment.objects.filter(course=course, status="confirmed").count() >= course.max_students:
                return Response({"error": "This course is full. Increase the course capacity first.", "slotsFull": True},
                                status=status.HTTP_400_BAD_REQUEST)
            was_claim = e.status == "pending" and e.payment_method == "bank_transfer"
            e.status = "confirmed"
            e.confirmed_by, e.confirmed_at = request.user, now()
            e.refund_requested = False
            if was_claim and course.is_paid:
                e.amount_paid, e.payment_verified = course.price, True
            elif not e.payment_method:
                e.payment_method = "trainer"
            e.save()
            ensure_trainer_connection(e.student, course.trainer, "active")
        notify(e.student, "Enrolment confirmed", f"You are enrolled in “{course.title}”. Start learning now.",
               reason="enrolment", link=course_link(course), cta_label="Open course")
        return Response({"ok": True, "enrollment": _row(e)})


class RejectEnrollmentView(_Action):
    """Decline a bank-transfer claim (the money did not arrive)."""

    def post(self, request, enrollment_id):
        reason = str(request.data.get("reason") or "").strip()[:300]
        with transaction.atomic():
            e = _load(request, enrollment_id)
            if e is None:
                return _nf()
            if e.status != "pending":
                return Response({"error": "Only a pending request can be declined."}, status=status.HTTP_400_BAD_REQUEST)
            _revert(e)
        notify(e.student, "Enrolment not confirmed",
               f"The trainer could not confirm your payment for “{e.course.title}”."
               + (f" Reason: {reason}" if reason else " Please contact the trainer."),
               reason="enrolment", link=course_link(e.course))
        return Response({"ok": True, "message": "Declined. The request has been cleared."})


class RemoveEnrollmentView(_Action):
    """De-enrol a corps member: the enrolment is deleted and they can enrol again."""

    def post(self, request, enrollment_id):
        reason = str(request.data.get("reason") or "").strip()[:300]
        with transaction.atomic():
            e = _load(request, enrollment_id)
            if e is None:
                return _nf()
            if e.status not in ("confirmed", "pending"):
                return Response({"error": "This corps member is not enrolled."}, status=status.HTTP_400_BAD_REQUEST)
            paid = e.status == "confirmed" and (e.payment_verified or e.amount_paid > 0)
            _revert(e)
        notify(e.student, "Removed from course",
               f"You were removed from “{e.course.title}”." + (f" Reason: {reason}" if reason else "")
               + " You can enrol again if you wish.",
               reason="enrolment", link=course_link(e.course))
        msg = "Removed. They can enrol again."
        if paid:
            msg += " Any refund of what they paid is not automatic; settle it with them directly."
        return Response({"ok": True, "message": msg, "refundNotAutomatic": paid})
