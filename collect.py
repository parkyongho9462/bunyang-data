"""전국 분양·실거래 공개 자료를 모아 릴리스 'data' 에 올린다. (표준 라이브러리만 사용)

- 청약홈: 전국 공고·주택형·경쟁률·특별공급·가점 전체를 매번 새로 받는다.
- 아파트 매매 실거래: 최근 석 달은 매번, 그 전 달은 아직 없는 것만 한 번에 몇 달씩 채운다 (최대 36개월).
- 파일을 먼저 올리고 manifest.json 을 마지막에 바꾼다. 받는 쪽은 manifest 의 sha256 으로 확인한다.
- 받다가 실패하거나 건수가 갑자기 줄면 그 자료는 올리지 않고 어제 것을 그대로 둔다. 그리고 실패로 끝내 메일이 가게 한다.

환경 변수: DATAGO_KEY(인증키), GH_TOKEN·GITHUB_REPOSITORY(올리기). --dry 는 올리지 않고 out 폴더에만 만든다.
"""
import argparse
import gzip
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from region_codes import SIGUNGU

OUT = Path(__file__).resolve().parent / "out"
ODCLOUD = "https://api.odcloud.kr/api"
RTMS = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
HOME = {"notice": "ApplyhomeInfoDetailSvc/v1/getAPTLttotPblancDetail", "mdl": "ApplyhomeInfoDetailSvc/v1/getAPTLttotPblancMdl", "cmpet": "ApplyhomeInfoCmpetRtSvc/v1/getAPTLttotPblancCmpet",
        "sps": "ApplyhomeInfoCmpetRtSvc/v1/getAPTSpsplyReqstStus", "score": "ApplyhomeInfoCmpetRtSvc/v1/getAptLttotPblancScore"}
TRADE_KEYS = ("aptNm", "umdNm", "excluUseAr", "floor", "dealAmount", "dealYear", "dealMonth", "dealDay", "buildYear", "cdealType", "dealingGbn")
KEEP, RECENT = 36, 3
MONTH_MAX, TOTAL_MAX, CALL_MAX = 15 * 60, 140 * 60, 90      # 초: 한 달치, 전체, 요청 하나. 포털이 느린 날 실행 제한(3시간)에 걸려 전부 버리는 일을 막는다
KST = timezone(timedelta(hours=9))
now = lambda: datetime.now(KST).replace(tzinfo=None).isoformat(timespec="seconds")
TAG = "data"


class Failed(Exception):
    pass


class Late(Failed):
    """정해 둔 시간을 넘겼다. 그 달은 건너뛴다."""


class Limit(Failed):
    """하루 조회 한도. 더 부르지 않고 멈춘다."""


def read(res, stop: float) -> bytes:
    """조금씩 끊겨 오는 응답은 소켓 제한 시간에 걸리지 않으므로 전체 시간도 본다."""
    out = []
    while chunk := res.read1(65536):
        out.append(chunk)
        if time.monotonic() > stop:
            raise TimeoutError
    return b"".join(out)


def get(url: str, params: dict, key: str, until: float = float("inf")) -> bytes:
    full = url + "?" + urllib.parse.urlencode({**params, "serviceKey": key})
    why = ""
    for attempt in range(4):
        if time.monotonic() > until:
            raise Late(f"제한 시간 초과{f' ({why})' if why else ''}")
        try:
            with urllib.request.urlopen(urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as res:
                return read(res, min(until, time.monotonic() + CALL_MAX))
        except urllib.error.HTTPError as exc:   # 주소에 인증키가 들어 있으므로 예외 원문은 내보내지 않는다
            why = f"응답 {exc.code}"
            if exc.code == 429:
                raise Limit("하루 조회 한도 초과") from None
            if exc.code in (401, 403):
                raise Failed(f"인증키 또는 활용신청 확인 필요 ({exc.code})") from None
        except OSError as exc:
            why = f"연결 실패 ({type(exc).__name__})"
        time.sleep(2 + attempt * 4)
    raise Failed(why)


def home(path: str, key: str) -> list[dict]:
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
        if len(out) >= total:
            return out
        if not body["data"]:
            raise Failed(f"전체 {total}줄 중 {len(out)}줄만 받음")
        page += 1


def trade(lawd: str, ym: str, key: str, until: float = float("inf")) -> list[list[str]]:
    out, page = [], 1
    while True:
        try:
            root = ET.fromstring(get(RTMS, {"LAWD_CD": lawd, "DEAL_YMD": ym, "pageNo": page, "numOfRows": 1000}, key, until))
        except ET.ParseError:
            raise Failed("응답 형식이 다름") from None
        code = (root.findtext("header/resultCode") or "").strip()
        if code not in ("00", "000"):
            msg = root.findtext(".//returnAuthMsg") or root.findtext("header/resultMsg") or "오류 응답"
            raise (Limit if "LIMITED" in msg.upper() else Failed)(msg)
        items = root.findall("body/items/item")
        out += [[lawd, *((it.findtext(k) or "").strip() for k in TRADE_KEYS)] for it in items]
        if not items or page * 1000 >= int(root.findtext("body/totalCount") or 0):
            return out
        page += 1


def trade_month(ym: str, key: str, until: float = float("inf")) -> list[list[str]]:
    todo, rows, last = [c for c, _, _ in SIGUNGU], [], ""
    for _ in range(3):   # 실패한 시군구만 다시
        def one(code):
            try:
                return trade(code, ym, key, until)
            except Failed as exc:
                return exc
        with ThreadPoolExecutor(4) as pool:
            got = dict(zip(todo, pool.map(one, todo)))
        for g in got.values():
            if isinstance(g, Limit):
                raise g
            if isinstance(g, list):
                rows += g
            else:
                last = str(g)
        todo = [c for c, g in got.items() if not isinstance(g, list)]
        if not todo:
            return sorted(rows)
        if time.monotonic() > until:
            raise Late(f"제한 시간 초과. 시군구 {len(SIGUNGU) - len(todo)}/{len(SIGUNGU)}곳까지 받음, 마지막 사유: {last}")
        print(f"실거래 {ym}: 시군구 {len(todo)}곳 다시 시도 ({last})", flush=True)
        time.sleep(10)
    raise Failed(f"시군구 {len(todo)}곳 실패: {last}")


def pack(name: str, data, rows: int) -> dict:
    raw = gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0)
    (OUT / name).write_bytes(raw)
    return {"file": name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "rows": rows, "at": now()}


