import pytest


@pytest.mark.django_db(transaction=True)
def test_RobotsTXTView(client):
    response = client.get("/robots.txt")
    assert response.wsgi_request.user.is_anonymous
    assert response.headers["Content-Type"] == "text/plain"
    assert response.text == "User-agent: *\nDisallow: /oidc/"
