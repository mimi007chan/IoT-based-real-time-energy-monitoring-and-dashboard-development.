from flask import Flask, render_template, jsonify, request, Response
import requests, time, hmac, hashlib, json, sqlite3, io, csv, threading
from datetime import datetime, timedelta

app = Flask(__name__)

# ------------- Tuya config -------------
ACCESS_ID     = 'n7a94wxgphkspwhctnmt'
ACCESS_SECRET = '0186f1038c8c4872b96474ac3ab91e43'
DEVICE_ID     = 'd7e067b67e398bcc85ogax'
BASE_URL      = 'https://openapi.tuyain.com'

# ------------- Database Path -------------
DB_PATH = '/home/mimi2mimi/mysite/power.db'

# ------------- DB init -------------
def init_db():
    print("Initializing DB at:", DB_PATH)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS readings (
            dt TEXT PRIMARY KEY,
            voltage REAL,
            current_mA INTEGER,
            power REAL
        )
    ''')
    conn.commit()
    conn.close()

init_db()

# ------------- Tuya Helpers -------------
def sign(method, path, body='', token=''):
    t = str(int(time.time() * 1000))
    msg = ACCESS_ID + (token or '') + t + f"{method}\n{hashlib.sha256(body.encode()).hexdigest()}\n\n{path}"
    sig = hmac.new(ACCESS_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest().upper()
    return t, sig

def get_token():
    t, sig = sign('GET', '/v1.0/token?grant_type=1')
    r = requests.get(BASE_URL + '/v1.0/token?grant_type=1',
                     headers={'client_id': ACCESS_ID, 'sign': sig, 't': t, 'sign_method': 'HMAC-SHA256'},
                     timeout=10)
    r.raise_for_status()
    return r.json()['result']['access_token']

def get_device_data():
    token = get_token()
    path = f'/v1.0/devices/{DEVICE_ID}/status'
    t, sig = sign('GET', path, '', token)
    headers = {'client_id': ACCESS_ID, 'access_token': token, 'sign': sig, 't': t, 'sign_method': 'HMAC-SHA256'}
    r = requests.get(BASE_URL + path, headers=headers, timeout=10)
    r.raise_for_status()
    data = r.json().get('result', [])
    switch = False
    voltage = 0.0
    current_mA = 0
    power = 0.0
    for d in data:
        code = d.get('code')
        val = d.get('value')
        if code == 'switch_1':
            switch = bool(val)
        elif code == 'cur_voltage':
            try: voltage = float(val)/10.0
            except: voltage = float(val)
        elif code == 'cur_current':
            try: current_mA = int(val)
            except: current_mA = int(float(val))
        elif code == 'cur_power':
            try: power = float(val)/10.0
            except: power = float(val)
    return voltage, current_mA, power, switch

# ------------- Background Collector Thread -------------
def collect_data_periodically():
    while True:
        try:
            voltage, current_mA, power, switch = get_device_data()
            dt = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            power_to_save = power if switch else 0.0
            current_to_save = current_mA if switch else 0
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            conn.execute('INSERT OR IGNORE INTO readings (dt, voltage, current_mA, power) VALUES (?,?,?,?)',
                         (dt, voltage, current_to_save, power_to_save))
            conn.commit()
            conn.close()
            print(f"[{dt}] V={voltage}V, I={current_to_save}mA, P={power_to_save}W, Switch={'ON' if switch else 'OFF'}")
        except Exception as e:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{now}] Collector error: {e}")
        time.sleep(15)

# Start background thread (daemon)
collector_thread = threading.Thread(target=collect_data_periodically, daemon=True)
collector_thread.start()

# ------------- API Endpoints -------------
@app.route('/api/live')
def api_live():
    try:
        voltage, current_mA, power, switch = get_device_data()
        return jsonify({
            'switch': switch,
            'power': power,
            'voltage': voltage,
            'current_mA': current_mA,
            'current_A': round(current_mA/1000.0, 3)
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/summary')
def api_summary():
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start_str = today_start.strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    energy_ws = (conn.execute("SELECT SUM(power) * 15 FROM readings WHERE dt >= ?", (start_str,)).fetchone()[0] or 0)
    runtime_seconds = (conn.execute("SELECT COUNT(*) * 15 FROM readings WHERE dt >= ? AND power > 0", (start_str,)).fetchone()[0] or 0)
    conn.close()
    energy_kwh = energy_ws / 3600.0 / 1000.0
    return jsonify({'today_energy_kwh': round(energy_kwh,2), 'daily_runtime_seconds': runtime_seconds})

@app.route('/api/history')
def api_history():
    date_str = request.args.get('date')
    if not date_str: return jsonify({'error': "date param required"}), 400
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT dt, voltage, current_mA, power FROM readings WHERE dt LIKE ? ORDER BY dt ASC",
                            (f"{date_str}%",)).fetchall()
        conn.close()
        result = [{'dt': r[0],'voltage': r[1],'current_mA': r[2],'power': r[3]} for r in rows]
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/switch', methods=['POST'])
def switch_power():
    on = request.json.get('on', False)
    try:
        token = get_token()
        body = json.dumps({"commands":[{"code":"switch_1","value":on}]})
        path = f'/v1.0/devices/{DEVICE_ID}/commands'
        t,sig = sign('POST', path, body, token)
        headers = {'client_id': ACCESS_ID,'access_token':token,'sign':sig,'t':t,'sign_method':'HMAC-SHA256','Content-Type':'application/json'}
        r = requests.post(BASE_URL + path, headers=headers, data=body, timeout=10)
        r.raise_for_status()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False,'error': str(e)}), 500

@app.route('/download')
def download_csv():
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT dt, voltage, current_mA, power FROM readings ORDER BY dt DESC").fetchall()
        conn.close()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Date-Time','Voltage (V)','Current (mA)','Power (W)'])
        writer.writerows(rows)
        output.seek(0)
        return Response(output, mimetype="text/csv", headers={"Content-Disposition":"attachment;filename=power_readings.csv"})
    except Exception as e:
        return f"Could not generate CSV: {e}", 500

@app.route('/')
def index():
    return render_template('dashboard.html', device_id=DEVICE_ID)

# ------------- WSGI -----------------
application = app
