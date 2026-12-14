import threading
import time
import requests
from bs4 import BeautifulSoup
from fastapi import HTTPException
from config.redisClient import redisClient
from redis.exceptions import RedisError
from typing import List
import datetime
from datetime import datetime, timedelta

import json
import re
import models.models as models
from config.settings import settings


CACHE_SECONDS = 86400
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
# Camoufox runs one browser, so only one render job is sent at a time
_camoufox_lock = threading.Lock()


class UnavailableData(HTTPException):
    def __init__(self, key):
        super().__init__(
            status_code=503,
            detail=f"'{key}' is not available: mawaqit no longer publishes confData in its page, "
                   "only the prayer times of the day can be read from the rendered page",
        )


def _cache_key(masjid_id: str) -> str:
    # times change every day, so the cache is per day
    return f"{masjid_id}:{datetime.now().strftime('%Y-%m-%d')}"


def _fetch_html_camoufox(url: str):
    base = settings.CAMOUFOX_URL.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.CAMOUFOX_TOKEN}"} if settings.CAMOUFOX_TOKEN else {}
    job_request = {"url": url, "operation": "content", "wait_until": "load", "format": "html"}
    deadline = time.monotonic() + settings.CAMOUFOX_TIMEOUT
    with _camoufox_lock:
        try:
            r = requests.post(f"{base}/jobs", json=job_request, headers=headers, timeout=20)
            r.raise_for_status()
            job_id = r.json()["id"]
            while True:
                job = requests.get(f"{base}/jobs/{job_id}", headers=headers, timeout=20).json()
                if job.get("status") == "succeeded":
                    break
                if job.get("status") not in ("queued", "running"):
                    raise HTTPException(status_code=502, detail=f"Camoufox job failed for {url}: {job.get('error')}")
                if time.monotonic() > deadline:
                    raise HTTPException(status_code=504, detail=f"Camoufox timed out rendering {url}")
                time.sleep(1)
            result = requests.get(f"{base}/jobs/{job_id}/result", headers=headers, timeout=20).json()
        except requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"Camoufox request failed: {e}")
    return 200, result.get("html") or ""


def _fetch_html(url: str):
    if settings.CAMOUFOX_URL:
        return _fetch_html_camoufox(url)
    r = requests.get(url)
    return r.status_code, r.text


def _text(el):
    return el.get_text(" ", strip=True) if el is not None else None


def _parse_conf_data(soup):
    searchString = r'(?:var|let)\s+confData\s*=\s*(.*?);'
    script = soup.find('script', string=re.compile(searchString, re.DOTALL))
    if script:
        match = re.search(searchString, script.string, re.DOTALL)
        if match:
            return json.loads(match.group(1))
    return None


def parse_rendered_page(soup):
    """Read the prayer times of the day from the page as rendered by the browser."""
    prayers = soup.select("div.prayers > div")
    times = [_text(p.select_one(".time")) for p in prayers]
    shuruq = _text(soup.select_one(".chourouk-id"))
    if len(times) != 5 or not all(t and TIME_RE.match(t) for t in times + [shuruq]):
        return None
    title = _text(soup.find("title")) or ""
    jumua = [_text(soup.select_one(sel)) for sel in (".joumouaa-id", ".joumouaa2-id")]
    return {
        "source": "rendered-page",
        "name": title.split("|")[0].strip() or None,
        "times": times,
        "shuruq": shuruq,
        # iqama is shown as a delay ("+10") or a fixed time ("13:30")
        "iqama": [_text(p.select_one(".wait")) for p in prayers],
        "jumua": [j for j in jumua if j and TIME_RE.match(j)],
    }


def fetch_mawaqit(masjid_id:str):
    retrieved_data = None
    cache_key = _cache_key(masjid_id)

    # Check if Redis client is initialized
    if redisClient is not None:
        try:
            retrieved_data = redisClient.get(cache_key)
        except RedisError:
            print("Error when reading from cache")

        if retrieved_data:
            return json.loads(retrieved_data)

    url = f"https://mawaqit.net/fr/{masjid_id}"
    status_code, html = _fetch_html(url)
    if status_code == 404:
        raise HTTPException(status_code=404, detail=f"{masjid_id} not found")
    if status_code != 200:
        raise HTTPException(status_code=502, detail=f"something went wrong fetching {url}")

    soup = BeautifulSoup(html, 'html.parser')
    data = _parse_conf_data(soup) or parse_rendered_page(soup)
    if data is None:
        title = _text(soup.find("title")) or ""
        if "404" in title or "introuvable" in title.lower() or "not found" in title.lower():
            raise HTTPException(status_code=404, detail=f"{masjid_id} not found")
        raise HTTPException(status_code=500, detail=f"No confData or prayer times found in the page of {masjid_id}")

    if redisClient is not None:
        try:
            redisClient.set(cache_key, json.dumps(data), ex=CACHE_SECONDS)
        except RedisError:
            print("Error when writing to cache")
    return data


def _require(confData, key):
    if key not in confData:
        raise UnavailableData(key)
    return confData[key]


def iqama_time(adhan: str, iqama):
    """Turn '+10' into adhan + 10 minutes, keep a fixed 'HH:MM' as is."""
    if not iqama:
        return None
    if TIME_RE.match(iqama):
        return iqama
    m = re.fullmatch(r"\+?\s*(\d+)", iqama.replace("min", "").strip())
    if not m:
        return None
    t = datetime.strptime(adhan, "%H:%M") + timedelta(minutes=int(m.group(1)))
    return t.strftime("%H:%M")


