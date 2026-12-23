"""시험 수집: 공개 자료를 모아 파일로 만들고 크기를 잰다. (표준 라이브러리만 사용)

  py -3.14 collect/collect.py            인증키는 환경 변수 DATAGO_KEY 에서 읽는다
  py -3.14 collect/collect.py --app-key  분양데스크에 저장해 둔 인증키를 읽기 전용으로 꺼내 쓴다 (그 밖의 자료는 읽지 않는다)

청약홈은 전체를, 실거래는 전국 시군구의 표본 달만 받아 1년 치를 어림한다. 결과는 collect/out 에 둔다.
인증키는 화면과 파일에 남기지 않는다.
"""
import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
sys.path.insert(0, str(HERE.parent / "backend" / "app"))
from region_codes import SIGUNGU  # noqa: E402

ODCLOUD = "https://api.odcloud.kr/api"
RTMS = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
HOME = [("notice", "분양 공고", "ApplyhomeInfoDetailSvc/v1/getAPTLttotPblancDetail"),
        ("mdl", "주택형·분양가", "ApplyhomeInfoDetailSvc/v1/getAPTLttotPblancMdl"),
        ("cmpet", "청약 경쟁률", "ApplyhomeInfoCmpetRtSvc/v1/getAPTLttotPblancCmpet"),
        ("sps", "특별공급 신청", "ApplyhomeInfoCmpetRtSvc/v1/getAPTSpsplyReqstStus"),
        ("score", "당첨 가점", "ApplyhomeInfoCmpetRtSvc/v1/getAptLttotPblancScore")]
TRADE_KEYS = ("aptNm", "umdNm", "excluUseAr", "floor", "dealAmount", "dealYear", "dealMonth", "dealDay", "buildYear", "cdealType", "dealingGbn")
calls = 0


class Failed(Exception):
    pass


def app_key() -> str:
    import base64
    import ctypes
    import sqlite3
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("n", wintypes.DWORD), ("p", ctypes.POINTER(ctypes.c_char))]

    path = Path(os.environ["LOCALAPPDATA"]) / "분양데스크" / "desk.db"
    if not path.exists():
        return ""
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        row = con.execute("select value from settings where key='datago_key'").fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        return ""
    raw = base64.b64decode(row[0])
    src, out = Blob(len(raw), ctypes.cast(ctypes.create_string_buffer(raw, len(raw)), ctypes.POINTER(ctypes.c_char))), Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        return ""
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    try:
        return ctypes.string_at(out.p, out.n).decode()
    finally:
        free(ctypes.cast(out.p, ctypes.c_void_p))


