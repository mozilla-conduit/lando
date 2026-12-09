from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpResponse
from django.views import View


class LandoView(View):
    pass


class RobotsTXTView(LandoView):
    """Return a robots.txt."""

    def get(self, request: WSGIRequest) -> HttpResponse:
        content = "\n".join(
            [
                "User-agent: *",
                "Disallow: /oidc/",
            ]
        )
        return HttpResponse(content, content_type="text/plain")