def gh(*args, check=True):
    return subprocess.run(["gh", *args, "-R", os.environ["GITHUB_REPOSITORY"]], check=check, capture_output=True, text=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="올리지 않는다")
    ap.add_argument("--fill", type=int, default=8, help="지난 달을 한 번에 몇 달 채울지")
    a = ap.parse_args()
    began = time.monotonic()
    key = urllib.parse.unquote(os.environ.get("DATAGO_KEY", "").strip())
    if not key:
        print("인증키(DATAGO_KEY)가 없습니다.")
        return 2
    OUT.mkdir(exist_ok=True)
    path = OUT / "manifest.json"
    if not a.dry:
        if gh("release", "view", TAG, check=False).returncode:
            gh("release", "create", TAG, "--title", "자료", "--notes", "매일 새벽 자동으로 바뀌는 공개 자료입니다. 출처: 한국부동산원 청약홈, 국토교통부 실거래가 (공공데이터포털)")
        elif "manifest.json" in gh("release", "view", TAG, "--json", "assets").stdout:
            gh("release", "download", TAG, "-p", "manifest.json", "-D", str(OUT), "--clobber")   # 못 받으면 멈춘다. 빈 목록으로 덮어쓰면 안 된다
    man = json.loads(path.read_text("utf-8")) if path.exists() else {"version": 1, "home": {}, "trades": {}}
    bad = []

    def publish(names):
        path.write_text(json.dumps(man, ensure_ascii=False, indent=1), "utf-8")
        if a.dry:
            return
        for group in ([str(OUT / n) for n in names], [str(path)]):
            for attempt in range(3):
                if group and gh("release", "upload", TAG, *group, "--clobber", check=False).returncode == 0:
                    break
                time.sleep(5)
            else:
                if group:
                    raise SystemExit("릴리스에 올리지 못했습니다.")

    new = {}
    try:   # 다섯 가지가 서로 이어지므로 모두 받았을 때만 바꾼다
        for name, p in HOME.items():
            rows = home(p, key)
            old = ((man["home"].get("files") or {}).get(name) or {}).get("rows", 0)
            if len(rows) < max(1, old * 0.9):
                raise Failed(f"{name} 건수가 줄어듦 ({old} → {len(rows)})")
            new[name] = pack(f"{name}.json.gz", rows, len(rows))
            print(f"청약홈 {name}: {len(rows):,}줄 {new[name]['size'] / 1e6:.2f}MB", flush=True)
        man["home"] = {"at": now(), "files": new}
        publish([f["file"] for f in new.values()])
    except Failed as exc:
        bad.append(f"청약홈: {exc}")
        print(bad[-1], flush=True)

    t = datetime.now(KST)
    yms = [f"{y}{m + 1:02d}" for y, m in (divmod(t.year * 12 + t.month - 1 - i, 12) for i in range(KEEP))]
    todo = yms[:RECENT] + [ym for ym in yms[RECENT:] if ym not in man["trades"]][:a.fill]
    late = 0
    for ym in todo:
        t0 = time.monotonic()
        if t0 - began > TOTAL_MAX or late >= 2:      # 두 달 잇따라 늦으면 포털이 느린 날이다. 나머지는 내일 받는다
            bad.append(f"실거래 {ym}부터 받지 못함: {'포털 응답이 느림' if late >= 2 else '전체 시간 초과'}")
            print(bad[-1], flush=True)
            break
        try:
            rows = trade_month(ym, key, min(t0 + MONTH_MAX, began + TOTAL_MAX))
            late = 0
            old = (man["trades"].get(ym) or {}).get("rows", 0)
            if len(rows) < old * 0.9:
                raise Failed(f"건수가 줄어듦 ({old} → {len(rows)})")
            man["trades"][ym] = pack(f"trade_{ym}.json.gz", {"cols": ["lawd", *TRADE_KEYS], "rows": rows}, len(rows))
            publish([f"trade_{ym}.json.gz"])
            print(f"실거래 {ym}: {len(rows):,}건 {man['trades'][ym]['size'] / 1e6:.2f}MB, {time.monotonic() - t0:.0f}초", flush=True)
        except Failed as exc:
            late = late + 1 if isinstance(exc, Late) else 0
            print(f"실거래 {ym}: {exc}", flush=True)
            if isinstance(exc, Limit) and ym not in yms[:RECENT]:
                break   # 지난 달 채우기는 내일 이어서 한다
            bad.append(f"실거래 {ym}: {exc}")
            if isinstance(exc, Limit):
                break
    print("문제 없음" if not bad else "문제: " + " / ".join(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
