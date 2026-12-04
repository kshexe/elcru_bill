"""citywaste.or.kr(RFID 음쓰(음식물쓰레기) 종량기) 조회 - 두 가지 소스를 섞어 쓴다.

1) "나의 수수료 조회"(로그인 필요) - 이미 끝난 달의 확정된 정산금액/배출량/배출건수.
   이번달(진행 중)은 아직 정산 배치가 안 돌아서 전부 0으로 나온다.
2) selectDischargerQuantityQuickMonthNew.do - 로그인조차 필요 없이 RFID 태그ID+동+호수
   만으로 "이번달 1일부터 지금까지"의 배출 건별 내역(건마다 kg)을 실시간으로 준다.
   이미 설치돼 있던 oukene/citywaste HACS 컴포넌트가 바로 이 API만 쓰고 있었다
   (로그인 없이 그 3개 값만 설정에서 입력받는 방식) - 실측 비교로 수치 일치 확인됨.

그래서 이번달은 2)를 써서 실시간 배출량/배출건수를 보여주고, 그 전 달들은 1)의 확정
값을 쓴다. 태그ID는 로그인 응답(membInfo.tagprintcd)에서, 동/호수는 "나의 수수료
조회" 페이지의 "배출원 : ○○아파트 102-1302" 문구에서 그대로 뽑아 쓴다 - 따로 입력받을
필요가 없다.
"""
from __future__ import annotations

import re
from datetime import date

import aiohttp
from bs4 import BeautifulSoup

BASE = "https://www.citywaste.or.kr"
LOGIN_URL = f"{BASE}/actionLoginNew.do"
LOGIN_PAGE_URL = f"{BASE}/ucwmsNew/member/memberLogin.do"
CHARGE_URL = f"{BASE}/portal/status/selectMyEmissionCharge.do"
UNIT_PRICE_URL = f"{BASE}/portal/status/selectStdUnitDetail.do"
QUICK_MONTH_URL = f"{BASE}/portal/status/selectDischargerQuantityQuickMonthNew.do"
QUICK_MONTH_REFERER = f"{BASE}/portal/status/selectSimpleEmissionQuantity.do"

# staiji/citywaste_korea 0.2.0 참고 - 서버가 비정상적인 totalPageCount를 돌려줘도
# 무한히 페이지를 돌지 않도록 하는 상한.
MAX_PAGES = 50

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; SM-S918N) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
    ),
}

_DISCHARGE_ORIGIN_RE = re.compile(r"배출원\s*:\s*.*?(\d+)\s*-\s*(\d+)")
# 정산내역 페이지 제목("2026년 10월 음식물 쓰레기 정산정보")에 서버가 직접 달을
# 라벨링해서 준다 - kocom/GSE/관리비처럼 이 서버 쪽 라벨을 그대로 쓴다(우리가 요청한
# 년월은 그 라벨을 못 찾았을 때만 쓰는 fallback).
_PAGE_MONTH_RE = re.compile(r"(\d{4})년\s*(\d{1,2})월\s*음식물\s*쓰레기")

# 로그인 실패를 뜻하는 코드만 에러로 본다 - "PW"(비밀번호 변경 권고)는 로그인 자체는
# 성공이라 그대로 진행한다.
_LOGIN_ERROR_CODES = {"E", "MEMUSEYN"}


class CitywasteLoginError(Exception):
    """아이디/비밀번호가 틀렸거나 로그인에 실패했을 때."""


def _num(text: str) -> float | int | None:
    text = text.strip().replace(",", "")
    m = re.match(r"^(-?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    raw = m.group(1)
    return float(raw) if "." in raw else int(raw)


def _parse_charge_page(html: str) -> dict | None:
    """정산금액/배출량/배출건수(+동/호수)를 뽑는다. 해당 달 데이터가 없으면 None."""
    soup = BeautifulSoup(html, "html.parser")
    amount_el = soup.select_one("div.total_amount span.num")
    if amount_el is None:
        return None
    result: dict = {"final_amount": _num(amount_el.get_text())}
    for th in soup.find_all("th"):
        label = th.get_text(strip=True)
        td = th.find_next_sibling("td")
        if td is None:
            continue
        value = td.get_text(strip=True)
        if label == "배출량":
            result["discharge_kg"] = _num(value)
        elif label == "배출건수":
            result["discharge_count"] = _num(value)
    origin_match = _DISCHARGE_ORIGIN_RE.search(soup.get_text())
    if origin_match:
        result["dong"], result["ho"] = origin_match.group(1), origin_match.group(2)
    month_match = _PAGE_MONTH_RE.search(soup.get_text())
    if month_match:
        result["page_month"] = f"{int(month_match.group(1)):04d}-{int(month_match.group(2)):02d}"
    return result


def _parse_unit_price(html: str) -> float | int | None:
    """"단가조회" 팝업(selectStdUnitDetail.do) - "1 Kg" 행 바로 옆 칸이 kg당 단가."""
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) == 2 and "kg" in cells[0].get_text(strip=True).lower():
            return _num(cells[1].get_text())
    return None


