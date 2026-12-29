import cProfile
import logging
import pstats
from collections.abc import Callable
from io import StringIO
from typing import Optional
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import authenticate
from django.core.handlers.wsgi import WSGIRequest
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import resolve

from lando.main.auth import get_bearer_token, user_is_conduit_admin
from lando.main.models import ConfigurationKey, ConfigurationVariable
from lando.utils.phabricator import (
    PhabricatorAPIException,
    PhabricatorCommunicationException,
)
from lando.utils.profiling import marker, profile

logger = logging.getLogger(__name__)


class ResponseHeadersMiddleware:
    """Add custom response headers for each request."""

    def __init__(self, get_response: Callable[[WSGIRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: WSGIRequest) -> HttpResponse:
        # NOTE: These headers were ported from both the legacy UI and API.
        # API specific CSP headers should be implemented as part of bug 1927163.

        response = self.get_response(request)

        response["X-Frame-Options"] = "DENY"
        response["X-Content-Type-Options"] = "nosniff"

        # The uplift train-selector widget fetches release guidance from an
        # external API, so `connect-src` must allow that origin in addition to
        # `'self'`. A same-origin or unset URL yields an empty origin, which
        # `strip` removes to leave just `'self'`.
        train_api_origin = url_origin(settings.WHATTRAINISITNOW_UPLIFT_TRAIN_API_URL)
        connect_src = f"connect-src 'self' {train_api_origin}".strip()

        csp = [
            "default-src 'self'",
            connect_src,
            "base-uri 'none'",
            "font-src 'self'  *.googleapis.com https://code.cdn.mozilla.net",
            "frame-ancestors 'none'",
            "frame-src 'none'",
            "img-src 'self' *.gravatar.com *.googleapis.com",
            "manifest-src 'none'",
            "media-src 'none'",
            "object-src 'none'",
            "script-src 'self' *.googleapis.com",
            "worker-src 'none'",
        ]

        if settings.DEBUG and response.status_code >= 400:
            # `unsafe-inline` is needed for debug pages which have inline CSS.
            csp.append(
                "style-src 'self' 'unsafe-inline' *.googleapis.com https://code.cdn.mozilla.net"
            )
        else:
            csp.append("style-src 'self' *.googleapis.com https://code.cdn.mozilla.net")

        report_uri = settings.CSP_REPORTING_URL

        if report_uri:
            csp.append("report-uri {}".format(report_uri))

        response["Content-Security-Policy"] = "; ".join(csp)

        return response


def url_origin(url: str) -> str:
    """Return the `scheme://host` origin of `url`, or `""` if it has none.

    A relative or same-origin URL has no distinct origin, so it yields an empty
    string; deciding what to do with that is left to the caller.
    """
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


class MaintenanceModeMiddleware:
    """If maintenance mode is enabled, non-admin requests should be redirected."""

    def __init__(self, get_response: Callable[[WSGIRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: WSGIRequest) -> HttpResponse:
        if user_is_conduit_admin(request.user):
            return self.get_response(request)

        excepted_namespaces = (
            "dockerflow",
            "admin",
            # Treestatus is consulted by CI and sheriffs independently of landing,
            # so it should stay available while Lando is under maintenance.
            "treestatus-api",
        )

        excepted_url_names = (
            "oidc_logout",
            "oidc_authentication_init",
            "oidc_authentication_callback",
        )

        in_maintenance = ConfigurationVariable.get(
            ConfigurationKey.API_IN_MAINTENANCE, False
        )

        maintenance_message = ConfigurationVariable.get(
            ConfigurationKey.MAINTENANCE_MESSAGE,
            "Lando is under maintenance and is temporarily unavailable. Please try again later.",
        )

        if (
            in_maintenance
            and resolve(request.path).namespace not in excepted_namespaces
            and resolve(request.path).url_name not in excepted_url_names
        ):
            return HttpResponse(
                render_to_string(
                    "503.html",
                    {
                        "in_maintenance": True,
                        "maintenance_message": maintenance_message,
                    },
                ),
                status=503,
            )

        return self.get_response(request)


class PhabricatorExceptionsMiddleware:
    """A middleware to provide more information on 500s due to Phabricator
    reachability."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_exception(
        self, request: HttpRequest, exception: Exception
    ) -> HttpResponse | None:
        if exception.__class__ not in [
            PhabricatorAPIException,
            PhabricatorCommunicationException,
        ]:
            # Let the exception bubble up.
            return

        # Log the exception (and report it to Sentry).
        logger.exception(exception)

        return TemplateResponse(
            request,
            template="500.html",
            context={"details": f"Error communicating with Phabricator. {exception}"},
            status=500,
        )


class cProfileMiddleware:
    """A middleware to profile requests/responses and return the result.

    To generate a profile report for a request, the following conditions must be met:
    - Request must be sent by an authenticated staff user.
    - The PROFILING_ENABLED configuration variable must be set to True.
    - The "profile" query parameter must be passed in the URL.

    In addition, the following parameters can be passed to customize the report:
    - sort (see https://docs.python.org/3/library/profile.html#pstats.Stats.sort_stats for options).

    Passing `profile=firefox` returns a profile for https://profiler.firefox.com instead,
    with a marker for the view, its rendering, each Conduit call, each SQL query and each
    call of a function decorated with `lando.utils.profiling.marker`.
    """

    @staticmethod
    def _should_profile(request: WSGIRequest) -> bool:
        return (
            ConfigurationVariable.get(ConfigurationKey.PROFILING_ENABLED, False)
            and request.user.is_staff
            and "profile" in request.GET
        )

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_view(
        self,
        request: WSGIRequest,
        view_func: Callable,
        view_args: tuple,
        view_kwargs: dict,
    ) -> Optional[HttpResponse]:
        """If profile is requested, run cprofile and generate the output in html format."""
        if not self._should_profile(request):
            return

        if request.GET["profile"] == "firefox":
            return self._firefox_profile(request, view_func, view_args, view_kwargs)

        profiler = cProfile.Profile()
        profiler.runcall(view_func, request, *view_args, **view_kwargs)
        profiler.create_stats()
        out = StringIO()
        stats = pstats.Stats(profiler, stream=out)
        stats.strip_dirs().sort_stats(request.GET.get("sort", "cumtime"))
        stats.print_stats()
        return HttpResponse(f"<pre>{out.getvalue()}</pre>")

    @staticmethod
    def _firefox_profile(
        request: WSGIRequest,
        view_func: Callable,
        view_args: tuple,
        view_kwargs: dict,
    ) -> JsonResponse:
        def record_query(
            execute: Callable, sql: str, params: tuple, many: bool, context: dict
        ) -> object:
            with marker("SQL", sql):
                return execute(sql, params, many, context)

        with profile() as monitor, connection.execute_wrapper(record_query):
            with marker("View", request.path):
                response = view_func(request, *view_args, **view_kwargs)
            if isinstance(response, TemplateResponse):
                with marker("Render", response.template_name):
                    response.render()

        return JsonResponse(
            monitor.as_profile(),
            headers={
                "Content-Disposition": 'attachment; filename="lando-profile.json"'
            },
        )


class PhabricatorTokenAuthenticationMiddleware:
    """If a Phabricator token header is in the request, attempt to authenticate."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        key = "HTTP_X_PHABRICATOR_API_KEY"

        if key in request.META:
            phabricator_token = request.META.get(key)
            user = authenticate(request, phabricator_token=phabricator_token)
            if user:
                request.user = user

        return self.get_response(request)


class APITokenAuthenticationMiddleware:
    """If a bearer token is present and the endpoint is allowed, attempt to authenticate."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        allowed_namespaces = []
        allowed_url_names = ["batch"]
        if (
            resolve(request.path).namespace not in allowed_namespaces
            and resolve(request.path).url_name not in allowed_url_names
        ) or "HTTP_AUTHORIZATION" not in request.META:
            return self.get_response(request)

        try:
            token_string = get_bearer_token(request)
        except ValueError:
            return self.get_response(request)

        if token_string:
            user = authenticate(request, token_string=token_string)
            if user:
                request.user = user

        return self.get_response(request)
