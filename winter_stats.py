"""KST schedules and pre-game regular-season aggregates for the four winter leagues."""
from concurrent.futures import ThreadPoolExecutor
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
FETCH_ERRORS = (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, ZeroDivisionError)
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
        "gameId": row["gameId"], "gameDate": day, "gameDateTime": f"{day}T{clock[:2]}:{clock[2:4]}",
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
        "gameId": g.get("gameId") if isinstance(g.get("gameId"), int) else None,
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


# Optional details are fetched only for the selected game. Missing data never
# prevents loading the schedule. Keep trimmed box scores instead of play-by-play.
DETAIL_POOL = ThreadPoolExecutor(max_workers=4)
RECENT_LIMIT = 5
ATTACK_TYPES = {"오픈", "시간차", "속공", "퀵오픈", "이동", "백어택", "후위공격"}


def _get_json(url, **params):
    response = requests.get(url, params=params, headers=HEADERS, timeout=(3, 5))
    response.raise_for_status()
    return response.json()


@lru_cache(maxsize=16)
def _rank(league, year, period):
    doc = _get_json("https://sports.daum.net/api/arms/SPORTS_TEAM_RANK",
                    leagueCode=DAUM_CODES[league], seasonKey=f"{year}{year + 1}")["document"]
    return {row["teamId"]: row for row in doc["list"]}


@lru_cache(maxsize=4)
def _kovo_season(year):
    seasons = _get_json("https://user-api.kovo.co.kr/stat/season-list", gcode="001")["payload"]
    for item in seasons:
        if item["ryear"] == f"{year}-{year+1}":
            return item["seasonCode"]
    raise ValueError("KOVO season missing")


@lru_cache(maxsize=8)
def _kovo_rank(league, year, period):
    rows = _get_json("https://user-api.kovo.co.kr/stat/team-records",
                     page=0, size=30, sort="atsp,desc", gender=1 if league == "kovo" else 2,
                     round=0, seasonCodes=_kovo_season(year), leagueCodes="201")["payload"]["content"]
    return {str(row["tcode"]): row for row in rows}


def _averages(rows, volley):
    # Use totals for percentages and per-set rates so short games do not get extra weight.
    def total(key):
        return sum(row[key] for row in rows)

    if volley:
        sets = total("cset")
        result = {"blk": round(total("bb") / sets, 2), "ace": round(total("v") / sets, 2)}
        if all(row.get("attempts") for row in rows):
            result["atk"] = round(100 * total("a") / total("attempts"), 2)
        return result
    n = total("gp")
    result = {key: round(total(key) / n, 2) for key in ("ast", "to", "stl", "pf", "dreb", "blk")}
    for field, prefix in (("fg", "fg"), ("3p", "pt3")):
        if total(prefix + "A"):
            result[field] = round(100 * total(prefix + "M") / total(prefix + "A"), 2)
    return result


