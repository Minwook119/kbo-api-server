"""
npb_stats.py
============
NPB(일본프로야구) 공식 사이트(npb.jp)에서 팀/선수 스탯을 긁어오는 모듈.
pro-analyzer 백엔드(app.py)에 붙여 쓴다.

의존성: requests, lxml  (둘 다 이미 requirements.txt 에 있음 → 추가 설치 불필요)
Playwright 불필요 — npb.jp는 정적 HTML이라 requests로 충분하다. (메모리 절약)

npb.jp 페이지 구조
------------------
  /bis/{year}/stats/std_{c|p}.html   팀 승패표
  /bis/{year}/stats/tmb_{c|p}.html   팀 타격
  /bis/{year}/stats/tmp_{c|p}.html   팀 투수
  /bis/{year}/stats/tmf_{c|p}.html   팀 수비
  /bis/{year}/stats/idp1_{team}.html 팀별 개인 투수
  /bis/{year}/stats/idb1_{team}.html 팀별 개인 타격

설계 원칙
---------
1. 컬럼은 "순서"가 아니라 "헤더 이름"으로 매핑 → NPB가 컬럼 바꿔도 안 깨짐
2. 테이블은 "N번째"가 아니라 "헤더에 특정 키워드가 있는 것"으로 탐색
3. 팀 식별은 팀명이 아니라 행 안의 링크(idp1_xx.html)에서 추출
   ('阪　神' 처럼 전각공백 들어간 표기 문제 회피)
4. 시즌 누적 스탯은 하루 1회만 바뀌므로 TTL 3시간 캐시 + 요청 간격 제한

주의: npb.jp 푸터에 2차 이용/무단 전재 금지 문구가 있음.
      저빈도 호출 + 출처 표기("데이터 출처: NPB.jp") 권장.
"""

from __future__ import annotations

import os
import re
import time
import threading
from datetime import date, datetime

import requests
from lxml import html as lxml_html

BASE = "https://npb.jp"
UA = os.getenv("NPB_UA", "Mozilla/5.0 (compatible; pro-analyzer/1.0; +https://pro-analyzer.com)")

TTL_SEASON = int(os.getenv("NPB_TTL_SEASON", str(3 * 3600)))  # 시즌 누적 스탯: 3시간
TTL_SCHEDULE = int(os.getenv("NPB_TTL_SCHEDULE", "600"))      # 일정: 10분
MIN_INTERVAL = float(os.getenv("NPB_MIN_INTERVAL", "0.7"))    # 요청 간 최소 간격(초)
TIMEOUT = 15

CENTRAL, PACIFIC = "c", "p"

# 팀 코드 -> (한글명, 일본어 표기, 리그)
TEAMS: dict[str, tuple[str, str, str]] = {
    "g":  ("요미우리",     "巨人",         CENTRAL),
    "t":  ("한신",         "阪神",         CENTRAL),
    "db": ("요코하마",     "DeNA",         CENTRAL),
    "c":  ("히로시마",     "広島",         CENTRAL),
    "s":  ("야쿠르트",     "ヤクルト",     CENTRAL),
    "d":  ("주니치",       "中日",         CENTRAL),
    "h":  ("소프트뱅크",   "ソフトバンク", PACIFIC),
    "f":  ("니혼햄",       "日本ハム",     PACIFIC),
    "b":  ("오릭스",       "オリックス",   PACIFIC),
    "e":  ("라쿠텐",       "楽天",         PACIFIC),
    "l":  ("세이부",       "西武",         PACIFIC),
    "m":  ("지바롯데",     "ロッテ",       PACIFIC),
}

# 구장 -> 홈 구단 코드. 홈/원정 판별의 "보조" 검증용.
# (npb.jp는 주최구단을 먼저 표기하므로 순서가 1순위. 富山·新潟 같은 중립구장 주최경기가
#  있어서 구장만으로는 판단할 수 없다 → 아래 맵에 없으면 순서를 그대로 신뢰한다.)
STADIUM_HOME: dict[str, str] = {
    "東京ドーム": "g", "甲子園": "t", "横浜": "db", "マツダ": "c",
    "神宮": "s", "バンテリン": "d",
    "みずほPayPay": "h", "エスコン": "f", "京セラD大阪": "b", "ほっと神戸": "b",
    "楽天モバイル": "e", "ベルーナ": "l", "ZOZOマリン": "m",
}

