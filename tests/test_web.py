from fastapi.testclient import TestClient

from pi_keymux.web import create_app


def test_web_page_serves_no_build_step_interface():
    response = TestClient(create_app()).get("/")
    assert response.status_code == 200
    assert "Macro editor" in response.text
    assert "Deck" in response.text
    assert "ws/events" in response.text
