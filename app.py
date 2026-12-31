import io
import os
import re
import time
import requests
import uvicorn
import pandas as pd
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from playwright.sync_api import sync_playwright

from winter_stats import router as winter_router
import npb_stats as npb  # NPB(npb.jp) 팀/선수 스탯 스크레이퍼

app = FastAPI(
    title="Sports Stats Scraper API",
    description="KBO(종합 전력 및 일정 통합), NPB, Soccer, Basketball 스크래핑 API",
    version="3.1.0"
)

app.include_router(winter_router)

# ── ① 레이트 리밋: IP별 분당 요청 제한 (백엔드 남용 / 유료 API 쿼터 소진 방어) ──
#    환경변수 RATE_LIMIT_MAX 로 조정 가능(기본 100/분). 인메모리 방식(단일 인스턴스 가정).
RATE_LIMIT_MAX = int(os.getenv("RATE_LIMIT_MAX", "100"))
RATE_LIMIT_WINDOW = 60  # 초
_rate_buckets: dict[str, tuple[float, int]] = {}


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    # Render 등 프록시 뒤에서는 X-Forwarded-For 의 첫 IP가 실제 클라이언트
    xff = request.headers.get("x-forwarded-for")
    ip = xff.split(",")[0].strip() if xff else (request.client.host if request.client else "unknown")
    now = time.time()
    win_start, count = _rate_buckets.get(ip, (now, 0))
    if now - win_start >= RATE_LIMIT_WINDOW:
        win_start, count = now, 0
    count += 1
    _rate_buckets[ip] = (win_start, count)
    # 메모리 방어: 항목이 너무 많아지면 오래된 윈도우 정리
    if len(_rate_buckets) > 5000:
        cutoff = now - RATE_LIMIT_WINDOW
        for k in [k for k, (s, _) in _rate_buckets.items() if s < cutoff]:
            _rate_buckets.pop(k, None)
    if count > RATE_LIMIT_MAX:
        return JSONResponse(status_code=429, content={
            "status": "error",
            "message": "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.",
            "data": []
        })
    return await call_next(request)


