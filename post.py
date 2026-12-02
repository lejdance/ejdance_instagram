#!/usr/bin/env python3
"""
임은주무용학원 인스타그램 자동 업로드 프로그램

하는 일
  1. posts.csv 에서 '예약시간'이 지난 게시물을 찾아요.
  2. 아직 안 올린 게시물이면 인스타그램 API로 올려요.
  3. 올린 기록을 posted.json 에 남겨서 같은 글이 두 번 올라가지 않게 해요.

사용법
  python post.py            예약 시간이 된 게시물 올리기
  python post.py --check    posts.csv 에 실수가 없는지 검사만 하기 (토큰 필요 없음)
  python post.py --whoami   토큰이 어떤 인스타 계정에 연결됐는지 확인하기
  python post.py --refresh  토큰 사용 기간 연장하기 (새 토큰은 new_token.txt 에 저장)
  DRY_RUN=1 python post.py  실제로 올리지 않고 무엇을 올릴지 보여 주기만 하기
"""
import csv
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

# ───────────── 설정 ─────────────
KST = timezone(timedelta(hours=9))                   # 한국 시간
ROOT = Path(__file__).resolve().parent
POSTS_CSV = ROOT / "posts.csv"                       # 예약표
POSTED_JSON = ROOT / "posted.json"                   # 올린 기록
PHOTOS_DIR = ROOT / "photos"                         # 사진 폴더

API_VERSION = os.environ.get("IG_API_VERSION", "v26.0")
TOKEN = os.environ.get("IG_TOKEN", "").strip()       # 비밀 열쇠 (코드에 직접 쓰지 않아요)
# 열쇠 종류 자동 구분: IG… = 인스타 로그인 방식 / EAA… = 페이스북(통합) 로그인 방식
FB_TOKEN = TOKEN.startswith("EAA")
API = f"https://graph.facebook.com/{API_VERSION}" if FB_TOKEN else f"https://graph.instagram.com/{API_VERSION}"
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
MAX_LATE = timedelta(hours=int(os.environ.get("MAX_LATE_HOURS", "24")))  # 이보다 늦으면 안 올려요
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "5"))                    # 한 번에 최대 몇 개

CAPTION_MAX = 2200     # 인스타 문구 최대 글자 수
HASHTAG_MAX = 30       # 해시태그 최대 개수
PHOTO_MAX = 10         # 슬라이드 최대 장수
PHOTO_MB_MAX = 8       # 사진 1장 최대 용량(MB)


class ApiError(Exception):
    pass


# ───────────── 예약표 읽기 ─────────────
@dataclass
class Post:
    line: int          # posts.csv 의 몇 번째 줄인지 (오류 안내용)
    num: str           # 번호
    when_text: str     # 예약시간 (글자)
    photos_text: str   # 사진
    caption: str       # 문구
    when: datetime = None
    photos: list = None


def read_posts():
    if not POSTS_CSV.exists():
        sys.exit("❌ posts.csv 파일이 없어요.")
    raw = POSTS_CSV.read_bytes()
    for enc in ("utf-8-sig", "cp949"):  # 엑셀에서 저장하면 cp949 일 때가 있어요
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        sys.exit("❌ posts.csv 글자를 읽을 수 없어요. 'CSV UTF-8' 형식으로 다시 저장해 주세요.")

    reader = csv.DictReader(io.StringIO(text))
    headers = [(h or "").strip() for h in (reader.fieldnames or [])]
    need = ["번호", "예약시간", "사진", "문구"]
    missing = [h for h in need if h not in headers]
    if missing:
        sys.exit(f"❌ posts.csv 첫 줄에 {', '.join(missing)} 칸이 없어요. 첫 줄은 꼭 '번호,예약시간,사진,문구' 여야 해요.")

    posts = []
    for line, row in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
        num = row.get("번호", "")
        if not num or num.startswith("#"):   # 비어 있거나 # 으로 시작하면 예시/메모 → 건너뛰기
            continue
        caption = row.get("문구", "").replace("\\n", "\n")
        posts.append(Post(line, num, row.get("예약시간", ""), row.get("사진", ""), caption))
    return posts


