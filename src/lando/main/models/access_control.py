import logging

from django.db import models
from django.utils.translation import gettext_lazy

from lando.main.models.base import BaseModel

logger = logging.getLogger(__name__)


class HTTPMethodChoices(models.TextChoices):
    """Types that will be used to determine what to parse string values into."""

    GET = "GET", gettext_lazy("GET")
    QUERY = "QUERY", gettext_lazy("QUERY")
    HEAD = "HEAD", gettext_lazy("HEAD")
    OPTIONS = "OPTIONS", gettext_lazy("OPTIONS")
    TRACE = "TRACE", gettext_lazy("TRACE")
    PUT = "PUT", gettext_lazy("PUT")
    DELETE = "DELETE", gettext_lazy("DELETE")
    POST = "POST", gettext_lazy("POST")
    PATCH = "PATCH", gettext_lazy("PATCH")
    CONNECT = "CONNECT", gettext_lazy("CONNECT")


class AccessControlRule(BaseModel):
    path = models.CharField(
        blank=True, help_text='An exact path to match against, e.g., "/treestatus/".'
    )
    namespace = models.CharField(blank=True, help_text='E.g., "dockerflow".')
    url_name = models.CharField(blank=True, help_text='E.g., "revisions-page".')
    method = models.CharField(
        choices=HTTPMethodChoices, help_text="The HTTP method to apply this rule to."
    )
    require_login = models.BooleanField(default=True)
    required_permission = models.CharField(
        blank=True,
        default="",
        help_text="The permission required to be able to access this endpoint or namespace.",
    )