# ── ② CORS: 기본은 전체 허용, ALLOWED_ORIGINS 환경변수로 특정 도메인만 허용하도록 제한 가능 ──
#    예) ALLOWED_ORIGINS="https://내사이트.com,https://www.내사이트.com"
#    (CORS 미들웨어를 마지막에 추가해 항상 가장 바깥에서 감싸도록 함 → 429 응답에도 CORS 헤더 부여)
_origins_env = os.getenv("ALLOWED_ORIGINS", "*").strip()
_allow_origins = ["*"] if _origins_env == "*" else [o.strip() for o in _origins_env.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


def handle_error(e: Exception, sport_name: str):
    # 상세 예외(스택/내부 URL/라이브러리 메시지)는 서버 로그에만 남기고,
    # 클라이언트에는 내부 구조가 드러나지 않는 일반 메시지만 반환한다(정보 노출 방지).
    print(f"[{sport_name} API Error] {str(e)}")
    return JSONResponse(status_code=500, content={
        "status": "error",
        "message": "일시적인 오류로 데이터를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.",
        "data": []
    })


# ──────────────────────────────────────────────────────────────────────────
# API-Football (Pro) — 2026 월드컵 일정/세부지표의 1순위 소스.
# 키는 환경변수 API_FOOTBALL_KEY 로만 주입(클라이언트 노출 금지). 미설정/오류 시 FIFA 폴백.
# ──────────────────────────────────────────────────────────────────────────
API_FOOTBALL_KEY = os.getenv("API_FOOTBALL_KEY", "56b655b93ba83e349f606c0e8d70d72a")
API_FOOTBALL_BASE = "https://v3.football.api-sports.io"
WORLDCUP_AF = {"league": 1, "season": 2026}  # league 1 = FIFA World Cup

# api-sports 야구 API(NPB 일정 프록시). 동일 계정 키를 football/baseball 이 공유하므로
# API_SPORTS_KEY 우선, 없으면 기존 API_FOOTBALL_KEY 재사용(키 회전 시 env 1개만 갱신).
API_SPORTS_KEY = os.getenv("API_SPORTS_KEY") or API_FOOTBALL_KEY
API_BASEBALL_BASE = "https://v1.baseball.api-sports.io"

# 아주 단순한 인메모리 TTL 캐시(인스턴스 단위). 비싼 집계/라이브 호출 재요청 방지.
_AF_CACHE: dict[str, tuple[float, object]] = {}


def _cache_get(key: str, ttl: float):
    hit = _AF_CACHE.get(key)
    if hit and (time.time() - hit[0] < ttl):
        return hit[1]
    return None


def _cache_set(key: str, value):
    # 메모리 방어: 항목이 과하게 쌓이면 오래된 절반을 버린다(경기별 키 누적 대비)
    if len(_AF_CACHE) > 300:
        for k in sorted(_AF_CACHE, key=lambda k: _AF_CACHE[k][0])[:150]:
            _AF_CACHE.pop(k, None)
    _AF_CACHE[key] = (time.time(), value)
    return value


def _cache_stale(key: str):
    """TTL을 무시하고 마지막 성공 값을 반환. 스크래핑 실패 시 500 대신 옛 데이터라도 주기 위함."""
    hit = _AF_CACHE.get(key)
    return hit[1] if hit else None


def af_get(path: str, params: dict | None = None, timeout: int = 20) -> dict:
    """API-Football GET. 키 미설정/HTTP 오류/응답 errors 가 있으면 예외를 던져 폴백을 유도한다."""
    if not API_FOOTBALL_KEY:
        raise RuntimeError("API_FOOTBALL_KEY 미설정")
    resp = requests.get(
        f"{API_FOOTBALL_BASE}{path}",
        params=params or {},
        headers={"x-apisports-key": API_FOOTBALL_KEY, "Accept": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    errors = payload.get("errors")
    # API-Football 은 errors 를 {} 또는 [] 로 주며, 비어있지 않으면 실패(쿼터/파라미터 등)
    if errors and (isinstance(errors, dict) and errors or isinstance(errors, list) and errors):
        raise RuntimeError(f"API-Football errors: {errors}")
    return payload


def _af_stat_value(stat_items: list, *names):
    """fixtures/statistics 의 [{type,value}] 목록에서 주어진 type 이름들 중 첫 매칭 값을 반환."""
    wanted = {n.lower() for n in names}
    for item in stat_items or []:
        if str(item.get("type", "")).lower() in wanted:
            return item.get("value")
    return None


def _pct_to_number(val):
    """'61%' → 61.0, 숫자면 그대로. None/'' → None."""
    if val is None or val == "":
        return None
    if isinstance(val, str) and val.endswith("%"):
        try:
            return float(val.rstrip("%"))
        except ValueError:
            return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


# ──────────────────────────────────────────────────────────────────────────
# KBO 페이지 수집 공통 헬퍼
#   ① requests 로 먼저 시도 — 표가 그대로 내려오면 Chromium 을 아예 안 띄운다.
#   ② 하나라도 못 받으면 그때만 브라우저를 1회 띄워 나머지를 처리(폴백).
#   ③ 브라우저를 쓸 때도 이미지/폰트/CSS 를 차단해 로딩 시간과 메모리를 줄인다.
# ──────────────────────────────────────────────────────────────────────────
_KBO_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0"
_HEAVY_RESOURCES = {"image", "font", "media", "stylesheet"}
_CHROMIUM_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",   # 컨테이너의 작은 /dev/shm 때문에 크래시하는 것 방지
    "--disable-gpu",
    "--disable-extensions",
    "--blink-settings=imagesEnabled=false",
]


def _kbo_table_rows(html: str, needle: str) -> int:
    """needle 이 헤더에 있는 표의 데이터 행 수. 표가 없거나 못 읽으면 0.

    '표 태그가 있는지'가 아니라 '실제 데이터 행이 있는지'로 판정해야 한다.
    일정 페이지(Schedule.aspx)는 표 뼈대만 먼저 내려오고 행은 JS로 채워지므로,
    태그 존재만 보면 빈 표를 정상 응답으로 착각해 경기 0건이 된다.
    """
    try:
        tables = pd.read_html(io.StringIO(html), match=needle)
        return len(tables[0]) if tables else 0
    except Exception:
        return 0


def _kbo_fetch_pages(urls: dict, needle: str) -> dict:
    """{key: url} 들의 HTML을 {key: html} 로. needle 은 표 확인용 문자열(예: '팀명')."""
    out, todo = {}, []

    for key, url in urls.items():
        try:
            resp = requests.get(url, headers={"User-Agent": _KBO_UA}, timeout=15)
            resp.raise_for_status()
            # 데이터 행까지 실려 왔을 때만 브라우저 생략(빈 표는 인정하지 않음)
            if _kbo_table_rows(resp.text, needle) > 0:
                out[key] = resp.text
                continue
            print(f"[KBO] requests 응답에 데이터 행 없음({key}) → Playwright 필요")
        except Exception as e:
            print(f"[KBO] requests 실패({key}): {e}")
        todo.append(key)

    if todo:
        print(f"[KBO] Playwright 폴백 필요: {todo}")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=_CHROMIUM_ARGS)
            try:
                context = browser.new_context(user_agent=_KBO_UA)
                context.route(
                    "**/*",
                    lambda route: route.abort()
                    if route.request.resource_type in _HEAVY_RESOURCES
                    else route.continue_(),
                )
                page = context.new_page()
                for key in todo:
                    page.goto(urls[key], wait_until="domcontentloaded", timeout=25000)
                    try:
                        page.wait_for_selector(f"table:has-text('{needle}') tbody tr td", timeout=20000)
                    except Exception as se:
                        print(f"[KBO] 선택자 대기 실패({key}): {se}")
                    # 선택자가 바깥 레이아웃 표에 먼저 걸려 조기 캡처될 수 있으므로,
                    # 실제 데이터 행이 생길 때까지 재확인한다.
                    html = page.content()
                    for _ in range(6):
                        if _kbo_table_rows(html, needle) > 0:
                            break
                        page.wait_for_timeout(1500)
                        html = page.content()
                    out[key] = html
            finally:
                browser.close()
    return out


@app.get("/api/kbo/all")
def get_kbo_all_stats():
    """KBO 팀 종합 스탯. 시즌 누적이라 하루 1회만 바뀌므로 3시간 캐시.
    수집은 requests 우선, 실패 시에만 Chromium 1회(_kbo_fetch_pages 참조)."""
    cached = _cache_get("kbo_all", ttl=3 * 3600)
    if cached:
        return cached

    urls = {
        "hitter1": "https://www.koreabaseball.com/Record/Team/Hitter/Basic1.aspx",
        "hitter2": "https://www.koreabaseball.com/Record/Team/Hitter/Basic2.aspx",
        "pitcher1": "https://www.koreabaseball.com/Record/Team/Pitcher/Basic1.aspx",
        "runner": "https://www.koreabaseball.com/Record/Team/Runner/Basic.aspx",
        "defense": "https://www.koreabaseball.com/Record/Team/Defense/Basic.aspx"
    }

    try:
        html_contents = _kbo_fetch_pages(urls, "팀명")
    except Exception as e:
        # 수집 실패 시 500 대신 마지막 성공 데이터라도 준다(무료 인스턴스 일시 장애 대비)
        stale = _cache_stale("kbo_all")
        if stale:
            print(f"[KBO-All] 수집 실패 → 캐시(stale) 반환: {e}")
            return stale
        return handle_error(e, "KBO-All-Fetch")

    try:
        # 1. 투수 기록 베이스 (승, 패, ERA, WHIP, 탈삼진, 볼넷 등)
        df_p1 = pd.read_html(io.StringIO(html_contents["pitcher1"]), match="팀명")[0].fillna(0)
        df_p1 = df_p1.rename(columns={
            "팀명": "team", "W": "wins", "L": "losses", "ERA": "era",
            "WHIP": "whip", "SO": "strikeouts_pitched", "BB": "walks_allowed", "WPCT": "win_rate"
        })[["team", "wins", "losses", "era", "whip", "strikeouts_pitched", "walks_allowed", "win_rate"]]

        # 2. 타자1 (홈런, 득점)
        df_h1 = pd.read_html(io.StringIO(html_contents["hitter1"]),
                             match="team" if "team" in html_contents["hitter1"] else "팀명")[0].fillna(0)
        df_h1 = df_h1.rename(columns={"팀명": "team", "HR": "home_runs", "R": "runs"})[["team", "home_runs", "runs"]]

        # 3. 타자2 (OPS)
        df_h2 = pd.read_html(io.StringIO(html_contents["hitter2"]), match="팀명")[0].fillna(0)
        df_h2 = df_h2.rename(columns={"팀명": "team", "OPS": "ops"})[["team", "ops"]]

        # 4. 주루 (도루)
        df_r = pd.read_html(io.StringIO(html_contents["runner"]), match="팀명")[0].fillna(0)
        df_r = df_r.rename(columns={"팀명": "team", "SB": "stolen_bases"})[["team", "stolen_bases"]]

        # 5. 수비 (실책)
        df_d = pd.read_html(io.StringIO(html_contents["defense"]), match="팀명")[0].fillna(0)
        df_d = df_d.rename(columns={"팀명": "team", "E": "errors"})[["team", "errors"]]

        # 백엔드 메모리 상에서 안전하게 가로 병합(Merge)
        merged = pd.merge(df_p1, df_h1, on="team", how="inner")
        merged = pd.merge(merged, df_h2, on="team", how="inner")
        merged = pd.merge(merged, df_r, on="team", how="inner")
        merged = pd.merge(merged, df_d, on="team", how="inner")

        return _cache_set("kbo_all", {"status": "success", "data": merged.to_dict(orient="records")})
    except Exception as e:
        stale = _cache_stale("kbo_all")
        if stale:
            print(f"[KBO-All] 파싱 실패 → 캐시(stale) 반환: {e}")
            return stale
        return handle_error(e, "KBO-All-Parsing")


@app.get("/api/kbo/schedule")
def get_kbo_schedule():
    """KBO 일정. 10분 캐시 + requests 우선 수집(실패 시에만 Chromium)."""
    cached = _cache_get("kbo_schedule", ttl=600)
    if cached:
        return cached

    url = "https://www.koreabaseball.com/Schedule/Schedule.aspx"
    try:
        html_content = _kbo_fetch_pages({"schedule": url}, "구장")["schedule"]
        tables = pd.read_html(io.StringIO(html_content), match="구장")
        if not tables:
            raise ValueError("일정 테이블을 찾을 수 없습니다.")

        df = tables[0]
        if "날짜" in df.columns:
            df["날짜"] = df["날짜"].ffill()

        df = df.fillna("")
        col_mapping = {"날짜": "date", "시간": "time", "경기": "game", "중계방송": "broadcast", "구장": "stadium", "비고": "note"}
        df = df.rename(columns=col_mapping)
        return _cache_set("kbo_schedule", {"status": "success", "data": df.to_dict(orient="records")})
    except Exception as e:
        stale = _cache_stale("kbo_schedule")
        if stale:
            print(f"[KBO-Schedule] 실패 → 캐시(stale) 반환: {e}")
            return stale
        return handle_error(e, "KBO-Schedule")


KBO_TEAMS = {"두산", "삼성", "KT", "LG", "KIA", "NC", "SSG", "롯데", "한화", "키움"}


def _kbo_ip(val) -> float:
    """KBO 이닝 표기 -> 실수. '155' -> 155.0, '133 2/3' -> 133.667.
    ※ 야구 이닝의 1/3·2/3를 소수로 잘못 읽으면 ERA·FIP가 전부 어긋난다."""
    s = str(val or "").strip()
    if not s or s in ("-", "nan"):
        return 0.0
    m = re.fullmatch(r"(?:(\d+)\s*)?(?:(\d)/3)?", s.replace("\xa0", " ").strip())
    if not m or not any(m.groups()):
        try:
            return float(s)
        except ValueError:
            return 0.0
    whole = int(m.group(1) or 0)
    frac = int(m.group(2) or 0) / 3
    return whole + frac


def _kbo_league_fip_const() -> float:
    """KBO 리그 FIP 상수 = 리그ERA - 리그 raw FIP. 팀 투수 기록 합계로 역산(3시간 캐시).

    MLB 상수 3.15를 그대로 쓰면 득점 환경이 달라 어긋난다.
    HBP는 개인 상세 페이지에 없으므로 리그 상수도 HBP를 빼고 계산해 기준을 맞춘다
    (프런트의 MLB FIP 계산도 HBP를 쓰지 않는다)."""
    cached = _cache_get("kbo_fip_const", ttl=3 * 3600)
    if cached is not None:
        return cached
    try:
        html = _kbo_fetch_pages(
            {"p": "https://www.koreabaseball.com/Record/Team/Pitcher/Basic1.aspx"}, "팀명")["p"]
        df = pd.read_html(io.StringIO(html), match="팀명")[0]
        df = df[df["팀명"].astype(str).isin(KBO_TEAMS)]      # '합계' 행 중복 합산 방지
        ip = sum(_kbo_ip(v) for v in df["IP"])
        if ip <= 0:
            return _cache_set("kbo_fip_const", 3.15)
        hr, bb, so = float(df["HR"].sum()), float(df["BB"].sum()), float(df["SO"].sum())
        er = float(df["ER"].sum())
        const = round(er * 9 / ip - (13 * hr + 3 * bb - 2 * so) / ip, 3)
        print(f"[KBO] 리그 FIP 상수 {const} (IP {ip:.1f})")
        return _cache_set("kbo_fip_const", const)
    except Exception as e:
        print(f"[KBO] 리그 FIP 상수 계산 실패 → 기본값 사용: {e}")
        return _cache_set("kbo_fip_const", 3.15)


def _kbo_pitcher_fip(player_id) -> float | None:
    """선수 상세 페이지(PitcherDetail)에서 IP·HR·BB·SO를 읽어 FIP 계산. 3시간 캐시."""
    if not player_id:
        return None
    key = f"kbo_fip_{player_id}"
    cached = _cache_get(key, ttl=3 * 3600)
    if cached is not None:
        return cached
    try:
        url = f"https://www.koreabaseball.com/Record/Player/PitcherDetail/Basic.aspx?playerId={player_id}"
        resp = requests.get(url, headers={"User-Agent": _KBO_UA}, timeout=15)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        # 시즌 기록이 두 표로 나뉘어 있다(IP·HR은 앞 표, BB·SO는 뒤 표)
        vals: dict[str, float] = {}
        for t in pd.read_html(io.StringIO(resp.text)):
            if len(t) != 1:
                continue
            row = t.iloc[0]
            for col in ("IP", "HR", "BB", "SO"):
                if col in t.columns and col not in vals:
                    vals[col] = _kbo_ip(row[col]) if col == "IP" else float(row[col] or 0)
        ip = vals.get("IP", 0.0)
        if ip < 5 or not {"HR", "BB", "SO"} <= vals.keys():
            return _cache_set(key, None)
        fip = (13 * vals["HR"] + 3 * vals["BB"] - 2 * vals["SO"]) / ip + _kbo_league_fip_const()
        return _cache_set(key, round(fip, 2))
    except Exception as e:
        print(f"[KBO] 선발 FIP 계산 실패(player {player_id}): {e}")
        return _cache_set(key, None)


@app.get("/api/kbo/starters")
def get_kbo_starters(date: str):
    """KBO 경기별 선발투수 + 개별 ERA/WHIP.
    소스: koreabaseball.com 게임센터 AJAX(GetKboGameList → GetPitcherRecordAnalysis).
    Playwright 불필요(가벼운 requests). date: YYYYMMDD 또는 YYYY-MM-DD.
    반환 data: [{game_id, away_team, home_team, away:{name,era,whip}, home:{name,era,whip}}]
    ※ KBO 게임센터는 선발 ERA·WHIP만 제공(K/BB/HR 없음) → FIP는 프런트에서 미계산(ERA 사용)."""
    import json as _json

    d = (date or "").replace("-", "")
    if len(d) != 8 or not d.isdigit():
        return {"status": "error", "message": "date는 YYYYMMDD 형식이어야 합니다.", "data": []}

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0"
    ref = "https://www.koreabaseball.com/schedule/gamecenter/main.aspx"

    def _leading_json(text):
        # KBO .asmx 응답은 JSON 뒤에 오류 HTML이 붙는 경우가 있어 앞의 JSON만 파싱
        return _json.JSONDecoder().raw_decode(text)[0]

    def _num(x):
        try:
            return round(float(str(x).strip()), 2)
        except (TypeError, ValueError):
            return None

    try:
        # 1) 경기 목록(선발투수 이름/ID/팀ID 포함)
        gl = requests.post(
            "https://www.koreabaseball.com/ws/Main.asmx/GetKboGameList",
            data=_json.dumps({"leId": "1", "srId": "0,9,6", "date": d}),
            headers={"Content-Type": "application/json; charset=UTF-8", "User-Agent": ua, "Referer": ref},
            timeout=20,
        )
        games = _leading_json(gl.text).get("game", []) or []

        out = []
        for g in games:
            away_pid, home_pid = g.get("B_PIT_P_ID"), g.get("T_PIT_P_ID")
            entry = {
                "game_id": g.get("G_ID"),
                "away_team": g.get("AWAY_NM"),
                "home_team": g.get("HOME_NM"),
                "away": {"name": (g.get("B_PIT_P_NM") or "").strip() or None, "era": None, "whip": None,
                         "fip": _kbo_pitcher_fip(away_pid)},
                "home": {"name": (g.get("T_PIT_P_NM") or "").strip() or None, "era": None, "whip": None,
                         "fip": _kbo_pitcher_fip(home_pid)},
            }
            # 2) 선발 전력분석(ERA/WHIP) — 양 선발이 모두 등록됐을 때만
            if away_pid and home_pid:
                try:
                    pr = requests.post(
                        "https://www.koreabaseball.com/ws/Schedule.asmx/GetPitcherRecordAnalysis",
                        data={
                            "leId": "1", "srId": "0", "seasonId": str(g.get("SEASON_ID")),
                            "awayTeamId": g.get("AWAY_ID"), "awayPitId": str(away_pid),
                            "homeTeamId": g.get("HOME_ID"), "homePitId": str(home_pid), "groupSc": "",
                        },
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "X-Requested-With": "XMLHttpRequest", "User-Agent": ua, "Referer": ref,
                        },
                        timeout=20,
                    )
                    rows = _leading_json(pr.text).get("rows", []) or []
                    # rows[0]=원정 선발, rows[1]=홈 선발 / 컬럼: [투수명, ERA, 경기, 선발평균이닝, QS, WHIP]
                    for idx, side in ((0, "away"), (1, "home")):
                        if idx < len(rows):
                            cells = [c.get("Text") for c in rows[idx].get("row", [])]
                            if len(cells) >= 6:
                                entry[side]["era"] = _num(cells[1])
                                entry[side]["whip"] = _num(cells[5])
                except Exception as pe:
                    print(f"[KBO-Starters] 선발 스탯 파싱 실패({g.get('G_ID')}): {pe}")
            out.append(entry)

        return {"status": "success", "data": out}
    except Exception as e:
        return handle_error(e, "KBO-Starters")


