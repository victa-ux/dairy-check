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
PRINT_URL = f"{BASE_URL}/portal/printresults/2026"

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

HASH_DIR = "hashes"
COOKIE_FILE = f"{HASH_DIR}/session_cookies.json"
HEARTBEAT_FILE = f"{HASH_DIR}/last_heartbeat.txt"
PDF_FILE = f"{HASH_DIR}/results_2026.pdf"
TEXT_FILE = f"{HASH_DIR}/results_2026_latest.txt"
HASH_FILE = f"{HASH_DIR}/results_2026.txt"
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


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from PDF bytes using pypdf if available."""
    try:
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(pdf_bytes))
        parts = []
        for page in reader.pages:
            parts.append(page.extract_text() or "")
        return "\n".join(parts)
    except Exception as e:
        print(f"PDF text extraction failed: {type(e).__name__}")
        return ""


def fetch_print_results(session: requests.Session) -> tuple[bool, bytes, str]:
    """
    Fetch /portal/printresults/2026.
    Returns (is_pdf, pdf_bytes, html_or_text).
    """
    print_url = PRINT_URL
    try:
        r = session.get(print_url, timeout=TIMEOUT, allow_redirects=True)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"Print results request failed: {type(e).__name__}")
        return False, b"", ""

    content_type = (r.headers.get("Content-Type") or "").lower()
    print(f"printresults status={r.status_code} content-type={content_type}")

    if "application/pdf" in content_type or r.content[:4] == b"%PDF":
        return True, r.content, ""

    html = r.text
    # Look for an embedded PDF URL in the PDF.js viewer HTML
    # e.g. file: "..." or src="/portal/printresults/2026?pdf=1"
    m = re.search(r'file["\']?\s*:\s*["\']([^"\']+)["\']', html)
    if m:
        pdf_url = m.group(1)
        if not pdf_url.startswith("http"):
            pdf_url = BASE_URL + (pdf_url if pdf_url.startswith("/") else "/" + pdf_url)
        print(f"Found embedded PDF URL: {pdf_url}")
        try:
            r2 = session.get(pdf_url, timeout=TIMEOUT)
            r2.raise_for_status()
            if r2.content[:4] == b"%PDF":
                return True, r2.content, ""
            return False, b"", r2.text
        except requests.RequestException as e:
            print(f"Embedded PDF fetch failed: {type(e).__name__}")

    return False, b"", html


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

        is_pdf, pdf_bytes, html = fetch_print_results(s)

        if is_pdf:
            print(f"Got raw PDF ({len(pdf_bytes)} bytes).")
            with open(PDF_FILE, "wb") as f:
                f.write(pdf_bytes)

            text = extract_pdf_text(pdf_bytes)
            if not text.strip():
                print("PDF text empty; using HTML fallback or raw bytes hash.")
                text = f"PDF_BYTES_{len(pdf_bytes)}"

            # Save text snapshot
            _, text_sha = read_repo_file(TEXT_FILE)
            write_repo_file(TEXT_FILE, text, "Update 2026 results text", text_sha)

            current_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            last_hash_raw, hash_sha = read_repo_file(HASH_FILE)
            last_hash = last_hash_raw.strip()

            if not last_hash:
                write_repo_file(HASH_FILE, current_hash, "Save baseline hash for results 2026", hash_sha)
                print(f"[results_2026] Baseline saved ({current_hash[:12]}...).")
            elif current_hash != last_hash:
                any_change_detected = True
                print("[results_2026] Change detected! Sending Telegram alert...")
                msg = f"KMU Results 2026 updated!\n\n{text[:3800]}"
                send_telegram(msg)
                write_repo_file(HASH_FILE, current_hash, "Update hash for results 2026", hash_sha)
            else:
                print("[results_2026] No change.")

        else:
            soup = BeautifulSoup(html, "html.parser")
            content = soup.get_text(separator="\n", strip=True)

            if not content:
                print("[results_2026] Empty response; skipping.")
            else:
                print("[results_2026] Got HTML (not PDF). First 1000 chars:")
                print(content[:1000])

                _, text_sha = read_repo_file(TEXT_FILE)
                write_repo_file(TEXT_FILE, content, "Update 2026 results text", text_sha)

                current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                last_hash_raw, hash_sha = read_repo_file(HASH_FILE)
                last_hash = last_hash_raw.strip()

                if not last_hash:
                    write_repo_file(HASH_FILE, current_hash, "Save baseline hash for results 2026", hash_sha)
                    print(f"[results_2026] Baseline saved ({current_hash[:12]}...).")
                elif current_hash != last_hash:
                    any_change_detected = True
                    print("[results_2026] Change detected! Sending Telegram alert...")
                    msg = f"KMU Results 2026 updated!\n\n{content[:3800]}"
                    send_telegram(msg)
                    write_repo_file(HASH_FILE, current_hash, "Update hash for results 2026", hash_sha)
                else:
                    print("[results_2026] No change.")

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
