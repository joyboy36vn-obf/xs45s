import re
import json
import time
import random
import threading
from collections import Counter
from flask import Flask, jsonify, render_template_string
from flask_cors import CORS

try:
    from curl_cffi import requests as curl_requests
    HAS_CURL_CFFI = True
except ImportError:
    import requests
    HAS_CURL_CFFI = False

API_URL = "https://fwa8jwka.dly12314.com/api/front/lottery/lastlottery?gameId=276"

app = Flask(__name__)
CORS(app)

# ============================================================
# STATE
# ============================================================
history_map: dict[str, dict] = {}
history_lock = threading.Lock()

current_dande: list[str] | None = None
current_dande_lock = threading.Lock()

pending_prediction: dict | None = None
pending_lock = threading.Lock()

prediction_history: list[dict] = []
prediction_history_lock = threading.Lock()
MAX_PREDICTION_HISTORY = 50

auto_enabled = True


# ============================================================
# XỬ LÝ SỐ PHIÊN (ĐUÔI 0323)
# ============================================================
def tach_so_phien(turn_str: str) -> str:
    if not turn_str:
        return "?"
    s = str(turn_str).strip()
    if "-" in s:
        tail = s.rsplit("-", 1)[-1].strip()
        if tail.isdigit():
            return tail
    m = re.search(r"(\d+)$", s)
    return m.group(1) if m else s


def tang_so_phien(turn_str: str) -> str:
    tail = tach_so_phien(turn_str)
    if tail.isdigit():
        width = len(tail)
        return f"{int(tail) + 1:0{width}d}"
    return "?"


# ============================================================
# PARSE API
# ============================================================
def doc_json_an_toan(raw):
    if isinstance(raw, (list, dict)):
        return raw
    if not isinstance(raw, str):
        return []
    try:
        return json.loads(raw)
    except Exception:
        try:
            return json.loads(raw.encode().decode("unicode_escape"))
        except Exception:
            return []


def lay_lo_2so_tu_detail(detail_arr):
    lo = set()
    if not isinstance(detail_arr, list):
        return lo
    for idx, group in enumerate(detail_arr):
        if idx == 0:
            continue
        nums = group.split(",") if isinstance(group, str) else (
            group if isinstance(group, list) else []
        )
        for v in nums:
            digits = re.sub(r"\D", "", str(v))
            if len(digits) >= 2:
                lo.add(digits[-2:])
    return lo


def lay_tat_ca_so_day_du(detail_arr):
    all_nums = set()
    if not isinstance(detail_arr, list):
        return all_nums
    for group in detail_arr:
        nums = group.split(",") if isinstance(group, str) else (
            group if isinstance(group, list) else []
        )
        for v in nums:
            digits = re.sub(r"\D", "", str(v))
            if digits:
                all_nums.add(digits)
    return all_nums


def parse_session(t):
    if not isinstance(t, dict) or t.get("status") != 2:
        return None
    raw_turn = str(t.get("turnNum", "")).strip()
    turn_num = tach_so_phien(raw_turn)
    if not turn_num or turn_num == "?":
        return None
    detail_arr = doc_json_an_toan(t.get("detail", "[]"))
    if not isinstance(detail_arr, list) or not detail_arr:
        return None
    gdb = detail_arr[0]
    if isinstance(gdb, list):
        gdb = gdb[0] if gdb else ""
    gdb_digits = re.sub(r"\D", "", str(gdb))
    if len(gdb_digits) < 2:
        return None
    return {
        "turn_num": turn_num,
        "turn_raw": raw_turn,
        "gdb": gdb_digits,
        "de": gdb_digits[-2:],
        "cang_3_thuc_te": gdb_digits[-3:] if len(gdb_digits) >= 3 else "",
        "cang_4_thuc_te": gdb_digits[-4:] if len(gdb_digits) >= 4 else "",
        "lo_2so": sorted(lay_lo_2so_tu_detail(detail_arr)),
        "all_nums": sorted(lay_tat_ca_so_day_du(detail_arr)),
        "open_num": str(t.get("openNum", "")),
        "open_time": t.get("openTime") or 0,
    }


