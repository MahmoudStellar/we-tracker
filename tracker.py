import os
import json
import time
import random
import string
import uuid
import threading
import logging
from datetime import datetime
from flask import Flask, jsonify, send_from_directory, request
import requests as std_requests
from curl_cffi import requests as cffi_requests

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("WETracker")

FLARESOLVERR_URL = os.getenv("FLARESOLVERR_URL", "http://10.71.71.220:8191/v1")
USE_FLARESOLVERR = os.getenv("USE_FLARESOLVERR", "true").lower() == "true"
REFRESH_INTERVAL = int(os.getenv("REFRESH_INTERVAL", "600"))   # 10 minutes base
LOCKOUT_COOLDOWN = int(os.getenv("LOCKOUT_COOLDOWN", "3720"))  # 62 minutes

DATA_DIR = "/app/data"
HTML_DIR = "/app/html"
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
SESSION_ID = "we_tracker_session"

# Per-account lockout tracker: { line_id: unlock_timestamp_epoch }
LOCKOUT_UNTIL = {}
# Lock to prevent concurrent polls on the same line
SYNC_LOCK = threading.Lock()

app = Flask(__name__, static_folder=HTML_DIR, static_url_path="")


class LineTracker:
    def __init__(self, account):
        self.raw_number = str(account.get('number', '')).strip()
        self.clean_number = self.raw_number.lstrip('0')
        self.password = account.get('password', '')
        self.alias = (account.get('alias') or '').strip() or f"0{self.clean_number}"

        self.line_id = account.get('id') or f"line_0{self.clean_number}"
        self.data_file = os.path.join(DATA_DIR, f"{self.line_id}.json")
        self.session_file = os.path.join(DATA_DIR, f"session_{self.line_id}.json")
        account['id'] = self.line_id

        self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"

        # Dynamically generate realistic per-line device ID and Dynatrace WAF cookies
        now_ms = str(int(time.time() * 1000))
        rand_visitor = ''.join(random.choices(string.ascii_uppercase + string.digits, k=32))
        rand_dtpc = ''.join(random.choices(string.ascii_uppercase + string.digits, k=32))

        self.device_id = uuid.uuid4().hex + uuid.uuid4().hex
        self.cookies = {
            "rxVisitor": f"{now_ms}{rand_visitor}",
            "dtPC": f"1${int(time.time())}_350h-v{rand_dtpc}-0e0",
        }

        self.utoken = None
        self.csrf_token = None
        self.subscriber_id = None
        self.is_authenticated = False

        self.load_cached_session()

    def save_error_state(self, error_message):
        """Saves error state without deleting historical data in the JSON."""
        log.error(f"[{self.alias}] {error_message}")
        existing_data = {
            "line_name": self.alias,
            "total": 0.0,
            "used": 0.0,
            "remain": 0.0,
            "breakdown": [],
            "history": []
        }
        if os.path.exists(self.data_file):
            try:
                with open(self.data_file, 'r') as f:
                    existing_data = json.load(f)
            except Exception:
                pass

        existing_data["line_name"] = self.alias
        existing_data["status"] = "blocked"
        existing_data["error_message"] = error_message

        os.makedirs(DATA_DIR, exist_ok=True)
        with open(self.data_file, 'w') as f:
            json.dump(existing_data, f, indent=2)

    def load_cached_session(self):
        legacy_session_file = os.path.join(DATA_DIR, f"session_0{self.clean_number}.json")
        target_file = self.session_file if os.path.exists(self.session_file) else legacy_session_file

        if not os.path.exists(target_file):
            return
        try:
            with open(target_file, "r") as f:
                cache = json.load(f)
            self.utoken = cache.get("utoken")
            self.csrf_token = cache.get("csrf_token")
            self.subscriber_id = cache.get("subscriber_id")
            self.device_id = cache.get("device_id") or self.device_id
            self.user_agent = cache.get("user_agent") or self.user_agent
            if cache.get("cookies"):
                self.cookies.update(cache["cookies"])

            if self.utoken and self.csrf_token and self.subscriber_id:
                self.is_authenticated = True
                log.info(f"[Session Cache] Restored live session for {self.alias} (0{self.clean_number})")
        except Exception as e:
            log.warning(f"[Session Cache] Failed to read session cache: {e}")

    def save_cached_session(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            cache = {
                "number": f"0{self.clean_number}",
                "utoken": self.utoken,
                "csrf_token": self.csrf_token,
                "subscriber_id": self.subscriber_id,
                "device_id": self.device_id,
                "user_agent": self.user_agent,
                "cookies": self.cookies,
                "saved_at": datetime.now().isoformat()
            }
            with open(self.session_file, "w") as f:
                json.dump(cache, f, indent=2)
        except Exception as e:
            log.warning(f"[Session Cache] Failed to save session cache: {e}")

    def clear_cached_session(self):
        self.is_authenticated = False
        self.utoken = None
        self.csrf_token = None
        self.subscriber_id = None
        for fpath in [
            self.session_file,
            os.path.join(DATA_DIR, f"session_0{self.clean_number}.json")
        ]:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

    def harvest_flaresolverr_cookies(self):
        if not USE_FLARESOLVERR:
            return
        try:
            std_requests.post(FLARESOLVERR_URL, json={"cmd": "sessions.destroy", "session": SESSION_ID}, timeout=10)
            res = std_requests.post(
                FLARESOLVERR_URL,
                json={"cmd": "request.get", "url": "https://my.te.eg/", "maxTimeout": 45000},
                timeout=55
            ).json()
            if res.get("status") == "ok":
                for c in res.get("solution", {}).get("cookies", []):
                    self.cookies[c["name"]] = c["value"]
                log.info(f"[FlareSolverr] Harvested fresh routing cookies for {self.alias}.")
        except Exception as e:
            log.warning(f"[FlareSolverr] Warning: {e}")

    def login(self):
        log.info(f"--- Authenticating {self.alias} (0{self.clean_number}) ---")
        self.harvest_flaresolverr_cookies()

        current_time_ms = str(int(time.time() * 1000))
        init_time_ms = str(int((time.time() - 15) * 1000))

        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/json; charset=UTF-8',
            'Origin': 'https://my.te.eg',
            'Referer': 'https://my.te.eg/',
            'User-Agent': self.user_agent,
        }

        r_cap = cffi_requests.post(
            'https://captcha.te.eg/api/Captcha/GenerateCaptcha',
            headers=headers,
            json={'merchantName': 'E-Care', 'serviceName': 'Login', 'identifier': f'0{self.clean_number}'},
            impersonate="chrome110"
        )
        if r_cap.status_code != 200:
            raise RuntimeError(f"Captcha Blocked [HTTP {r_cap.status_code}]")

        cap_json = r_cap.json()
        captcha_token = cap_json.get('token')
        if not captcha_token:
            raise RuntimeError(f"Captcha token missing: {cap_json}")

        headers.update({
            'channelId': '702',
            'csrftoken': '',
            'deviceId': self.device_id,
            'isCoporate': 'false',
            'isMobile': 'false',
            'isSelfcare': 'true',
            'languageCode': 'en-US',
            'x-client-time': current_time_ms,
            'x-init-time': init_time_ms,
        })

        r_auth = cffi_requests.post(
            'https://my.te.eg/echannel/service/besapp/base/rest/busiservice/v1/auth/userAuthenticate',
            headers=headers,
            cookies=self.cookies,
            json={
                'acctId': f'FBB{self.clean_number}',
                'password': self.password,
                'appLocale': 'en-US',
                'isSelfcare': 'Y',
                'isMobile': 'N',
                'imgCacheKey': captcha_token
            },
            impersonate="chrome110"
        )
        data = r_auth.json()
        header_info = data.get('header') or {}
        ret_code = str(header_info.get('retCode'))
        error_no = header_info.get('errorNo', '')
        error_msg = header_info.get('errorMsg') or header_info.get('retMsg') or 'Unknown API Error'

        body_data = data.get('body') or {}
        if ret_code != '0' or not body_data.get('subscriber'):
            if error_no in ('60301025072100001', '60301025072100002'):
                raise PermissionError(f"TE Cooldown/Lockout [{error_no}]: {error_msg}")
            raise RuntimeError(f"Auth Failed [{ret_code}]: {error_msg}")

        self.utoken = body_data['utoken']
        self.csrf_token = body_data['token']
        self.subscriber_id = body_data['subscriber']['subscriberId']
        self.cookies['indiv_login_token'] = self.utoken
        self.is_authenticated = True

        log.info(f"[Auth] SUCCESS for {self.alias}! subscriberId={self.subscriber_id}")
        self.save_cached_session()

    def fetch_quota(self):
        if not self.is_authenticated:
            self.login()

        current_time_ms = str(int(time.time() * 1000))
        init_time_ms = str(int((time.time() - 15) * 1000))

        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/json; charset=UTF-8',
            'Origin': 'https://my.te.eg',
            'Referer': 'https://my.te.eg/',
            'User-Agent': self.user_agent,
            'channelId': '702',
            'csrftoken': self.csrf_token,
            'deviceId': self.device_id,
            'isCoporate': 'false',
            'isMobile': 'false',
            'isSelfcare': 'true',
            'languageCode': 'en-US',
            'x-client-time': current_time_ms,
            'x-init-time': init_time_ms,
        }

        cookies = self.cookies.copy()
        cookies['indiv_login_token'] = self.utoken

        r_quota = cffi_requests.post(
            'https://my.te.eg/echannel/service/besapp/base/rest/busiservice/cz/cbs/bb/queryFreeUnit',
            cookies=cookies,
            headers=headers,
            json={'subscriberId': self.subscriber_id, 'needQueryPoint': True},
            impersonate="chrome110"
        )
        resp_json = r_quota.json()
        header_info = resp_json.get('header') or {}
        ret_code = str(header_info.get('retCode'))
        body_list = resp_json.get('body') or []

        if ret_code == '9999':
            log.warning(f'[{self.alias}] TE backend busy (9999). Keeping cached session for next poll.')
            return
        if ret_code != '0' or not body_list:
            log.warning(f"[Keep-Alive] Token expired for {self.alias} (retCode={ret_code}). Re-authenticating...")
            self.clear_cached_session()
            self.login()
            return self.fetch_quota()

        plan_info = body_list[0]
        total_quota = plan_info.get('total', 0.0)
        used_quota = plan_info.get('used', 0.0)
        remain_quota = plan_info.get('remain', 0.0)
        details_list = plan_info.get('freeUnitBeanDetailList', [])

        log.info(f"=== {self.alias} Summary: {remain_quota} / {total_quota} GB Remaining (Used: {used_quota} GB) ===")

        # Preserves raw originType including trailing spaces like "WE TOPUP "
        plans_snapshot = {}
        for item in details_list:
            key = str(item.get('originType', 'Unknown'))
            amt = float(item.get('currentAmount', 0))
            plans_snapshot[key] = round(plans_snapshot.get(key, 0.0) + amt, 2)

        existing_history = []
        if os.path.exists(self.data_file):
            try:
                with open(self.data_file, 'r') as f:
                    existing_history = json.load(f).get('history', [])
            except Exception:
                pass

        for h in existing_history:
            p = h.get("plans")
            if isinstance(p, dict) and "WE TOPUP" in p:
                p["WE TOPUP "] = p.pop("WE TOPUP")

        existing_history.append({
            "time": datetime.now().strftime("%b %d, %H:%M"),
            "remain": remain_quota,
            "plans": plans_snapshot
        })
        existing_history = existing_history[-1440:]

        os.makedirs(DATA_DIR, exist_ok=True)
        with open(self.data_file, 'w') as f:
            json.dump({
                "status": "success",
                "error_message": "",
                "line_name": self.alias,
                "total": total_quota,
                "used": used_quota,
                "remain": remain_quota,
                "breakdown": details_list,
                "history": existing_history
            }, f, indent=2)

        log.info(f"[Saved] Updated {self.data_file}")