def _season_details(league, year, histories):
    period = int(time() // 300)
    ranks = _rank(league, year, period)
    volley = league in ("kovo", "wkovo")
    result = {}
    for code, games in histories.items():
        rank = ranks[code]
        stats = rank["stat"]
        # The live standings must have exactly the same games as our KST cutoff.
        if stats["gp"] != len(games):
            return None
        scored = sum(g[side + "TeamScore"] for g, side in games)
        allowed = sum(g["awayTeamScore" if side == "home" else "homeTeamScore"] for g, side in games)
        if volley:
            if (stats["wset"], stats["lset"]) != (scored, allowed):
                return None
            row = _kovo_rank(league, year, period)[str(rank["cpTeamId"])]
            if (row["g_count"], row["s_count"], row["ats"]) != (len(games), scored + allowed, stats["a"]):
                return None
            stats = {"cset": row["s_count"], "bb": row["bs"], "v": row["ss"],
                     "a": row["ats"], "attempts": row["att"]}
        elif (stats["pts"], stats["lostPts"]) != (scored, allowed):
            return None
        result[code] = _averages([stats], volley)
    return result


def _attack_attempts(doc, side, kills):
    # Daum's team box has kills but no attempt count. Only use a complete
    # rally log whose successful attacks reconcile to the box score.
    name = doc[side]["team"]["shortNameKo"]
    attempts = successes = 0
    for event in (doc.get("liveData") or {}).get("liveText") or []:
        text = event.get("text") or ""
        if not text.startswith(name + " "):
            continue
        words = text[len(name):].split()
        if len(words) >= 2 and words[1] in ATTACK_TYPES:
            attempts += 1
            successes += "득점" in words
    return attempts if attempts and successes == kills else None


@lru_cache(maxsize=768)
def _box(game_id):
    doc = _get_json("https://sports.daum.net/api/arms/SPORTS_GAME",
                    gameId=game_id, detail="liveData")["document"]
    if doc["gameId"] != game_id or doc["gameStatus"] != "END":
        raise ValueError("Incomplete box score")
    result = {}
    for side in ("home", "away"):
        stats = doc[side + "TeamStat"]
        if not stats or stats["gp"] != 1:
            raise ValueError("Missing team records")
        if "cset" in stats:
            stats["attempts"] = _attack_attempts(doc, side, stats["a"])
        result[doc[side]["participant"]] = stats
    return result


def _recent_details(league, histories):
    recent = {code: [g["gameId"] for g, _ in games[:RECENT_LIMIT]]
              for code, games in histories.items()}
    jobs = {gid: DETAIL_POOL.submit(_box, gid) for gid in set().union(*recent.values())}
    result = {}
    for code, ids in recent.items():
        rows = [jobs[gid].result()[code] for gid in ids]
        result[code] = _averages(rows, league in ("kovo", "wkovo"))
    return result


@router.get("/api/winter/details")
def winter_details(league: Literal["kbl", "nba", "kovo", "wkovo"], day: date, game_id: int):
    today = datetime.now(KST).date()
    if not 2020 <= day.year <= today.year + 1:
        raise HTTPException(422, "지원하지 않는 시즌입니다.")
    try:
        games = _daum(league, day, today)
        target = next((g for g in games if g["gameId"] == game_id and g["gameDate"] == day.isoformat()
                       and not g["cancel"]), None)
        if not target:
            raise HTTPException(404, "선택한 날짜와 경기를 확인해 주세요.")
        home, away = target["homeTeamCode"], target["awayTeamCode"]
        histories = {home: [], away: []}
        for g in sorted(games, key=lambda x: x["gameDateTime"], reverse=True):
            if (g["gameDate"] >= day.isoformat() or g["statusCode"] != "RESULT"
                    or g["cancel"] or g["roundCode"] != ROUNDS[league]):
                continue
            for side in ("home", "away"):
                code = g[side + "TeamCode"]
                if code in histories:
                    histories[code].append((g, side))
        if not home or not away or home == away or not all(histories.values()):
            raise HTTPException(404, "시즌 경기 기록이 부족합니다.")
        year = day.year if day.month >= 9 else day.year - 1
        stats = None
        # A past match or a completed game today must never use today's season totals.
        if day >= today and target["statusCode"] == "BEFORE":
            try:
                stats = _season_details(league, year, histories)
            except FETCH_ERRORS as exc:
                logger.warning("winter season details %s: %s", league, type(exc).__name__)
        mode = "season" if stats else "recent"
        if not stats:
            stats = _recent_details(league, histories)
        counts = [len(histories[c]) for c in (home, away)]
        if mode == "recent":
            counts = [min(n, RECENT_LIMIT) for n in counts]
        return {"league": league, "day": day, "gameId": game_id, "mode": mode,
                "counts": counts, "home": stats[home], "away": stats[away]}
    except FETCH_ERRORS as exc:
        logger.warning("winter details %s %s: %s", league, game_id, type(exc).__name__)
        raise HTTPException(502, "세부 기록을 불러오지 못했습니다.") from exc
