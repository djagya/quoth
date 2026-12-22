"""The page's server: fixed routes, bounded errors, strict headers. No vault or production service."""
import io
import json
from unittest.mock import patch

import pytest

from quoth.control.api import PREFIX, ControlApp
from quoth.control.memory import MemoryViews


def call(app, path, method="GET", body=None, **env):
    data = b"" if body is None else json.dumps(body).encode()
    headers = {}

    def respond(status, fields):
        headers["status"] = int(status[:3])
        headers.update(dict(fields))
    result = app({"PATH_INFO": path, "REQUEST_METHOD": method, "QUERY_STRING": "",
                  "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(data)),
                  "wsgi.input": io.BytesIO(data), "HTTP_HOST": "127.0.0.1:17889", **env}, respond)
    return headers, json.loads(b"".join(result) or b"null")


@pytest.fixture
def app():
    return ControlApp(memory=MemoryViews())


@pytest.mark.parametrize("path", [PREFIX + "/../status", "/status", PREFIX + "/status", PREFIX + "/lab/runs/trace",
                                  PREFIX + "/memory", "/api/memory/v2/memory/queue"])
def test_only_the_fixed_memory_routes_exist(app, path):
    assert call(app, path)[0]["status"] == 404


def test_a_query_string_is_refused(app):
    assert call(app, PREFIX + "/memory/sources", QUERY_STRING="private")[0]["status"] == 404


@pytest.mark.parametrize("body, status", [({"text": "x", "extra": 1}, 400), ({}, 400)])
def test_a_request_body_has_a_fixed_shape(app, body, status):
    assert call(app, PREFIX + "/memory/ask", "POST", body)[0]["status"] == status


def test_an_unexpected_failure_is_bounded_json(app):
    with patch.object(app.memory, "queue", side_effect=RuntimeError("PRIVATE_SENTINEL")):
        headers, body = call(app, PREFIX + "/memory/queue")
    assert headers["status"] == 500
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"
    assert body == {"error": {"code": "internal_error", "retryable": False}}
    assert "PRIVATE_SENTINEL" not in json.dumps(body)
