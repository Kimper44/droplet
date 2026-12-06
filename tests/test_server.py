"""Проверки обмена заявками между отправителем и получателем."""

from hashlib import sha256

import pytest

from errors import ProtocolError
from server import Receiver, create_app


@pytest.fixture
def offer():
    return {
        "filename": "отчёт.txt",
        "size": 0,
        "sha256": sha256(b"").hexdigest(),
    }


@pytest.mark.parametrize("accept, status", [
    (True, "accepted"), (False, "declined"),
])
def test_transfer_decision(offer, accept, status):
    receiver = Receiver()
    client = create_app(receiver).test_client()
    proposed = client.post("/transfers", json=offer)
    assert proposed.status_code == 201
    card = proposed.get_json()
    assert card["status"] == "pending"
    assert card["filename"] == offer["filename"]
    assert card["size"] == offer["size"]
    assert card["sha256"] == offer["sha256"]
    location = proposed.headers["Location"]
    assert client.get(location).get_json() == card

    waiting = receiver.pending()[0]
    assert waiting.id == card["id"]
    receiver.decide(waiting.id, accept=accept)
    assert receiver.pending() == []
    assert client.get(location).get_json()["status"] == status
    with pytest.raises(ProtocolError):
        receiver.decide(waiting.id, accept=not accept)
    assert client.get(location).get_json()["status"] == status


@pytest.mark.parametrize(("field", "value"), [
    ("filename", ""), ("filename", "../file"), ("filename", "dir\\file"),
    ("size", -1), ("size", True), ("size", "10"),
    ("sha256", "0" * 63), ("sha256", "g" * 64),
])
def test_invalid_offer(offer, field, value):
    receiver = Receiver()
    offer[field] = value
    client = create_app(receiver).test_client()
    response = client.post("/transfers", json=offer)
    assert response.status_code == 400
    assert response.get_json()["error"]
    assert receiver.pending() == []


def test_invalid_requests():
    client = create_app(Receiver()).test_client()
    assert client.post("/transfers", data="hello").status_code == 415
    malformed = client.post(
        "/transfers", data="{", content_type="application/json"
    )
    assert malformed.status_code == 400
    assert client.post("/transfers", json=[]).status_code == 400
    assert client.post("/transfers", json={}).status_code == 400
    assert client.post("/transfers", json="x" * 8192).status_code == 413
    assert client.get("/transfers/unknown").status_code == 404
    assert client.get("/").get_data(as_text=True) == "Server is up and running"