def parse_time(text):
    t = re.sub(r"[./]", "-", text.strip())
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(t, fmt).replace(tzinfo=KST)
        except ValueError:
            pass
    return None


def check_posts(posts):
    """실수를 찾아서 오류 목록을 돌려줘요. 빈 목록이면 통과!"""
    errors = []
    seen = set()
    try:
        from PIL import Image
    except ImportError:
        Image = None

    for p in posts:
        where = f"번호 {p.num} 게시물"
        if p.num in seen:
            errors.append(f"{where}: 번호가 다른 줄과 겹쳐요. 번호는 모두 달라야 해요.")
        seen.add(p.num)

        p.when = parse_time(p.when_text)
        if not p.when:
            errors.append(f"{where}: 예약시간 '{p.when_text}' 을 읽을 수 없어요. 예) 2026-12-24 19:00")

        p.photos = [s.strip() for s in p.photos_text.split("|") if s.strip()]
        if not p.photos:
            errors.append(f"{where}: 사진 칸이 비어 있어요.")
        if len(p.photos) > PHOTO_MAX:
            errors.append(f"{where}: 사진은 한 게시물에 {PHOTO_MAX}장까지만 돼요.")
        for name in p.photos:
            if name.startswith("http"):
                continue
            f = PHOTOS_DIR / name
            if not f.exists():
                errors.append(f"{where}: photos 폴더에 '{name}' 사진이 없어요. (파일 이름, 대소문자 확인!)")
                continue
            if f.suffix.lower() not in (".jpg", ".jpeg"):
                errors.append(f"{where}: '{name}' 은 JPG 사진이 아니에요. 인스타 API는 JPG만 받아요.")
            if f.stat().st_size > PHOTO_MB_MAX * 1024 * 1024:
                errors.append(f"{where}: '{name}' 이 {PHOTO_MB_MAX}MB보다 커요. 사진 크기를 줄여 주세요.")
            if Image:
                try:
                    with Image.open(f) as im:
                        ratio = im.width / im.height
                    if not (0.8 - 0.01 <= ratio <= 1.91 + 0.01):
                        errors.append(f"{where}: '{name}' 가로세로 비율이 인스타 허용 범위(4:5 ~ 1.91:1)를 벗어나요. 정사각형이나 4:5로 잘라 주세요.")
                except Exception:
                    errors.append(f"{where}: '{name}' 을 사진으로 열 수 없어요.")

        if not p.caption:
            errors.append(f"{where}: 문구가 비어 있어요.")
        if len(p.caption) > CAPTION_MAX:
            errors.append(f"{where}: 문구가 {CAPTION_MAX}자를 넘어요. ({len(p.caption)}자)")
        tags = re.findall(r"#\w+", p.caption)
        if len(tags) > HASHTAG_MAX:
            errors.append(f"{where}: 해시태그가 {HASHTAG_MAX}개를 넘어요. ({len(tags)}개)")
    return errors


def image_base_url():
    base = os.environ.get("IMAGE_BASE_URL", "").strip()
    if base:
        return base.rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY")          # GitHub에서 실행되면 자동으로 채워져요
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    if repo:
        return f"https://raw.githubusercontent.com/{repo}/{branch}/photos/"
    return None


def photo_urls(p):
    base = image_base_url()
    urls = []
    for name in p.photos:
        if name.startswith("http"):
            urls.append(name)
        elif base:
            urls.append(base + quote(name))
        else:
            raise ApiError("사진 주소를 만들 수 없어요. GitHub에서 실행하거나 IMAGE_BASE_URL 을 정해 주세요.")
    return urls


# ───────────── 인스타그램 API ─────────────
def call(method, path, **params):
    if not TOKEN:
        raise ApiError("IG_TOKEN 이 없어요. GitHub Secrets 에 IG_TOKEN 을 등록했는지 확인해 주세요.")
    params["access_token"] = TOKEN
    url = path if path.startswith("http") else f"{API}/{path}"
    if method == "POST":
        r = requests.post(url, data=params, timeout=60)
    else:
        r = requests.get(url, params=params, timeout=60)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400 or "error" in body:
        err = body.get("error", {}) if isinstance(body, dict) else {}
        msg = err.get("message") or r.text[:300]
        raise ApiError(f"{msg} (오류 코드 {err.get('code', r.status_code)})")
    return body


