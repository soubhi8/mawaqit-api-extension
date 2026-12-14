import json

import pytest
import requests
from fastapi import HTTPException

import scraping.script as script


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


def _conf_data():
    return {
        "times": ["05:10", "12:30", "15:45", "18:12", "19:40"],
        "shuruq": "06:42",
        "calendar": [{"1": ["05:10", "06:42", "12:30", "15:45", "18:12", "19:40"]}],
        "iqamaCalendar": [{"1": ["05:20", "12:40", "16:00", "18:20", "19:50"]}],
        "announcements": [],
        "womenSpace": True,
        "janazaPrayer": False,
        "aidPrayer": True,
        "childrenCourses": False,
        "adultCourses": True,
        "ramadanMeal": False,
        "handicapAccessibility": True,
        "ablutions": True,
        "parking": False,
    }


def test_fetch_mawaqit_extracts_and_caches_config(monkeypatch):
    payload = _conf_data()
    html = (
        "<html><script>var confData = "
        + json.dumps(payload)
        + ";</script></html>"
    )
    calls = []
    cache_calls = []

    class FakeRedis:
        def get(self, key):
            calls.append(("get", key))
            return None

        def set(self, key, value, ex):
            cache_calls.append((key, json.loads(value), ex))

    monkeypatch.setattr(script, "redisClient", FakeRedis())
    monkeypatch.setattr(
        script.requests,
        "get",
        lambda url: calls.append(("request", url)) or FakeResponse(text=html),
    )

    result = script.fetch_mawaqit("test-mosque")

    assert result == payload
    key = script._cache_key("test-mosque")
    assert key.startswith("test-mosque:")
    assert calls == [
        ("get", key),
        ("request", "https://mawaqit.net/fr/test-mosque"),
    ]
    assert cache_calls == [(key, payload, 86400)]


def test_fetch_mawaqit_uses_cached_config(monkeypatch):
    payload = _conf_data()

    class FakeRedis:
        def get(self, key):
            return json.dumps(payload)

    def unexpected_request(*args, **kwargs):
        pytest.fail("Should not request Mawaqit when a cache entry exists")

    monkeypatch.setattr(script, "redisClient", FakeRedis())
    monkeypatch.setattr(script.requests, "get", unexpected_request)

    assert script.fetch_mawaqit("test-mosque") == payload


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [(404, 404), (500, 502)],
)
def test_fetch_mawaqit_maps_upstream_errors(monkeypatch, status_code, expected_status):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(
        script.requests,
        "get",
        lambda _: FakeResponse(status_code=status_code),
    )

    with pytest.raises(HTTPException) as error:
        script.fetch_mawaqit("missing-mosque")

    assert error.value.status_code == expected_status


