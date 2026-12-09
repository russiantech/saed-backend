"""Authorization-header session fallback for browsers that block cross-site cookies (Safari/WebKit)."""
import json

from django.test import Client, TestCase

from .helpers import mk_user

PW = "Password123!"


def post(c, url, body=None, **extra):
    return c.post(url, json.dumps(body or {}), content_type="application/json", **extra)


class TokenAuthTests(TestCase):
    def setUp(self):
        self.user = mk_user("tok@x.com", "trainer", is_email_verified=True)

    def _token(self, **extra):
        r = post(Client(), "/api/auth/login/", {"email": "tok@x.com", "password": PW, "tokenAuth": True, **extra})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["sessionToken"]

    def test_token_only_issued_when_asked(self):
        r = post(Client(), "/api/auth/login/", {"email": "tok@x.com", "password": PW})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("sessionToken", r.json())

    def test_bearer_header_authenticates_without_cookie(self):
        token = self._token()
        c = Client()                         # fresh client: no cookie at all
        r = c.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(r.json()["user"]["email"], "tok@x.com")
        self.assertIsNone(Client().get("/api/auth/me/").json()["user"])

    def test_unsafe_requests_need_no_csrf_with_bearer_but_cookie_sessions_still_do(self):
        token = self._token()
        strict = Client(enforce_csrf_checks=True)
        r = strict.patch("/api/auth/update-profile/", json.dumps({"firstName": "Zed"}), content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertNotEqual(r.status_code, 403, r.content)
        # cookie-based session on a strict client is still CSRF protected
        cookie = Client(enforce_csrf_checks=True)
        cookie.login(username="tok@x.com", password=PW)
        r2 = cookie.patch("/api/auth/update-profile/", json.dumps({"firstName": "Zed"}), content_type="application/json")
        self.assertEqual(r2.status_code, 403)

    def test_bad_token_is_rejected(self):
        r = Client().get("/api/auth/me/", HTTP_AUTHORIZATION="Bearer nonsense")
        self.assertEqual(r.status_code, 403)
        self.assertIn("session has expired", r.json()["detail"].lower())

    def test_logout_ends_the_token_session(self):
        token = self._token()
        c = Client()
        post(c, "/api/auth/logout/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(c.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 403)

    def test_password_change_invalidates_token(self):
        token = self._token()
        self.user.set_password("Another-Pass-9!")
        self.user.save()
        self.assertEqual(Client().get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 403)

    def test_deactivated_user_token_stops_working(self):
        token = self._token()
        self.user.is_active = False
        self.user.save()
        self.assertEqual(Client().get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 403)
