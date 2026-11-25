from unittest import mock
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth.models import AnonymousUser, Group, User
from django.http import HttpResponse
from django.urls import reverse

from lando.main.auth import (
    CONDUIT_ADMIN_GROUP_NAME,
    LandoOIDCAuthenticationBackend,
    require_phabricator_api_key,
    user_is_conduit_admin,
)
from lando.main.models.profile import CLAIM_GROUPS_KEY
from lando.utils.phabricator import PhabricatorClient


@pytest.mark.parametrize(
    "groups,has_scm_conduit_perm",
    [
        # User should have permission if they have the active/all groups.
        (["active_scm_conduit", "all_scm_conduit"], True),
        # User should not have permission in all other cases.
        (["expired_scm_conduit", "all_scm_conduit"], False),
        (["expired_scm_conduit", "all_scm_conduit", "active_scm_conduit"], False),
        (["all_scm_conduit"], False),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_LandoOIDCAuthenticationBackend__update_user_scm_access(
    monkeypatch, groups, has_scm_conduit_perm
):
    backend = LandoOIDCAuthenticationBackend()
    user = User.objects.create_user(username="test_user", password="test_password")
    backend.update_user(user, {CLAIM_GROUPS_KEY: groups})
    assert user.has_perm("main.scm_conduit") is has_scm_conduit_perm


@pytest.mark.django_db(transaction=True)
def test_LandoOIDCAuthenticationBackend__update_user_filter_claims():
    FILTERED_OUT_FIELD = "some_other_field"
    backend = LandoOIDCAuthenticationBackend()
    user = User.objects.create_user(username="test_user", password="test_password")
    backend.update_user(
        user,
        {
            "picture": "test picture",
            FILTERED_OUT_FIELD: "test",
            CLAIM_GROUPS_KEY: ["scm_level_1", "something_else"],
        },
    )
    assert FILTERED_OUT_FIELD not in user.profile.userinfo
    assert "something_else" in user.profile.userinfo[CLAIM_GROUPS_KEY]


def noop(phab, *args, **kwargs):
    response = HttpResponse(status=200)
    response.body = phab
    return response


@pytest.mark.parametrize(
    "optional,valid_key,status",
    [
        (False, None, 401),
        (False, False, 403),
        (False, True, 200),
        (True, None, 200),
        (True, False, 403),
        (True, True, 200),
    ],
)
def test_require_phabricator_api_key(monkeypatch, optional, valid_key, status):
    fake_request = MagicMock()
    fake_request.user.profile.phabricator_api_key = None
    fake_request.user.is_authenticated = True

    if valid_key is not None:
        fake_request.user.profile.phabricator_api_key = "custom-key"
        monkeypatch.setattr(
            "lando.main.auth.PhabricatorClient.verify_api_token",
            lambda *args, **kwargs: valid_key,
        )

    resp = require_phabricator_api_key(optional=optional)(noop)(fake_request)
    if status == 200:
        assert isinstance(resp.body, PhabricatorClient)
    if valid_key:
        assert resp.body.api_token == "custom-key"

    assert resp.status_code == status


@pytest.mark.parametrize(
    "is_staff,in_group,expected",
    (
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ),
)
@pytest.mark.django_db
def test_user_is_conduit_admin(is_staff: bool, in_group: bool, expected: bool):
    user = User.objects.create_user("testuser", is_staff=is_staff)
    if in_group:
        group, _ = Group.objects.get_or_create(name=CONDUIT_ADMIN_GROUP_NAME)
        group.user_set.add(user)

    assert user_is_conduit_admin(user) is expected, (
        f"A staff={is_staff}, in_group={in_group} user should "
        f"{'' if expected else 'not '}be a Conduit admin."
    )


@pytest.mark.django_db
def test_user_is_conduit_admin_anonymous():
    assert user_is_conduit_admin(AnonymousUser()) is False, (
        "An unauthenticated user should not be a Conduit admin."
    )


@pytest.mark.parametrize(
    "logged_in,error,expected_location",
    (
        (
            True,
            "login_required",
            "/oidc/authenticate/?next=%2FD1234%2F%3Fquery_string%3Dtest",
        ),
        (True, "access_denied", "/"),
        # A failed interactive login must not restart login, or it could loop.
        (False, "login_required", "/"),
    ),
)
@pytest.mark.django_db
def test_oidc_callback_failed_silent_refresh_returns_to_page(
    client, logged_in: bool, error: str, expected_location: str
):
    if logged_in:
        client.force_login(User.objects.create_user("testuser"))
    session = client.session
    session["oidc_login_next"] = "/D1234/?query_string=test"
    session["oidc_states"] = {"some-state": {"nonce": "n", "code_verifier": None}}
    session.save()

    response = client.get(
        reverse("oidc_authentication_callback"),
        {"error": error, "state": "some-state"},
    )

    assert response.status_code == 302
    assert response["Location"] == expected_location, (
        f"A `{error}` callback error should redirect to `{expected_location}`."
    )
    assert "_auth_user_id" not in client.session, (
        "The user should be logged out after a failed OIDC callback."
    )


@pytest.mark.django_db
def test_oidc_failed_silent_refresh_then_failed_login_does_not_loop(client):
    client.force_login(User.objects.create_user("testuser"))
    session = client.session
    session["oidc_login_next"] = "/D1234/"
    session.save()
    callback_url = reverse("oidc_authentication_callback")

    response = client.get(callback_url, {"error": "login_required"})
    assert response["Location"] == "/oidc/authenticate/?next=%2FD1234%2F", (
        "A failed silent refresh should start an interactive login."
    )

    client.get(response["Location"])
    assert client.session["oidc_login_next"] == "/D1234/", (
        "The interactive login should preserve the requested page."
    )

    response = client.get(callback_url, {"error": "login_required"})
    assert response["Location"] == "/", (
        "A failed interactive login should not restart login."
    )


@pytest.mark.django_db
def test_oidc_expired_session_returns_to_page_after_login(client):
    user = User.objects.create_user("testuser")
    client.force_login(user, backend="lando.main.auth.LandoOIDCAuthenticationBackend")
    session = client.session
    session["oidc_id_token_expiration"] = 0
    session.save()

    response = client.get("/D1234/?query_string=test")
    query = parse_qs(urlparse(response["Location"]).query)
    assert query.get("prompt") == ["none"], (
        "An expired session should start a silent refresh."
    )

    response = client.get(
        reverse("oidc_authentication_callback"),
        {"error": "login_required", "state": query["state"][0]},
    )
    response = client.get(response["Location"])
    query = parse_qs(urlparse(response["Location"]).query)
    assert "prompt" not in query, "The retry should be an interactive login."

    user.backend = "lando.main.auth.LandoOIDCAuthenticationBackend"
    with mock.patch("mozilla_django_oidc.views.auth.authenticate", return_value=user):
        response = client.get(
            reverse("oidc_authentication_callback"),
            {"code": "code", "state": query["state"][0]},
        )
    assert response["Location"] == "/D1234/?query_string=test", (
        "A successful login should return to the originally requested page."
    )