def test_fetch_mawaqit_reports_missing_conf_data(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(script.requests, "get", lambda _: FakeResponse(text="<html></html>"))

    with pytest.raises(HTTPException) as error:
        script.fetch_mawaqit("test-mosque")

    assert error.value.status_code == 500
    assert "confData" in error.value.detail


RENDERED_HTML = """
<html><head><title>Mosquee Test | Mawaqit - Horaire de priere</title></head><body>
<div class="chourouk custom-time"><div class="name">Chourouk</div>
  <div class="time chourouk-id"><div>08:37</div></div></div>
<div class="joumouaa-id time"><div>12:30</div></div>
<div class="joumouaa2-id"><div>13:30</div></div>
<div class="prayers">
  <div class="prayer-highlighted"><div class="name">Fajr</div><div class="time"><div>07:14</div></div><div class="wait">+10</div></div>
  <div><div class="name">Dhuhr</div><div class="time"><div>12:50</div></div><div class="wait">13:30</div></div>
  <div><div class="name">Asr</div><div class="time"><div>14:37</div></div><div class="wait">+10</div></div>
  <div><div class="name">Maghrib</div><div class="time"><div>16:57</div></div><div class="wait">+7</div></div>
  <div><div class="name">Isha</div><div class="time"><div>18:17</div></div><div class="wait">+10</div></div>
</div>
<script type="application/octet-stream" id="screen-payload">encrypted</script>
</body></html>
"""


def test_fetch_mawaqit_reads_rendered_page_without_conf_data(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(script.requests, "get", lambda _: FakeResponse(text=RENDERED_HTML))

    data = script.fetch_mawaqit("test-mosque")

    assert data == {
        "source": "rendered-page",
        "name": "Mosquee Test",
        "times": ["07:14", "12:50", "14:37", "16:57", "18:17"],
        "shuruq": "08:37",
        "iqama": ["+10", "13:30", "+10", "+7", "+10"],
        "jumua": ["12:30", "13:30"],
    }
    assert script.get_prayer_times_of_the_day("test-mosque")["sunrise"] == "08:37"


def test_rendered_page_has_no_calendar(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(script.requests, "get", lambda _: FakeResponse(text=RENDERED_HTML))

    with pytest.raises(HTTPException) as error:
        script.get_month("test-mosque", 1)

    assert error.value.status_code == 503


def test_get_display_builds_e_ink_payload(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(script.requests, "get", lambda _: FakeResponse(text=RENDERED_HTML))

    display = script.get_display("test-mosque")

    assert display["name"] == "Mosquee Test"
    assert display["times"] == {
        "fajr": "07:14", "sunrise": "08:37", "dohr": "12:50",
        "asr": "14:37", "maghreb": "16:57", "icha": "18:17",
    }
    assert display["iqama"] == {
        "fajr": "07:24", "dohr": "13:30", "asr": "14:47", "maghreb": "17:04", "icha": "18:27",
    }
    assert display["next"]["name"] in {"fajr", "dohr", "asr", "maghreb", "icha"}


def test_fetch_mawaqit_uses_camoufox_when_configured(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)
    monkeypatch.setattr(script.settings, "CAMOUFOX_URL", "http://camoufox:8000/")
    monkeypatch.setattr(script.settings, "CAMOUFOX_TOKEN", "secret")
    monkeypatch.setattr(script.time, "sleep", lambda _: None)
    seen = []

    class Resp:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

        def raise_for_status(self):
            pass

    def fake_post(url, json, headers, timeout):
        seen.append(("post", url, json["url"], headers["Authorization"]))
        return Resp({"id": "job1", "status": "queued"})

    statuses = iter(["running", "succeeded"])

    def fake_get(url, headers, timeout):
        seen.append(("get", url))
        if url.endswith("/result"):
            return Resp({"html": RENDERED_HTML})
        return Resp({"status": next(statuses)})

    monkeypatch.setattr(script.requests, "post", fake_post)
    monkeypatch.setattr(script.requests, "get", fake_get)

    assert script.fetch_mawaqit("test-mosque")["times"][0] == "07:14"
    assert seen[0] == ("post", "http://camoufox:8000/jobs", "https://mawaqit.net/fr/test-mosque", "Bearer secret")
    assert seen[-1] == ("get", "http://camoufox:8000/jobs/job1/result")


def test_fetch_mawaqit_propagates_request_errors(monkeypatch):
    monkeypatch.setattr(script, "redisClient", None)

    def raise_request_error(_):
        raise requests.ConnectionError("upstream unavailable")

    monkeypatch.setattr(script.requests, "get", raise_request_error)

    with pytest.raises(requests.ConnectionError):
        script.fetch_mawaqit("test-mosque")


def test_get_prayer_times_maps_mawaqit_payload(monkeypatch):
    monkeypatch.setattr(script, "fetch_mawaqit", lambda _: _conf_data())

    assert script.get_prayer_times_of_the_day("test-mosque") == {
        "fajr": "05:10",
        "sunrise": "06:42",
        "dohr": "12:30",
        "asr": "15:45",
        "maghreb": "18:12",
        "icha": "19:40",
    }


@pytest.mark.parametrize("month_number", [0, 13])
def test_get_month_rejects_out_of_range_month(month_number):
    with pytest.raises(HTTPException) as error:
        script.get_month("test-mosque", month_number)

    assert error.value.status_code == 400