def goi_api_lay_phien():
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 14; SM-S918B) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        "Referer": "https://fwa8jwka.dly12314.com/",
        "Origin": "https://fwa8jwka.dly12314.com",
    }
    for attempt in range(3):
        try:
            if HAS_CURL_CFFI:
                r = curl_requests.get(API_URL, headers=headers,
                                      impersonate="chrome124", timeout=10)
            else:
                r = requests.get(API_URL, headers=headers, timeout=10)
            if r.status_code == 403:
                if HAS_CURL_CFFI and attempt < 2:
                    time.sleep(random.uniform(0.5, 1.5))
                    continue
                print("[API] 403 Forbidden (IP bị chặn)", flush=True)
                return None
            r.raise_for_status()
            data = r.json()
            if not data.get("success") or data.get("code") != 0:
                print(f"[API] Trả về không hợp lệ: code={data.get('code')}", flush=True)
                return None
            return parse_session(data.get("t"))
        except Exception as e:
            print(f"[API] Lỗi lần {attempt+1}: {e}", flush=True)
            if attempt < 2:
                time.sleep(random.uniform(0.5, 1.5))
                continue
            return None
    return None


# ============================================================
# LOGIC DỰ ĐOÁN
# ============================================================
def dao_so(num_str):
    return num_str[::-1] if len(num_str) == 2 else num_str


def bong_duong_2so(num_str):
    bong = {"0": "5", "5": "0", "1": "6", "6": "1", "2": "7", "7": "2",
            "3": "8", "8": "3", "4": "9", "9": "4"}
    return "".join(bong.get(ch, ch) for ch in num_str)


def tinh_score_de(history_list):
    recent_30 = history_list[-30:]
    recent_10 = history_list[-10:]
    last_de = history_list[-1]["de"]

    freq_de = Counter(x["de"] for x in recent_30)
    freq_dau = Counter(x["de"][0] for x in recent_30)
    freq_duoi = Counter(x["de"][1] for x in recent_30)
    freq_tong = Counter((int(x["de"][0]) + int(x["de"][1])) % 10 for x in recent_30)

    score = {f"{i:02d}": 0.0 for i in range(100)}
    for s in score:
        score[s] += freq_de[s] * 2.5
        score[s] += freq_dau[s[0]] * 0.8
        score[s] += freq_duoi[s[1]] * 0.8
        score[s] += freq_tong[(int(s[0]) + int(s[1])) % 10] * 0.5

    if len(history_list) >= 2 and history_list[-2]["de"] == last_de:
        score[last_de] += 3.5
    score[bong_duong_2so(last_de)] += 3.0
    score[dao_so(last_de)] += 3.0

    d1, d2 = last_de[0], last_de[1]
    for s in score:
        if s[0] == d1 or s[1] == d2:
            score[s] += 1.5
        if s[0] == d2 or s[1] == d1:
            score[s] += 1.0

    tong_last = (int(last_de[0]) + int(last_de[1])) % 10
    for s in score:
        if (int(s[0]) + int(s[1])) % 10 == tong_last:
            score[s] += freq_tong[tong_last] * 0.4

    for x in recent_10:
        score[x["de"]] += 1.0
        score[dao_so(x["de"])] += 0.6
        score[bong_duong_2so(x["de"])] += 0.6

    score[last_de] -= 1.0
    return score


def tao_dan_de(history_list):
    if len(history_list) < 3:
        raise ValueError(
            f"Chưa đủ dữ liệu lịch sử (hiện có {len(history_list)} phiên, cần >= 3)."
        )
    score_de = tinh_score_de(history_list)
    ranked_de = sorted(score_de.items(), key=lambda kv: (-kv[1], kv[0]))
    de_nums = [num for num, _ in ranked_de]
    with current_dande_lock:
        dan_dang_dung = current_dande
    if dan_dang_dung is None:
        return sorted(de_nums[:59])
    return sorted(dan_dang_dung)