_ig_id = None


def ig_id():
    """올릴 계정 번호. IG_USER_ID 가 없으면 토큰으로 알아내요."""
    global _ig_id
    if _ig_id:
        return _ig_id
    _ig_id = os.environ.get("IG_USER_ID", "").strip()
    if _ig_id:
        return _ig_id
    if FB_TOKEN:
        accounts = fb_ig_accounts()
        if not accounts:
            raise ApiError("이 열쇠로 연결된 인스타 계정을 찾지 못했어요. 토큰을 만들 때 학원 인스타(와 연결된 페이스북 페이지)를 골랐는지, "
                           "instagram_basic·instagram_content_publish·pages_show_list 권한을 넣었는지 확인해 주세요.")
        if len(accounts) > 1:
            names = ", ".join(f"@{a['username']}({a['id']})" for a in accounts)
            raise ApiError(f"인스타 계정이 여러 개 연결돼 있어요: {names}. 올릴 계정 번호를 Secrets 의 IG_USER_ID 에 넣어 주세요.")
        _ig_id = accounts[0]["id"]
    else:
        me = call("GET", "me", fields="user_id,username")
        _ig_id = str(me.get("user_id") or me.get("id"))
    return _ig_id


def fb_ig_accounts():
    """페이스북 방식 열쇠로 연결된 인스타 비즈니스 계정 목록을 찾아요."""
    found = []
    # 방법 1: 페이스북 페이지에 연결된 인스타 찾기 (pages_show_list 권한이 있을 때)
    try:
        data = call("GET", "me/accounts", fields="name,instagram_business_account{id,username}", limit="100")
        for page in data.get("data", []):
            ig = page.get("instagram_business_account")
            if ig and ig.get("id") not in [a["id"] for a in found]:
                found.append({"id": ig["id"], "username": ig.get("username", "?"), "page": page.get("name", "")})
    except ApiError:
        pass
    if found:
        return found
    # 방법 2: 열쇠를 만들 때 허락한 인스타 계정 번호를 열쇠 정보에서 직접 읽기
    info = call("GET", "debug_token", input_token=TOKEN).get("data", {})
    ids = []
    for g in info.get("granular_scopes", []):
        if g.get("scope", "").startswith("instagram"):
            for t in g.get("target_ids", []) or []:
                if t not in ids:
                    ids.append(t)
    for t in ids:
        try:
            ig = call("GET", t, fields="id,username")
        except ApiError:
            continue
        if ig.get("username"):
            found.append({"id": str(ig.get("id", t)), "username": ig["username"], "page": "-"})
    return found


def wait_ready(container_id):
    """인스타가 사진을 다 가져갈 때까지 기다려요."""
    for _ in range(40):
        status = call("GET", container_id, fields="status_code").get("status_code")
        if status in (None, "FINISHED"):
            return
        if status in ("ERROR", "EXPIRED"):
            raise ApiError(f"인스타가 사진을 처리하지 못했어요 (상태: {status}). 사진 주소가 열리는지 확인해 주세요.")
        time.sleep(3)
    raise ApiError("사진 처리가 너무 오래 걸려요. 다음 실행 때 다시 시도할게요.")


def publish(p):
    urls = photo_urls(p)
    uid = ig_id()
    if len(urls) == 1:
        # ① 상자(컨테이너) 만들기: 사진 1장 + 문구
        box = call("POST", f"{uid}/media", image_url=urls[0], caption=p.caption)["id"]
    else:
        # ① 슬라이드: 사진마다 작은 상자 → 큰 상자 하나로 묶기
        kids = [call("POST", f"{uid}/media", image_url=u, is_carousel_item="true")["id"] for u in urls]
        for k in kids:
            wait_ready(k)
        box = call("POST", f"{uid}/media", media_type="CAROUSEL",
                   children=",".join(kids), caption=p.caption)["id"]
    wait_ready(box)
    # ② 상자를 실제로 게시하기
    media_id = call("POST", f"{uid}/media_publish", creation_id=box)["id"]
    try:
        link = call("GET", media_id, fields="permalink").get("permalink", "")
    except ApiError:
        link = ""
    return media_id, link