# api-sports / 영문 팀명 -> 팀 코드 (기존 /api/npb/schedule 결과를 코드로 매핑)
_NAME_HINTS: list[tuple[str, str]] = [
    ("yomiuri", "g"), ("giants", "g"), ("巨人", "g"), ("読売", "g"),
    ("hanshin", "t"), ("tigers", "t"), ("阪神", "t"),
    ("denA".lower(), "db"), ("baystars", "db"), ("yokohama", "db"), ("横浜", "db"),
    ("hiroshima", "c"), ("carp", "c"), ("広島", "c"),
    ("yakult", "s"), ("swallows", "s"), ("ヤクルト", "s"),
    ("chunichi", "d"), ("dragons", "d"), ("中日", "d"),
    ("softbank", "h"), ("hawks", "h"), ("ソフトバンク", "h"), ("福岡", "h"),
    ("nippon-ham", "f"), ("nippon ham", "f"), ("fighters", "f"), ("日本ハム", "f"),
    ("orix", "b"), ("buffaloes", "b"), ("オリックス", "b"),
    ("rakuten", "e"), ("eagles", "e"), ("楽天", "e"),
    ("seibu", "l"), ("lions", "l"), ("西武", "l"),
    ("lotte", "m"), ("marines", "m"), ("ロッテ", "m"),
]


# ---------------------------------------------------------------------------
# HTTP + 캐시 (app.py 의 _AF_CACHE 와 같은 인메모리 TTL 방식)
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()
_last_at = 0.0


def fetch(url: str, ttl: int = TTL_SEASON) -> str:
    """npb.jp 페이지 HTML. 인메모리 TTL 캐시 + 최소 요청 간격."""
    global _last_at
    hit = _CACHE.get(url)
    if hit and (time.time() - hit[0] < ttl):
        return hit[1]

    with _lock:
        wait = MIN_INTERVAL - (time.time() - _last_at)
        if wait > 0:
            time.sleep(wait)
        _last_at = time.time()

    resp = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    resp.raise_for_status()
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding or "utf-8"

    # 캐시 폭주 방어(인스턴스당 페이지 수는 많아야 수십 개)
    if len(_CACHE) > 200:
        _CACHE.clear()
    _CACHE[url] = (time.time(), resp.text)
    return resp.text


def _doc(url: str, ttl: int = TTL_SEASON):
    return lxml_html.fromstring(fetch(url, ttl))


# ---------------------------------------------------------------------------
# 파싱 유틸
# ---------------------------------------------------------------------------

_WS = re.compile(r"[\s\u3000\u00a0]+")


def norm(s) -> str:
    """공백/전각공백 제거 + 전각 영숫자 -> 반각."""
    if s is None:
        return ""
    s = _WS.sub("", str(s))
    return "".join(chr(ord(ch) - 0xFEE0) if 0xFF01 <= ord(ch) <= 0xFF5E else ch for ch in s)