def cap_nhat_dande(sess):
    global current_dande
    with current_dande_lock:
        old = current_dande
    if old is None:
        return
    de_thuc_te = sess["de"]
    if de_thuc_te in old:
        print(f"[DÀN ĐỀ] Phiên {sess['turn_num']} TRÚNG -> giữ nguyên dàn {len(old)} số", flush=True)
        return
    old_set = set(old)
    all_100 = [f"{i:02d}" for i in range(100)]
    new_dan = sorted([x for x in all_100 if x not in old_set])
    with current_dande_lock:
        current_dande = new_dan
    print(f"[DÀN ĐỀ] Phiên {sess['turn_num']} TRƯỢT -> đổi sang dàn {len(new_dan)} số ngoài", flush=True)


def them_lich_su_du_doan(turn_num, dan_list):
    entry = {"turn": turn_num, "dan_list": list(dan_list),
             "de_thuc_te": None, "hit": None, "time": time.time()}
    with prediction_history_lock:
        prediction_history.append(entry)
        if len(prediction_history) > MAX_PREDICTION_HISTORY:
            del prediction_history[:len(prediction_history) - MAX_PREDICTION_HISTORY]


def cap_nhat_ket_qua_lich_su(turn_num, de_thuc_te):
    with prediction_history_lock:
        for entry in reversed(prediction_history):
            if entry["turn"] == turn_num and entry["hit"] is None:
                entry["de_thuc_te"] = de_thuc_te
                entry["hit"] = de_thuc_te in entry["dan_list"]
                print(f"[ĐỐI CHIẾU] Phiên {turn_num} | Đề {de_thuc_te} -> "
                      f"{'TRÚNG' if entry['hit'] else 'TRƯỢT'}", flush=True)
                return True
    return False


def doi_chieu_bu(history_list):
    de_by_turn = {x["turn_num"]: x["de"] for x in history_list}
    with prediction_history_lock:
        for entry in prediction_history:
            if entry["hit"] is None and entry["turn"] in de_by_turn:
                entry["de_thuc_te"] = de_by_turn[entry["turn"]]
                entry["hit"] = entry["de_thuc_te"] in entry["dan_list"]


def lay_history_list():
    with history_lock:
        return sorted(history_map.values(),
                      key=lambda x: (x.get("open_time") or 0, x["turn_num"]))


# ============================================================
# THREAD POLLING
# ============================================================
def thread_theo_doi():
    global pending_prediction
    print("🔄 Thread polling bắt đầu chạy...", flush=True)
    while True:
        try:
            sess = goi_api_lay_phien()
            if sess:
                turn = sess["turn_num"]
                is_new = False
                with history_lock:
                    if turn not in history_map:
                        history_map[turn] = sess
                        is_new = True
                if is_new:
                    history_list = lay_history_list()
                    print(f"[NEW] Phiên {turn} | ĐB {sess['gdb']} | Đề {sess['de']} | Tổng: {len(history_list)}", flush=True)

                    cap_nhat_ket_qua_lich_su(turn, sess["de"])
                    doi_chieu_bu(history_list)

                    with pending_lock:
                        pending_prediction = None

                    cap_nhat_dande(sess)

                    if len(history_list) >= 3 and auto_enabled:
                        try:
                            dan_list = tao_dan_de(history_list)
                            next_turn = tang_so_phien(turn)
                            with pending_lock:
                                pending_prediction = {"dan_list": dan_list,
                                                      "for_turn": next_turn}
                            them_lich_su_du_doan(next_turn, dan_list)
                            print(f"[DỰ ĐOÁN] Phiên {next_turn} | Dàn {len(dan_list)} số", flush=True)
                        except Exception as e:
                            print("Lỗi dự đoán:", e, flush=True)
        except Exception as e:
            print("Lỗi thread:", e, flush=True)
        time.sleep(3)