def get(url: str, params: dict, key: str) -> bytes:
    global calls
    full = url + "?" + urllib.parse.urlencode({**params, "serviceKey": key})
    why = ""
    for attempt in range(3):
        calls += 1
        try:
            with urllib.request.urlopen(urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as res:
                return res.read()
        except urllib.error.HTTPError as exc:   # 주소에 인증키가 들어 있으므로 예외 원문은 내보내지 않는다
            why = f"응답 {exc.code}"
            if exc.code in (401, 403, 429):
                break
        except OSError as exc:
            why = f"연결 실패 ({type(exc).__name__})"
        time.sleep(1 + attempt * 2)
    raise Failed({"응답 401": "인증키가 맞지 않거나 활용신청이 안 됨 (401)", "응답 403": "활용신청이 안 됨 (403)", "응답 429": "하루 조회 한도 초과 (429)"}.get(why, why))


def home(path: str, key: str) -> tuple[list[dict], int]:
    out, page = [], 1
    while True:
        try:
            body = json.loads(get(f"{ODCLOUD}/{path}", {"page": page, "perPage": 1000}, key))
        except ValueError:
            raise Failed("응답 형식이 다름") from None
        if "data" not in body:
            raise Failed(str(body.get("msg") or "응답 형식이 다름"))
        out += body["data"]
        total = int(body.get("totalCount") or 0)
        if not body["data"] or len(out) >= total:
            return out, total
        page += 1


def trade(lawd: str, ym: str, key: str) -> list[list[str]]:
    out, page = [], 1
    while True:
        try:
            root = ET.fromstring(get(RTMS, {"LAWD_CD": lawd, "DEAL_YMD": ym, "pageNo": page, "numOfRows": 1000}, key))
        except ET.ParseError:
            raise Failed("응답 형식이 다름") from None
        code = (root.findtext("header/resultCode") or "").strip()
        if code not in ("00", "000"):
            raise Failed(root.findtext(".//returnAuthMsg") or root.findtext("header/resultMsg") or "오류 응답")
        items = root.findall("body/items/item")
        out += [[lawd, *((it.findtext(k) or "").strip() for k in TRADE_KEYS)] for it in items]
        if not items or page * 1000 >= int(root.findtext("body/totalCount") or 0):
            return out
        page += 1


def save(name: str, data) -> tuple[int, int]:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    packed = gzip.compress(raw, 9)
    (OUT / f"{name}.json.gz").write_bytes(packed)
    return len(raw), len(packed)


mb = lambda n: f"{n / 1024 / 1024:.2f}MB"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-key", action="store_true")
    ap.add_argument("--skip-trade", action="store_true")
    a = ap.parse_args()
    key = os.environ.get("DATAGO_KEY", "").strip() or (app_key() if a.app_key else "")
    if not key:
        print("인증키가 없습니다. DATAGO_KEY 를 넣거나 --app-key 로 실행하세요.")
        return 2
    if "%" in key:
        key = urllib.parse.unquote(key)
    OUT.mkdir(exist_ok=True)
    began, bad, home_total = time.time(), 0, 0
    print("[청약홈 전체]", flush=True)
    for name, label, path in HOME:
        try:
            rows, total = home(path, key)
        except Failed as exc:
            print(f"  {label}: 실패 - {exc}", flush=True)
            bad += 1
            continue
        raw, packed = save(name, rows)
        home_total += packed
        short = "" if len(rows) >= total else f"  (전체 {total:,}줄 중 일부만 받음)"
        bad += bool(short)
        print(f"  {label}: {len(rows):,}줄, 원본 {mb(raw)}, 압축 {mb(packed)}{short}", flush=True)
    print(f"  합계 압축 {mb(home_total)}", flush=True)
    if not a.skip_trade:
        today = date.today()
        yms = []
        for back in (3, 7, 11):   # 신고가 끝난 달을 계절별로 고르게
            y, m = divmod(today.year * 12 + today.month - 1 - back, 12)
            yms.append(f"{y}{m + 1:02d}")
        print(f"[아파트 매매 실거래: 전국 {len(SIGUNGU)}개 시군구, 표본 {', '.join(yms)}]", flush=True)
        try:   # 한 건 먼저: 안 되는 키로 수백 번 부르지 않는다
            trade(SIGUNGU[0][0], yms[0], key)
        except Failed as exc:
            print(f"  실패 - {exc}")
            bad, yms = bad + 1, []
        sizes = []
        for ym in yms:
            def one(code):
                try:
                    return trade(code, ym, key)
                except Failed as exc:
                    return str(exc)
            with ThreadPoolExecutor(4) as pool:
                got = list(pool.map(one, [c for c, _, _ in SIGUNGU]))
            errs = [g for g in got if isinstance(g, str)]
            rows = [r for g in got if isinstance(g, list) for r in g]
            raw, packed = save(f"trade_{ym}", {"cols": ["lawd", *TRADE_KEYS], "rows": rows})
            print(f"  {ym}: {len(rows):,}건, 원본 {mb(raw)}, 압축 {mb(packed)}" + (f"  (시군구 {len(errs)}곳 실패: {errs[0]})" if errs else ""), flush=True)
            bad += bool(errs)
            if not errs:
                sizes.append(packed)
        if sizes:
            print(f"  1년 치 어림 {mb(sum(sizes) / len(sizes) * 12)} (빠짐없이 받은 {len(sizes)}개 달 평균 × 12)")
    print(f"조회 {calls:,}번, {time.time() - began:.0f}초" + (f", 문제 {bad}건" if bad else ", 문제 없음"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
