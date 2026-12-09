"""Header-based session fallback for browsers that refuse cross-site cookies.

Safari/WebKit on iPhone, iPad and Mac (and Chrome on iOS, which is WebKit underneath) block third-party cookies
outright: when the web app (saed.example.ng) and the API (saed-api.other.ng) are on different registrable
domains, the session cookie is dropped even with ``SameSite=None; Secure``. Android Chrome still accepts it.

The fix keeps the same server-side Django session but lets the client present its key in an
``Authorization: Bearer <session key>`` header instead of a cookie.

* The key is only handed out when the client asks for it at sign-in (``tokenAuth: true``), and the web app
  only stores it after it has proved the cookie did not work.
* It is exactly as strong as the session cookie (same expiry, ended by logout, invalidated by a password
  change). Requests authenticated this way are not CSRF-exposed because browsers never attach this header on
  their own, so CSRF enforcement is skipped for them (as for any bearer scheme).
* Cookie sessions keep working unchanged; the header, when present, wins.

Lesson video/documents are already fetched with their own short-lived signed ``?t=`` URL, so they need no cookie.
"""
from importlib import import_module

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import User
from django.utils.crypto import constant_time_compare
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import AuthenticationFailed

def _store(key):
    return import_module(settings.SESSION_ENGINE).SessionStore(session_key=key)


def user_for_session_key(key):
    """The active user a live session key belongs to, or None. Verifies the password-change hash."""
    if not key or len(key) > 64:
        return None
    store = _store(key)
    uid = store.get(SESSION_KEY)          # loads the session; expired/missing sessions read as empty
    if not uid:
        return None
    user = User.objects.filter(pk=uid, is_active=True).first()
    if user is None:
        return None
    if not constant_time_compare(store.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash()):
        return None                       # password changed since this session was created
    return user


def delete_session_key(key):
    if key and len(key) <= 64:
        _store(key).delete(key)


def bearer_key(request):
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip()
    return ""


class SessionOrTokenAuthentication(SessionAuthentication):
    """Cookie session (default) or ``Authorization: Bearer <session key>``."""

    def authenticate(self, request):
        key = bearer_key(request)
        if key:
            user = user_for_session_key(key)
            if user is None:
                raise AuthenticationFailed("Your session has expired. Please sign in again.")
            return (user, None)
        return super().authenticate(request)