def to_float(s):
    if s is None:
        return None
    t = norm(s).replace(",", "")
    if t in ("", "-", "--", "----", "***", "―"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def to_int(s):
    v = to_float(s)
    return int(v) if v is not None else None


def parse_ip(s):
    """
    NPB 이닝 표기 -> 실수 이닝.
    '1277.1' -> 1277+1/3,  '162.2' -> 162+2/3,  '1305' -> 1305.0
    ※ 야구 이닝의 .1/.2 는 소수가 아니라 1/3, 2/3.
      그냥 float() 하면 ERA/WHIP/FIP 가 전부 미세하게 틀어진다.
    """
    if s is None:
        return None
    t = norm(s)
    if t in ("", "-", "--"):
        return None
    m = re.fullmatch(r"(\d+)(?:\.(\d))?", t)
    if not m:
        return to_float(t)
    whole, frac = int(m.group(1)), m.group(2)
    if frac == "1":
        return whole + 1 / 3
    if frac == "2":
        return whole + 2 / 3
    return float(whole)


def _row_cells(tr) -> list[str]:
    return [norm(td.text_content()) for td in tr.xpath("./th|./td")]


def find_table(doc, *keywords):
    """헤더 행에 keywords 가 전부 들어있는 첫 테이블."""
    want = [norm(k) for k in keywords]
    for table in doc.xpath("//table"):
        rows = table.xpath(".//tr")
        if not rows:
            continue
        joined = "".join(_row_cells(rows[0]))
        if all(w in joined for w in want):
            return table
    return None


def parse_rows(table) -> list[dict]:
    """테이블 -> [{헤더명: 값, '_links': [...]}]. 중복 헤더는 '#2' 접미사."""
    rows = table.xpath(".//tr")
    if not rows:
        return []
    headers = _row_cells(rows[0])
    if not headers:
        return []

    seen: dict[str, int] = {}
    cols: list[str] = []
    for h in headers:
        seen[h] = seen.get(h, 0) + 1
        cols.append(h if seen[h] == 1 else f"{h}#{seen[h]}")

    out = []
    for tr in rows[1:]:
        cells = _row_cells(tr)
        if not cells or len(cells) < max(2, len(cols) // 2):
            continue
        if cells == headers:
            continue
        row = {name: (cells[i] if i < len(cells) else None) for i, name in enumerate(cols)}
        row["_links"] = tr.xpath(".//a/@href")
        out.append(row)
    return out


_TEAM_LINK = re.compile(r"/id[bpf]1[^/]*_([a-z]{1,2})\.html")


def team_from_row(row: dict):
    for href in row.get("_links") or []:
        m = _TEAM_LINK.search(href or "")
        if m and m.group(1) in TEAMS:
            return m.group(1)
    return None


def team_from_name(name):
    """일본어/영문/api-sports 팀명 -> 팀 코드."""
    n = norm(name)
    for code, (_, ja, _lg) in TEAMS.items():
        if ja and ja in n:
            return code
    low = str(name or "").lower()
    for hint, code in _NAME_HINTS:
        if hint in low:
            return code
    return None


def _pick(row: dict, *names):
    """헤더 이름 후보 중 먼저 매칭되는 값(정확일치 우선, 부분일치 폴백)."""
    for name in names:
        if name in row:
            return row[name]
    for name in names:
        for k, v in row.items():
            if k != "_links" and name in k:
                return v
    return None


def _url(year: int, page: str) -> str:
    return f"{BASE}/bis/{year}/stats/{page}"


def season_year() -> int:
    """NPB 시즌은 3~11월. 1~2월엔 직전 시즌을 본다."""
    today = date.today()
    return today.year - 1 if today.month < 3 else today.year


# ---------------------------------------------------------------------------
# 팀 단위 스탯
# ---------------------------------------------------------------------------

def get_standings(year: int, league: str) -> dict[str, dict]:
    doc = _doc(_url(year, f"std_{league}.html"))
    table = find_table(doc, "勝率")
    out: dict[str, dict] = {}
    if table is None:
        return out
    for row in parse_rows(table):
        code = team_from_row(row) or team_from_name(_pick(row, "チーム"))
        if not code:
            continue
        out[code] = {
            "games":   to_int(_pick(row, "試合")),
            "wins":    to_int(_pick(row, "勝利", "勝")),
            "losses":  to_int(_pick(row, "敗北", "敗")),
            "draws":   to_int(_pick(row, "引分", "分")),
            "win_rate": to_float(_pick(row, "勝率")),
        }
    return out


def get_team_batting(year: int, league: str) -> dict[str, dict]:
    doc = _doc(_url(year, f"tmb_{league}.html"))
    table = find_table(doc, "打率")
    out: dict[str, dict] = {}
    if table is None:
        return out
    for row in parse_rows(table):
        code = team_from_row(row) or team_from_name(_pick(row, "チーム"))
        if not code:
            continue
        obp, slg = to_float(_pick(row, "出塁率")), to_float(_pick(row, "長打率"))
        out[code] = {
            "avg": to_float(_pick(row, "打率")),
            "obp": obp,
            "slg": slg,
            "ops": round(obp + slg, 4) if (obp is not None and slg is not None) else None,
            "runs": to_int(_pick(row, "得点")),
            "home_runs": to_int(_pick(row, "本塁打")),
            "stolen_bases": to_int(_pick(row, "盗塁")),
        }
    return out


def get_team_pitching(year: int, league: str) -> dict[str, dict]:
    doc = _doc(_url(year, f"tmp_{league}.html"))
    table = find_table(doc, "防御率")
    out: dict[str, dict] = {}
    if table is None:
        return out
    for row in parse_rows(table):
        code = team_from_row(row) or team_from_name(_pick(row, "チーム"))
        if not code:
            continue
        ip = parse_ip(_pick(row, "投球回"))
        h, bb = to_int(_pick(row, "安打")), to_int(_pick(row, "四球"))
        out[code] = {
            "era": to_float(_pick(row, "防御率")),
            "innings": ip,
            "hits_allowed": h,
            "walks_allowed": bb,
            "hbp_allowed": to_int(_pick(row, "死球")),
            "hr_allowed": to_int(_pick(row, "本塁打")),
            "strikeouts_pitched": to_int(_pick(row, "三振")),
            "earned_runs": to_int(_pick(row, "自責点")),
            "whip": round((h + bb) / ip, 3) if (ip and h is not None and bb is not None) else None,
        }
    return out


def get_team_fielding(year: int, league: str) -> dict[str, dict]:
    doc = _doc(_url(year, f"tmf_{league}.html"))
    table = find_table(doc, "失策")
    out: dict[str, dict] = {}
    if table is None:
        return out
    for row in parse_rows(table):
        code = team_from_row(row) or team_from_name(_pick(row, "チーム"))
        if not code:
            continue
        out[code] = {"errors": to_int(_pick(row, "失策"))}
    return out


def get_league_teams(year: int, league: str) -> dict[str, dict]:
    """한 리그 6팀의 통합 스탯."""
    std = get_standings(year, league)
    bat = get_team_batting(year, league)
    pit = get_team_pitching(year, league)
    fld = get_team_fielding(year, league)

    out: dict[str, dict] = {}
    for code, (ko, ja, lg) in TEAMS.items():
        if lg != league:
            continue
        row = {"team": code, "team_name": ko, "team_name_ja": ja, "league": lg}
        for src in (std.get(code), bat.get(code), pit.get(code), fld.get(code)):
            if src:
                row.update({k: v for k, v in src.items() if v is not None})
        out[code] = row
    return out


def get_all_teams(year: int) -> dict[str, dict]:
    out = get_league_teams(year, CENTRAL)
    out.update(get_league_teams(year, PACIFIC))
    return out


# ---------------------------------------------------------------------------
# 개인 투수
# ---------------------------------------------------------------------------

def get_pitchers(year: int, team: str) -> list[dict]:
    """
    팀별 개인 투수 성적.
    NPB 개인 투수표에는 '선발 등판 수' 컬럼이 없어서
    '등판당 평균 이닝 >= 3.0' 으로 선발/불펜을 나눈다. (선발은 보통 5이닝+)

    ※ 등판 수 컬럼명은 '試合'이 아니라 '登板'. '試合'로만 찾으면 전원 None이 되어
      is_starter 가 모두 False 로 떨어지고, 선발진이 빈 그룹이 되어 선발 ERA 가
      팀 ERA 로 폴백해 버린다(= 선발/불펜 분리가 통째로 무의미해짐).
    """
    doc = _doc(_url(year, f"idp1_{team}.html"))
    table = find_table(doc, "防御率")
    out: list[dict] = []
    if table is None:
        return out

    for row in parse_rows(table):
        name = norm(_pick(row, "選手", "選手名"))
        if not name or name in ("計", "合計", "チーム計", "team"):
            continue
        # npb.jp는 좌완 투수 이름 앞에 '*'를 붙인다(예: *髙橋遥人) → 표기에서 분리
        throws = "L" if name.startswith("*") else "R"
        name = name.lstrip("*")
        ip = parse_ip(_pick(row, "投球回"))
        g = to_int(_pick(row, "登板", "試合"))
        h = to_int(_pick(row, "安打"))
        bb = to_int(_pick(row, "四球"))
        ipg = (ip / g) if (ip and g) else None
        out.append({
            "name": name,
            "throws": throws,
            "team": team,
            "era": to_float(_pick(row, "防御率")),
            "games": g,
            "innings": round(ip, 2) if ip else ip,
            "hits": h,
            "walks": bb,
            "hbp": to_int(_pick(row, "死球")),
            "strikeouts": to_int(_pick(row, "三振")),
            "hr": to_int(_pick(row, "本塁打")),
            "earned_runs": to_int(_pick(row, "自責点")),
            "wins": to_int(_pick(row, "勝利", "勝")),
            "losses": to_int(_pick(row, "敗北", "敗")),
            "saves": to_int(_pick(row, "セーブ")),
            "holds": to_int(_pick(row, "ホールド")),
            "whip": round((h + bb) / ip, 3) if (ip and h is not None and bb is not None) else None,
            "ip_per_game": round(ipg, 2) if ipg else None,
            "is_starter": bool(ipg and ipg >= 3.0),
        })
    return out


def get_batters(year: int, team: str) -> list[dict]:
    doc = _doc(_url(year, f"idb1_{team}.html"))
    table = find_table(doc, "打率")
    out: list[dict] = []
    if table is None:
        return out
    for row in parse_rows(table):
        name = norm(_pick(row, "選手", "選手名"))
        if not name or name in ("計", "合計", "チーム計"):
            continue
        obp, slg = to_float(_pick(row, "出塁率")), to_float(_pick(row, "長打率"))
        out.append({
            "name": name, "team": team,
            "avg": to_float(_pick(row, "打率")),
            "games": to_int(_pick(row, "試合")),
            "hits": to_int(_pick(row, "安打")),
            "home_runs": to_int(_pick(row, "本塁打")),
            "rbi": to_int(_pick(row, "打点")),
            "stolen_bases": to_int(_pick(row, "盗塁")),
            "obp": obp, "slg": slg,
            "ops": round(obp + slg, 4) if (obp is not None and slg is not None) else None,
        })
    return out


def find_pitcher(year: int, team: str, name: str):
    """이름 부분일치로 투수 찾기. '村上'만 넣어도 '村上頌樹'가 잡힌다."""
    target = norm(name)
    if not target:
        return None
    cands = [p for p in get_pitchers(year, team) if target in norm(p["name"])]
    if not cands:
        return None
    return max(cands, key=lambda p: p["innings"] or 0)   # 동명이인 방어: 이닝 많은 쪽


# ---------------------------------------------------------------------------
# 파생 지표: FIP, 불펜
# ---------------------------------------------------------------------------

def league_fip_constant(year: int, league: str) -> float:
    """
    리그 FIP 상수 = 리그ERA - 리그 raw FIP.
    MLB 상수(약 3.1)를 그대로 쓰면 NPB는 득점환경이 달라 어긋나므로 매번 역산한다.
    """
    pit = get_team_pitching(year, league)
    ip = sum((v.get("innings") or 0) for v in pit.values())
    if not ip:
        return 3.10
    hr = sum((v.get("hr_allowed") or 0) for v in pit.values())
    bb = sum((v.get("walks_allowed") or 0) for v in pit.values())
    hbp = sum((v.get("hbp_allowed") or 0) for v in pit.values())
    k = sum((v.get("strikeouts_pitched") or 0) for v in pit.values())
    er = sum((v.get("earned_runs") or 0) for v in pit.values())
    return round(er * 9 / ip - (13 * hr + 3 * (bb + hbp) - 2 * k) / ip, 3)


def fip_of(p: dict, constant: float):
    ip = p.get("innings")
    if not ip:
        return None
    return round(
        (13 * (p.get("hr") or 0)
         + 3 * ((p.get("walks") or 0) + (p.get("hbp") or 0))
         - 2 * (p.get("strikeouts") or 0)) / ip + constant, 2
    )


def _aggregate(group: list[dict], constant: float) -> dict:
    """투수 묶음의 합산 ERA/WHIP/FIP/K-BB."""
    ip = sum(p["innings"] or 0 for p in group)
    if not ip:
        return {"era": None, "whip": None, "fip": None, "k_bb": None, "innings": 0.0, "count": 0}
    h = sum(p["hits"] or 0 for p in group)
    bb = sum(p["walks"] or 0 for p in group)
    hbp = sum(p["hbp"] or 0 for p in group)
    k = sum(p["strikeouts"] or 0 for p in group)
    hr = sum(p["hr"] or 0 for p in group)
    # 자책점(自責点)이 개인표에 있으면 그대로 합산. 없는 경우에만 ERA×이닝으로 역산
    # (역산은 반올림된 ERA를 쓰므로 미세 오차가 누적된다)
    er = sum(
        p["earned_runs"] if p.get("earned_runs") is not None
        else (p["era"] or 0) * (p["innings"] or 0) / 9
        for p in group
    )
    return {
        "era": round(er * 9 / ip, 2),
        "whip": round((h + bb) / ip, 3),
        "fip": round((13 * hr + 3 * (bb + hbp) - 2 * k) / ip + constant, 2),
        "k_bb": round((k - bb) * 9 / ip, 2),   # 9이닝당 (탈삼진 - 볼넷)
        "innings": round(ip, 1),
        "count": len(group),
    }


def bullpen_stats(pitchers: list[dict], constant: float) -> dict:
    return _aggregate([p for p in pitchers if not p["is_starter"] and p["innings"]], constant)


def rotation_stats(pitchers: list[dict], constant: float) -> dict:
    return _aggregate([p for p in pitchers if p["is_starter"] and p["innings"]], constant)


# ---------------------------------------------------------------------------
# 경기 일정 / 결과  (소스: /bis/{year}/games/gm{YYYYMMDD}.html)
# ---------------------------------------------------------------------------
#
# 이 페이지는 날짜 하나당 URL 하나이고, 예정 경기와 종료 경기를 모두 담는다.
# ★ 구조는 <table>이 아니라 <div>다. 실제 경기는 아래 컨테이너에 들어있다.
#
#   div.wrap.game_result > div.unit  (하루 6경기, 각 unit 안에 로고 2개)
#     .team_left  / .score_text.score_left   왼쪽(=홈) 팀·점수
#     .round      "21回戦東京ドーム"(종료) 또는 "東京ドーム18:00"(예정)
#     .team_right / .score_text.score_right  오른쪽(=원정) 팀·점수
#
# 주의: 페이지 최상단의 div.score_wrap 은 "요청 날짜와 무관하게" 최신 경기일 스코어를
#       보여주는 사이트 공통 위젯이다. 여기서 경기를 읽으면 어떤 날짜를 요청하든
#       같은 결과가 나온다. 다만 이 위젯에는 '9回裏' 같은 진행 상황이 있어서,
#       날짜 라벨이 요청 날짜와 일치할 때만 '진행중' 판정에 보조로 활용한다.
#
# 팀 식별은 팀명 문자열이 아니라 로고 이미지 파일명(logo_{코드}_s.gif)에서 뽑는다.
# '巨 人'처럼 전각공백이 들어가고 표기도 페이지마다 달라서 이름 매칭보다 훨씬 안정적이다.
# 왼쪽이 주최(홈), 오른쪽이 원정 — 실측 검증 완료(도쿄돔=요미우리, 고시엔=한신 …).

_LOGO = re.compile(r"logo_([a-z]{1,2})_[a-z]\.gif", re.I)
_TIME = re.compile(r"(\d{1,2}:\d{2})")
_ROUND = re.compile(r"\d+回戦")
_STRIP_DATE = re.compile(r"(\d{4})\D{0,4}?(\d{1,2})/(\d{1,2})")


def _norm_date(d) -> str:
    """'2026-09-12' / '20260912' / date 객체 -> '20260912'."""
    if isinstance(d, (date, datetime)):
        return d.strftime("%Y%m%d")
    s = re.sub(r"[^0-9]", "", str(d or ""))
    if len(s) != 8:
        raise ValueError("date는 YYYY-MM-DD 또는 YYYYMMDD 형식이어야 합니다.")
    return s


def _codes_of(el) -> list[str]:
    """요소 안의 로고 이미지에서 팀 코드를 등장 순서대로 추출(중복 제거)."""
    codes: list[str] = []
    for src in el.xpath(".//img/@src"):
        m = _LOGO.search(src or "")
        if m:
            code = m.group(1).lower()
            if code in TEAMS and code not in codes:
                codes.append(code)
    return codes


def _live_states(doc, ymd: str) -> dict[tuple[str, str], dict]:
    """상단 스코어 위젯에서 {(홈,원정): {state, sh, sa}}. 위젯 날짜가 다르면 빈 dict.

    위젯은 요청 날짜와 무관하게 '최신 경기일'을 보여주므로 날짜 라벨을 반드시 대조한다.
    당일 경기는 npb.jp가 상세 유닛에 점수를 채우지 않고 이 위젯에만 반영하므로,
    상태뿐 아니라 점수도 여기서 가져와 병합한다.
    """
    for wrap in doc.xpath('//div[contains(@class,"score_wrap")]'):
        label = ""
        for box in wrap.xpath('./div[contains(@class,"date")]'):
            label = norm(box.text_content())
            break
        m = _STRIP_DATE.search(label)
        if not m:
            continue
        if f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}" != ymd:
            return {}          # 다른 날짜의 위젯 → 사용하지 않음
        out: dict[tuple[str, str], dict] = {}
        for box in wrap.xpath('./div[contains(@class,"score_box")]'):
            codes = _codes_of(box)
            if len(codes) != 2:
                continue
            state, score = "", ""
            for s in box.xpath('.//*[contains(@class,"state")]'):
                state = norm(s.text_content())
                break
            for s in box.xpath('.//*[contains(@class,"score")]'):
                score = norm(s.text_content())
                break
            sm = re.fullmatch(r"(\d+)-(\d+)", score or "")
            out[(codes[0], codes[1])] = {
                "state": state,
                "sh": int(sm.group(1)) if sm else None,
                "sa": int(sm.group(2)) if sm else None,
            }
        return out
    return {}


def _parse_unit(unit, live: dict) -> dict | None:
    """div.unit 하나를 경기 dict로. 경기 유닛이 아니면 None."""
    codes = _codes_of(unit)
    if len(codes) != 2:
        return None
    home, away = codes

    def _cell(cls):
        for el in unit.xpath(f'.//*[contains(@class,"{cls}")]'):
            return norm(el.text_content())
        return ""

    sh, sa = to_int(_cell("score_left")), to_int(_cell("score_right"))
    round_txt = _cell("round")            # "21回戦東京ドーム" | "東京ドーム18:00" | "中止甲子園"

    tm = _TIME.search(round_txt)
    postponed = "中止" in round_txt
    stadium = _ROUND.sub("", _TIME.sub("", round_txt)).replace("中止", "").strip() or None

    # 홈/원정 보조 검증 — 구장이 '오른쪽 팀'의 홈이면 뒤집는다.
    # (중립구장 주최경기는 맵에 없으므로 그대로 통과 → 왼쪽=홈 순서를 신뢰)
    owner = next((v for k, v in STADIUM_HOME.items() if stadium and k in stadium), None)
    if owner == away and owner != home:
        home, away = away, home
        sh, sa = sa, sh

    # 당일 경기는 상세 유닛에 점수가 비어 있으므로 상단 위젯 값으로 채운다
    info = live.get((home, away))
    flipped = False
    if info is None:
        info = live.get((away, home))
        flipped = info is not None
    if info and sh is None and sa is None:
        sh, sa = (info["sa"], info["sh"]) if flipped else (info["sh"], info["sa"])

    # 상태: 취소 > 점수 없음(예정) > 위젯의 '9回裏 / 試合終了' 로 진행/종료 구분
    state = (info or {}).get("state", "")
    if postponed or "中止" in state:
        status = "취소"
    elif sh is None or sa is None:
        status = "예정"
    else:
        status = "진행중" if ("回" in state and "終了" not in state) else "종료"

    return {
        "home_code": home,
        "away_code": away,
        "home": TEAMS[home][0],
        "away": TEAMS[away][0],
        "home_ja": TEAMS[home][1],
        "away_ja": TEAMS[away][1],
        "stadium": stadium,
        "time": tm.group(1) if tm else None,
        "score_home": sh,
        "score_away": sa,
        "status": status,
        "league": "교류전" if TEAMS[home][2] != TEAMS[away][2] else (
            "센트럴리그" if TEAMS[home][2] == CENTRAL else "퍼시픽리그"),
        "country": "Japan",
    }


def get_games(d) -> list[dict]:
    """
    특정 날짜의 NPB 경기 목록. 예정·진행중·종료 모두 포함.
    경기가 없는 날은 페이지가 404 이거나 유닛이 0개 → 빈 리스트.
    """
    ymd = _norm_date(d)
    url = f"{BASE}/bis/{ymd[:4]}/games/gm{ymd}.html"
    try:
        doc = _doc(url, ttl=TTL_SCHEDULE)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []          # 경기 없는 날
        raise

    live = _live_states(doc, ymd)
    games: list[dict] = []
    # 더블헤더(같은 날 같은 카드 2차전)도 별도 유닛이므로 중복 제거하지 않는다
    for unit in doc.xpath('//div[contains(@class,"game_result")]//div[@class="unit"]'):
        g = _parse_unit(unit, live)
        if not g:
            continue
        g["date"] = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
        games.append(g)
    return games


# ---------------------------------------------------------------------------
# pro-analyzer 입력 포맷
# ---------------------------------------------------------------------------

def build_side(year: int, team: str, starter_name: str | None = None) -> dict:
    """
    분석기 야구 입력 한쪽(홈 또는 원정) 페이로드.
    반환 키가 사이트 입력칸과 1:1 대응된다.

      선발투수 : starter_era / starter_whip / starter_fip
      팀 타격  : ops / home_runs / stolen_bases / runs
      불펜     : bullpen_era / bullpen_whip / bullpen_k_bb
      수비·전적 : errors / wins / losses
    """
    ko, ja, league = TEAMS[team]
    ts = get_league_teams(year, league).get(team, {})
    pitchers = get_pitchers(year, team)
    const = league_fip_constant(year, league)

    starter = find_pitcher(year, team, starter_name) if starter_name else None
    if starter:
        s_era, s_whip = starter["era"], starter["whip"]
        s_fip, s_label, s_exact = fip_of(starter, const), starter["name"], True
    else:
        rot = rotation_stats(pitchers, const)
        # 선발진 평균으로 폴백 (KBO에서 선발 미등록 경기에 팀 평균 쓰는 것과 동일)
        s_era = rot["era"] if rot["era"] is not None else ts.get("era")
        s_whip = rot["whip"] if rot["whip"] is not None else ts.get("whip")
        # FIP는 폴백 소스가 없으면 None → 프런트가 ERA로 대체 계산하도록 비워 둔다
        s_fip, s_exact = rot["fip"], False
        s_label = "선발진 평균(미정)" if rot["count"] else "팀 평균(선발 데이터 없음)"

    pen = bullpen_stats(pitchers, const)
    return {
        "team": team,
        "team_name": ko,
        "team_name_ja": ja,
        "league": league,
        "starter_name": s_label,
        "starter_exact": s_exact,
        "starter_era": s_era,
        "starter_whip": s_whip,
        "starter_fip": s_fip,
        "ops": ts.get("ops"),
        "home_runs": ts.get("home_runs"),
        "stolen_bases": ts.get("stolen_bases"),
        "runs": ts.get("runs"),
        "bullpen_era": pen["era"],
        "bullpen_whip": pen["whip"],
        "bullpen_k_bb": pen["k_bb"],
        "errors": ts.get("errors"),
        "wins": ts.get("wins"),
        "losses": ts.get("losses"),
    }


def build_matchup(year: int, home: str, away: str,
                  home_starter: str | None = None,
                  away_starter: str | None = None) -> dict:
    return {
        "year": year,
        "source": "NPB.jp",
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "home": build_side(year, home, home_starter),
        "away": build_side(year, away, away_starter),
        # npb.jp는 구장별 득점 데이터를 제공하지 않음 → 중립값
        "park_factor": 1.0,
    }