# ============================================================
# KHỞI ĐỘNG THREAD (CHẮC CHẮN CHẠY TRÊN GUNICORN/RENDER)
# ============================================================
_thread_started = False
_thread_start_lock = threading.Lock()


def _start_background():
    global _thread_started
    with _thread_start_lock:
        if _thread_started:
            return
        _thread_started = True
    t = threading.Thread(target=thread_theo_doi, daemon=True)
    t.start()
    print("🚀 Đã khởi động thread polling (Render/Gunicorn)", flush=True)


# Gọi ngay khi Gunicorn import module app
_start_background()


@app.before_request
def _ensure_thread_before_request():
    _start_background()


# ============================================================
# API ENDPOINTS
# ============================================================
@app.route("/api/state")
def api_state():
    history_list = lay_history_list()
    doi_chieu_bu(history_list)
    with current_dande_lock:
        cd = current_dande
    with pending_lock:
        pred = pending_prediction
    with prediction_history_lock:
        hist = list(prediction_history)[-20:]

    latest = history_list[-1] if history_list else None
    last_results = [
        {"turn": x["turn_num"], "gdb": x["gdb"], "de": x["de"],
         "open_time": x["open_time"]}
        for x in history_list[-15:]
    ]
    dan_now = cd or (pred["dan_list"] if pred else None)
    next_turn = tang_so_phien(latest["turn_num"]) if latest else None

    return jsonify({
        "auto_enabled": auto_enabled,
        "latest": {
            "turn": latest["turn_num"], "gdb": latest["gdb"],
            "de": latest["de"], "open_time": latest["open_time"]
        } if latest else None,
        "next_turn": next_turn,
        "dan_hien_tai": dan_now,
        "dan_size": len(dan_now) if dan_now else 0,
        "so_phien": len(history_list),
        "lich_su_du_doan": hist,
        "last_results": last_results,
    })