@app.get("/api/mlb/lineups")
def get_mlb_lineups():
    """MLB 당일 선발 라인업 — RotoWire daily-lineups 페이지 파싱 프록시.
    RotoWire는 CORS가 없어 브라우저 직접 호출이 불가해 백엔드 경유(requests만, Playwright 불필요).
    공식(statsapi) 라인업은 경기 1~3시간 전에야 올라오지만 RotoWire는 예상 라인업을 일찍 제공.
    15분 캐시(_AF_CACHE 재사용). 반환 data: [{time, away:{abbr,status,pitcher:{name,hand},
    batters:[{pos,name,bats}×9]}, home:{...}}] — status: expected(예상)/confirmed(확정)."""
    import re as _re

    cached = _cache_get("mlb_lineups", 900)
    if cached is not None:
        return cached
    try:
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0"
        html = requests.get(
            "https://www.rotowire.com/baseball/daily-lineups.php",
            headers={"User-Agent": ua}, timeout=20,
        ).text

        out = []
        for b in html.split("lineup__box")[1:]:
            teams = [m.strip() for m in _re.findall(r"lineup__abbr[^>]*>([^<]+)<", b)]
            # 시간 형식(예: "1:00 PM ET")을 강제 — 프로모션 문구가 lineup__time 으로 잡히는 것 방지
            time_m = _re.search(r"lineup__time[^>]*>\s*(\d{1,2}:\d{2}\s*[AP]M[^<]*?)\s*<", b)
            statuses = _re.findall(r"lineup__status\s+is-(\w+)", b)
            pitchers = _re.findall(
                r"lineup__player-highlight-name\">\s*<a[^>]*>([^<]+)</a>\s*<span[^>]*>([RL])", b)
            batters = _re.findall(
                r"lineup__pos[^>]*>([^<]+)</div>\s*<a[^>]*title=\"([^\"]+)\"[^>]*>[^<]*</a>\s*<span[^>]*>([RLS])", b)
            # 우천취소/프로모션 박스 등 라인업이 완전하지 않은 박스는 건너뜀
            if len(teams) < 2 or len(pitchers) < 2 or len(batters) < 18:
                continue

            def _side(i):
                return {
                    "abbr": teams[i],
                    "status": statuses[i] if i < len(statuses) else None,
                    "pitcher": {"name": pitchers[i][0].strip(), "hand": pitchers[i][1]},
                    "batters": [
                        {"pos": p, "name": n.strip(), "bats": h}
                        for p, n, h in batters[i * 9:(i + 1) * 9]
                    ],
                }

            out.append({
                "time": time_m.group(1).strip() if time_m else None,
                "away": _side(0),  # RotoWire 박스는 원정(visit) → 홈 순서
                "home": _side(1),
            })

        return _cache_set("mlb_lineups", {"status": "success", "count": len(out), "data": out})
    except Exception as e:
        return handle_error(e, "MLB-Lineups")