async def _fetch_unit_price(session: aiohttp.ClientSession) -> float | int | None:
    try:
        async with session.get(UNIT_PRICE_URL, headers={"Referer": CHARGE_URL}) as resp:
            resp.raise_for_status()
            html = await resp.text()
    except aiohttp.ClientError:
        return None
    return _parse_unit_price(html)


async def _login(session: aiohttp.ClientSession, member_id: str, member_pwd: str) -> dict:
    async with session.get(LOGIN_PAGE_URL) as resp:
        resp.raise_for_status()
        await resp.text()
    async with session.post(
        LOGIN_URL,
        data={"userid": member_id, "userpwd": member_pwd},
        headers={"Referer": LOGIN_PAGE_URL, "X-Requested-With": "XMLHttpRequest"},
    ) as resp:
        resp.raise_for_status()
        result = await resp.json(content_type=None)
    if result.get("msgCode") in _LOGIN_ERROR_CODES:
        raise CitywasteLoginError(result.get("msg") or "로그인 실패 - 아이디/비밀번호를 확인하세요")
    return result.get("membInfo") or {}


async def _fetch_current_month_live(
    session: aiohttp.ClientSession, tag_id: str, dong: str, ho: str
) -> dict | None:
    """selectDischargerQuantityQuickMonthNew.do - 로그인 없이도 태그ID+동+호수만으로
    이번달 1일부터 지금까지의 배출 건별 내역(건마다 kg + dttime)을 바로 준다. 이미
    설치돼 있던 oukene/citywaste 컴포넌트가 쓰던 바로 그 API(실측으로 수치 일치
    확인됨) - 정산 배치가 아직 안 돈 이번달의 실시간 배출량/배출건수/최근배출량을
    보여주는 용도.

    한 페이지가 10건이라 배출이 그보다 많은 달엔 여러 페이지로 나뉜다 - staiji/
    citywaste_korea(github) 참고해서 totalPageCount만큼 다 돌며 합산한다(단, 서버가
    비정상 값을 주는 경우에 대비해 MAX_PAGES로 상한을 둔다 - 같은 참고 레포의 0.2.0
    에서 가져온 방어). 각 건의 "dttime"("YYYY-MM-DD HH:MM:SS")을 문자열 그대로
    비교해서 제일 최근 건의 kg을 같이 뽑는다 - 페이지 1의 첫 건이 보통 최신이지만,
    순서를 보장받지 않고 직접 최댓값을 찾는다."""
    today = date.today()
    params = {
        "tagprintcd": tag_id,
        "aptdong": dong,
        "apthono": ho,
        "startchdate": today.strftime("%Y%m01"),
        "endchdate": today.strftime("%Y%m%d"),
    }
    total_kg = 0.0
    total_count = 0
    last_dttime: str | None = None
    # 이번 달 배출 건이 아예 없으면(월초) total_count도 0으로 내려오니, 최근배출량도
    # None("알 수 없음")이 아니라 0으로 맞춘다 - 조회 자체는 성공했고(live_ok=True)
    # 그 결과가 "0건/0kg"이라는 뜻이라, 조회 실패와 구분되는 진짜 0이다. 0.0(float)으로
    # 써야 한다 - sensor.py가 native_value를 그대로 띄우기만 해서(suggested_display_
    # precision 없음), int 0을 넣으면 "0"으로, float 0.0을 넣으면 "0.0"으로 그대로
    # 찍힌다. discharge_kg(총 배출량)는 total_kg이 처음부터 float(0.0)이라 round()
    # 결과도 항상 float인데, 여긴 안 맞춰주면 둘이 서로 다른 정밀도로 보인다.
    last_discharge_kg: float = 0.0
    page = 1
    total_pages = 1
    try:
        while page <= total_pages:
            async with session.get(
                QUICK_MONTH_URL,
                params={**params, "pageIndex": page},
                headers={"Referer": QUICK_MONTH_REFERER},
            ) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
            if page == 1:
                total_count = data.get("totalCnt", 0)
                total_pages = min((data.get("paginationInfo") or {}).get("totalPageCount", 1), MAX_PAGES)
            for item in data.get("list") or []:
                qty = item.get("qtyvalue", 0)
                total_kg += qty
                dttime = item.get("dttime")
                if dttime and (last_dttime is None or dttime > last_dttime):
                    last_dttime = dttime
                    # round(float(...), 2): API가 qtyvalue를 정수로 줄 때도(예: 2)
                    # discharge_kg와 같은 float/정밀도로 맞춘다.
                    last_discharge_kg = round(float(qty), 2)
            page += 1
    except (aiohttp.ClientError, ValueError):
        return None
    return {
        "discharge_kg": round(total_kg, 2),
        "discharge_count": total_count,
        "last_discharge_kg": last_discharge_kg,
    }