@app.route("/api/dudoan", methods=["POST"])
def api_dudoan():
    try:
        history_list = lay_history_list()
        dan_list = tao_dan_de(history_list)
        latest = history_list[-1]
        next_turn = tang_so_phien(latest["turn_num"])
        with pending_lock:
            global pending_prediction
            pending_prediction = {"dan_list": dan_list, "for_turn": next_turn}
        them_lich_su_du_doan(next_turn, dan_list)
        return jsonify({"ok": True, "dan": dan_list, "next_turn": next_turn,
                        "size": len(dan_list)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/toggle_auto", methods=["POST"])
def api_toggle_auto():
    global auto_enabled
    auto_enabled = not auto_enabled
    return jsonify({"auto_enabled": auto_enabled})


@app.route("/api/lichsu")
def api_lichsu():
    with prediction_history_lock:
        hist = list(prediction_history)
    return jsonify({"ok": True, "history": hist})


# ============================================================
# GIAO DIỆN WEB
# ============================================================
INDEX_HTML = r"""
<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>JOYBOY36 • Dàn Đề Auto</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: linear-gradient(135deg, #0f0c29 0%, #302b63 50%, #24243e 100%);
    color: #fff; min-height: 100vh; padding: 16px;
  }
  .container { max-width: 960px; margin: 0 auto; }
  h1 {
    text-align: center; font-size: 26px; margin-bottom: 6px;
    background: linear-gradient(90deg, #ffd700, #ff8c00, #ffd700);
    -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    background-clip: text;
  }
  .subtitle { text-align: center; color: #aaa; font-size: 13px; margin-bottom: 20px; }
  .card {
    background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12);
    border-radius: 16px; padding: 20px; margin-bottom: 16px;
    backdrop-filter: blur(10px);
  }
  .card h2 { font-size: 16px; color: #ffd700; margin-bottom: 12px; }
  .row { display: flex; gap: 12px; flex-wrap: wrap; }
  .stat {
    flex: 1; min-width: 140px; background: rgba(0,0,0,0.3);
    border-radius: 12px; padding: 14px; text-align: center;
  }
  .stat .label { font-size: 12px; color: #aaa; margin-bottom: 6px; }
  .stat .value { font-size: 22px; font-weight: 700; color: #4ade80; }
  .stat .value.warn { color: #fbbf24; }
  .dan-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(46px, 1fr));
    gap: 6px; margin-top: 12px;
  }
  .num-chip {
    background: rgba(74, 222, 128, 0.15); border: 1px solid rgba(74,222,128,0.4);
    color: #4ade80; text-align: center; padding: 6px 0; border-radius: 8px;
    font-weight: 700; font-size: 14px; font-family: monospace;
  }
  button {
    padding: 12px 24px; border-radius: 12px; border: none; cursor: pointer;
    font-weight: 700; font-size: 14px; transition: all 0.2s;
  }
  .btn-primary {
    background: linear-gradient(135deg, #ffd700, #ff8c00); color: #000;
  }
  .btn-primary:hover { transform: translateY(-2px); box-shadow: 0 6px 20px rgba(255,215,0,0.4); }
  .btn-secondary { background: rgba(255,255,255,0.12); color: #fff; }
  .btn-secondary:hover { background: rgba(255,255,255,0.2); }
  .btn-off { background: rgba(239,68,68,0.3); color: #fca5a5; }
  .toggle-row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  .history-item {
    padding: 10px 12px; border-radius: 10px; margin-bottom: 8px;
    background: rgba(0,0,0,0.25); display: flex; justify-content: space-between;
    align-items: center; font-size: 13px; flex-wrap: wrap; gap: 8px;
  }
  .badge { padding: 3px 10px; border-radius: 20px; font-size: 11px; font-weight: 700; }
  .badge.hit { background: #166534; color: #4ade80; }
  .badge.miss { background: #7f1d1d; color: #fca5a5; }
  .badge.wait { background: #78350f; color: #fbbf24; }
  .time-badge { color: #aaa; font-size: 11px; }
  #status { font-size: 12px; color: #4ade80; text-align: center; margin-top: 8px; }
  .live-dot {
    display: inline-block; width: 8px; height: 8px; border-radius: 50%;
    background: #4ade80; margin-right: 6px; animation: pulse 1.5s infinite;
  }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.3} }
  .copy-row {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    margin-top: 14px; padding-top: 14px;
    border-top: 1px dashed rgba(255,255,255,0.15);
  }
  .btn-copy {
    background: linear-gradient(135deg, #22c55e, #16a34a);
    color: #fff; padding: 10px 18px; border-radius: 10px;
    font-weight: 700; font-size: 13px; border: none; cursor: pointer;
    transition: all 0.2s;
  }
  .btn-copy:hover { transform: translateY(-2px); box-shadow: 0 6px 18px rgba(34,197,94,0.4); }
  .btn-copy:active { transform: scale(0.97); }
  .btn-copy.copied {
    background: linear-gradient(135deg, #ffd700, #ff8c00);
    color: #000;
  }
  .btn-copy-alt {
    background: rgba(255,255,255,0.12); color: #fff;
  }
  .btn-copy-alt:hover { background: rgba(255,255,255,0.2); box-shadow: none; }
  .toast {
    font-size: 13px; color: #4ade80; font-weight: 700;
    opacity: 0; transition: opacity 0.3s;
  }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
<div class="container">
  <h1>💎 JOYBOY36 • DÀN ĐỀ AUTO 💎</h1>
  <p class="subtitle"><span class="live-dot"></span>XSMB 45s • Cập nhật tự động mỗi 3 giây</p>

  <div class="card">
    <h2>📊 Phiên hiện tại</h2>
    <div class="row">
      <div class="stat"><div class="label">Phiên</div><div class="value" id="stat-turn">-</div></div>
      <div class="stat"><div class="label">Giải ĐB</div><div class="value" id="stat-gdb">-</div></div>
      <div class="stat"><div class="label">Đề</div><div class="value" id="stat-de">-</div></div>
      <div class="stat"><div class="label">Tổng phiên</div><div class="value" id="stat-total">0</div></div>
    </div>
  </div>

  <div class="card">
    <h2>🎯 Dàn đề <span id="dan-turn-label"></span></h2>
    <div class="row" style="margin-bottom:12px;">
      <div class="stat"><div class="label">Số lượng</div><div class="value" id="dan-size">0</div></div>
      <div class="stat"><div class="label">Trạng thái Auto</div><div class="value" id="auto-state">-</div></div>
    </div>
    <div id="dan-container"><em style="color:#888;">Chưa có dàn đề. Cần ít nhất 3 phiên lịch sử.</em></div>
    <div class="copy-row" id="copy-row" style="display:none;">
      <button class="btn-copy" onclick="copyDan()">📋 Sao chép dàn đề</button>
      <button class="btn-copy btn-copy-alt" onclick="copyDanCompact()">📋 Sao chép (gọn)</button>
      <span id="copy-toast" class="toast"></span>
    </div>
  </div>

  <div class="card">
    <h2>⚙️ Điều khiển</h2>
    <div class="toggle-row">
      <button class="btn-primary" onclick="doDudoan()">🔮 Dự đoán ngay</button>
      <button id="btn-auto" class="btn-secondary" onclick="toggleAuto()">🔄 Bật/Tắt Auto</button>
      <span id="status"></span>
    </div>
  </div>

  <div class="card">
    <h2>📜 Lịch sử dự đoán</h2>
    <div id="history-container"><em style="color:#888;">Chưa có lịch sử.</em></div>
  </div>

  <div class="card">
    <h2>🕒 Kết quả gần đây</h2>
    <div id="results-container"><em style="color:#888;">Đang tải...</em></div>
  </div>
</div>

<script>
let autoEnabled = true;
let lastDanKey = "";
let currentDan = [];

async function fetchState() {
  try {
    const r = await fetch('/api/state');
    const d = await r.json();
    render(d);
  } catch (e) {
    document.getElementById('status').textContent = '⚠️ Mất kết nối';
  }
}

function render(d) {
  if (d.latest) {
    document.getElementById('stat-turn').textContent = d.latest.turn;
    document.getElementById('stat-gdb').textContent = d.latest.gdb;
    document.getElementById('stat-de').textContent = d.latest.de;
  }
  document.getElementById('stat-total').textContent = d.so_phien;
  document.getElementById('dan-size').textContent = d.dan_size;

  autoEnabled = d.auto_enabled;
  const autoEl = document.getElementById('auto-state');
  autoEl.textContent = autoEnabled ? '✅ BẬT' : '🛑 TẮT';
  autoEl.className = 'value' + (autoEnabled ? '' : ' warn');
  const btnAuto = document.getElementById('btn-auto');
  btnAuto.className = autoEnabled ? 'btn-secondary' : 'btn-off';
  btnAuto.textContent = autoEnabled ? '🛑 Tắt Auto' : '✅ Bật Auto';

  document.getElementById('dan-turn-label').textContent =
    d.next_turn ? `(Phiên ${d.next_turn})` : '';

  const copyRow = document.getElementById('copy-row');
  if (d.dan_hien_tai && d.dan_hien_tai.length) {
    currentDan = d.dan_hien_tai;
    copyRow.style.display = 'flex';
    const key = d.dan_hien_tai.join(',');
    if (key !== lastDanKey) {
      lastDanKey = key;
      const c = document.getElementById('dan-container');
      c.innerHTML = '<div class="dan-grid">' +
        d.dan_hien_tai.map(n => `<div class="num-chip">${n}</div>`).join('') +
        '</div>';
    }
  } else {
    currentDan = [];
    copyRow.style.display = 'none';
  }

  const hc = document.getElementById('history-container');
  if (d.lich_su_du_doan && d.lich_su_du_doan.length) {
    hc.innerHTML = d.lich_su_du_doan.slice(-10).reverse().map(e => {
      const badge = e.hit === null ? '<span class="badge wait">⏳ Chờ</span>'
        : e.hit ? '<span class="badge hit">✅ TRÚNG</span>'
        : '<span class="badge miss">❌ TRƯỢT</span>';
      const de = e.de_thuc_te || '?';
      return `<div class="history-item">
        <div><strong>Phiên ${e.turn}</strong> • Dàn ${e.dan_list.length} số • Đề <strong>${de}</strong></div>
        <div>${badge}</div>
      </div>`;
    }).join('');
  } else {
    hc.innerHTML = '<em style="color:#888;">Chưa có lịch sử.</em>';
  }

  const rc = document.getElementById('results-container');
  if (d.last_results && d.last_results.length) {
    rc.innerHTML = d.last_results.slice().reverse().map(x =>
      `<div class="history-item">
        <div>Phiên ${x.turn} • ĐB <strong style="color:#ffd700">${x.gdb}</strong> • Đề <strong>${x.de}</strong></div>
        <span class="time-badge">${x.open_time ? new Date(x.open_time*1000).toLocaleTimeString('vi-VN') : ''}</span>
      </div>`
    ).join('');
  }
}

async function doDudoan() {
  document.getElementById('status').textContent = '⏳ Đang phân tích...';
  try {
    const r = await fetch('/api/dudoan', { method: 'POST' });
    const d = await r.json();
    if (d.ok) {
      document.getElementById('status').textContent = `✅ Đã tạo dàn ${d.size} số cho phiên ${d.next_turn}`;
      lastDanKey = "";
      fetchState();
    } else {
      document.getElementById('status').textContent = '❌ ' + d.error;
    }
  } catch (e) {
    document.getElementById('status').textContent = '❌ Lỗi kết nối';
  }
}

async function toggleAuto() {
  try {
    const r = await fetch('/api/toggle_auto', { method: 'POST' });
    const d = await r.json();
    document.getElementById('status').textContent =
      d.auto_enabled ? '✅ Đã bật Auto' : '🛑 Đã tắt Auto';
    fetchState();
  } catch (e) {
    document.getElementById('status').textContent = '❌ Lỗi kết nối';
  }
}

function setToast(msg) {
  const t = document.getElementById('copy-toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove('show'), 2000);
}

async function writeClipboard(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch (e) {
    return false;
  }
}

async function copyDan() {
  if (!currentDan.length) { setToast('⚠️ Chưa có dàn đề'); return; }
  const ok = await writeClipboard(currentDan.join(', '));
  if (ok) { setToast(`✅ Đã sao chép ${currentDan.length} số`); flashButton(0); }
  else { setToast('❌ Không sao chép được'); }
}

async function copyDanCompact() {
  if (!currentDan.length) { setToast('⚠️ Chưa có dàn đề'); return; }
  const ok = await writeClipboard(currentDan.join(' '));
  if (ok) { setToast(`✅ Đã sao chép (gọn) ${currentDan.length} số`); flashButton(1); }
  else { setToast('❌ Không sao chép được'); }
}

function flashButton(idx) {
  const btns = document.querySelectorAll('.btn-copy');
  const btn = btns[idx];
  if (!btn) return;
  const old = btn.textContent;
  btn.classList.add('copied');
  btn.textContent = '✅ Đã sao chép!';
  setTimeout(() => { btn.classList.remove('copied'); btn.textContent = old; }, 1500);
}

fetchState();
setInterval(fetchState, 3000);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


if __name__ == "__main__":
    if not HAS_CURL_CFFI:
        print("⚠️ Chưa cài curl_cffi (có thể bị 403). Cài: pip install curl_cffi")
    print("🚀 Web bot JOYBOY36 chạy tại http://0.0.0.0:5000")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