# ───────────── 기록 ─────────────
def load_posted():
    if POSTED_JSON.exists():
        return json.loads(POSTED_JSON.read_text(encoding="utf-8") or "{}")
    return {}


def save_posted(data):
    POSTED_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ───────────── 명령 ─────────────
def cmd_check():
    posts = read_posts()
    errors = check_posts(posts)
    if errors:
        print("❌ 고쳐야 할 곳이 있어요:")
        for e in errors:
            print("  -", e)
        return 1
    posted = load_posted()
    print(f"✅ 문제 없어요! 예약된 게시물 {len(posts)}개")
    for p in sorted(posts, key=lambda x: x.when):
        mark = "올림 ✔" if p.num in posted else "대기 ⏳"
        first = p.caption.splitlines()[0][:30]
        print(f"  [{mark}] 번호 {p.num} | {p.when:%Y-%m-%d %H:%M} | 사진 {len(p.photos)}장 | {first}")
    return 0


def token_shape():
    """열쇠 전체는 숨기고, 모양만 알려 줘요 (문제 찾기용)."""
    raw = os.environ.get("IG_TOKEN", "")
    print("🔍 열쇠 모양 점검")
    print(f"  앞 3글자: {raw.strip()[:3]!r} | 길이: {len(raw.strip())}자")
    if raw != raw.strip():
        print("  ℹ️ 앞이나 뒤에 띄어쓰기/빈 줄이 있었어요 (자동으로 지웠어요)")
    inner = raw.strip()
    if any(c.isspace() for c in inner):
        print("  ❌ 열쇠 중간에 띄어쓰기나 줄바꿈이 있어요! 다시 복사해서 붙여 넣어 주세요.")
    if any(not c.isascii() for c in inner):
        print("  ❌ 열쇠 안에 한글이나 특수 문자가 섞여 있어요! 열쇠만 정확히 복사해 주세요.")
    if inner[:3] not in ("EAA", "IGA", "IGQ"):
        print("  ❌ 열쇠는 보통 'EAA' 나 'IGA' 로 시작해요. 다른 글자를 복사한 것 같아요.")
    elif len(inner) < 100:
        print("  ❌ 열쇠가 너무 짧아요. 보통 150~300자예요. 일부만 복사됐거나 다른 글자일 수 있어요.")
    else:
        print("  ✅ 모양은 정상이에요.")


def token_days_left():
    """열쇠가 며칠 남았는지 알려 줘요. (페이스북 방식 열쇠만 확인 가능, 모르면 None)"""
    if not FB_TOKEN:
        return None
    try:
        d = call("GET", "debug_token", input_token=TOKEN).get("data", {})
    except ApiError:
        return None
    exp = d.get("expires_at") or 0
    if not exp:            # 0 이면 만료 없음
        return None
    return (datetime.fromtimestamp(exp, KST) - datetime.now(KST)).days


def cmd_whoami():
    token_shape()
    if FB_TOKEN:
        me = call("GET", "me", fields="name")
        print(f"✅ 토큰이 잘 연결됐어요! (페이스북 방식, 로그인한 사람: {me.get('name')})")
        accounts = fb_ig_accounts()
        if not accounts:
            print("  ⚠️ 그런데 연결된 인스타 계정이 안 보여요. 토큰을 만들 때 학원 인스타/페이지를 골랐는지, 권한을 다 넣었는지 확인해 주세요.")
            return 1
        for a in accounts:
            print(f"  인스타 계정: @{a['username']}  (계정 번호: {a['id']}, 연결된 페이지: {a['page']})")
        days = token_days_left()
        if days is not None:
            print(f"  ⏳ 열쇠 남은 기간: 약 {days}일")
            if days < 30:
                print("  ⚠️ 열쇠가 곧 끝나요. 설명서 9단계대로 새 열쇠로 바꿔 주세요.")
        return 0
    me = call("GET", "me", fields="user_id,username,account_type")
    print("✅ 토큰이 잘 연결됐어요!")
    print(f"  계정 이름: @{me.get('username')}")
    print(f"  계정 종류: {me.get('account_type')}")
    print(f"  계정 번호(IG_USER_ID): {me.get('user_id') or me.get('id')}")
    return 0