def get_prayer_times_of_the_day(masjid_id):
    confData = fetch_mawaqit(masjid_id)
    times = confData["times"]
    sunrise = confData["shuruq"]
    prayer_time = models.PrayerTimes(fajr=times[0], sunrise=sunrise, dohr=times[1], asr=times[2], maghreb=times[3], icha=times[4])
    prayer_dict = prayer_time.model_dump()
    return prayer_dict

def get_next_day_prayers(confData):
    next_month = int((datetime.today() + timedelta(+1)).strftime('%m')) - 1
    next_day = (datetime.today() + timedelta(+1)).strftime('%-d')
    calendar = _require(confData, "calendar")
    monthly_times = calendar[next_month]
    next_day_times = monthly_times[next_day]
    return models.PrayerTimes(
        fajr=next_day_times[0],
        sunrise=next_day_times[1],
        dohr=next_day_times[2],
        asr=next_day_times[3],
        maghreb=next_day_times[4],
        icha=next_day_times[5],
    )

def get_next_prayer_times_of_the_day(masjid_id):
    now = datetime.now().strftime("%H:%M")
    confData = fetch_mawaqit(masjid_id)
    times = confData["times"]
    if "calendar" not in confData:
        # tomorrow's times are not in the rendered page, they differ by a minute or two at most
        next_day_prayer_time = None
    else:
        next_day_prayer_time = get_next_day_prayers(confData)
    sunrise = confData["shuruq"]
    prayer_time = models.PrayerTimes(fajr=times[0], sunrise=sunrise, dohr=times[1], asr=times[2], maghreb=times[3], icha=times[4])
    prayer_time = dict(prayer_time)
    if next_day_prayer_time is None:
        return prayer_time
    next_day_prayer_time = dict(next_day_prayer_time)
    for n, value in prayer_time.items():
        if value < now:
            prayer_time[n] = next_day_prayer_time[n]
        else: value
    #prayer_dict = prayer_time.model_dump()
    return prayer_time

def get_calendar(masjid_id):
    confData = fetch_mawaqit(masjid_id)
    return _require(confData, "calendar")

def get_month(masjid_id, month_number):
    if month_number < 1 or month_number > 12:
        raise HTTPException(status_code=400, detail=f"Month number should be between 1 and 12")
    confData = fetch_mawaqit(masjid_id)
    month = _require(confData, "calendar")[month_number - 1]
    prayer_times_list = [
        models.PrayerTimes( 
            fajr=prayer[0],
            sunrise=prayer[1],
            dohr=prayer[2],
            asr=prayer[3],
            maghreb=prayer[4],
            icha=prayer[5]
        )
        for prayer in month.values()
    ]
    return prayer_times_list

def get_month_iqama(masjid_id, month_number):
    if month_number < 1 or month_number > 12:
        raise HTTPException(status_code=400, detail=f"Month number should be between 1 and 12")
    confData = fetch_mawaqit(masjid_id)
    month = _require(confData, "iqamaCalendar")[month_number - 1]
    iqama_times_list = [
        models.IqamaPrayerTimes( 
            fajr=iqama[0],
            dohr=iqama[1],
            asr=iqama[2],
            maghreb=iqama[3],
            icha=iqama[4]
        )
        for iqama in month.values()
    ]

    return iqama_times_list

def get_announcements(masjid_id: int) -> List[models.Announcement]:
    confData = fetch_mawaqit(masjid_id)
    announcements = _require(confData, "announcements")
    return [models.Announcement(**a) for a in announcements]

def get_services(masjid_id: int) -> models.MosqueServices:
    confData = fetch_mawaqit(masjid_id)
    if confData.get("source") == "rendered-page":
        raise UnavailableData("services")
    mosque_services = models.MosqueServices(**confData)
    return mosque_services

PRAYER_NAMES = ["fajr", "dohr", "asr", "maghreb", "icha"]


def get_display(masjid_id):
    """Small payload for e-ink displays: today's times, iqama and the next prayer."""
    confData = fetch_mawaqit(masjid_id)
    times = confData["times"]
    if confData.get("source") == "rendered-page":
        raw_iqama = confData.get("iqama") or [None] * 5
    else:
        today = datetime.today()
        try:
            raw_iqama = confData["iqamaCalendar"][today.month - 1][str(today.day)]
        except (KeyError, IndexError, TypeError):
            raw_iqama = [None] * 5
    now = datetime.now()
    hhmm = now.strftime("%H:%M")
    next_name, next_time = next(
        ((n, t) for n, t in zip(PRAYER_NAMES, times) if t > hhmm), ("fajr", times[0])
    )
    return {
        "name": confData.get("name"),
        "date": now.strftime("%Y-%m-%d"),
        "updated": now.strftime("%H:%M"),
        "times": dict(zip(PRAYER_NAMES[:1] + ["sunrise"] + PRAYER_NAMES[1:], [times[0], confData["shuruq"]] + times[1:])),
        "iqama": {n: iqama_time(t, i) for n, t, i in zip(PRAYER_NAMES, times, raw_iqama)},
        "jumua": confData.get("jumua") or [],
        "next": {"name": next_name, "time": next_time, "tomorrow": next_time <= hhmm},
    }
