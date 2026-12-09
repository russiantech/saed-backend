import json

from django.middleware.gzip import GZipMiddleware


class SessionTokenMiddleware:
    """Adds ``sessionToken`` to the JSON body of a sign-in response when the client asked for it (see
    ``saed.authentication``). Only responses flagged by `_login` are touched."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        token = getattr(request, "_saed_session_token", None)
        if token and 200 <= response.status_code < 300 and "json" in (response.get("Content-Type") or ""):
            try:
                body = json.loads(response.content)
                if isinstance(body, dict):
                    body["sessionToken"] = token
                    response.content = json.dumps(body).encode()
                    response["Cache-Control"] = "no-store"
            except ValueError:
                pass
        return response


class JsonGZipMiddleware(GZipMiddleware):
    """gzip only buffered JSON/text API responses.

    Private media (video/PDF) is streamed with Range support and must never be re-encoded, and
    streaming/partial responses are skipped entirely.
    """

    COMPRESSIBLE = ("application/json", "text/html", "text/plain", "application/javascript", "text/css")

    def process_response(self, request, response):
        ctype = (response.get("Content-Type") or "").split(";")[0].strip().lower()
        if response.streaming or response.status_code != 200 or ctype not in self.COMPRESSIBLE:
            return response
        return super().process_response(request, response)
