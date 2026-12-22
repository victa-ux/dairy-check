import os
import re
import json
import time
import base64
import hashlib
import requests
from requests.utils import dict_from_cookiejar, cookiejar_from_dict
from bs4 import BeautifulSoup

BASE_URL = "https://apanel.kmu.ac.zm"
LOGIN_PAGE = f"{BASE_URL}/login"
AUTH_URL = f"{BASE_URL}/login/auth"

STUDENT_ID = os.environ.get("KMU_STUDENT_ID", "").strip()
PASSWORD = os.environ.get("KMU_PASSWORD", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

GH_PAT = os.environ.get("KEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "kulusia/daily-check").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

ENDPOINTS = {
    "results": ("/portal/x_results", "/portal/results"),
    "transcript": ("/portal/x_transcript", "/portal/transcript"),
    "registration_history": ("/portal/x_registration_history", "/portal/registration_history"),
    "courseregistration": ("/portal/x_courseregistration", "/portal/courseregistration"),
}

HASH_DIR = "hashes"
COOKIE_FILE = f"{HASH_DIR}/session_cookies.json"
HEARTBEAT_FILE = f"{HASH_DIR}/last_heartbeat.txt"
TIMEOUT = 20
HEARTBEAT_INTERVAL = 30 * 60  # 30 minutes


def github_headers() -> dict:
    return {
        "Authorization": f"Bearer {GH_PAT}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def read_repo_file(path: str) -> tuple[str, str]:
    if GH_PAT and GH_REPO:
        url = f"https://api.github.com/repos/{GH_REPO}/contents/{path}"
        try:
            r = requests.get(url, headers=github_headers(), timeout=TIMEOUT)
            if r.status_code == 200:
                payload = r.json()
                decoded = base64.b64decode(payload["content"]).decode("utf-8")
                return decoded, payload.get("sha", "")
            if r.status_code == 404:
                return "", ""
            print(f"GitHub read warning for {path}: HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"GitHub read failed for {path}: {type(e).__name__}")

    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read(), ""
    return "", ""


def write_repo_file(path: str, content: str, message: str, sha: str = "") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    if not (GH_PAT and GH_REPO):
        return

    url = f"https://api.github.com/repos/{GH_REPO}/contents/{path}"
    if not sha:
        _, sha = read_repo_file(path)

    body = {
        "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
    }
    if sha:
        body["sha"] = sha

    try:
        r = requests.put(url, headers=github_headers(), json=body, timeout=TIMEOUT)
        if r.status_code not in (200, 201):
            print(f"GitHub write warning for {path}: HTTP {r.status_code}")
    except requests.RequestException as e:
        print(f"GitHub write failed for {path}: {type(e).__name__}")


def send_telegram(text: str) -> None:
    if not TG_TOKEN or not TG_CHAT:
        print("Telegram credentials not configured.")
        return

    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            data={"chat_id": TG_CHAT, "text": text[:4000]},
            timeout=TIMEOUT,
        )
        print(f"Telegram notification status: {r.status_code}")
    except requests.RequestException as e:
        print(f"Telegram request failed: {type(e).__name__}")


def load_cookies(session: requests.Session) -> tuple[bool, str]:
    raw, sha = read_repo_file(COOKIE_FILE)
    if not raw:
        return False, ""
    try:
        cookies_dict = json.loads(raw)
        if cookies_dict:
            session.cookies = cookiejar_from_dict(cookies_dict)
            return True, sha
    except json.JSONDecodeError:
        pass
    return False, sha


def save_cookies(session: requests.Session, sha: str = "") -> None:
    cookies_dict = dict_from_cookiejar(session.cookies)
    serialized = json.dumps(cookies_dict, indent=2)
    write_repo_file(COOKIE_FILE, serialized, "Update persisted session cookies", sha)


def is_logged_out(response: requests.Response) -> bool:
    if "/login" in response.url.lower():
        return True
    lower_body = response.text.lower()
    return 'name="submit_login"' in lower_body or 'id="login_form"' in lower_body


def login(session: requests.Session, cookie_sha: str = "") -> bool:
    print("Authenticating with new session...")
    try:
        init_resp = session.get(LOGIN_PAGE, timeout=TIMEOUT)
        init_resp.raise_for_status()
    except requests.RequestException as e:
        print(f"Failed to load login page: {type(e).__name__}")
        return False

    auth_headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": LOGIN_PAGE,
        "Origin": BASE_URL,
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    try:
        r = session.post(
            AUTH_URL,
            data={
                "sin": STUDENT_ID,
                "password": PASSWORD,
                "submit_login": "1",
            },
            headers=auth_headers,
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        print(f"Login request failed: {type(e).__name__}")
        return False

    if data.get("err") != 0:
        print(f"Login rejected (err={data.get('err')}).")
        return False

    save_cookies(session, cookie_sha)
    print("Login OK and session cookies saved.")
    return True


def normalize_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    raw_text = soup.get_text(separator="\n", strip=True)
    lines = [re.sub(r"\s+", " ", line).strip() for line in raw_text.splitlines()]
    return "\n".join(line for line in lines if line)


def main() -> None:
    if not STUDENT_ID or not PASSWORD:
        print("Missing KMU_STUDENT_ID or KMU_PASSWORD environment variables.")
        return

    if not GH_PAT:
        print("Warning: KEN secret not set; falling back to local files only.")

    any_change_detected = False

    with requests.Session() as s:
        s.headers.update(HEADERS)

        has_saved_cookies, cookie_sha = load_cookies(s)
        if not has_saved_cookies:
            if not login(s, cookie_sha):
                return
        else:
            print("Loaded saved session cookies.")

        for name, (xhr_path, page_path) in ENDPOINTS.items():
            xhr_headers = {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{BASE_URL}{page_path}",
                "Accept": "text/html, */*; q=0.01",
            }

            try:
                r2 = s.get(f"{BASE_URL}{xhr_path}", headers=xhr_headers, timeout=TIMEOUT)
                r2.raise_for_status()

                if is_logged_out(r2):
                    print("Saved session expired. Re-authenticating...")
                    s.cookies.clear()
                    if not login(s, cookie_sha):
                        return
                    r2 = s.get(f"{BASE_URL}{xhr_path}", headers=xhr_headers, timeout=TIMEOUT)
                    r2.raise_for_status()
                    if is_logged_out(r2):
                        print(f"[{name}] Still unauthorized after re-login; aborting.")
                        return

            except requests.RequestException as e:
                print(f"[{name}] Request failed: {type(e).__name__}")
                continue

            content = normalize_text(r2.text)
            if not content:
                print(f"[{name}] Empty response; skipping.")
                continue

            snapshot_file = f"{HASH_DIR}/{name}_latest.txt"
            _, snapshot_sha = read_repo_file(snapshot_file)
            write_repo_file(
                snapshot_file,
                content,
                f"Update latest snapshot for {name}",
                snapshot_sha,
            )

            current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            hash_file = f"{HASH_DIR}/{name}.txt"
            last_hash_raw, hash_sha = read_repo_file(hash_file)
            last_hash = last_hash_raw.strip()

            if not last_hash:
                write_repo_file(hash_file, current_hash, f"Save baseline hash for {name}", hash_sha)
                print(f"[{name}] Baseline saved ({current_hash[:12]}...).")
            elif current_hash != last_hash:
                any_change_detected = True
                print(f"[{name}] Change detected! Sending Telegram alert...")
                msg = f"KMU Apanel ({name}) updated!\n\n{content[:3800]}"
                send_telegram(msg)
                write_repo_file(hash_file, current_hash, f"Update hash for {name}", hash_sha)
            else:
                print(f"[{name}] No change.")

        _, latest_cookie_sha = read_repo_file(COOKIE_FILE)
        save_cookies(s, latest_cookie_sha)

    if not any_change_detected:
        last_hb_raw, hb_sha = read_repo_file(HEARTBEAT_FILE)
        now = time.time()
        last_hb = float(last_hb_raw.strip()) if last_hb_raw.strip() else 0

        if now - last_hb >= HEARTBEAT_INTERVAL:
            print("No changes. Sending 30-minute heartbeat...")
            send_telegram("up and running")
            write_repo_file(
                HEARTBEAT_FILE,
                str(now),
                "Update heartbeat timestamp",
                hb_sha,
            )
        else:
            print("No changes. Heartbeat suppressed (last sent < 30 min ago).")


if __name__ == "__main__":
    main()
