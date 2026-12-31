"""KST schedules and pre-game regular-season aggregates for the four winter leagues."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from time import time
from typing import Annotated, Literal
from threading import Lock
import hashlib
import hmac

import logging
import requests
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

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



# The public fixture list supplies the G101 rounds for a KST date. Cache only
# the pregame prices and lines for the supported leagues.
BETMAN = "https://www.betman.co.kr"
BETMAN_LEAGUES = {"kbl": "KBL", "nba": "NBA", "kovo": "KOVO남", "wkovo": "KOVO여"}


def _betman(path, **params):
    headers = {**HEADERS, "X-Requested-With": "XMLHttpRequest", "Referer": BETMAN + "/"}
    payload = {**params, "_sbmInfo": {"_sbmInfo": {"debugMode": "false"}}}
    # These two read-only queries can be repeated once on a dropped connection.
    for attempt in range(2):
        try:
            response = requests.post(BETMAN + path, headers=headers, json=payload, timeout=(2, 4))
            response.raise_for_status()
            return response.json()
        except requests.ConnectionError as exc:
            if attempt or isinstance(exc, requests.exceptions.SSLError):
                raise


@lru_cache(maxsize=32)
def _rounds(day, period):
    feed = _betman("/matchinfo/inqMainLivescreMchList.do", schDate=day.strftime("%Y.%m.%d"))
    return tuple(sorted({(g["LEAG_NM"], int(g["GM_TS"])) for g in feed["gameData"]
                         if g.get("GM_ID") == "G101" and g.get("GM_TS")
                         and g.get("LEAG_NM") in BETMAN_LEAGUES.values()}))


def _team_key(name):
    return "".join((name or "").lower().split())


def _prices(g, keys):
    from math import isfinite
    fields = ("winAllot", "drawAllot", "loseAllot") if len(keys) == 3 else ("winAllot", "loseAllot")
    try:
        odds = [float(g[field]) for field in fields]
        if all(isfinite(v) and v > 1 for v in odds):
            return dict(zip(keys, odds))
    except (ValueError, TypeError, KeyError, OverflowError):
        pass
    return None


def _market(g):
    # A positive handicap is added to the HOME score (sets in volleyball).
    basket = g["leagueShortName"] in ("NBA", "KBL")
    market = (g.get("betTypNm"), g.get("winTxt"), g.get("loseTxt"))
    line, opposite = float(g["winHandi"]), float(g["loseHandi"])
    if (basket and market == ("승N패", "승", "패") and str(g.get("drawTxt")) == "5"
            and line == opposite == 0):
        odds = _prices(g, ("home", "close", "away"))
        return ("fiveOdds", odds) if odds else None
    if g.get("drawTxt") not in ("-", "", None) or float(g.get("drawAllot") or 0) != 0:
        return None
    if market == ("일반 언더오버", "언더", "오버"):
        if 50 < line < 400 and line == opposite and line * 2 % 1 == 0:
            return "total", dict(line=line, totalOdds=_prices(g, ("under", "over")))
        return None
    odds = _prices(g, ("home", "away"))
    if not odds:
        return None
    if market == ("일반 승패", "승", "패") and line == opposite == 0:
        return "winnerOdds", odds
    spread = "일반 소수핸디캡" if basket else "일반 세트핸디캡"
    if (market == (spread, "승", "패") and line == -opposite and abs(line) % 1 == .5
            and (abs(line) < 100 if basket else abs(line) in (1.5, 2.5))):
        return line, dict(line=line, **odds)
    return None


@lru_cache(maxsize=32)
def _round_lines(number, period):
    schedule = _betman("/buyPsblGame/gameInfoInq.do", gmId="G101", gmTs=number,
                       gameYear="")["compSchedules"]
    rows = []
    for raw in schedule["datas"]:
        g = dict(zip(schedule["keys"], raw))
        if (g.get("leagueShortName") not in BETMAN_LEAGUES.values()
                or g.get("gameSubject")
                or g.get("live") != "N" or str(g.get("gameReject")) != "0"
                or str(g.get("buyReject")) != "0" or g.get("unsetSchedule") == "Y"):
            continue
        try:
            quote = _market(g)
            if not quote:
                continue
            when = datetime.fromtimestamp(g["gameDate"] / 1000, KST)
            rows.append((g["leagueShortName"], when.strftime("%Y-%m-%d %H:%M"),
                         _team_key(g["homeName"]), _team_key(g["awayName"]), quote))
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            continue
    return datetime.now(KST).isoformat(timespec="minutes"), rows


def collect_quote(league, day, game, period):
    """Collector only. The public read route never has to contact Betman."""
    h, a = (_team_key(game[key]["name"]) for key in ("home", "away"))
    if not h or not a or h == a:
        return None
    target = f"{day} {game['time']}"
    code = BETMAN_LEAGUES[league]
    matches = {}
    for lg, number in _rounds(day, period):
        if lg != code:
            continue
        checked, rows = _round_lines(number, period)
        for name, when, home, away, value in rows:
            if name == code and when == target and home.startswith(h) and away.startswith(a):
                kind, quote = value
                matches.setdefault((number, checked), {}).setdefault(kind, []).append(quote)
    if len(matches) != 1:
        return None
    (number, checked), markets = next(iter(matches.items()))
    result = dict(round=number, checkedAt=checked, handicaps=[])
    for kind, quotes in markets.items():
        if len(quotes) != 1:
            continue
        if kind == "total":
            result.update(quotes[0])
        elif isinstance(kind, float):
            result["handicaps"].append(quotes[0])
        else:
            result[kind] = quotes[0]
    return result


# Only the digest of a random 256-bit token is deployed. The token is kept
# encrypted by the operator's Windows account and sent over TLS in a header.
COLLECTOR_DIGEST = "f7d03e6c9c8f09aa1e6132437d8a0647c78c88ce3f83486c76c8977a0b2ebfed"
MAX_AGE = timedelta(minutes=15)
League = Literal["kbl", "nba", "kovo", "wkovo"]
Price = Annotated[float, Field(gt=1, lt=10000, allow_inf_nan=False)]


class Winner(BaseModel):
    home: Price
    away: Price


class Spread(Winner):
    line: float = Field(gt=-100, lt=100)


class Total(BaseModel):
    under: Price
    over: Price


class Five(Winner):
    close: Price


class Quote(BaseModel):
    league: League
    day: date
    gameId: int = Field(gt=0)
    home: str = Field(min_length=1, max_length=64)
    away: str = Field(min_length=1, max_length=64)
    start: datetime
    checkedAt: datetime
    round: int = Field(gt=0)
    line: float | None = Field(default=None, gt=50, lt=400)
    winnerOdds: Winner | None = None
    totalOdds: Total | None = None
    fiveOdds: Five | None = None
    handicaps: list[Spread] = Field(default_factory=list, max_length=20)

    def valid(self, now):
        if self.start.tzinfo is None or self.checkedAt.tzinfo is None:
            return False
        volleyball = self.league in ("kovo", "wkovo")
        return (self.start.astimezone(KST).date() == self.day and self.home != self.away
                and now - timedelta(days=8) <= self.start <= now + timedelta(days=4)
                and now - timedelta(days=8) <= self.checkedAt <= now + timedelta(minutes=2)
                and (self.line is None or self.line * 2 % 1 == 0)
                and (not self.totalOdds or self.line is not None)
                and (not self.fiveOdds or not volleyball)
                and len({s.line for s in self.handicaps}) == len(self.handicaps)
                and all(abs(s.line) % 1 == .5 and (not volleyball or abs(s.line) in (1.5, 2.5))
                        for s in self.handicaps))


class Batch(BaseModel):
    sentAt: int
    games: list[Quote] = Field(min_length=1, max_length=500)


# Single Uvicorn process. Replace the entire table atomically. On a restart
# the PC restores it at the next update, including recent completed matches.
_snapshot = (0, {})
_snapshot_lock = Lock()


@router.post("/api/winter/quotes", include_in_schema=False)
async def receive_quotes(request: Request):
    global _snapshot
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), COLLECTOR_DIGEST):
        raise HTTPException(401, "인증 실패")
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 512000:
            raise HTTPException(413, "자료 크기 초과")
        body.extend(part)
    try:
        batch = Batch.model_validate_json(body)
    except ValueError:
        raise HTTPException(422, "배당 자료 형식 오류") from None
    now = datetime.now(KST)
    games = {(g.league, g.day, g.gameId): g for g in batch.games}
    if (abs(now.timestamp() - batch.sentAt) > 180 or len(games) != len(batch.games)
            or not all(g.valid(now) for g in games.values())):
        raise HTTPException(422, "수집 시각 또는 경기 자료 오류")
    with _snapshot_lock:
        if batch.sentAt < _snapshot[0]:
            raise HTTPException(409, "이전 자료")
        _snapshot = batch.sentAt, games
    return {"accepted": len(games)}


@router.get("/api/winter/line")
def winter_line(league: League, day: date, game_id: int, response: Response):
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(KST)
    if not 2020 <= day.year <= now.year + 1:
        raise HTTPException(422, "지원하지 않는 시즌입니다.")
    result = dict(league=league, day=day, gameId=game_id, line=None, winnerOdds=None,
                  totalOdds=None, fiveOdds=None, handicaps=[])
    g = _snapshot[1].get((league, day, game_id))
    if not g:
        return result
    # A pregame quote cannot become a final price just by aging.
    archived = g.checkedAt >= g.start and now >= g.start
    if now - g.checkedAt > (timedelta(days=7) if archived else MAX_AGE):
        return result
    try:
        games = summarize(league, day, _daum(league, day, now.date()))
        game = next((match for match in games if match["gameId"] == game_id), None)
    except FETCH_ERRORS as exc:
        raise HTTPException(502, "경기 일정을 확인할 수 없습니다.") from exc
    if (not game or game["time"] != g.start.astimezone(KST).strftime("%H:%M")
            or game["home"]["name"] != g.home or game["away"]["name"] != g.away):
        return result
    result.update(g.model_dump(include={"line", "winnerOdds", "totalOdds", "fiveOdds",
                                       "handicaps", "round"}))
    result.update(checkedAt=g.checkedAt.astimezone(KST).isoformat(timespec="minutes"),
                  source="betman", archived=archived)
    return result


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


# 경기 요약 — 분석용 경기 전 통계와 분리해 확정된 경기 결과만 내보낸다.
RECAP_CODES = {"KBL": "kbl", "NBA": "nba", "VL": "kovo", "WVL": "wkovo", "KBO": "kbo"}


def _score(value):
    text = str(value).strip().rstrip("xX")
    return int(text) if text.isdecimal() else None


def _recap_side(row, side, league, final):
    entry = row.get(side) or {}
    team = entry.get("team") or {}
    result = {"name": team.get("shortNameKo") or team.get("nameKo") or "미정"}
    if not final:
        return result
    line = row.get(side + "Score") or {}
    score = _score(entry.get("result"))
    if score is None:
        score = _score(line.get("run" if league == "kbo" else "total"))
    result["score"] = score
    if league == "kbo":
        parts = (line.get("inning") or "").split(",") if line.get("inning") else []
        result.update(hits=_score(line.get("hit")), errors=_score(line.get("error")))
    elif league in ("kovo", "wkovo"):
        parts = [line.get(f"set{i}") for i in range(1, 6)]
    else:
        parts = [line.get(f"quarter{i}") for i in range(1, 5)]
        if line.get("extra") is not None:
            parts.append(line["extra"])
    result["parts"] = [_score(s) for s in parts]
    return result


@lru_cache(maxsize=96)
def _daum_recaps(ymd, period):
    doc = _get_json("https://sports.daum.net/api/arms/SPORTS_GAME_LIST",
                    leagueCode=",".join(RECAP_CODES).lower(), fromDate=ymd, toDate=ymd,
                    pageSize=100)["document"]
    if len(doc["list"]) < doc["pagingInfo"]["totalCount"]:
        raise ValueError("Incomplete results")
    games = []
    for row in doc["list"]:
        league = RECAP_CODES.get(row["league"]["leagueCode"])
        if not league or row["startDate"] != ymd:
            continue
        state = row.get("gameStatus")
        if state in ("CANCEL", "CANCELED", "CANCELLED", "POSTPONE", "POSTPONED", "SUSPENDED") or (
                row.get("finalResultType") in ("CANCEL", "POSTPONE", "SUSPENDED")):
            status = "cancelled"
        elif state == "END":
            status = "final"
        else:
            status = "upcoming" if state == "BEFORE" else "live"
        home, away = [_recap_side(row, side, league, status == "final") for side in ("home", "away")]
        if status == "final":
            if home["score"] is None or away["score"] is None:
                status = "waiting"
            elif league in ("kovo", "wkovo"):
                length = home["score"] + away["score"]
                if max(home["score"], away["score"]) != 3 or length > 5:
                    status = "waiting"
                for team in (home, away):
                    team["parts"] = team["parts"][:length]
            elif league != "kbo" and home["score"] == away["score"]:
                status = "waiting"
        clock = row.get("startTime") or ""
        games.append({"id": row["gameId"], "league": league, "status": status,
                      "time": f"{clock[:2]}:{clock[2:4]}" if len(clock) >= 4 else "",
                      "venue": (row.get("field") or {}).get("nameKo") or "",
                      "home": home, "away": away})
    return games


@lru_cache(maxsize=48)
def _npb_recaps(ymd, period):
    import npb_stats as npb
    games = []
    for i, row in enumerate(npb.get_games(ymd)):
        status = {"종료": "final", "진행중": "live", "예정": "upcoming",
                  "취소": "cancelled"}.get(row.get("status"), "waiting")
        game = {"id": i, "league": "npb", "venue": row.get("stadium") or "",
                "time": row.get("time") or ""}
        for side in ("home", "away"):
            score = _score(row.get("score_" + side))
            game[side] = {"name": row[side], "score": score, "code": row[side + "_code"]}
            if status == "final" and score is None:
                status = "waiting"
        game["status"] = status
        games.append(game)
    return games


def _recap_date(day):
    today = datetime.now(KST).date()
    if not 2020 <= day.year <= today.year + 1:
        raise HTTPException(422, "지원하지 않는 날짜입니다.")
    return day.strftime("%Y%m%d"), int(time() // (120 if day >= today - timedelta(days=1) else 21600))


@router.get("/api/recaps")
def daily_recaps(day: date, source: Literal["daum", "npb"] = "daum"):
    ymd, period = _recap_date(day)
    try:
        loader = _npb_recaps if source == "npb" else _daum_recaps
        return {"day": day, "source": source, "games": loader(ymd, period)}
    except FETCH_ERRORS as exc:
        logger.warning("recaps %s %s: %s", source, ymd, type(exc).__name__)
        raise HTTPException(502, "경기 결과를 불러오지 못했습니다.") from exc


@router.get("/api/recaps/npb")
def npb_linescore(day: date, game_id: int):
    """Fetch the official inning table only when a reader expands this game."""
    import npb_stats as npb
    import re
    from lxml import html
    ymd, period = _recap_date(day)
    try:
        games = _npb_recaps(ymd, period)
        if not 0 <= game_id < len(games) or games[game_id]["status"] != "final":
            raise HTTPException(404, "종료된 경기가 아닙니다.")
        game = games[game_id]
        listing = html.fromstring(npb.fetch(f"{npb.BASE}/bis/{ymd[:4]}/games/gm{ymd}.html", npb.TTL_SCHEDULE))
        links = listing.xpath('//div[contains(@class,"game_result")]//a[.//div[@class="unit"]]/@href')
        prefix = f"/scores/{ymd[:4]}/{ymd[4:]}/"
        if game_id >= len(links) or not re.fullmatch(prefix + r"[a-z]{1,2}-[a-z]{1,2}-[0-9]+/", links[game_id]):
            raise ValueError("Missing scorecard")
        url = links[game_id]
        if not url.startswith(prefix + game["home"]["code"] + "-" + game["away"]["code"] + "-"):
            raise ValueError("Teams do not match")
        doc = html.fromstring(npb.fetch(npb.BASE + url))
        rows = doc.xpath('//table[@id="tablefix_ls"]//tr[td]')
        if len(rows) < 3:
            raise ValueError("Missing innings")
        out = {"url": npb.BASE + url}
        for key, row in zip(("away", "home"), rows[-2:]):
            values = [_score(cell.text_content()) for cell in row.xpath("./td")]
            if len(values) <= 3 or values[-3] != game[key]["score"]:
                raise ValueError("Score does not match")
            out[key] = {"parts": values[:-3], "hits": values[-2], "errors": values[-1]}
        return out
    except FETCH_ERRORS as exc:
        raise HTTPException(502, "이닝별 기록을 확인할 수 없습니다.") from exc