def cmd_refresh():
    if FB_TOKEN:
        app_id = os.environ.get("META_APP_ID", "").strip()
        secret = os.environ.get("META_APP_SECRET", "").strip()
        if not (app_id and secret):
            raise ApiError("페이스북 방식 열쇠를 연장하려면 Secrets 에 META_APP_ID 와 META_APP_SECRET 이 필요해요.")
        r = requests.get(f"https://graph.facebook.com/{API_VERSION}/oauth/access_token", params={
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": secret, "fb_exchange_token": TOKEN}, timeout=60).json()
        if "access_token" not in r:
            raise ApiError(f"연장 실패: {r.get('error', {}).get('message', r)}")
        (ROOT / "new_token.txt").write_text(r["access_token"], encoding="utf-8")
        days = int(r.get("expires_in", 0)) // 86400
        print(f"✅ 토큰을 연장했어요." + (f" 앞으로 약 {days}일 동안 쓸 수 있어요." if days else ""))
        return 0
    r = call("GET", "https://graph.instagram.com/refresh_access_token", grant_type="ig_refresh_token")
    days = int(r.get("expires_in", 0)) // 86400
    (ROOT / "new_token.txt").write_text(r["access_token"], encoding="utf-8")
    print(f"✅ 토큰을 연장했어요. 앞으로 약 {days}일 동안 쓸 수 있어요.")
    return 0


def cmd_run():
    posts = read_posts()
    errors = check_posts(posts)
    if errors:
        print("❌ posts.csv 에 고쳐야 할 곳이 있어서 아무것도 올리지 않았어요:")
        for e in errors:
            print("  -", e)
        return 1

    posted = load_posted()
    now = datetime.now(KST)
    due = sorted((p for p in posts if p.num not in posted and p.when <= now), key=lambda x: x.when)
    print(f"지금 한국 시간: {now:%Y-%m-%d %H:%M} | 올릴 차례인 게시물: {len(due)}개" + (" (연습 모드)" if DRY_RUN else ""))

    failures = 0
    done = 0
    for p in due:
        if now - p.when > MAX_LATE:
            print(f"  ⚠️ 번호 {p.num}: 예약 시간이 {MAX_LATE.total_seconds()//3600:.0f}시간 넘게 지나서 올리지 않았어요.")
            if not DRY_RUN:
                posted[p.num] = {"skipped": "예약 시간이 너무 지남", "at": now.isoformat(timespec="minutes")}
                save_posted(posted)
            continue
        if done >= MAX_PER_RUN:
            print(f"  ⏭️ 한 번에 {MAX_PER_RUN}개까지만 올려요. 나머지는 다음 실행 때 올릴게요.")
            break
        if DRY_RUN:
            print(f"  🧪 번호 {p.num}: 올릴 예정 → 사진 {photo_urls(p) if image_base_url() else p.photos}")
            done += 1
            continue
        try:
            media_id, link = publish(p)
        except (ApiError, requests.RequestException) as e:
            failures += 1
            print(f"  ❌ 번호 {p.num}: 올리기 실패 → {e}")
            continue
        posted[p.num] = {"media_id": media_id, "link": link, "at": datetime.now(KST).isoformat(timespec="minutes")}
        save_posted(posted)   # 하나 올릴 때마다 바로 기록
        done += 1
        print(f"  ✅ 번호 {p.num}: 올렸어요! {link}")

    days = token_days_left() if not DRY_RUN else None
    if days is not None and days <= 7:
        print(f"⚠️ 열쇠가 약 {days}일 뒤에 끝나요! 설명서 9단계대로 새 열쇠로 바꿔 주세요.")
        if now.hour == 9:      # 하루에 한 번(아침 9시 실행)만 빨간 X 로 이메일 알림
            return 1

    return 1 if failures else 0


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if arg == "--check":
            return cmd_check()
        if arg == "--whoami":
            return cmd_whoami()
        if arg == "--refresh":
            return cmd_refresh()
        return cmd_run()
    except ApiError as e:
        print(f"❌ {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
