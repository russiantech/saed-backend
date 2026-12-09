"""Enrolment management for Post-Camp trainers (admins can act too).

A trainer sees everyone enrolled (or waiting to be confirmed) in their Post-Camp courses and can:
  * confirm  - a corps member's direct bank-transfer claim (after the money reached the trainer's own account),
               or re-confirm a declined/removed corps member;
  * reject   - decline a transfer claim that never arrived;
  * remove   - de-enrol a corps member (their access ends immediately; progress is kept, so reinstating restores it).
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
        "canConfirm": e.status in ("pending", "rejected", "removed"),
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
        counts = {s: base.filter(status=s).count() for s in ("pending", "confirmed", "removed", "rejected")}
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
            e.removed_by, e.removed_at = None, None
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
            e.status, e.note = "rejected", reason or e.note
            e.save(update_fields=["status", "note"])
        notify(e.student, "Enrolment not confirmed",
               f"The trainer could not confirm your payment for “{e.course.title}”."
               + (f" Reason: {reason}" if reason else " Please contact the trainer."),
               reason="enrolment", link=course_link(e.course))
        return Response({"ok": True, "enrollment": _row(e)})


class RemoveEnrollmentView(_Action):
    """De-enrol a corps member. Access ends now; progress is kept in case they are reinstated."""

    def post(self, request, enrollment_id):
        reason = str(request.data.get("reason") or "").strip()[:300]
        with transaction.atomic():
            e = _load(request, enrollment_id)
            if e is None:
                return _nf()
            if e.status not in ("confirmed", "pending"):
                return Response({"error": "This corps member is not enrolled."}, status=status.HTTP_400_BAD_REQUEST)
            paid = e.status == "confirmed" and (e.payment_verified or e.amount_paid > 0)
            e.status, e.removed_by, e.removed_at = "removed", request.user, now()
            e.note = reason or e.note
            e.save(update_fields=["status", "removed_by", "removed_at", "note"])
        notify(e.student, "Removed from course",
               f"You were removed from “{e.course.title}”." + (f" Reason: {reason}" if reason else "")
               + " Contact your trainer if you think this is a mistake.",
               reason="enrolment", link=course_link(e.course))
        msg = "Removed. Their access has ended."
        if paid:
            msg += " Any refund of what they paid is not automatic; settle it with them directly."
        return Response({"ok": True, "message": msg, "refundNotAutomatic": paid, "enrollment": _row(e)})
