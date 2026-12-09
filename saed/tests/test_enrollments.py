"""Paid Post-Camp enrolment: Paystack to the trainer's subaccount or a direct transfer to the trainer's own
account (trainer confirms), plus trainer management (confirm / decline / de-enrol / reinstate)."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from ..models import CourseEnrollment, Payment
from .helpers import gateway_success, login, mk_course, mk_user, post

SECRET = "sk_test_secret"
BANK = dict(bank_name="GTB", account_number="0123456789", account_name="T Trainer")


@override_settings(PAYSTACK_SECRET_KEY=SECRET, PAYSTACK_PUBLIC_KEY="pk_test_x")
class PaidEnrolmentTests(TestCase):
    def setUp(self):
        self.trainer = mk_user("tr@x.com", "trainer", bank_verified=True, paystack_subaccount_code="ACCT_1", **BANK)
        self.student = mk_user("st@x.com", "corps_member")
        self.other = mk_user("st2@x.com", "corps_member")
        self.course = mk_course(self.trainer, price="20000.00", max_students=2)
        self.tc, self.sc, self.oc = login(self.trainer), login(self.student), login(self.other)
        self.cid = str(self.course.public_id)

    def detail(self, client=None):
        return (client or self.sc).get(f"/api/courses/{self.cid}/").json()

    # ── the reported loop ────────────────────────────────────────────────────
    def test_course_object_tells_the_page_payment_is_required(self):
        d = self.detail()
        self.assertTrue(d["course"]["requiresPayment"])          # the page reads it from the course object
        self.assertTrue(d["requiresPayment"])
        opts = d["course"]["paymentOptions"]
        self.assertTrue(opts["paystack"])
        self.assertEqual(opts["bankTransfer"]["accountNumber"], "0123456789")

    def test_plain_enrol_is_402_and_never_leaves_a_row(self):
        r = post(self.sc, f"/api/courses/{self.cid}/enroll/")
        self.assertEqual(r.status_code, 402)
        self.assertTrue(r.json()["paymentOptions"]["paystack"])
        self.assertFalse(CourseEnrollment.objects.exists())

    # ── Paystack straight to the trainer's account ───────────────────────────
    def test_paystack_still_offered_without_a_trainer_subaccount(self):
        self.trainer.profile.paystack_subaccount_code = ""
        self.trainer.profile.save()
        opts = self.detail()["course"]["paymentOptions"]
        self.assertTrue(opts["paystack"])
        self.assertFalse(opts["paystackSplit"])
        with patch("saed.services.paystack.initialize_transaction") as init:
            init.return_value = {"status": True, "data": {"access_code": "A", "authorization_url": "https://p/y"}}
            r = post(self.sc, "/api/payments/course/", {"courseId": self.cid})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Payment.objects.exists())

    def test_paystack_payment_enrols_and_records_method(self):
        with patch("saed.services.paystack.initialize_transaction") as init:
            init.return_value = {"status": True, "data": {"access_code": "A", "authorization_url": "https://p/y"}}
            ref = post(self.sc, "/api/payments/course/", {"courseId": self.cid}).json()["reference"]
            self.assertEqual(init.call_args.kwargs["subaccount"], "ACCT_1")
        with patch("saed.services.paystack.verify_transaction") as v:
            v.return_value = {"status": True, "data": gateway_success(ref, 2000000, "st@x.com")}
            self.assertEqual(post(self.sc, "/api/payments/verify/", {"reference": ref}).status_code, 200)
        e = CourseEnrollment.objects.get()
        self.assertEqual((e.status, e.payment_method, e.payment_verified), ("confirmed", "paystack", True))
        d = self.detail()
        self.assertFalse(d["course"]["requiresPayment"])
        self.assertTrue(d["isEnrolled"])

    # ── Direct transfer to the trainer's configured account ──────────────────
    def test_bank_transfer_claim_then_trainer_confirms(self):
        r = post(self.sc, f"/api/courses/{self.cid}/enroll/", {"method": "bank_transfer", "note": "Ref 99"})
        self.assertEqual(r.status_code, 202, r.content)
        e = CourseEnrollment.objects.get()
        self.assertEqual((e.status, e.payment_method, e.note), ("pending", "bank_transfer", "Ref 99"))
        self.assertTrue(self.trainer.notifications.filter(title="Enrolment payment to confirm").exists())
        self.assertFalse(self.detail()["isEnrolled"])
        self.assertEqual(self.detail()["course"]["paymentOptions"]["requestStatus"], "pending")
        # trainer sees it first in their list and confirms
        rows = self.tc.get("/api/trainer/enrollments/").json()
        self.assertEqual(rows["counts"]["pending"], 1)
        self.assertEqual(rows["enrollments"][0]["student"]["email"], "st@x.com")
        c = post(self.tc, f"/api/trainer/enrollments/{e.id}/confirm/")
        self.assertEqual(c.status_code, 200, c.content)
        e.refresh_from_db()
        self.assertEqual((e.status, e.payment_verified, str(e.amount_paid)), ("confirmed", True, "20000.00"))
        self.assertTrue(self.detail()["isEnrolled"])

    def test_bank_transfer_needs_trainer_bank_details(self):
        p = self.trainer.profile
        p.account_number = ""
        p.save()
        r = post(self.sc, f"/api/courses/{self.cid}/enroll/", {"method": "bank_transfer"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(CourseEnrollment.objects.exists())

    def test_declined_claim(self):
        post(self.sc, f"/api/courses/{self.cid}/enroll/", {"method": "bank_transfer"})
        e = CourseEnrollment.objects.get()
        r = post(self.tc, f"/api/trainer/enrollments/{e.id}/reject/", {"reason": "Not received"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(CourseEnrollment.objects.exists())        # cleared, not left on the trainer's list
        self.assertEqual(post(self.sc, f"/api/courses/{self.cid}/enroll/", {"method": "bank_transfer"}).status_code, 202)

    # ── Trainer manages / de-enrols students ────────────────────────────────
    def _enrolled(self, client=None, user=None):
        e = CourseEnrollment.objects.create(student=user or self.student, course=self.course, status="confirmed",
                                            payment_method="paystack", payment_verified=True, amount_paid="20000")
        return e

    def test_de_enrolment_reverts_completely(self):
        from ..models import Connection, Lesson, LessonProgress
        e = self._enrolled()
        les = Lesson.objects.create(course=self.course, title="L1", order=1, is_published=True)
        LessonProgress.objects.create(student=self.student, lesson=les)
        Connection.objects.create(corps_member=self.student, trainer=self.trainer, status="active")
        r = post(self.tc, f"/api/trainer/enrollments/{e.id}/remove/", {"reason": "Left the class"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["refundNotAutomatic"])
        # gone: no row, no progress, no connection, nothing on the trainer's list
        self.assertFalse(CourseEnrollment.objects.exists())
        self.assertFalse(LessonProgress.objects.exists())
        self.assertFalse(Connection.objects.filter(corps_member=self.student).exists())
        self.assertEqual(self.tc.get("/api/trainer/enrollments/").json()["enrollments"], [])
        # the corps member is back to the normal pay-to-enrol state, button active
        d = self.detail()
        self.assertFalse(d["isEnrolled"])
        self.assertTrue(d["course"]["requiresPayment"])
        self.assertFalse(d["course"]["paymentOptions"]["removed"])
        self.assertEqual(post(self.sc, f"/api/courses/{self.cid}/enroll/").status_code, 402)
        with patch("saed.services.paystack.initialize_transaction") as init:
            init.return_value = {"status": True, "data": {"access_code": "A", "authorization_url": "https://p/y"}}
            self.assertEqual(post(self.sc, "/api/payments/course/", {"courseId": self.cid}).status_code, 200)
        self.assertEqual(self.sc.get("/api/my-courses/").json()["courses"], [])

    def test_removed_member_can_pay_and_enrol_again(self):
        e = self._enrolled()
        post(self.tc, f"/api/trainer/enrollments/{e.id}/remove/")
        self._enrolled()      # a fresh paid enrolment works as for anyone
        self.assertTrue(self.detail()["isEnrolled"])

    def test_remove_keeps_connection_if_still_enrolled_elsewhere(self):
        from ..models import Connection
        other_course = mk_course(self.trainer, price="1000.00")
        other_course.course_type = "post_camp"; other_course.save()
        CourseEnrollment.objects.create(student=self.student, course=other_course, status="confirmed")
        e = self._enrolled()
        Connection.objects.create(corps_member=self.student, trainer=self.trainer, status="active")
        post(self.tc, f"/api/trainer/enrollments/{e.id}/remove/")
        self.assertTrue(Connection.objects.filter(corps_member=self.student).exists())

    def test_only_the_courses_own_trainer_can_manage(self):
        e = self._enrolled()
        rival = login(mk_user("rival@x.com", "trainer"))
        self.assertEqual(rival.get("/api/trainer/enrollments/").json()["enrollments"], [])
        self.assertEqual(post(rival, f"/api/trainer/enrollments/{e.id}/remove/").status_code, 404)
        self.assertEqual(post(self.sc, f"/api/trainer/enrollments/{e.id}/remove/").status_code, 403)

    def test_admin_can_manage_any_and_list_filters(self):
        e = self._enrolled()
        admin = login(mk_user("adm@x.com", "saed_admin"))
        j = admin.get(f"/api/trainer/enrollments/?courseId={self.cid}&status=confirmed&q=st@x").json()
        self.assertEqual(len(j["enrollments"]), 1)
        self.assertEqual(post(admin, f"/api/trainer/enrollments/{e.id}/remove/").status_code, 200)

    def test_in_camp_enrolments_are_out_of_scope(self):
        from .helpers import mk_incamp_world, mk_incamp
        stream, camp, tr, course = mk_incamp_world()
        st = mk_incamp("ic@x.com", "corps_member", stream, orientation_camp=camp)
        e = CourseEnrollment.objects.create(student=st, course=course, status="confirmed")
        self.assertEqual(post(login(tr), f"/api/trainer/enrollments/{e.id}/remove/").status_code, 404)


class AccountDeletionTests(TestCase):
    """Admins can permanently delete accounts (not just 'Remove' them)."""

    def setUp(self):
        self.dunis = mk_user("dunis@x.com", "dunis_admin")
        self.saed = mk_user("saed@x.com", "saed_admin")
        self.trainer = mk_user("gone@x.com", "trainer")
        self.student = mk_user("learner@x.com", "corps_member")

    def delete(self, actor, target, email=None):
        import json
        return login(actor).delete(f"/api/manage/users/{target.id}/",
                                   json.dumps({"confirmEmail": target.email if email is None else email}),
                                   content_type="application/json")

    def test_both_admin_roles_can_delete_a_corps_member(self):
        from django.contrib.auth.models import User
        for actor, email in ((self.saed, "learner@x.com"), (self.dunis, "other-learner@x.com")):
            target = self.student if actor is self.saed else mk_user(email, "corps_member")
            r = self.delete(actor, target)
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(User.objects.filter(pk=target.pk).exists())

    def test_requires_typing_the_email(self):
        from django.contrib.auth.models import User
        for bad in ("", "wrong@x.com"):
            r = self.delete(self.saed, self.student, email=bad)
            self.assertEqual(r.status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())
        self.assertEqual(self.delete(self.saed, self.student, email="  LEARNER@x.com ").status_code, 200)

    def test_protected_accounts(self):
        self.assertEqual(self.delete(self.saed, self.saed).status_code, 400)          # self
        self.assertEqual(self.delete(self.dunis, self.dunis).status_code, 400)
        self.assertEqual(self.delete(self.saed, self.dunis).status_code, 403)         # Dunis admin is untouchable
        other_saed = mk_user("saed2@x.com", "saed_admin")
        self.assertEqual(self.delete(self.saed, other_saed).status_code, 403)         # SAED can't delete admins
        self.assertEqual(self.delete(self.dunis, other_saed).status_code, 200)        # Dunis can

    def test_non_admins_cannot(self):
        self.assertEqual(self.delete(self.trainer, self.student).status_code, 403)
        self.assertEqual(self.delete(self.student, self.trainer).status_code, 403)

    def test_trainer_deletion_unpublishes_courses_and_keeps_payment_records(self):
        from ..models import Course, Payment
        course = mk_course(self.trainer, price="5000.00")
        pay = Payment.objects.create(payer=self.student, trainer=self.trainer, course=course, payment_type="course_fee",
                                     reference="SAED-CRS-X1", expected_amount_kobo=500000, status="success")
        CourseEnrollment.objects.create(student=self.student, course=course, status="confirmed")
        r = self.delete(self.dunis, self.trainer)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["coursesUnpublished"], 1)
        course.refresh_from_db()
        self.assertFalse(course.is_published)
        self.assertIsNone(course.trainer)
        pay.refresh_from_db()
        self.assertEqual(pay.metadata["deleted_trainer"], "gone@x.com")
        self.assertEqual(pay.status, "success")

    def test_student_deletion_removes_their_data_but_keeps_payer_email_on_payments(self):
        from ..models import Payment
        course = mk_course(self.trainer, price="5000.00")
        CourseEnrollment.objects.create(student=self.student, course=course, status="confirmed")
        pay = Payment.objects.create(payer=self.student, trainer=self.trainer, course=course, payment_type="course_fee",
                                     reference="SAED-CRS-X2", expected_amount_kobo=500000, status="success")
        self.assertEqual(self.delete(self.saed, self.student).status_code, 200)
        self.assertFalse(CourseEnrollment.objects.filter(course=course).exists())
        pay.refresh_from_db()
        self.assertEqual(pay.metadata["deleted_payer"], "learner@x.com")
