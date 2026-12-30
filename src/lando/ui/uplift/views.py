from django.core.handlers.wsgi import WSGIRequest
from django.template.response import TemplateResponse

from lando.ui.uplift.help import help_data
from lando.ui.views import LandoView
from lando.utils.const import UPLIFT_DOCS_URL


class UpliftHelpView(LandoView):
    """A guide to requesting an uplift."""

    def get(self, request: WSGIRequest) -> TemplateResponse:
        return TemplateResponse(
            request=request,
            template="uplift/help.html",
            context={"help_data": help_data(), "docs_url": UPLIFT_DOCS_URL},
        )