def _month_back(base: date, months_back: int) -> tuple[int, int]:
    total = base.year * 12 + (base.month - 1) - months_back
    year, month = divmod(total, 12)
    return year, month + 1


async def fetch_citywaste_live(tag_id: str, dong: str, ho: str) -> dict | None:
    """로그인 없이 되는 실시간 조회 API만 따로 호출한다 - fetch_citywaste_history의
    로그인+정산내역 페이지 조회(월 1회만 도는 무거운 쪽)와 분리해서, 이번 달 배출량/
    배출건수만 더 자주(기본 1800초) 가볍게 갱신하고 싶을 때 쓴다."""
    async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as session:
        return await _fetch_current_month_live(session, tag_id, dong, ho)


async def fetch_citywaste_history(
    member_id: str, member_pwd: str, months_back: int = 1
) -> tuple[list[dict], float | int | None, str | None, str | None, str | None]:
    """로그인 후 과거 `months_back`개월치(이번 달은 제외, 이미 끝난 달만) 음쓰
    정산내역을 달마다 따로 조회한다. 그 달 데이터가 아직 없으면 조용히 건너뛴다.

    이번 달은 정산 배치가 아직 안 돌아서 "나의 수수료 조회"가 어차피 0만 줘서, 그
    페이지를 따로 긁지 않고 실시간 조회 API(로그인 때 받은 태그ID + 과거 달 페이지
    에서 뽑은 동/호수)만으로 채운다 - 조회마다 "이번 달 0원" 페이지 요청을 하나 아낀다.

    kg당 단가는 달마다 달라지지 않으니(요금은 "단가조회" 팝업 기준 고정값) 한 번만
    같이 조회해서 별도로 돌려준다. 태그ID/동/호수도 같이 돌려줘서, 호출한 쪽이
    fetch_citywaste_live로 더 자주 실시간 조회만 따로 돌릴 때 재로그인 없이 그대로
    쓸 수 있게 한다."""
    rows: list[dict] = []
    today = date.today()
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True), headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)
    ) as session:
        memb_info = await _login(session, member_id, member_pwd)
        tag_id = memb_info.get("tagprintcd")
        unit_price = await _fetch_unit_price(session)

        dong = ho = None
        for offset in range(1, months_back + 1):
            year, month = _month_back(today, offset)
            async with session.post(
                CHARGE_URL,
                data={"searchYYYY": str(year), "searchMM": f"{month:02d}"},
                headers={"Referer": CHARGE_URL},
            ) as resp:
                resp.raise_for_status()
                html = await resp.text()
            parsed = _parse_charge_page(html)
            if parsed is None:
                continue
            page_month = parsed.pop("page_month", None)
            parsed["month"] = page_month or f"{year:04d}-{month:02d}"
            if dong is None and parsed.get("dong") and parsed.get("ho"):
                dong, ho = parsed["dong"], parsed["ho"]
            rows.append(parsed)

        # pending=True: final_amount은 아직 정산 전이라는 뜻의 자리채우기 0 - 실제
        # 정산되기 전까지는 이 0이 sensor.py의 헤드라인 값을 덮어쓰면 안 된다.
        #
        # live_ok=False(기본값): 배출량/배출건수/최근배출량은 바로 아래 실시간 API
        # 호출이 실패하면 이 행에 그 키들 자체가 안 생긴다 - 네트워크 오류로 이번
        # 조회만 실패한 건데 그걸 "0건/0kg"으로 착각해 헤드라인을 덮어쓰면 안 되니,
        # live_ok를 같이 넘겨서 sensor.py가 그 경우에만 기존 값을 보존하게 한다.
        current_row: dict = {
            "month": f"{today.year:04d}-{today.month:02d}",
            "final_amount": 0,
            "pending": True,
            "live_ok": False,
        }
        if tag_id and dong and ho:
            live = await _fetch_current_month_live(session, tag_id, dong, ho)
            if live is not None:
                current_row.update(live)
                current_row["live_ok"] = True
        rows.append(current_row)
    return rows, unit_price, tag_id, dong, ho
