"""KST schedules and pre-game regular-season aggregates for the four winter leagues."""
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from time import time
from typing import Literal

import logging
import requests
from fastapi import APIRouter, HTTPException

router = APIRouter()
logger = logging.getLogger("uvicorn.error")
DAUM_URL = "https://sports.daum.net/api/arms/SPORTS_SCHEDULE"
DAUM_CODES = {"kbl": "kbl", "nba": "nba", "kovo": "vl", "wkovo": "wvl"}
HEADERS = {"User-Agent": "Pro-Analyzer/1.0 (+https://pro-analyzer.com)", "Accept": "application/json"}
FETCH_ERRORS = (requests.RequestException, ValueError, TypeError, KeyError, AttributeError)
KST = timezone(timedelta(hours=9))
ROUNDS = {"kbl": "kbl_r", "nba": "nba_r", "kovo": "kovo_r", "wkovo": "kovo_r"}
SCHEDULE_URL = "https://api-gw.sports.naver.com/schedule/games"


@lru_cache(maxsize=32)
def _games(league, start, end, period):
    # period is a cache key. Never cache partial responses or network errors.
    response = requests.get(SCHEDULE_URL, params={
        "fields": "basic,schedule", "categoryId": league, "fromDate": start,
        "toDate": end, "size": 1000,
    }, headers=HEADERS, timeout=(3, 5))
    response.raise_for_status()
    result = response.json()["result"]
    games = result["games"]
    if len(games) != result["gameTotalCount"]:
        raise ValueError("Incomplete schedule")
    return [g for g in games if g["categoryId"] == league]


def _naver(league, day, today):
    year = day.year if day.month >= 9 else day.year - 1
    start = date(year, 9, 1)
    split = date(year + 1, 2, 1)
    # NBA has more than 1,000 fixtures. Split before the provider's response limit.
    end = (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    intervals = [(start, min(end, split - timedelta(days=1)))]
    if day >= split:
        intervals.append((split, end))
    games = {}
    for first, last in intervals:
        ttl = 21600 if last < today - timedelta(days=1) else 300
        for g in _games(league, first, last, int(time() // ttl)):
            games[g["gameId"]] = g
    return games.values()


def _daum_game(league, row):
    # The result of a volleyball game is a set score. Don't substitute point totals.
    raw_day = row["startDate"]
    day = datetime.strptime(raw_day, "%Y%m%d").date().isoformat()
    clock = row.get("startTime") or ""
    state = row["gameStatus"]
    regular = (row.get("gameDetailType") or {}).get("nameKo") in ("정규시즌", "정규리그")
    game = {
        "gameDate": day, "gameDateTime": f"{day}T{clock[:2]}:{clock[2:4]}",
        "timeTbd": len(clock) < 4 or not clock.isdigit(),
        "stadium": row.get("fieldName"),
        "roundCode": ROUNDS[league] if regular else None,
        "statusCode": {"END": "RESULT", "BEFORE": "BEFORE"}.get(state, "STARTED"),
        "cancel": state in ("CANCEL", "CANCELLED", "POSTPONE", "POSTPONED", "SUSPENDED"),
    }
    for side in ("home", "away"):
        game[side + "TeamCode"] = row.get(side + "TeamId")
        game[side + "TeamName"] = row.get(side + "TeamName")
        if state == "END" and regular:
            if not row.get(side + "TeamId"):
                raise ValueError("Missing team identifier")
            game[side + "TeamScore"] = int(row[side + "Result"])
    return game


@lru_cache(maxsize=16)
def _daum_games(league, year, end, period):
    # seasonKey is necessary for historical seasons. Dates in this feed are KST.
    code = DAUM_CODES[league]
    response = requests.get(DAUM_URL, params={
        "leagueCode": code, "fromDate": f"{year}0901",
        "toDate": end.strftime("%Y%m%d"), "seasonKey": f"{year}{year + 1}",
    }, headers=HEADERS, timeout=(3, 6))
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 200:
        raise ValueError("Daum schedule unavailable")
    groups = payload["document"]["schedule"]
    games = {}
    for rows in groups.values():
        for row in rows:
            if row["leagueCode"].lower() == code:
                games[row["gameId"]] = _daum_game(league, row)
    if not games:
        raise ValueError("Empty season")
    return list(games.values())


def _daum(league, day, today):
    year = day.year if day.month >= 9 else day.year - 1
    end = (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    ttl = 21600 if end < today - timedelta(days=1) else 300
    return _daum_games(league, year, end, int(time() // ttl))


def summarize(league, day, games):
    # gameDate and gameDateTime are already in Korea time, including NBA games.
    target = day.isoformat()
    totals = {}
    matches = []
    for game in games:
        if game.get("cancel") or game.get("suspended"):
            continue
        if game["gameDate"] == target:
            matches.append(game)
            continue
        if (game["gameDate"] > target or game.get("statusCode") != "RESULT"
                or game.get("roundCode") != ROUNDS[league]):
            continue
        h, a = game.get("homeTeamScore"), game.get("awayTeamScore")
        if not isinstance(h, int) or not isinstance(a, int) or h == a:
            continue
        if league in ("kovo", "wkovo") and max(h, a) != 3:
            continue
        for side, scored, allowed in (("home", h, a), ("away", a, h)):
            code = game[side + "TeamCode"]
            row = totals.setdefault(code, dict(w=0, l=0, sw=0, sl=0))
            row["w" if scored > allowed else "l"] += 1
            row["sw"] += scored
            row["sl"] += allowed

    def team(g, side):
        row = totals.get(g.get(side + "TeamCode"))
        stats = None
        if row and league in ("kbl", "nba"):
            n = row["w"] + row["l"]
            stats = dict(w=row["w"], l=row["l"], pts=round(row["sw"] / n, 1),
                         opp_pts=round(row["sl"] / n, 1))
        elif row:
            stats = row
        return {"name": g.get(side + "TeamName") or "미정", "stats": stats}

    return [{
        "time": "미정" if g.get("timeTbd") else (g.get("gameDateTime") or "")[11:16],
        "stadium": g.get("stadium") or "",
        "status": g.get("statusCode"),
        "home": team(g, "home"), "away": team(g, "away"),
    } for g in sorted(matches, key=lambda x: x.get("gameDateTime") or "")]


@router.get("/api/winter/schedule")
def winter_schedule(league: Literal["kbl", "nba", "kovo", "wkovo"], day: date):
    today = datetime.now(KST).date()
    if not 2020 <= day.year <= today.year + 1:
        raise HTTPException(422, "지원하지 않는 시즌입니다.")
    # Keep fixtures and aggregates from the same source. Team IDs are provider-specific.
    for source, loader in (("daum", _daum), ("naver", _naver)):
        try:
            data = summarize(league, day, loader(league, day, today))
            return {"league": league, "day": day, "games": data, "source": source}
        except FETCH_ERRORS as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning("winter league=%s day=%s source=%s error=%s status=%s",
                           league, day, source, type(exc).__name__, status)
    raise HTTPException(502, "두 일정 제공처 모두 응답하지 않습니다.")