def run_account_sync(acc, force=False):
    """Syncs an account with per-line cooldown and safe state recording."""
    line_id = acc.get('id') or f"line_0{str(acc.get('number', '')).lstrip('0')}"
    now = time.time()

    if not force and line_id in LOCKOUT_UNTIL and now < LOCKOUT_UNTIL[line_id]:
        mins_left = int((LOCKOUT_UNTIL[line_id] - now) // 60) + 1
        log.info(f"[Cooldown] Skipping {acc.get('alias', line_id)} ({mins_left}m left in lockout cooldown)")
        return False

    with SYNC_LOCK:
        tracker = LineTracker(acc)
        try:
            tracker.fetch_quota()
            LOCKOUT_UNTIL.pop(line_id, None)
            return True
        except PermissionError as e:
            LOCKOUT_UNTIL[line_id] = time.time() + LOCKOUT_COOLDOWN
            tracker.save_error_state(f"{e} (Auto-retry in 62m)")
            return False
        except Exception as e:
            err_str = str(e)
            if any(k in err_str for k in ('curl: (28)', 'Expecting value', '9999', 'maxmium')):
                log.warning(f'[{tracker.alias}] Transient TE outage (keeping cached state): {err_str}')
            else:
                tracker.save_error_state(err_str)
            return False


def get_start_of_day_gb(history, raw_origin, current_scaled_gb, multiplier):
    """Finds the earliest 00:00 snapshot for today's date and applies the plan multiplier."""
    if not history:
        return current_scaled_gb

    latest_time = str(history[-1].get('time', ''))
    today_prefix = latest_time.split(',')[0].strip()
    if not today_prefix:
        return current_scaled_gb

    for entry in history:
        t_str = str(entry.get('time', ''))
        if t_str.startswith(today_prefix + ','):
            plans_dict = entry.get('plans') or {}
            if raw_origin in plans_dict and plans_dict[raw_origin] is not None:
                try:
                    raw_val = float(plans_dict[raw_origin]) * multiplier
                    return round(max(raw_val, current_scaled_gb), 2)
                except (ValueError, TypeError):
                    pass

    return current_scaled_gb


# --- FLASK DASHBOARD API ENDPOINTS ---

@app.route('/')
def serve_index():
    return send_from_directory(HTML_DIR, 'index.html')

@app.route('/data/<path:filename>')
def serve_data(filename):
    fpath = os.path.join(DATA_DIR, filename)
    if filename == 'netflow.json' and not os.path.exists(fpath):
        return jsonify({"top_devices": []})
    return send_from_directory(DATA_DIR, filename)

@app.route('/api/accounts', methods=['GET'])
def api_get_accounts():
    accounts = []
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                for acc in config.get('accounts', []):
                    clean_num = str(acc.get('number', '')).lstrip('0')
                    line_id = acc.get('id') or f"line_0{clean_num}"
                    alias = (acc.get('alias') or '').strip() or f"0{clean_num}"
                    accounts.append({
                        "id": line_id,
                        "number": f"0{clean_num}",
                        "alias": alias
                    })
        except Exception as e:
            log.error(f"Failed reading config.json: {e}")
    return jsonify({"accounts": accounts})

@app.route('/api/accounts', methods=['POST'])
def api_add_account():
    try:
        req_data = request.json or {}
        raw_num = str(req_data.get('number') or '').strip()
        password = str(req_data.get('password') or '').strip()

        if not raw_num or not password:
            return jsonify({"success": False, "error": "Number and password are required"}), 400

        clean_num = raw_num.lstrip('0')
        formatted_num = f"0{clean_num}"
        line_id = req_data.get('id') or f"line_{formatted_num}"
        alias = (req_data.get('alias') or '').strip() or f"WE ({formatted_num})"

        config = {"accounts": []}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r') as f:
                    config = json.load(f)
            except Exception:
                pass

        existing = next(
            (acc for acc in config.get('accounts', [])
             if str(acc.get('number', '')).lstrip('0') == clean_num or acc.get('id') == line_id),
            None
        )
        acc_obj = {
            "id": line_id,
            "number": formatted_num,
            "password": password,
            "alias": alias
        }

        if existing:
            existing.update(acc_obj)
        else:
            config.setdefault('accounts', []).append(acc_obj)

        os.makedirs(DATA_DIR, exist_ok=True)
        with open(CONFIG_FILE, 'w') as f:
            json.dump(config, f, indent=2)

        LOCKOUT_UNTIL.pop(line_id, None)

        threading.Thread(target=run_account_sync, args=(acc_obj, True), daemon=True).start()
        return jsonify({"success": True, "message": f"Account {alias} saved and syncing..."})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/accounts/<line_id>', methods=['DELETE'])
def api_delete_account(line_id):
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
            config['accounts'] = [acc for acc in config.get('accounts', []) if acc.get('id') != line_id]
            with open(CONFIG_FILE, 'w') as f:
                json.dump(config, f, indent=2)

        LOCKOUT_UNTIL.pop(line_id, None)
        clean_num = line_id.replace("line_", "").lstrip('0')

        for fpath in [
            os.path.join(DATA_DIR, f"{line_id}.json"),
            os.path.join(DATA_DIR, f"session_{line_id}.json"),
            os.path.join(DATA_DIR, f"session_0{clean_num}.json")
        ]:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

        log.info(f"[Account Deleted] Removed {line_id}")
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/sync/<line_id>', methods=['POST'])
def api_sync(line_id):
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
            acc = next((a for a in config.get('accounts', []) if a.get('id') == line_id), None)
            if acc:
                ok = run_account_sync(acc, force=True)
                return jsonify({"success": ok})
        return jsonify({"success": False, "error": "Account not found in config"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/metrics', methods=['GET'])
def api_metrics():
    metrics = []

    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)

            for acc in config.get('accounts', []):
                clean_num = str(acc.get('number', '')).lstrip('0')
                line_id = acc.get('id') or f"line_0{clean_num}"
                data_file = os.path.join(DATA_DIR, f"{line_id}.json")

                if not os.path.exists(data_file):
                    continue

                with open(data_file, 'r') as df:
                    data = json.load(df)

                line_name = data.get('line_name', acc.get('alias', line_id))
                safe_name = str(line_name).replace('"', '')
                labels = f'line_id="{line_id}",line_name="{safe_name}"'

                history = data.get('history', [])
                recent_24h = []
                if len(history) >= 2:
                    try:
                        year = datetime.now().year
                        latest_dt = datetime.strptime(f"{history[-1]['time']} {year}", "%b %d, %H:%M %Y")
                        cutoff_ts = latest_dt.timestamp() - 86400
                        for h in history:
                            h_dt = datetime.strptime(f"{h['time']} {year}", "%b %d, %H:%M %Y")
                            if h_dt.timestamp() >= cutoff_ts:
                                recent_24h.append(h)
                    except Exception:
                        recent_24h = history[-144:]

                extra_initial = 0.0
                extra_current = 0.0
                main_days_left = 0
                total_ideal_burn = 0.0
                total_burned_today = 0.0

                # 1. Per-Plan Metrics (with 2x Streaming Multiplier, inclusive days_left + 1, and 00:00 lock)
                for item in data.get('breakdown', []):
                    raw_origin = str(item.get('originType', 'Unknown'))
                    plan_name = raw_origin.strip().replace('"', '')
                    raw_init = float(item.get('initialAmount', 0))
                    raw_curr = float(item.get('currentAmount', 0))

                    # Count day 0 as a full remaining day (0..29 -> 1..30)
                    raw_days = int(item.get('remainingDaysForRenewal', 0))
                    days_left = max(0, raw_days) + 1

                    is_streaming_2x = 'streaming quota x 2' in plan_name.lower()
                    multiplier = 2.0 if is_streaming_2x else 1.0

                    init_amt = round(raw_init * multiplier, 2)
                    curr_amt = round(raw_curr * multiplier, 2)

                    if is_streaming_2x:
                        extra_initial += raw_init
                        extra_current += raw_curr

                    if 'main quota' in plan_name.lower() or main_days_left == 0:
                        main_days_left = days_left

                    # Lock Ideal daily rate to 00:00 start-of-day snapshot
                    start_of_day_gb = get_start_of_day_gb(history, raw_origin, curr_amt, multiplier)
                    burned_today_gb = round(max(0.0, start_of_day_gb - curr_amt), 2)

                    if curr_amt >= 0.5:
                        ideal_burn = round(start_of_day_gb / days_left, 1)
                        target_floor = round(max(0.0, start_of_day_gb - ideal_burn), 2)
                        total_ideal_burn += ideal_burn
                        total_burned_today += burned_today_gb
                    else:
                        ideal_burn = 0.0
                        target_floor = 0.0

                    # 24H Burn Rate per Plan
                    spent_24h = 0.0
                    for i in range(1, len(recent_24h)):
                        p_prev = (recent_24h[i - 1].get('plans') or {}).get(raw_origin)
                        p_curr = (recent_24h[i].get('plans') or {}).get(raw_origin)
                        if p_prev is not None and p_curr is not None:
                            delta = (float(p_prev) - float(p_curr)) * multiplier
                            if delta > 0:
                                spent_24h += delta
                    spent_24h = round(spent_24h, 2)

                    p_labels = f'{labels},plan_name="{plan_name}"'
                    metrics.append(f'we_quota_plan_current_gb{{{p_labels}}} {curr_amt}')
                    metrics.append(f'we_quota_plan_initial_gb{{{p_labels}}} {init_amt}')
                    metrics.append(f'we_quota_plan_days_left{{{p_labels}}} {days_left}')
                    metrics.append(f'we_quota_plan_start_of_day_gb{{{p_labels}}} {start_of_day_gb}')
                    metrics.append(f'we_quota_plan_ideal_burn_gb{{{p_labels}}} {ideal_burn}')
                    metrics.append(f'we_quota_plan_target_floor_gb{{{p_labels}}} {target_floor}')
                    metrics.append(f'we_quota_plan_burned_today_gb{{{p_labels}}} {burned_today_gb}')
                    metrics.append(f'we_quota_plan_burn_24h_gb{{{p_labels}}} {spent_24h}')

                # 2. Line-Level Totals
                total = round(float(data.get('total', 0)) + extra_initial, 2)
                remain = round(float(data.get('remain', 0)) + extra_current, 2)
                used = round(max(0.0, total - remain), 2)
                total_ideal_burn = round(total_ideal_burn, 2)
                total_burned_today = round(total_burned_today, 2)

                metrics.append(f'we_quota_total_gb{{{labels}}} {total}')
                metrics.append(f'we_quota_used_gb{{{labels}}} {used}')
                metrics.append(f'we_quota_remain_gb{{{labels}}} {remain}')
                metrics.append(f'we_quota_days_left{{{labels}}} {main_days_left}')
                metrics.append(f'we_quota_ideal_burn_gb{{{labels}}} {total_ideal_burn}')
                metrics.append(f'we_quota_burned_today_gb{{{labels}}} {total_burned_today}')

                status_val = 0 if data.get('status') == 'blocked' else 1
                metrics.append(f'we_quota_status{{{labels}}} {status_val}')

        except Exception as e:
            log.error(f"Metrics generation error: {e}")

    return "\n".join(metrics) + "\n", 200, {'Content-Type': 'text/plain; version=0.0.4'}


def background_poller():
    """Monitors accounts in config.json with jitter to evade bot detection."""
    while True:
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r') as f:
                    config = json.load(f)
                for acc in config.get('accounts', []):
                    run_account_sync(acc, force=False)
                    time.sleep(3)
            except Exception as e:
                log.error(f"Poller error reading config: {e}")

        # Sleep between 9 and 11 minutes (random jitter)
        jitter_sleep = REFRESH_INTERVAL + random.randint(-60, 60)
        safe_sleep = max(60, jitter_sleep)
        log.info(f"[Poller] Sleeping for {safe_sleep} seconds (includes jitter) until next run...")
        time.sleep(safe_sleep)


if __name__ == "__main__":
    threading.Thread(target=background_poller, daemon=True).start()
    app.run(host="0.0.0.0", port=80, debug=False, use_reloader=False)