@app.get("/api/npb/schedule")
def get_npb_schedule(date: str):
    """NPB 일정/결과 — 1순위 npb.jp 크롤링, 실패 시 api-sports 폴백.
    npb.jp 날짜별 페이지(/bis/{year}/games/gm{YYYYMMDD}.html)는 예정·종료 경기를 모두 담고
    구장/시간/스코어까지 주므로 평상시엔 유료 쿼터를 전혀 쓰지 않는다.
    팀 식별은 팀명이 아니라 로고 파일명(logo_{코드}_l.gif)에서 뽑아 표기 흔들림에 강하다.
    date: YYYY-MM-DD 또는 YYYYMMDD.
    반환 data: [{home, away, home_code, away_code, home_ja, away_ja,
                 stadium, time, score_home, score_away, status, league, country, date}]"""
    npb_ok = False          # npb.jp 파싱 자체가 성공했는지(0건이어도 True)
    try:
        games = npb.get_games(date)
        npb_ok = True
        if games:
            return {"status": "success", "source": "NPB.jp", "data": games}
        # 0건이면 '진짜 휴식일'일 수도, npb.jp 구조 변경으로 파싱이 깨진 것일 수도 있다.
        # 후자를 조용히 넘기면 일정이 통째로 사라지므로 폴백으로 교차 확인한다.
        print("[NPB-Schedule] npb.jp 0건 → api-sports 교차 확인")
    except ValueError as ve:
        # 날짜 형식 오류는 폴백해도 똑같이 실패하므로 바로 알려준다
        return {"status": "error", "message": str(ve), "data": []}
    except Exception as e:
        print(f"[NPB-Schedule] npb.jp 실패 → api-sports 폴백: {e}")

    # ── 폴백: api-sports baseball /games (유료 쿼터 소모) ──────────────────
    try:
        if not API_SPORTS_KEY:
            raise RuntimeError("API_SPORTS_KEY/API_FOOTBALL_KEY 미설정")
        d = str(date or "")
        if len(d) == 8 and d.isdigit():          # YYYYMMDD -> YYYY-MM-DD
            d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        resp = requests.get(
            f"{API_BASEBALL_BASE}/games",
            params={"date": d, "timezone": "Asia/Seoul"},
            headers={"x-apisports-key": API_SPORTS_KEY, "Accept": "application/json"},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        errors = payload.get("errors")
        if errors and (isinstance(errors, dict) and errors or isinstance(errors, list) and errors):
            raise RuntimeError(f"api-sports baseball errors: {errors}")

        games = []
        for g in payload.get("response", []) or []:
            league = g.get("league") or {}
            country = g.get("country") or {}
            lname = str(league.get("name") or "").upper()
            cname = str(country.get("name") or "").upper()
            if "NPB" not in lname and "JAPAN" not in cname:
                continue
            teams = g.get("teams") or {}
            home_nm = (teams.get("home") or {}).get("name") or "미정"
            away_nm = (teams.get("away") or {}).get("name") or "미정"
            hc, ac = npb.team_from_name(home_nm), npb.team_from_name(away_nm)
            scores = g.get("scores") or {}
            # npb.jp 경로와 키·값을 맞춰, 프런트가 소스에 따라 분기하지 않도록 한다
            st_long = str((g.get("status") or {}).get("long") or "")
            if "Finished" in st_long or "Final" in st_long:
                st_ko = "종료"
            elif "Postponed" in st_long or "Cancel" in st_long:
                st_ko = "취소"
            elif "Not Started" in st_long or "Scheduled" in st_long:
                st_ko = "예정"
            else:
                st_ko = "진행중" if st_long else None
            games.append({
                "home": npb.TEAMS[hc][0] if hc else home_nm,
                "away": npb.TEAMS[ac][0] if ac else away_nm,
                "home_code": hc,
                "away_code": ac,
                "home_ja": npb.TEAMS[hc][1] if hc else None,
                "away_ja": npb.TEAMS[ac][1] if ac else None,
                "stadium": None,
                "time": None,
                "score_home": (scores.get("home") or {}).get("total"),
                "score_away": (scores.get("away") or {}).get("total"),
                "status": st_ko,
                "league": league.get("name"),
                "country": country.get("name"),
                "date": d,
            })
        return {"status": "success", "source": "api-sports", "data": games}
    except Exception as e:
        # npb.jp 파싱이 정상이었는데 0건이었다면 '경기 없는 날'이 맞다.
        # (api-sports 무료 플랜은 오늘 전후 며칠만 조회돼서 과거·미래 날짜는 늘 실패한다)
        if npb_ok:
            print(f"[NPB-Schedule] 폴백 실패({e}) -> npb.jp 기준 경기 없는 날로 처리")
            return {"status": "success", "source": "NPB.jp", "data": []}
        return handle_error(e, "NPB-Schedule")

# ──────────────────────────────────────────────────────────────────────────
# NPB 세부 스탯 — 소스: npb.jp (공식 API 없음 → 정적 HTML 파싱)
#   Playwright 불필요(정적 페이지) & 외부 유료 쿼터 소모 없음.
#   시즌 누적 스탯은 하루 1회만 바뀌므로 npb_stats 내부에서 3시간 캐시.
#   ※ npb.jp 는 2차 이용 금지 문구가 있으므로 저빈도 호출 + 화면에 출처 표기 권장.
# ──────────────────────────────────────────────────────────────────────────

@app.get("/api/npb/matchup")
def get_npb_matchup(home: str, away: str,
                    home_starter: str | None = None,
                    away_starter: str | None = None,
                    year: int | None = None):
    """NPB 경기 하나의 세부 스탯(양팀 선발/타격/불펜/수비).
    home·away 는 팀 코드(g/t/db/c/s/d/h/f/b/e/l/m) 또는 팀명(영문·일본어) 모두 허용.
    home_starter/away_starter 는 선발투수명(부분일치, 예: '村上') — 생략 시 선발진 평균.
    반환 data 의 키가 프런트 입력칸과 1:1 대응된다."""
    try:
        h = (home or "").strip().lower()
        a = (away or "").strip().lower()
        h = h if h in npb.TEAMS else npb.team_from_name(home)
        a = a if a in npb.TEAMS else npb.team_from_name(away)
        if not h or not a:
            return {"status": "error", "message": "팀을 식별하지 못했습니다.", "data": []}
        if h == a:
            return {"status": "error", "message": "홈/원정이 같은 팀입니다.", "data": []}

        data = npb.build_matchup(year or npb.season_year(), h, a, home_starter, away_starter)
        return {"status": "success", "data": data}
    except Exception as e:
        return handle_error(e, "NPB-Matchup")


@app.get("/api/npb/teams")
def get_npb_teams(year: int | None = None):
    """NPB 12팀 시즌 스탯(전적/OPS/홈런/도루/득점/ERA/WHIP/실책)."""
    try:
        data = npb.get_all_teams(year or npb.season_year())
        return {"status": "success", "data": list(data.values())}
    except Exception as e:
        return handle_error(e, "NPB-Teams")


@app.get("/api/npb/pitchers")
def get_npb_pitchers(team: str, year: int | None = None, starters_only: bool = False):
    """팀 투수 명단 — 프런트 '선발투수 선택' 드롭다운 채우기용."""
    try:
        code = (team or "").strip().lower()
        code = code if code in npb.TEAMS else npb.team_from_name(team)
        if not code:
            return {"status": "error", "message": "팀을 식별하지 못했습니다.", "data": []}

        y = year or npb.season_year()
        pitchers = npb.get_pitchers(y, code)
        const = npb.league_fip_constant(y, npb.TEAMS[code][2])
        if starters_only:
            pitchers = [p for p in pitchers if p["is_starter"]]
        pitchers.sort(key=lambda p: p["innings"] or 0, reverse=True)

        return {"status": "success", "data": [
            {**p, "fip": npb.fip_of(p, const)} for p in pitchers
        ]}
    except Exception as e:
        return handle_error(e, "NPB-Pitchers")


# 2026 FIFA 월드컵 식별자 (FIFA 공식 데이터 API 기준: 월드컵=17, 2026 시즌=285023)
WORLDCUP_2026 = {"competition": "17", "season": "285023"}


def _worldcup_schedule_af() -> list:
    """[1순위] API-Football /fixtures 로 2026 월드컵 일정. 실패 시 예외(→ FIFA 폴백)."""
    cached = _cache_get("wc_schedule", ttl=600)  # 10분 캐시
    if cached is not None:
        return cached

    payload = af_get("/fixtures", {"league": WORLDCUP_AF["league"], "season": WORLDCUP_AF["season"]})
    games = []
    for it in payload.get("response", []) or []:
        fx = it.get("fixture") or {}
        lg = it.get("league") or {}
        teams = it.get("teams") or {}
        goals = it.get("goals") or {}
        venue = fx.get("venue") or {}
        st = fx.get("status") or {}
        games.append({
            "match_id": fx.get("id"),                 # 라이브 상세 패널에서 사용
            "date": fx.get("date"),                   # UTC ISO
            "home": (teams.get("home") or {}).get("name"),
            "away": (teams.get("away") or {}).get("name"),
            "group": "",                              # 그룹 문자는 standings에서만 → 빈 값
            "stage": lg.get("round"),                 # 'Group Stage - 1' / 'Round of 16' ...
            "stadium": venue.get("name"),
            "city": venue.get("city"),
            "status": st.get("short"),                # NS/1H/HT/2H/FT/AET ...
            "home_score": goals.get("home"),
            "away_score": goals.get("away"),
        })
    return _cache_set("wc_schedule", games)


def _worldcup_schedule_fifa() -> list:
    """[폴백] FIFA 공식 데이터 API. 실패 시 예외."""
    url = "https://api.fifa.com/api/v3/calendar/matches"
    params = {
        "idCompetition": WORLDCUP_2026["competition"],
        "idSeason": WORLDCUP_2026["season"],
        "count": 500,
        "language": "en",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0",
        "Accept": "application/json",
    }
    resp = requests.get(url, params=params, headers=headers, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("Results") or payload.get("results") or []

    def localized(node):
        try:
            return node[0]["Description"]
        except (KeyError, IndexError, TypeError):
            return ""

    def team_name(side):
        try:
            return side["TeamName"][0]["Description"]
        except (KeyError, IndexError, TypeError):
            return "미정"

    games = []
    for m in results:
        home = m.get("Home") or {}
        away = m.get("Away") or {}
        stadium = m.get("Stadium") or {}
        games.append({
            "match_id": m.get("IdMatch"),
            "date": m.get("Date"),
            "home": team_name(home),
            "away": team_name(away),
            "group": localized(m.get("GroupName")),
            "stage": localized(m.get("StageName")),
            "stadium": localized(stadium.get("Name")),
            "city": "",
            "status": m.get("MatchStatus"),
            "home_score": home.get("Score"),
            "away_score": away.get("Score"),
        })
    return games


@app.get("/api/worldcup/schedule")
def get_worldcup_schedule():
    """2026 월드컵 일정 — API-Football 1순위, 실패 시 FIFA 공식 API 폴백."""
    try:
        return {"status": "success", "source": "api-football", "data": _worldcup_schedule_af()}
    except Exception as e_af:
        print(f"[WorldCup-Schedule] API-Football 실패 → FIFA 폴백: {e_af}")
        try:
            return {"status": "success", "source": "fifa", "data": _worldcup_schedule_fifa()}
        except Exception as e_fifa:
            return handle_error(e_fifa, "WorldCup-Schedule")


def _worldcup_teamstats_af() -> dict:
    """[1순위] API-Football: standings(전적/득실) + fixtures/statistics 집계(점유율·유효슈팅·xG/xGA)."""
    cached = _cache_get("wc_teamstats", ttl=3 * 3600)  # 3시간 캐시
    if cached is not None:
        return cached

    # 1) 순위표 → 전적/득실
    standings = af_get("/standings", {"league": WORLDCUP_AF["league"], "season": WORLDCUP_AF["season"]})
    data: dict = {}
    sresp = standings.get("response", []) or []
    if sresp:
        for group in ((sresp[0].get("league") or {}).get("standings") or []):
            for row in group:
                tname = (row.get("team") or {}).get("name")
                if not tname:
                    continue
                allg = row.get("all") or {}
                goals = allg.get("goals") or {}
                played = allg.get("played") or 0
                gf = goals.get("for") or 0
                ga = goals.get("against") or 0
                gp = played or 1
                data[tname] = {
                    "played": played,
                    "w": allg.get("win") or 0,
                    "d": allg.get("draw") or 0,
                    "l": allg.get("lose") or 0,
                    "gf": gf, "ga": ga,
                    "avg_gf": round(gf / gp, 2),
                    "avg_ga": round(ga / gp, 2),
                    "points": row.get("points"),
                    "group": row.get("group"),
                    # 세부지표(아래 집계에서 채움; 데이터 없으면 None 유지)
                    "avg_possession": None,
                    "avg_shots_on_target": None,
                    "avg_xg": None,
                    "avg_xga": None,
                }

    # 2) 종료(FT) 경기들의 매치 통계 집계 → 팀별 평균 점유율/유효슈팅/xG/xGA
    try:
        fixtures = _worldcup_schedule_af()
    except Exception:
        fixtures = []

    agg: dict = {}  # name -> 누적 {합계, 개수}
    finished = {"FT", "AET", "PEN"}  # 정규시간/연장/승부차기 종료 — 녹아웃 경기도 집계에 포함
    for g in fixtures:
        if g.get("status") not in finished or not g.get("match_id"):
            continue
        mid = g["match_id"]
        # 종료 경기의 통계는 더 이상 바뀌지 않으므로 경기 단위로 길게 캐시(24h) → 리빌드 시 API 재호출 최소화
        fxkey = f"wc_fxstat_{mid}"
        parsed = _cache_get(fxkey, ttl=24 * 3600)
        if parsed is None:
            try:
                stat_payload = af_get("/fixtures/statistics", {"fixture": mid})
            except Exception:
                continue
            sides = stat_payload.get("response", []) or []
            if len(sides) < 2:
                continue
            parsed = []
            for side in sides:
                items = side.get("statistics") or []
                parsed.append({
                    "name": (side.get("team") or {}).get("name"),
                    "pos": _pct_to_number(_af_stat_value(items, "Ball Possession")),
                    "sot": _pct_to_number(_af_stat_value(items, "Shots on Goal")),
                    "xg": _pct_to_number(_af_stat_value(items, "expected_goals")),
                })
            _cache_set(fxkey, parsed)
        if len(parsed) < 2:
            continue
        for i, p in enumerate(parsed):
            name = p["name"]
            if not name:
                continue
            opp = parsed[1 - i]
            a = agg.setdefault(name, {"pos": 0.0, "npos": 0, "sot": 0.0, "nsot": 0,
                                      "xg": 0.0, "nxg": 0, "xga": 0.0, "nxga": 0})
            if p["pos"] is not None:
                a["pos"] += p["pos"]; a["npos"] += 1
            if p["sot"] is not None:
                a["sot"] += p["sot"]; a["nsot"] += 1
            if p["xg"] is not None:
                a["xg"] += p["xg"]; a["nxg"] += 1
            if opp.get("xg") is not None:
                a["xga"] += opp["xg"]; a["nxga"] += 1

    for name, a in agg.items():
        d = data.get(name)
        if not d:
            continue
        if a["npos"]:
            d["avg_possession"] = round(a["pos"] / a["npos"], 1)
        if a["nsot"]:
            d["avg_shots_on_target"] = round(a["sot"] / a["nsot"], 2)
        if a["nxg"]:
            d["avg_xg"] = round(a["xg"] / a["nxg"], 2)
        if a["nxga"]:
            d["avg_xga"] = round(a["xga"] / a["nxga"], 2)

    return _cache_set("wc_teamstats", data)


def _worldcup_teamstats_fifa() -> dict:
    """[폴백] FIFA 경기 결과로부터 전적/득실만 계산(세부지표 없음)."""
    url = "https://api.fifa.com/api/v3/calendar/matches"
    params = {
        "idCompetition": WORLDCUP_2026["competition"],
        "idSeason": WORLDCUP_2026["season"],
        "count": 500,
        "language": "en",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0",
        "Accept": "application/json",
    }
    resp = requests.get(url, params=params, headers=headers, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("Results") or payload.get("results") or []

    def team_name(side):
        try:
            return side["TeamName"][0]["Description"]
        except (KeyError, IndexError, TypeError):
            return None

    stats = {}

    def slot(name):
        if name not in stats:
            stats[name] = {"played": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0}
        return stats[name]

    for m in results:
        if m.get("MatchStatus") != 0:
            continue
        hn = team_name(m.get("Home") or {})
        an = team_name(m.get("Away") or {})
        hs, as_ = m.get("HomeTeamScore"), m.get("AwayTeamScore")
        if not hn or not an or hs is None or as_ is None:
            continue
        try:
            hs, as_ = int(hs), int(as_)
        except (ValueError, TypeError):
            continue
        sh, sa = slot(hn), slot(an)
        sh["played"] += 1; sa["played"] += 1
        sh["gf"] += hs; sh["ga"] += as_
        sa["gf"] += as_; sa["ga"] += hs
        if hs > as_:
            sh["w"] += 1; sa["l"] += 1
        elif hs < as_:
            sh["l"] += 1; sa["w"] += 1
        else:
            sh["d"] += 1; sa["d"] += 1

    data = {}
    for name, s in stats.items():
        gp = s["played"] or 1
        data[name] = {
            "played": s["played"],
            "w": s["w"], "d": s["d"], "l": s["l"],
            "gf": s["gf"], "ga": s["ga"],
            "avg_gf": round(s["gf"] / gp, 2),
            "avg_ga": round(s["ga"] / gp, 2),
            "points": s["w"] * 3 + s["d"],
            "avg_possession": None, "avg_shots_on_target": None,
            "avg_xg": None, "avg_xga": None,
        }
    return data


@app.get("/api/worldcup/teamstats")
def get_worldcup_teamstats():
    """팀별 본선 성적+세부지표 — API-Football 1순위(점유율·유효슈팅·xG 포함), 실패 시 FIFA 폴백."""
    try:
        return {"status": "success", "source": "api-football", "data": _worldcup_teamstats_af()}
    except Exception as e_af:
        print(f"[WorldCup-TeamStats] API-Football 실패 → FIFA 폴백: {e_af}")
        try:
            return {"status": "success", "source": "fifa", "data": _worldcup_teamstats_fifa()}
        except Exception as e_fifa:
            return handle_error(e_fifa, "WorldCup-TeamStats")


@app.get("/api/worldcup/fixture/{fixture_id}")
def get_worldcup_fixture(fixture_id: int):
    """단일 경기 실시간 상세: 스코어/상태 + 매치통계(home/away) + 타임라인 + 라인업. (API-Football)"""
    cache_key = f"wc_fixture_{fixture_id}"
    cached = _cache_get(cache_key, ttl=45)  # 라이브 45초 캐시
    if cached is not None:
        return cached
    try:
        fx_payload = af_get("/fixtures", {"id": fixture_id})
        resp = fx_payload.get("response", []) or []
        if not resp:
            return {"status": "error", "message": "경기를 찾을 수 없습니다.", "data": None}
        item = resp[0]
        fx = item.get("fixture") or {}
        teams = item.get("teams") or {}
        goals = item.get("goals") or {}
        st = fx.get("status") or {}
        home_name = (teams.get("home") or {}).get("name")

        timeline = []
        for ev in item.get("events") or []:
            tm = ev.get("time") or {}
            timeline.append({
                "minute": tm.get("elapsed"),
                "extra": tm.get("extra"),
                "team": (ev.get("team") or {}).get("name"),
                "type": ev.get("type"),       # Goal / Card / subst
                "detail": ev.get("detail"),   # Normal Goal / Yellow Card / ...
                "player": (ev.get("player") or {}).get("name"),
                "assist": (ev.get("assist") or {}).get("name"),
            })

        statistics = {"home": {}, "away": {}}
        try:
            for side in af_get("/fixtures/statistics", {"fixture": fixture_id}).get("response", []) or []:
                key = "home" if (side.get("team") or {}).get("name") == home_name else "away"
                statistics[key] = {it.get("type"): it.get("value") for it in (side.get("statistics") or [])}
        except Exception as se:
            print(f"[WorldCup-Fixture] 통계 생략 fixture={fixture_id}: {se}")

        lineups = []
        try:
            for lu in af_get("/fixtures/lineups", {"fixture": fixture_id}).get("response", []) or []:
                lineups.append({
                    "team": (lu.get("team") or {}).get("name"),
                    "formation": lu.get("formation"),
                    "startXI": [(p.get("player") or {}).get("name") for p in (lu.get("startXI") or [])],
                })
        except Exception as le:
            print(f"[WorldCup-Fixture] 라인업 생략 fixture={fixture_id}: {le}")

        data = {
            "match_id": fixture_id,
            "home": home_name,
            "away": (teams.get("away") or {}).get("name"),
            "home_score": goals.get("home"),
            "away_score": goals.get("away"),
            "status": st.get("short"),
            "status_long": st.get("long"),
            "elapsed": st.get("elapsed"),
            "timeline": timeline,
            "statistics": statistics,
            "lineups": lineups,
        }
        return _cache_set(cache_key, {"status": "success", "data": data})
    except Exception as e:
        return handle_error(e, "WorldCup-Fixture")


def _wc_player_ratings_for_team(team_id) -> dict:
    """대회(league=1, season=2026) 시즌 선수별 평균 평점 {player_id: rating}. 페이지네이션 처리."""
    ratings: dict = {}
    page = 1
    while True:
        payload = af_get("/players", {
            "team": team_id, "league": WORLDCUP_AF["league"], "season": WORLDCUP_AF["season"], "page": page,
        })
        for it in payload.get("response", []) or []:
            pid = (it.get("player") or {}).get("id")
            if pid is None:
                continue
            r = None
            for s in it.get("statistics", []) or []:
                rating = _pct_to_number((s.get("games") or {}).get("rating"))
                if rating is None:
                    continue
                if ((s.get("league") or {}).get("id")) == WORLDCUP_AF["league"]:
                    r = rating  # 월드컵 평점 우선
                    break
                if r is None:
                    r = rating  # 폴백: 첫 유효 평점
            if r is not None:
                ratings[pid] = r
        paging = payload.get("paging") or {}
        if page >= (paging.get("total") or 1):
            break
        page += 1
    return ratings


def _worldcup_lineup_strength(fixture_id: int) -> dict:
    """선발 XI 평균 평점을 팀명 키 dict 로 반환: {teamName: {rating, count, formation}}.
    1) 라인업(startXI) 확보 → 2) 경기 선수평점(fixtures/players)이 있으면 그 선발 평점 평균,
    없으면 대회 시즌 선수 평균평점으로 startXI 매핑. 데이터 없으면 rating=None(프런트는 등급표 폴백)."""
    cache_key = f"wc_lineupstrength_{fixture_id}"
    cached = _cache_get(cache_key, ttl=600)  # 10분 캐시
    if cached is not None:
        return cached

    lineups = af_get("/fixtures/lineups", {"fixture": fixture_id}).get("response", []) or []

    # (있으면) 경기 선수평점에서 '선발(substitute=False)' 평균
    fx_team_rating: dict = {}
    try:
        for side in af_get("/fixtures/players", {"fixture": fixture_id}).get("response", []) or []:
            tid = (side.get("team") or {}).get("id")
            vals = []
            for p in side.get("players", []) or []:
                g = ((p.get("statistics") or [{}])[0] or {}).get("games") or {}
                if g.get("substitute") is False:
                    rr = _pct_to_number(g.get("rating"))
                    if rr is not None:
                        vals.append(rr)
            if vals:
                fx_team_rating[tid] = sum(vals) / len(vals)
    except Exception as pe:
        print(f"[WorldCup-LineupStrength] fixtures/players 생략 fixture={fixture_id}: {pe}")

    data: dict = {}
    for side in lineups:
        team = side.get("team") or {}
        tid, tname = team.get("id"), team.get("name")
        if not tname:
            continue
        rating, count = None, 0
        startxi_ids = [(e.get("player") or {}).get("id") for e in (side.get("startXI") or [])]
        if tid in fx_team_rating:
            rating = round(fx_team_rating[tid], 2)
            count = len(startxi_ids) or 11
        elif startxi_ids:
            tr = _wc_player_ratings_for_team(tid)
            vals = [tr[i] for i in startxi_ids if i in tr]
            if vals:
                rating = round(sum(vals) / len(vals), 2)
                count = len(vals)
        data[tname] = {"rating": rating, "count": count, "formation": side.get("formation")}
    return _cache_set(cache_key, data)


@app.get("/api/worldcup/lineup-strength/{fixture_id}")
def get_worldcup_lineup_strength(fixture_id: int):
    """선택 경기의 실제 선발 XI 평균 평점(라인업 전력 보정용). API-Football 전용 — 데이터 없으면 빈 값."""
    try:
        return {"status": "success", "data": _worldcup_lineup_strength(fixture_id)}
    except Exception as e:
        return handle_error(e, "WorldCup-LineupStrength")


# ──────────────────────────────────────────────────────────────────────────
# 배구 — FIVB 네이션스리그(VNL, 남/여). api-sports volleyball API 프록시.
# 동일 api-sports 계정 키 사용(API_SPORTS_KEY→API_FOOTBALL_KEY). 배구 별도 구독이 필요할 수 있음.
# 주의: api-sports 배구는 일정/세트스코어/순위 중심 — 세부 스킬스탯은 제공하지 않음.
# ──────────────────────────────────────────────────────────────────────────
VOLLEYBALL_BASE = "https://v1.volleyball.api-sports.io"
VNL_SEASON = int(os.getenv("VNL_SEASON", "2026"))


def vb_get(path: str, params: dict | None = None, timeout: int = 20) -> dict:
    """api-sports volleyball GET. 키 미설정/오류 시 예외."""
    if not API_SPORTS_KEY:
        raise RuntimeError("API_SPORTS_KEY/API_FOOTBALL_KEY 미설정")
    resp = requests.get(
        f"{VOLLEYBALL_BASE}{path}",
        params=params or {},
        headers={"x-apisports-key": API_SPORTS_KEY, "Accept": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    errors = payload.get("errors")
    if errors and (isinstance(errors, dict) and errors or isinstance(errors, list) and errors):
        raise RuntimeError(f"api-sports volleyball errors: {errors}")
    return payload


def _is_vnl(name) -> bool:
    return "nations league" in str(name or "").lower()


def _vnl_gender(name) -> str:
    n = str(name or "").lower()
    if "women" in n:
        return "여자"
    if "men" in n:
        return "남자"
    return ""


def _vb_sets(game: dict):
    """경기에서 (홈 세트, 원정 세트) 추출 — 제공처 필드명이 scores/goals 중 무엇이든 방어적으로 처리."""
    for key in ("scores", "goals"):
        node = game.get(key) or {}
        h, a = node.get("home"), node.get("away")
        if h is not None and a is not None:
            return h, a
    return None, None


@app.get("/api/volleyball/schedule")
def get_volleyball_schedule(date: str):
    """VNL(남/여) 일정 — api-sports volleyball /games?date= 에서 'Nations League'만 필터해 반환."""
    try:
        payload = vb_get("/games", {"date": date, "timezone": "Asia/Seoul"})
        games = []
        for g in payload.get("response", []) or []:
            league = g.get("league") or {}
            if not _is_vnl(league.get("name")):
                continue
            teams = g.get("teams") or {}
            status = g.get("status") or {}
            hs, as_ = _vb_sets(g)
            games.append({
                "match_id": g.get("id"),
                "date": g.get("date"),
                "home": (teams.get("home") or {}).get("name"),
                "away": (teams.get("away") or {}).get("name"),
                "home_sets": hs,
                "away_sets": as_,
                "status": status.get("short") or status.get("long"),
                "league": league.get("name"),
                "gender": _vnl_gender(league.get("name")),
            })
        return {"status": "success", "data": games}
    except Exception as e:
        return handle_error(e, "Volleyball-Schedule")


def _vnl_leagues() -> list:
    """VNL(남/여) league id 목록을 /leagues 검색으로 동적 확보(하드코딩 회피). 24h 캐시."""
    cached = _cache_get("vnl_leagues", ttl=24 * 3600)
    if cached is not None:
        return cached
    out = []
    try:
        payload = vb_get("/leagues", {"search": "Nations League"})
        for it in payload.get("response", []) or []:
            lg = it.get("league") or it  # 구조 방어(중첩/평면 모두 대응)
            name = lg.get("name") or it.get("name")
            lid = lg.get("id") or it.get("id")
            if _is_vnl(name) and lid is not None:
                out.append({"id": lid, "name": name})
    except Exception as e:
        print(f"[Volleyball] VNL 리그 검색 실패: {e}")
    return _cache_set("vnl_leagues", out)


@app.get("/api/volleyball/teamstats")
def get_volleyball_teamstats():
    """VNL 팀별 전적/세트 집계 — 경기 결과(/games?league=&season=)로부터 직접 계산(팀명 키 dict).
    일정과 동일 소스라 팀명이 100% 일치. 세부 스킬스탯은 api-sports 미제공 → 프런트에서 수동 입력."""
    cache_key = "vnl_teamstats"
    cached = _cache_get(cache_key, ttl=3 * 3600)
    if cached is not None:
        return {"status": "success", "data": cached}
    try:
        agg: dict = {}

        def slot(name):
            if name not in agg:
                agg[name] = {"played": 0, "w": 0, "l": 0, "sets_won": 0, "sets_lost": 0}
            return agg[name]

        leagues = _vnl_leagues()
        for lg in leagues:
            try:
                payload = vb_get("/games", {"league": lg["id"], "season": VNL_SEASON})
            except Exception:
                continue
            for g in payload.get("response", []) or []:
                teams = g.get("teams") or {}
                hn = (teams.get("home") or {}).get("name")
                an = (teams.get("away") or {}).get("name")
                hs, as_ = _vb_sets(g)
                if not hn or not an or hs is None or as_ is None:
                    continue
                try:
                    hs, as_ = int(hs), int(as_)
                except (ValueError, TypeError):
                    continue
                if hs == as_:  # 미완료/무효(배구는 무승부 없음)
                    continue
                sh, sa = slot(hn), slot(an)
                sh["played"] += 1; sa["played"] += 1
                sh["sets_won"] += hs; sh["sets_lost"] += as_
                sa["sets_won"] += as_; sa["sets_lost"] += hs
                if hs > as_:
                    sh["w"] += 1; sa["l"] += 1
                else:
                    sh["l"] += 1; sa["w"] += 1

        data = {}
        for name, s in agg.items():
            sw, sl = s["sets_won"], s["sets_lost"]
            data[name] = {
                "played": s["played"], "w": s["w"], "l": s["l"],
                "sets_won": sw, "sets_lost": sl,
                "set_ratio": round(sw / (sw + sl), 3) if (sw + sl) > 0 else None,
                "win_rate": round(s["w"] / s["played"], 3) if s["played"] > 0 else None,
            }
        _cache_set(cache_key, data)
        return {"status": "success", "data": data}
    except Exception as e:
        return handle_error(e, "Volleyball-TeamStats")


if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)