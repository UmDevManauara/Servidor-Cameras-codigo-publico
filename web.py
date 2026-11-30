"""
web.py — Dashboard unificado Youmart Servidor
FTP + RTMP em uma única interface web (porta 5000)
"""
import os
import sys
import json
import glob
import time
import logging
import math
import threading
import re
import uuid
import secrets
import sqlite3
import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from flask import Flask, render_template, request, jsonify, send_file, Response
from flask_cors import CORS
from jinja2 import ChoiceLoader, FileSystemLoader

BASE     = os.path.dirname(os.path.abspath(__file__))
FTP_DIR  = os.path.join(BASE, 'FTP')
RTMP_DIR = os.path.join(BASE, 'RTMP')

for d in (FTP_DIR, RTMP_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

app = Flask(__name__, template_folder=os.path.join(BASE, 'templates'))
app.jinja_loader = ChoiceLoader([
    FileSystemLoader(os.path.join(BASE, 'templates')),
    FileSystemLoader(os.path.join(RTMP_DIR, 'templates')),
])

# CORS apenas para a rota pública da API externa
CORS(app, resources={r"/api/externo/*": {"origins": "*"}})

# ── API Key ────────────────────────────────────────────────────────
_API_KEY_FILE = os.path.join(BASE, "api_key.txt")

def _get_api_key():
    """Lê a API key do arquivo. Cria uma aleatória se não existir."""
    if os.path.exists(_API_KEY_FILE):
        return open(_API_KEY_FILE).read().strip()
    import secrets
    key = secrets.token_urlsafe(32)
    with open(_API_KEY_FILE, 'w') as f:
        f.write(key)
    return key

def _verificar_api_key():
    """Retorna True se a requisição tiver a API key correta."""
    chave = request.headers.get("X-API-Key") or request.args.get("api_key")
    return chave == _get_api_key()


# ── Silencia spam do console (HEVC/FFmpeg) ─────────────────────────

class _StreamFilter:
    _PADROES = [
        re.compile(r"Could not find ref with POC", re.IGNORECASE),
        re.compile(r"Error constructing the frame RPS", re.IGNORECASE),
    ]
    def __init__(self, stream):
        self.stream = stream
        self._buf   = ""
        self._lock  = threading.Lock()
    def write(self, data):
        with self._lock:
            self._buf += str(data)
            while "\n" in self._buf:
                linha, self._buf = self._buf.split("\n", 1)
                if not any(p.search(linha.strip()) for p in self._PADROES):
                    self.stream.write(linha + "\n")
    def flush(self):
        with self._lock:
            if self._buf:
                if not any(p.search(self._buf.strip()) for p in self._PADROES):
                    self.stream.write(self._buf)
                self._buf = ""
            self.stream.flush()
    def isatty(self): return getattr(self.stream, 'isatty', lambda: False)()
    def fileno(self): return getattr(self.stream, 'fileno', lambda: -1)()

if not isinstance(sys.stderr, _StreamFilter):
    sys.stderr = _StreamFilter(sys.stderr)
if not isinstance(sys.stdout, _StreamFilter):
    sys.stdout = _StreamFilter(sys.stdout)


# ── Silencia requests repetitivas do werkzeug ──────────────────────

class _FiltroFlask(logging.Filter):
    _SILENCIADAS = {'/api/snapshot_stream', '/api/system_stats', '/api/radar_gestao'}
    def filter(self, record):
        return not any(r in record.getMessage() for r in self._SILENCIADAS)

logging.getLogger('werkzeug').addFilter(_FiltroFlask())


# ── Caminhos e constantes ──────────────────────────────────────────

FTP_CAMERAS_FILE  = os.path.join(FTP_DIR, "cameras.json")
FTP_PENDING_FILE  = os.path.join(FTP_DIR, "pending.json")
FTP_LOG_FILE      = os.path.expanduser("~/.local/state/youmart/logs/ftp/ftp_cams.log")
LIMITES_FILE      = os.path.join(BASE, "limites.json")
LIMPEZA_ESTADO_FILE = os.path.join(BASE, "limpeza_autorizacoes.json")
PUBLIC_STATUS_TOKEN_FILE = os.path.expanduser(
    "~/.local/state/youmart/public_status_token"
)
FTP_ROOT          = "/mnt/Monitoramento/cameras"
RTMP_ROOT         = "/mnt/Monitoramento/RTMP"
RTMP_LOG_DIR      = "/mnt/Monitoramento/RTMP/Logs"
TIMEOUT_SEEN      = 180  # minutos sem filmagem FTP → offline
PUBLIC_FTP_NEW_HOURS = 72
CAMERA_MEDIA_CACHE_TTL_SEG = 60
RTMP_DB_PATH = os.path.join(RTMP_DIR, "modules", "youmart_nvr.db")
INTELBRAS_API_BASE = "http://127.0.0.1:18770"
INTELBRAS_API_KEY_FILE = "/opt/servidor-cameras"


def _intelbras_request(path, method="GET", timeout=35):
    """Acessa a API Intelbras pelo loopback sem enviar sua chave ao navegador."""
    try:
        with open(INTELBRAS_API_KEY_FILE, encoding="utf-8") as key_file:
            api_key = key_file.read().strip()
        req = urllib.request.Request(
            urllib.parse.urljoin(INTELBRAS_API_BASE + "/", path.lstrip("/")),
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response), response.status
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read().decode("utf-8"))
        except Exception:
            payload = {"error": f"API Intelbras respondeu HTTP {error.code}."}
        return payload, error.code
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        logging.getLogger("youmart_intelbras").warning("API Intelbras indisponível: %s", type(error).__name__)
        return {"error": "API Intelbras indisponível no servidor."}, 503

_CAMERA_MEDIA_CACHE = {}
_CAMERA_MEDIA_CACHE_LOCK = threading.Lock()
_DATA_PASTA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VIDEO_NOME_RE = re.compile(
    r"^(?P<inicio>\d{2}[.-]\d{2}[.-]\d{2})(?:-(?P<fim>\d{2}[.-]\d{2}[.-]\d{2}))?",
    re.IGNORECASE,
)
_VIDEO_EXTENSOES = (".dav", ".mp4", ".mkv", ".avi", ".mov")

# Leituras incrementais da placa de rede para o painel. A utilização considera
# a direção mais ocupada, pois a interface é full-duplex (2,5 Gb/s em cada sentido).
_NET_STATS_LOCK = threading.Lock()
_NET_STATS_PREV = {}
_DISK_STATS_LOCK = threading.Lock()
_DISK_STATS_PREV = {}
_MOTOR_RESTART_LOCK = threading.Lock()
_MOTOR_RESTART_STATE = {
    "status": "idle",
    "message": "Nenhum reinício em andamento",
    "started_at": None,
    "finished_at": None,
}


def _disk_usage_stats(path):
    """Atividade e espaço do volume, sem confundir um HDD ausente com o SSD raiz."""
    import psutil
    if path != "/" and not os.path.ismount(path):
        return {"available": False, "mount": path}
    usage = psutil.disk_usage(path)
    device = next((p.device for p in psutil.disk_partitions(all=False)
                   if os.path.realpath(p.mountpoint) == os.path.realpath(path)), None)
    block = os.path.basename(device) if device else None
    if block and os.path.exists(os.path.join("/sys/class/block", block, "partition")):
        block = os.path.basename(os.path.dirname(os.path.realpath(os.path.join("/sys/class/block", block))))

    activity_pct = read_mbps = write_mbps = 0.0
    if block:
        try:
            with open(os.path.join("/sys/class/block", block, "stat")) as f:
                fields = [int(v) for v in f.read().split()]
            # Linux block stat: setores lidos, setores escritos e ms com I/O ativo.
            read_sectors, write_sectors, io_ms = fields[2], fields[6], fields[9]
            now = time.monotonic()
            with _DISK_STATS_LOCK:
                previous = _DISK_STATS_PREV.get(block)
                _DISK_STATS_PREV[block] = (now, read_sectors, write_sectors, io_ms)
                if previous:
                    elapsed = now - previous[0]
                    if elapsed > 0:
                        read_mbps = max(0.0, (read_sectors - previous[1]) * 512 / elapsed / 1_000_000)
                        write_mbps = max(0.0, (write_sectors - previous[2]) * 512 / elapsed / 1_000_000)
                        activity_pct = min(100.0, max(0.0, io_ms - previous[3]) / (elapsed * 1000) * 100)
        except (OSError, ValueError, IndexError):
            pass

    gib = 1024 ** 3
    return {
        "available": True,
        "mount": path,
        "device": device,
        "block": block,
        "pct": round(activity_pct, 1),
        "storage_pct": round(usage.percent, 1),
        "read_mbps": round(read_mbps, 1),
        "write_mbps": round(write_mbps, 1),
        "total_gb": round(usage.total / gib, 1),
        "used_gb": round(usage.used / gib, 1),
        "free_gb": round(usage.free / gib, 1),
    }


def _network_usage_stats():
    """Taxas e ocupação atual da melhor interface física ativa encontrada."""
    sys_net = "/sys/class/net"
    preferred = os.environ.get("YOUMART_NETWORK_INTERFACE", "").strip()
    candidates = []
    try:
        names = os.listdir(sys_net)
    except OSError:
        names = []

    for name in names:
        if name == "lo":
            continue
        base = os.path.join(sys_net, name)
        # Bridges Docker, veth e interfaces virtuais não representam o tráfego
        # real da rede local. Uma interface explicitamente configurada continua
        # tendo prioridade, mesmo quando virtual.
        if name != preferred and not os.path.exists(os.path.join(base, "device")):
            continue
        try:
            with open(os.path.join(base, "operstate")) as f:
                state = f.read().strip()
            with open(os.path.join(base, "speed")) as f:
                link_mbps = int(f.read().strip())
            if state == "up" and link_mbps > 0:
                candidates.append((name != preferred, -link_mbps, name, link_mbps))
        except (OSError, ValueError):
            continue

    if not candidates:
        return {"available": False}
    _, _, interface, link_mbps = sorted(candidates)[0]
    base = os.path.join(sys_net, interface, "statistics")
    try:
        with open(os.path.join(base, "rx_bytes")) as f:
            rx_bytes = int(f.read().strip())
        with open(os.path.join(base, "tx_bytes")) as f:
            tx_bytes = int(f.read().strip())
    except (OSError, ValueError):
        return {"available": False, "interface": interface}

    now = time.monotonic()
    rx_mbps = tx_mbps = 0.0
    with _NET_STATS_LOCK:
        previous = _NET_STATS_PREV.get(interface)
        _NET_STATS_PREV[interface] = (now, rx_bytes, tx_bytes)
        if previous:
            elapsed = now - previous[0]
            if elapsed > 0:
                rx_mbps = max(0.0, (rx_bytes - previous[1]) * 8 / elapsed / 1_000_000)
                tx_mbps = max(0.0, (tx_bytes - previous[2]) * 8 / elapsed / 1_000_000)

    pct = min(100.0, max(rx_mbps, tx_mbps) / link_mbps * 100)
    return {
        "available": True,
        "interface": interface,
        "link_mbps": link_mbps,
        "rx_mbps": round(rx_mbps, 1),
        "tx_mbps": round(tx_mbps, 1),
        "pct": round(pct, 1),
    }
TIMEOUT_UPLOAD    = 120  # fallback quando last_seen ainda não existe
LIMITE_PADRAO_GB  = 128.0
USO_CACHE_TTL_SEG = 300
USO_CACHE_BUDGET_SEG = 8.0
USO_CACHE_POR_PASTA_SEG = 0.35
_uso_gb_cache = {}
_uso_gb_cache_lock = threading.Lock()
_uso_gb_em_calculo: set = set()
_uso_gb_em_calculo_lock = threading.Lock()
_tarefas_exclusao: dict = {}
_tarefas_exclusao_lock = threading.Lock()
_cameras_em_exclusao: set = set()
_cameras_em_exclusao_lock = threading.Lock()


# ── Helpers ────────────────────────────────────────────────────────

def _load_json(path, fallback):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return fallback


def _save_json(path, data):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _public_status_token():
    """Token fora do repositorio para a pagina publica somente leitura."""
    try:
        with open(PUBLIC_STATUS_TOKEN_FILE, encoding="utf-8") as handle:
            token = handle.read().strip()
            if token:
                return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    os.makedirs(os.path.dirname(PUBLIC_STATUS_TOKEN_FILE), exist_ok=True)
    with open(PUBLIC_STATUS_TOKEN_FILE, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.chmod(PUBLIC_STATUS_TOKEN_FILE, 0o600)
    return token


def _public_status_authorized(token):
    return bool(token) and secrets.compare_digest(token, _public_status_token())


def _calcular_uso_gb(pasta):
    try:
        total = sum(
            os.path.getsize(os.path.join(r, arq))
            for r, _, arquivos in os.walk(pasta)
            for arq in arquivos
        )
        return round(total / 1024 ** 3, 2)
    except Exception:
        return 0.0


def _iniciar_calculo_uso_background(chave):
    """Dispara thread para calcular o uso de disco sem timeout e atualizar o cache."""
    with _uso_gb_em_calculo_lock:
        if chave in _uso_gb_em_calculo:
            return
        _uso_gb_em_calculo.add(chave)

    def _worker():
        try:
            gb = _calcular_uso_gb(chave)
            with _uso_gb_cache_lock:
                _uso_gb_cache[chave] = {"gb": gb, "ts": time.monotonic()}
        finally:
            with _uso_gb_em_calculo_lock:
                _uso_gb_em_calculo.discard(chave)

    threading.Thread(target=_worker, daemon=True, name=f"uso-{chave[-20:]}").start()


def _calcular_uso_gb_cacheado(pasta, prazo_final=None):
    chave = os.path.abspath(os.path.normpath(str(pasta or "")))
    agora = time.monotonic()
    with _uso_gb_cache_lock:
        cache = _uso_gb_cache.get(chave)
        if cache and agora - cache["ts"] <= USO_CACHE_TTL_SEG:
            return cache["gb"], False

    limite = agora + USO_CACHE_POR_PASTA_SEG
    if prazo_final is not None:
        limite = min(limite, prazo_final)

    if prazo_final is not None and agora >= prazo_final:
        with _uso_gb_cache_lock:
            cache = _uso_gb_cache.get(chave)
        if not cache:
            _iniciar_calculo_uso_background(chave)
        return (cache["gb"], True) if cache else (0.0, True)

    try:
        total = 0
        for raiz, _, arquivos in os.walk(chave):
            if time.monotonic() > limite:
                raise TimeoutError
            for arq in arquivos:
                try:
                    total += os.path.getsize(os.path.join(raiz, arq))
                except FileNotFoundError:
                    pass
        gb = round(total / 1024 ** 3, 2)
        with _uso_gb_cache_lock:
            _uso_gb_cache[chave] = {"gb": gb, "ts": time.monotonic()}
        return gb, False
    except TimeoutError:
        with _uso_gb_cache_lock:
            cache = _uso_gb_cache.get(chave)
        if not cache:
            _iniciar_calculo_uso_background(chave)
        return (cache["gb"], True) if cache else (0.0, True)
    except Exception:
        return 0.0, True


def _atualizar_cache_uso(pasta, uso_bytes=None):
    """Invalida ou atualiza imediatamente o cache depois de uma limpeza."""
    chave = os.path.abspath(os.path.normpath(str(pasta or "")))
    with _uso_gb_cache_lock:
        if uso_bytes is None:
            _uso_gb_cache.pop(chave, None)
        else:
            _uso_gb_cache[chave] = {
                "gb": round(max(0, uso_bytes) / 1024 ** 3, 2),
                "ts": time.monotonic(),
            }


def _arquivo_e_video(nome):
    """Aceita vídeos concluídos e arquivos de vídeo ainda em recebimento."""
    nome = nome.lower()
    if nome.endswith((".idx", ".idx_")):
        return False
    limpo = nome.rstrip("_")
    if limpo.endswith(".part"):
        limpo = limpo[:-5]
    return limpo.endswith(_VIDEO_EXTENSOES)


def _pastas_data_mais_recentes(raiz):
    """Localiza somente a data mais nova nos níveis curtos usados por FTP/RTMP."""
    encontradas = []
    fila = [(raiz, 0)]
    while fila:
        pasta, nivel = fila.pop()
        try:
            entradas = list(os.scandir(pasta))
        except OSError:
            continue
        for entrada in entradas:
            try:
                if not entrada.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if _DATA_PASTA_RE.match(entrada.name):
                encontradas.append((entrada.name, entrada.path))
            elif nivel < 1:
                fila.append((entrada.path, nivel + 1))
    if not encontradas:
        return []
    data_mais_nova = max(data for data, _ in encontradas)
    return [(data, pasta) for data, pasta in encontradas if data == data_mais_nova]


def _horario_video(data_pasta, nome, mtime):
    """Obtém o final da filmagem pelo nome; usa mtime para arquivo em andamento."""
    ativo = nome.lower().endswith(("_", ".part")) or "temporario" in nome.lower()
    match = _VIDEO_NOME_RE.match(nome)
    if ativo or not match:
        return datetime.fromtimestamp(mtime)
    horario = match.group("fim") or match.group("inicio")
    try:
        horario = horario.replace(".", ":").replace("-", ":")
        fim = datetime.strptime(f"{data_pasta} {horario}", "%Y-%m-%d %H:%M:%S")
        if match.group("fim"):
            inicio_txt = match.group("inicio").replace(".", ":").replace("-", ":")
            inicio = datetime.strptime(f"{data_pasta} {inicio_txt}", "%Y-%m-%d %H:%M:%S")
            if fim < inicio:
                fim += timedelta(days=1)
        return fim
    except ValueError:
        return datetime.fromtimestamp(mtime)


def _consultar_ultima_filmagem(raiz):
    """Consulta a filmagem mais nova sem percorrer datas históricas."""
    melhor = None
    for data_pasta, pasta in _pastas_data_mais_recentes(raiz):
        for atual, _, arquivos in os.walk(pasta):
            for nome in arquivos:
                if not _arquivo_e_video(nome):
                    continue
                caminho = os.path.join(atual, nome)
                try:
                    stat = os.stat(caminho)
                except OSError:
                    continue
                momento = _horario_video(data_pasta, nome, stat.st_mtime)
                item = {
                    "momento": momento,
                    "arquivo": caminho,
                    "em_andamento": nome.lower().endswith(("_", ".part")) or "temporario" in nome.lower(),
                }
                if melhor is None or item["momento"] > melhor["momento"]:
                    melhor = item
    return melhor


def _ultima_filmagem_cacheada(tipo, nome):
    chave = (tipo, nome)
    agora_mono = time.monotonic()
    with _CAMERA_MEDIA_CACHE_LOCK:
        cache = _CAMERA_MEDIA_CACHE.get(chave)
        if cache and agora_mono - cache["ts"] <= CAMERA_MEDIA_CACHE_TTL_SEG:
            return cache["valor"]
    raiz = os.path.join(FTP_ROOT if tipo == "ftp" else RTMP_ROOT, nome)
    valor = _consultar_ultima_filmagem(raiz)
    with _CAMERA_MEDIA_CACHE_LOCK:
        _CAMERA_MEDIA_CACHE[chave] = {"ts": agora_mono, "valor": valor}
    return valor


def _eventos_rtmp_abertos():
    """Retorna o início e o motivo da queda RTMP atualmente aberta por câmera."""
    if not os.path.exists(RTMP_DB_PATH):
        return {}
    try:
        conn = sqlite3.connect(f"file:{RTMP_DB_PATH}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT camera, MIN(ficou_offline) AS offline_desde,
                   GROUP_CONCAT(DISTINCT motivo) AS motivos
            FROM eventos_disponibilidade
            WHERE voltou_online IS NULL
            GROUP BY camera
        """).fetchall()
        conn.close()
        return {
            row["camera"]: {
                "offline_desde": row["offline_desde"],
                "motivo_offline": row["motivos"] or "stream_ausente",
            }
            for row in rows
        }
    except (OSError, sqlite3.Error):
        return {}


def _campos_tempo_camera(online, ultima_filmagem=None, offline_desde=None):
    agora = datetime.now()
    ultima = ultima_filmagem["momento"] if ultima_filmagem else None
    inicio_offline = None
    if not online:
        if offline_desde:
            try:
                inicio_offline = datetime.fromisoformat(str(offline_desde)[:19])
            except (TypeError, ValueError):
                inicio_offline = None
        inicio_offline = inicio_offline or ultima
    return {
        "ultima_filmagem_em": ultima.isoformat(timespec="seconds") if ultima else "",
        "ultima_filmagem_arquivo": ultima_filmagem["arquivo"] if ultima_filmagem else "",
        "filmagem_em_andamento": bool(ultima_filmagem and ultima_filmagem["em_andamento"]),
        "offline_desde": inicio_offline.isoformat(timespec="seconds") if inicio_offline else "",
        "offline_segundos": max(0, round((agora - inicio_offline).total_seconds())) if inicio_offline else None,
    }


def _ftp_cameras_com_status():
    cameras = _load_json(FTP_CAMERAS_FILE, {})
    limites = _carregar_limites()
    limite_padrao = float(limites.get("__padrao__", LIMITE_PADRAO_GB))
    agora   = datetime.now()
    resultado = []
    for key, cam in cameras.items():
        ultima_filmagem = _ultima_filmagem_cacheada("ftp", key)
        ultima_atividade = ultima_filmagem["momento"] if ultima_filmagem else None
        if not ultima_atividade:
            try:
                valor = cam.get("last_seen") or cam.get("last_upload", "")
                ultima_atividade = datetime.fromisoformat(valor) if valor else None
            except (TypeError, ValueError):
                ultima_atividade = None
        online = bool(
            ultima_atividade and
            (agora - ultima_atividade) < timedelta(minutes=TIMEOUT_SEEN)
        )
        try:
            tempo = _campos_tempo_camera(online, ultima_filmagem)
            if ultima_atividade and not ultima_filmagem:
                tempo["ultima_filmagem_em"] = ultima_atividade.isoformat(timespec="seconds")
                if not online:
                    tempo["offline_desde"] = tempo["ultima_filmagem_em"]
                    tempo["offline_segundos"] = max(0, round((agora - ultima_atividade).total_seconds()))
        except Exception:
            tempo = _campos_tempo_camera(online, ultima_filmagem)
        item = {
            "nome":        key,
            "apelido":     cam.get("apelido", key),
            "last_seen":   cam.get("last_seen", ""),
            "last_upload": cam.get("last_upload", ""),
            "first_seen":  cam.get("first_seen", ""),
            "last_file":   cam.get("last_file", ""),
            "condominio":  cam.get("condominio", ""),
            "limite_gb":   float(limites.get(f"ftp:{key}", limite_padrao)),
            "online":      online,
            "tipo":        "ftp",
        }
        item.update(tempo)
        resultado.append(item)
    return resultado


def _carregar_limites():
    return _load_json(LIMITES_FILE, {"__padrao__": LIMITE_PADRAO_GB})


def _salvar_limites(limites):
    _save_json(LIMITES_FILE, limites)


# ── Páginas ────────────────────────────────────────────────────────

@app.route('/')
def dashboard():
    return render_template('dashboard.html')


@app.route('/ftp')
def ftp_page():
    return render_template('ftp.html')


@app.route('/grid')
def grid_page():
    return render_template('grid.html')


@app.route('/camera/<path:nome>')
def camera_live_page(nome):
    return render_template('camera_live.html', camera_nome=nome)


@app.route('/cadastrar')
def cadastrar_page():
    return render_template('cadastrar.html')


@app.route('/gerenciar')
def gerenciar_page():
    return render_template('gerenciar.html')


@app.route('/armazenamento')
def armazenamento_page():
    return render_template('armazenamento.html')


@app.route('/logs')
def logs_page():
    return render_template('logs.html')


@app.route('/interfaces')
def interfaces_page():
    return render_template('interfaces.html')


@app.route('/api-youmart/atividades')
def api_youmart_activities_page():
    return render_template('api_youmart_activities.html')


@app.route('/api-youmart')
def api_youmart_page():
    return render_template('api_youmart.html')


@app.route('/api-youmart/analise')
def api_youmart_analysis_page():
    return render_template('api_youmart_analysis.html')


@app.route('/api/api-youmart/analise')
def api_youmart_analysis_data():
    from api_recording_analysis import analysis_view
    return jsonify(analysis_view())


@app.route('/api/api-youmart/cameras', methods=['GET', 'POST'])
def api_youmart_cameras():
    import api_recording_collector as collector
    if request.method == 'GET':
        return jsonify(collector.status())
    if not request.is_json:
        return jsonify({'error': 'Envie dados JSON'}), 415
    data = request.get_json(silent=True) or {}
    try:
        collector.configure(str(data.get('serial', '')), str(data.get('name', '')),
                            apelido=str(data.get('apelido', '')))
    except (ValueError, OSError) as error:
        return jsonify({'error': str(error)}), 400
    return jsonify({'ok': True})


@app.route('/api/api-youmart/cameras/<path:serial>/apelido', methods=['PATCH'])
def api_youmart_set_apelido(serial):
    import api_recording_collector as collector
    if not request.is_json:
        return jsonify({'error': 'Envie dados JSON'}), 415
    data = request.get_json(silent=True) or {}
    try:
        collector.set_apelido(serial, str(data.get('apelido', '')))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    return jsonify({'ok': True})


@app.route('/api/api-youmart/coleta/<action>', methods=['POST'])
def api_youmart_collection_control(action):
    if action not in {'pausar', 'retomar'}:
        return jsonify({'error': 'Ação inválida'}), 404
    import api_recording_collector as collector
    collector.set_all_paused(action == 'pausar')
    return jsonify({'ok': True, 'paused': action == 'pausar'})


@app.route('/api/api-youmart/cameras/<path:serial>', methods=['DELETE'])
def api_youmart_disable_camera(serial):
    import api_recording_collector as collector
    collector.disable(serial)
    return jsonify({'ok': True})


@app.route('/api/api-youmart/atividades')
def api_youmart_activities():
    from api_recording_events import recent_events
    try:
        limit = min(max(int(request.args.get('n', 200)), 1), 500)
    except ValueError:
        limit = 200
    return jsonify({'events': recent_events(limit)})


@app.before_request
def _api_youmart_lan_only():
    """The main dashboard can be proxied publicly; camera import is LAN-only."""
    if not (request.path.startswith('/api-youmart') or
            request.path.startswith('/api/api-youmart')):
        return None
    if _api_youmart_host_allowed():
        return None
    return jsonify({'error': 'API Youmart disponivel somente pelo IP da rede local'}), 403


def _api_youmart_host_allowed():
    host = request.host.split(':', 1)[0].lower()
    if host == 'localhost':
        return True
    try:
        address = ipaddress.ip_address(host)
        if address.is_loopback or address in ipaddress.ip_network('192.168.15.0/24'):
            return True
    except ValueError:
        pass
    return False


@app.route('/api/intelbras/status')
def api_intelbras_status():
    payload, status = _intelbras_request('/api/status')
    return jsonify(payload), status


@app.route('/api/intelbras/cameras')
def api_intelbras_cameras():
    payload, status = _intelbras_request('/api/cameras')
    return jsonify(payload), status


@app.route('/api/intelbras/sync', methods=['POST'])
def api_intelbras_sync():
    payload, status = _intelbras_request('/api/sync', method='POST', timeout=60)
    return jsonify(payload), status


@app.route('/api/intelbras/interface/<path:serial>', methods=['POST', 'DELETE'])
def api_intelbras_interface(serial):
    encoded = urllib.parse.quote(serial.strip(), safe='')
    payload, status = _intelbras_request(
        f'/api/interface/{encoded}', method=request.method, timeout=90
    )
    return jsonify(payload), status


@app.route('/status-publico/<token>')
def public_status_page(token):
    if not _public_status_authorized(token):
        return "Página não encontrada", 404
    response = Response(render_template('status_publico.html', token=token))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@app.route('/api/status-publico/<token>')
def api_public_status(token):
    """Resumo mínimo; consulta o radar apenas enquanto a página estiver aberta."""
    if not _public_status_authorized(token):
        return jsonify({"erro": "não encontrado"}), 404

    cameras = []
    eventos_abertos = _eventos_rtmp_abertos()
    try:
        from modules.adicionar_camera import obter_gestao_cameras
        for camera in obter_gestao_cameras():
            identificador = str(camera.get('nome') or '')
            cadastrada = bool(camera.get('cadastrada'))
            radar_status = str(camera.get('status', 'OFFLINE')).upper()
            status = 'NOVO' if not cadastrada else ('ONLINE' if radar_status == 'ON' else 'OFFLINE')
            evento = eventos_abertos.get(identificador, {}) if status == 'OFFLINE' else {}
            item = {
                'nome': str(camera.get('apelido') or camera.get('nome') or ''),
                'identificador': identificador,
                'condominio': str(camera.get('condominio') or ''),
                'tipo': 'RTMP',
                'status': status,
            }
            item.update(_campos_tempo_camera(
                status == 'ONLINE',
                _ultima_filmagem_cacheada('rtmp', identificador),
                evento.get('offline_desde'),
            ))
            cameras.append(item)
    except Exception:
        logging.getLogger('youmart_public_status').exception('Falha ao consultar radar RTMP')

    try:
        for camera in _ftp_cameras_com_status():
            novo = False
            first_seen = camera.get('first_seen')
            if first_seen:
                try:
                    novo = datetime.now() - datetime.fromisoformat(first_seen) < timedelta(
                        hours=PUBLIC_FTP_NEW_HOURS
                    )
                except (TypeError, ValueError):
                    pass
            cameras.append({
                'nome': str(camera.get('apelido') or camera.get('nome') or ''),
                'identificador': str(camera.get('nome') or ''),
                'condominio': str(camera.get('condominio') or ''),
                'tipo': 'FTP',
                'status': 'NOVO' if novo else ('ONLINE' if camera.get('online') else 'OFFLINE'),
                'offline_desde': camera.get('offline_desde', ''),
                'offline_segundos': camera.get('offline_segundos'),
            })
    except Exception:
        logging.getLogger('youmart_public_status').exception('Falha ao consultar status FTP')

    prioridade = {'NOVO': 0, 'OFFLINE': 1, 'ONLINE': 2}
    cameras.sort(key=lambda item: (
        prioridade.get(item['status'], 9),
        -(item.get('offline_segundos') or -1) if item['status'] == 'OFFLINE' else 0,
        item['nome'].casefold(),
        item['tipo'],
    ))
    grupos = {}
    for item in cameras:
        if item['status'] == 'NOVO':
            continue
        condominio = item.get('condominio') or 'Sem condomínio'
        grupo = grupos.setdefault(condominio, {
            'nome': condominio,
            'novo': 0,
            'online': 0,
            'offline': 0,
            'total': 0,
            'cameras': [],
        })
        grupo['total'] += 1
        grupo[item['status'].lower()] = grupo.get(item['status'].lower(), 0) + 1
        grupo['cameras'].append(item)
    condominios = list(grupos.values())
    for grupo in condominios:
        grupo['cameras'].sort(key=lambda item: (
            prioridade.get(item['status'], 9),
            -(item.get('offline_segundos') or -1) if item['status'] == 'OFFLINE' else 0,
            item['nome'].casefold(),
            item['tipo'],
        ))
    condominios.sort(key=lambda grupo: (
        grupo['nome'].casefold() == 'sem condomínio',
        0 if grupo['offline'] else 1,
        -grupo['offline'],
        grupo['nome'].casefold(),
    ))
    totais = {
        'novo': sum(item['status'] == 'NOVO' for item in cameras),
        'online': sum(item['status'] == 'ONLINE' for item in cameras),
        'offline': sum(item['status'] == 'OFFLINE' for item in cameras),
        'total': len(cameras),
    }
    response = jsonify({
        'atualizado_em': datetime.now().astimezone().isoformat(timespec='seconds'),
        'totais': totais,
        'condominios': condominios,
        'cameras': cameras,
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


# ── API: Dashboard (FTP + RTMP combinado) ─────────────────────────

@app.route('/api/cameras_todas')
def api_cameras_todas():
    ftp  = _ftp_cameras_com_status()
    rtmp = []
    eventos_abertos = _eventos_rtmp_abertos()
    try:
        from modules.adicionar_camera import obter_gestao_cameras
        for c in obter_gestao_cameras():
            nome = c.get("nome", "")
            online = c.get("status") == "ON"
            ultima_filmagem = _ultima_filmagem_cacheada("rtmp", nome)
            evento = eventos_abertos.get(nome, {}) if not online else {}
            item = {
                "nome":     nome,
                "apelido":  nome,
                "url":      c.get("url", ""),
                "online":   online,
                "gravando": c.get("gravando", False),
                "tipo":     "rtmp",
                "motivo_offline": evento.get("motivo_offline", "stream_ausente") if not online else "",
            }
            item.update(_campos_tempo_camera(
                online,
                ultima_filmagem,
                evento.get("offline_desde"),
            ))
            rtmp.append(item)
    except Exception:
        pass

    return jsonify({"ftp": ftp, "rtmp": rtmp})


# ── API: FTP ───────────────────────────────────────────────────────

@app.route('/api/ftp_cameras')
def api_ftp_cameras():
    cameras = _ftp_cameras_com_status()
    return jsonify({"cameras": cameras})


@app.route('/api/ftp_cadastrar', methods=['POST'])
def api_ftp_cadastrar():
    dados   = request.json or {}
    key     = dados.get("dir_remoto", "")
    apelido = dados.get("apelido", key)
    if not key:
        return jsonify({"erro": "dir_remoto obrigatório"}), 400
    cameras = _load_json(FTP_CAMERAS_FILE, {})
    cameras.setdefault(key, {"last_upload": "", "last_file": ""})["apelido"] = apelido
    _save_json(FTP_CAMERAS_FILE, cameras)
    pending = _load_json(FTP_PENDING_FILE, {})
    pending.pop(key, None)
    _save_json(FTP_PENDING_FILE, pending)
    return jsonify({"status": "sucesso"})


@app.route('/api/logs_ftp')
def api_logs_ftp():
    n = int(request.args.get("n", 200))
    try:
        with open(FTP_LOG_FILE, 'r', encoding='utf-8', errors='ignore') as f:
            linhas = f.readlines()[-n:]
        return jsonify({"logs": [l.rstrip() for l in linhas]})
    except Exception:
        return jsonify({"logs": []})


# ── API: RTMP ──────────────────────────────────────────────────────

@app.route('/api/radar_gestao')
def api_radar_gestao():
    from modules.adicionar_camera import obter_gestao_cameras, listar_cameras_salvas
    from modules.log_sistema import atualizar_disponibilidade
    cameras = obter_gestao_cameras()
    try:
        nomes_salvos = [c.get("nome") for c in listar_cameras_salvas()]
        nomes_online = [c.get("nome") for c in cameras if c.get("status") == "ON"]
        atualizar_disponibilidade(nomes_online, nomes_salvos)
    except Exception:
        pass
    return jsonify(cameras)


@app.route('/api/camera_telemetria')
def api_camera_telemetria():
    nome = request.args.get("nome", "").strip()
    if not nome:
        return jsonify({"erro": "Câmera não informada"}), 400
    from modules.adicionar_camera import listar_cameras_salvas
    camera = next(
        (item for item in listar_cameras_salvas() if item.get("nome") == nome),
        None,
    )
    if camera is None:
        return jsonify({"erro": "Câmera não encontrada", "camera": nome}), 404
    ia_habilitada = bool(camera.get("usar_ia"))
    try:
        import motor_central as mc
        worker = mc.obter_telemetria_camera(nome)
    except Exception:
        worker = None
    if worker is None:
        # Câmeras deliberadamente sem IA não possuem worker no motor, mas o
        # vídeo ao vivo continua disponível pelo MediaMTX.
        try:
            from modules.adicionar_camera import obter_gestao_cameras
            online = any(
                item.get("nome") == nome and item.get("status") == "ON"
                for item in obter_gestao_cameras()
            )
        except Exception:
            online = False
        worker = {
            "camera": nome,
            "connected": online,
            "recording": False,
            "video_fps": 0.0,
            "video_codec": "",
            "audio": False,
            "width": 0,
            "height": 0,
            "ai_state": "disabled" if not ia_habilitada else "unavailable",
        }
    worker["ai_enabled"] = ia_habilitada
    return jsonify(worker)


@app.route('/api/cameras_salvas')
def api_cameras_salvas():
    from modules.adicionar_camera import listar_cameras_salvas
    return jsonify(listar_cameras_salvas())


@app.route('/api/salvar_camera', methods=['POST'])
def api_salvar_camera():
    from modules.adicionar_camera import salvar_camera
    dados = request.json
    salvar_camera(dados)
    nome = dados.get("nome", "")
    if nome:
        try:
            from motor_central import reiniciar_camera
            reiniciar_camera(nome)
        except Exception:
            pass
    return jsonify({"status": "sucesso"})


@app.route('/api/excluir_camera/<nome>', methods=['DELETE'])
def api_excluir_camera(nome):
    from modules.adicionar_camera import excluir_camera
    excluir_camera(nome)
    return jsonify({"status": "sucesso"})


@app.route('/api/listar_pastas')
def api_listar_pastas():
    caminho = request.args.get('caminho', '/').strip() or '/'
    if not os.path.isdir(caminho):
        return jsonify({"erro": "Caminho inválido"}), 400
    try:
        pastas = sorted([
            {"nome": i, "caminho_absoluto": os.path.join(caminho, i)}
            for i in os.listdir(caminho)
            if os.path.isdir(os.path.join(caminho, i)) and not i.startswith('.')
        ], key=lambda x: x['nome'].lower())
    except PermissionError:
        return jsonify({"erro": "Sem permissão"}), 403
    caminho_pai = os.path.dirname(caminho.rstrip('/')) or '/'
    return jsonify({"sucesso": True, "caminho_atual": caminho, "caminho_pai": caminho_pai, "pastas": pastas})


@app.route('/api/teste_gravacao', methods=['POST'])
def api_teste_gravacao():
    from modules.adicionar_camera import fazer_teste_gravacao
    d = request.json or {}
    if not d.get("url"):
        return jsonify({"sucesso": False, "erro": "URL não informada"}), 400
    return jsonify(fazer_teste_gravacao(
        d.get("nome", "camera"), d.get("url"), d.get("encoder", "copy"),
        int(d.get("duracao", 5)), int(d.get("qualidade", 5)),
        float(d.get("ts_x", 5)), float(d.get("ts_y", 5))
    ))


@app.route('/api/snapshot_stream')
def api_snapshot_stream():
    nome = request.args.get("nome", "").strip()
    url  = request.args.get("url", "").strip()
    try:
        from motor_central import obter_snapshot_camera
        dados = obter_snapshot_camera(nome=nome) if nome else obter_snapshot_camera(url=url) if url else None
        if not dados:
            return jsonify({"erro": "Snapshot indisponível"}), 503
        return send_file(__import__('io').BytesIO(dados), mimetype='image/jpeg')
    except Exception as e:
        return jsonify({"erro": str(e)}), 503


@app.route('/api/logs_recentes')
def api_logs_recentes():
    n = int(request.args.get("n", 100))
    try:
        from motor_central import obter_logs_recentes
        return jsonify({"logs": obter_logs_recentes(n)})
    except Exception:
        pass
    try:
        arquivos = sorted(glob.glob(os.path.join(RTMP_LOG_DIR, "youmart_*.log")))
        if arquivos:
            with open(arquivos[-1], 'r', encoding='utf-8', errors='ignore') as f:
                linhas = f.readlines()[-n:]
            return jsonify({"logs": [l.rstrip() for l in linhas]})
    except Exception:
        pass
    return jsonify({"logs": []})


@app.route('/api/logs_rtmp')
def api_logs_rtmp():
    n = int(request.args.get("n", 200))
    try:
        from motor_central import obter_logs_rtmp
        return jsonify({"logs": obter_logs_rtmp(n)})
    except Exception:
        return jsonify({"logs": []})


@app.route('/api/logs_nvidia')
def api_logs_nvidia():
    n = int(request.args.get("n", 300))
    try:
        from motor_central import obter_logs_nvidia
        return jsonify({"logs": obter_logs_nvidia(n)})
    except Exception:
        return jsonify({"logs": []})


# ── API: System stats ──────────────────────────────────────────────

@app.route('/api/publication_status')
def api_publication_status():
    """Resumo somente leitura da fila do Motor C para o Dashboard."""
    database_path = '/tmp/youmart-plan-c/state.sqlite3'
    if not os.path.isfile(database_path):
        return jsonify({'available': False})
    try:
        uri = 'file:' + urllib.parse.quote(database_path) + '?mode=ro'
        with sqlite3.connect(uri, uri=True, timeout=2) as database:
            database.row_factory = sqlite3.Row
            counts = {row['state']: row['total'] for row in database.execute(
                'SELECT state, count(*) AS total FROM publication_jobs GROUP BY state')}
            oldest = database.execute("""SELECT MIN(r.started_at) FROM publication_jobs j
                LEFT JOIN recordings r ON r.recording_id=j.recording_id
                WHERE j.state='pending'""").fetchone()[0]
            cutoff = (datetime.now().astimezone() - timedelta(hours=1)).isoformat(timespec='seconds')
            done_hour = database.execute("""SELECT count(*) FROM publication_jobs
                WHERE state='done' AND updated_at>=?""", (cutoff,)).fetchone()[0]
            arrived_hour = database.execute("""SELECT count(*) FROM recordings
                WHERE finished_at>=?""", (cutoff,)).fetchone()[0]
        age_seconds = None
        if oldest:
            age_seconds = max(0, int((datetime.now().astimezone() -
                                      datetime.fromisoformat(oldest)).total_seconds()))
        pending = counts.get('pending', 0)
        net_rate = done_hour - arrived_hour
        return jsonify({
            'available': True, 'pending': pending,
            'processing': counts.get('processing', 0), 'failed': counts.get('failed', 0),
            'oldest_age_seconds': age_seconds, 'done_last_hour': done_hour,
            'arrived_last_hour': arrived_hour,
            'trend': 'falling' if net_rate > 0 else 'rising' if net_rate < 0 else 'stable',
            'eta_hours': round(pending / net_rate, 1) if pending and net_rate > 0 else None,
        })
    except (sqlite3.Error, ValueError, OSError) as exc:
        app.logger.warning('Falha ao consultar fila de publicacao: %s', type(exc).__name__)
        return jsonify({'available': False}), 503

@app.route('/api/system_stats')
def api_system_stats():
    import psutil, subprocess
    stats = {
        "cpu_pct":      psutil.cpu_percent(interval=0.5),
        "ram_total_gb": round(psutil.virtual_memory().total / 1024 ** 3, 1),
        "ram_usada_gb": round(psutil.virtual_memory().used  / 1024 ** 3, 1),
        "ram_pct":      psutil.virtual_memory().percent,
        "gpu_pct":      None,
        "gpu_vram_mb":  None,
        "gpu_vram_total": None,
        "gpu_temp":     None,
        "gpu_power_w":  None,
        "ssd":          _disk_usage_stats("/"),
        "hdd":          _disk_usage_stats("/mnt/Monitoramento"),
        "disks": [
            {"name": "HD 4 TB", **_disk_usage_stats("/mnt/monitoramento-4tb")},
            {"name": "HD 12 TB", **_disk_usage_stats("/mnt/monitoramento-12tb")},
        ],
        "network":      _network_usage_stats(),
    }
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5
        )
        if r.returncode == 0:
            p = [x.strip() for x in r.stdout.strip().split(",")]
            stats.update(gpu_pct=float(p[0]), gpu_vram_mb=float(p[1]),
                         gpu_vram_total=float(p[2]), gpu_temp=float(p[3]), gpu_power_w=float(p[4]))
        else:
            stats["gpu_erro"] = r.stderr.strip() or "nvidia-smi indisponivel"
    except Exception as e:
        stats["gpu_erro"] = str(e)
    try:
        from motor_central import obter_status_motor
        stats["gravacoes_ativas"] = obter_status_motor()["cameras_gravando"]
    except Exception:
        stats["gravacoes_ativas"] = 0
    return jsonify(stats)


# ── API: Analytics RTMP ────────────────────────────────────────────

@app.route('/api/dashboard_diario')
def api_dashboard_diario():
    from modules.log_sistema import obter_resumo_diario
    return jsonify(obter_resumo_diario(request.args.get("data")))


@app.route('/api/dashboard_ranking')
def api_dashboard_ranking():
    from modules.log_sistema import obter_ranking_movimento
    return jsonify(obter_ranking_movimento(request.args.get("data"), int(request.args.get("limite", 10))))


@app.route('/api/dashboard_atividade_hora')
def api_dashboard_atividade_hora():
    from modules.log_sistema import obter_atividade_por_hora
    return jsonify(obter_atividade_por_hora(request.args.get("data")))


@app.route('/api/disponibilidade_mes')
def api_disponibilidade_mes():
    from modules.log_sistema import obter_disponibilidade_mes
    agora = datetime.now()
    return jsonify(obter_disponibilidade_mes(ano=agora.year, mes=agora.month))


@app.route('/api/dashboard_uptime')
def api_dashboard_uptime():
    from modules.log_sistema import obter_uptime_cameras
    return jsonify(obter_uptime_cameras(int(request.args.get("dias", 7))))


def _normalizar_tipo_relatorio(tipo):
    tipo = (tipo or "queda_camera").strip()
    if tipo in ("queda", "quedas", "queda_camera", "rtmp"):
        return "queda_camera"
    if tipo in ("atividade", "atividade_camera", "movimento", "gravacoes"):
        return "atividade_camera"
    return ""


def _camera_online_atual(camera):
    try:
        from modules.adicionar_camera import obter_gestao_cameras
        for item in obter_gestao_cameras():
            if item.get("nome") == camera:
                return item.get("status") == "ON"
    except Exception:
        pass
    return None


def _obter_relatorio_camera(camera, tipo, dias):
    from modules.log_sistema import obter_relatorio_quedas_camera, obter_relatorio_atividade_camera
    tipo = _normalizar_tipo_relatorio(tipo)
    if tipo == "queda_camera":
        return obter_relatorio_quedas_camera(camera, dias, online_atual=_camera_online_atual(camera))
    if tipo == "atividade_camera":
        return obter_relatorio_atividade_camera(camera, dias)
    return None


def _nome_arquivo_relatorio(camera, tipo, extensao):
    import re
    camera_segura = re.sub(r"[^A-Za-z0-9_.-]+", "_", camera or "camera").strip("_") or "camera"
    data = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"relatorio_{tipo}_{camera_segura}_{data}.{extensao}"


def _csv_relatorio_quedas(relatorio):
    import csv
    import io

    saida = io.StringIO()
    writer = csv.writer(saida, delimiter=";")
    writer.writerow([
        "camera", "inicio", "fim", "duracao_seg", "duracao",
        "classificacao", "suspeito", "fonte", "motivo", "confianca",
    ])
    for item in relatorio["intervalos"]:
        writer.writerow([
            item["camera"], item["inicio"], item["fim"], item["duracao_seg"], item["duracao_fmt"],
            item["rotulo"], "sim" if item["suspeito"] else "nao",
            item["fonte"], item["motivo"], item["confianca"],
        ])
    return saida.getvalue()


def _csv_relatorio_atividade(relatorio):
    import csv
    import io

    saida = io.StringIO()
    writer = csv.writer(saida, delimiter=";")
    writer.writerow(["camera", "inicio", "fim", "duracao_seg", "duracao", "tipo", "arquivo", "tamanho_kb"])
    for item in relatorio["eventos"]:
        writer.writerow([
            item["camera"], item["inicio"], item["fim"], item["duracao_seg"], item["duracao_fmt"],
            item["tipo"], item["arquivo"], item["tamanho_kb"],
        ])
    return saida.getvalue()


@app.route('/api/relatorio_camera')
def api_relatorio_camera():
    camera = request.args.get("camera", "").strip()
    tipo = request.args.get("tipo", "queda_camera")
    dias = int(request.args.get("dias", 30))

    if not camera:
        return jsonify({"erro": "Informe a câmera."}), 400

    relatorio = _obter_relatorio_camera(camera, tipo, dias)
    if not relatorio:
        return jsonify({"erro": "Tipo de relatório inválido."}), 400

    return jsonify(relatorio)


@app.route('/api/exportar_relatorio_camera')
def api_exportar_relatorio_camera():
    camera = request.args.get("camera", "").strip()
    tipo = _normalizar_tipo_relatorio(request.args.get("tipo", "queda_camera"))
    formato = (request.args.get("formato", "html") or "html").lower()
    dias = int(request.args.get("dias", 30))

    if not camera:
        return jsonify({"erro": "Informe a câmera."}), 400
    if not tipo:
        return jsonify({"erro": "Tipo de relatório inválido."}), 400

    relatorio = _obter_relatorio_camera(camera, tipo, dias)

    if formato == "csv":
        conteudo = _csv_relatorio_quedas(relatorio) if tipo == "queda_camera" else _csv_relatorio_atividade(relatorio)
        nome = _nome_arquivo_relatorio(camera, tipo, "csv")
        return Response(
            conteudo,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{nome}"'},
        )

    if formato == "pdf":
        from modules.relatorio_pdf import gerar_pdf_relatorio_quedas, gerar_pdf_relatorio_atividade
        conteudo = gerar_pdf_relatorio_quedas(relatorio) if tipo == "queda_camera" else gerar_pdf_relatorio_atividade(relatorio)
        nome = _nome_arquivo_relatorio(camera, tipo, "pdf")
        return Response(
            conteudo,
            mimetype="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{nome}"'},
        )

    template = "relatorio_camera_quedas.html" if tipo == "queda_camera" else "relatorio_camera_atividade.html"
    html = render_template(template, rel=relatorio)
    nome = _nome_arquivo_relatorio(camera, tipo, "html")
    return Response(
        html,
        mimetype="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{nome}"'},
    )


@app.route('/api/status-motor')
def api_status_motor():
    try:
        import motor_central as mc
        status = mc.obter_status_motor()
    except Exception:
        status = {"motor_ativo": False, "heartbeat_ok": False}
    status["restart"] = dict(_MOTOR_RESTART_STATE)
    return jsonify(status)


@app.route('/api/reiniciar-motor', methods=['POST'])
def api_reiniciar_motor():
    import importlib, sys, threading

    if not _MOTOR_RESTART_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "erro": "Já existe um reinício em andamento"}), 409

    _MOTOR_RESTART_STATE.update(
        status="running", message="Parando e iniciando o motor", started_at=time.time(), finished_at=None
    )

    def _reiniciar():
        try:
            mc = sys.modules.get('motor_central')
            if mc is None:
                import motor_central as mc

            # Para o motor e sinaliza todas as câmeras
            mc.parar_motor()

            # Espera threads das câmeras encerrarem (cam.ativo=False)
            inicio = time.time()
            while time.time() - inicio < 20:
                if not any(c.ativo for c in mc.cameras_estado.values()):
                    break
                time.sleep(0.5)

            # Aguarda mais 2s para threads de IO (grab/write) terminarem
            time.sleep(2)

            mc.cameras_estado.clear()
            importlib.reload(mc)
            mc.iniciar_motor()
            _MOTOR_RESTART_STATE.update(
                status="success", message="Motor reiniciado com sucesso", finished_at=time.time()
            )
        except Exception as e:
            logging.getLogger('youmart_central').error(f'[reiniciar-motor] {e}')
            _MOTOR_RESTART_STATE.update(
                status="error", message=f"Falha ao reiniciar: {e}", finished_at=time.time()
            )
        finally:
            _MOTOR_RESTART_LOCK.release()

    threading.Thread(target=_reiniciar, daemon=True, name='reiniciar-motor').start()
    return jsonify({"ok": True, "status": "running"}), 202


# ── API: Armazenamento unificado (FTP + RTMP) ──────────────────────

@app.route('/api/armazenamento')
def api_armazenamento():
    limites = _carregar_limites()
    padrao  = limites.get("__padrao__", LIMITE_PADRAO_GB)
    resultado = []
    prazo_final = time.monotonic() + USO_CACHE_BUDGET_SEG

    cameras_ftp = _load_json(FTP_CAMERAS_FILE, {})
    for nome, cam in cameras_ftp.items():
        pasta  = os.path.join(FTP_ROOT, nome)
        uso_gb, uso_estimado = _calcular_uso_gb_cacheado(pasta, prazo_final)
        limite = limites.get(f"ftp:{nome}", padrao)
        chave  = os.path.abspath(os.path.normpath(pasta))
        with _uso_gb_em_calculo_lock:
            carregando = chave in _uso_gb_em_calculo
        resultado.append({
            "id":           f"ftp:{nome}",
            "nome":         cam.get("apelido", nome),
            "tipo":         "FTP",
            "pasta":        pasta,
            "uso_gb":       uso_gb,
            "uso_estimado": uso_estimado,
            "carregando":   carregando,
            "limite_gb":    limite,
            "pct":          round(uso_gb / limite * 100, 1) if limite > 0 and not carregando else 0,
        })

    try:
        from modules.adicionar_camera import listar_cameras_salvas
        for cam in listar_cameras_salvas():
            nome   = cam.get("nome", "")
            pasta  = cam.get("pasta_destino", os.path.join(RTMP_ROOT, nome))
            uso_gb, uso_estimado = _calcular_uso_gb_cacheado(pasta, prazo_final)
            limite = limites.get(f"rtmp:{nome}", padrao)
            chave  = os.path.abspath(os.path.normpath(pasta))
            with _uso_gb_em_calculo_lock:
                carregando = chave in _uso_gb_em_calculo
            resultado.append({
                "id":           f"rtmp:{nome}",
                "nome":         nome,
                "tipo":         "RTMP",
                "pasta":        pasta,
                "uso_gb":       uso_gb,
                "uso_estimado": uso_estimado,
                "carregando":   carregando,
                "limite_gb":    limite,
                "pct":          round(uso_gb / limite * 100, 1) if limite > 0 and not carregando else 0,
            })
    except Exception:
        pass

    try:
        from api_recording_quota import configured_cameras
        for cam in (configured_cameras() if _api_youmart_host_allowed() else []):
            nome = cam["name"]
            pasta = os.path.join("/mnt/Monitoramento/API Youmart", nome)
            stage = os.path.join("/mnt/Monitoramento/API Youmart/.staging", nome)
            uso_final, estimado_final = _calcular_uso_gb_cacheado(pasta, prazo_final)
            uso_stage, estimado_stage = _calcular_uso_gb_cacheado(stage, prazo_final)
            uso_gb = uso_final + uso_stage
            limite = float(limites.get(f"api:{nome}", padrao))
            with _uso_gb_em_calculo_lock:
                carregando = any(os.path.abspath(os.path.normpath(item)) in _uso_gb_em_calculo
                                 for item in (pasta, stage))
            resultado.append({
                "id": f"api:{nome}", "nome": nome, "tipo": "API", "pasta": pasta,
                "uso_gb": uso_gb, "uso_estimado": estimado_final or estimado_stage,
                "carregando": carregando, "limite_gb": limite,
                "pct": round(uso_gb / limite * 100, 1) if limite > 0 and not carregando else 0,
                "retencao_api": True,
            })
    except Exception:
        logging.getLogger("youmart_espaco").warning("Falha ao listar armazenamento da API")

    try:
        erros_seguranca = validar_catalogo(_catalogo_limpeza())
    except Exception as exc:
        erros_seguranca = {item["id"]: f"Falha na validacao: {exc}" for item in resultado}
    for item in resultado:
        item["erro_seguranca"] = erros_seguranca.get(item["id"], "")

    return jsonify({"cameras": resultado, "padrao_gb": padrao})


@app.route('/api/salvar_limite', methods=['POST'])
def api_salvar_limite():
    dados   = request.json or {}
    cam_id  = dados.get("id", "")
    limite  = float(dados.get("limite_gb", LIMITE_PADRAO_GB))
    if cam_id.startswith("api:"):
        if not _api_youmart_host_allowed():
            return jsonify({"erro": "Disponível somente pela rede local"}), 403
        from api_recording_quota import configured_cameras
        if not any(cam["name"] == cam_id[4:] for cam in configured_cameras()):
            return jsonify({"erro": "Câmera API não encontrada"}), 404
        if not math.isfinite(limite) or limite < 1:
            return jsonify({"erro": "Limite inválido"}), 400
    limites = _carregar_limites()
    limites[cam_id] = limite
    _salvar_limites(limites)
    return jsonify({"status": "sucesso"})


# ── API: Gerenciar (FTP + RTMP) ────────────────────────────────────

@app.route('/api/gerenciar_cameras')
def api_gerenciar_cameras():
    resultado = []

    cameras_ftp = _load_json(FTP_CAMERAS_FILE, {})
    # A limpeza e a tela de Armazenamento usam limites.json. Use a mesma
    # fonte aqui para nao exibir o antigo limite_gb gravado no cadastro FTP.
    limites = _carregar_limites()
    limite_padrao = float(limites.get("__padrao__", LIMITE_PADRAO_GB))
    for key, cam in cameras_ftp.items():
        resultado.append({
            "id":          f"ftp:{key}",
            "key":         key,
            "apelido":     cam.get("apelido", key),
            "condominio":  cam.get("condominio", ""),
            "tipo":        "FTP",
            "pasta":       os.path.join(FTP_ROOT, key),
            "limite_gb":   float(limites.get(f"ftp:{key}", limite_padrao)),
        })

    try:
        from modules.adicionar_camera import listar_cameras_salvas
        for cam in listar_cameras_salvas():
            nome = cam.get("nome", "")
            resultado.append({
                "id":         f"rtmp:{nome}",
                "key":        nome,
                "apelido":    nome,
                "condominio": cam.get("condominio", ""),
                "tipo":       "RTMP",
                "pasta":      cam.get("pasta_destino", os.path.join(RTMP_ROOT, nome)),
                "url":        cam.get("url", ""),
                "usar_ia":    cam.get("usar_ia", False),
                "encoder":    cam.get("encoder", ""),
            })
    except Exception:
        pass

    try:
        from api_recording_quota import configured_cameras
        for cam in (configured_cameras() if _api_youmart_host_allowed() else []):
            nome = cam["name"]
            resultado.append({
                "id": f"api:{nome}", "key": nome, "apelido": cam["apelido"] or nome,
                "condominio": cam["condominio"], "tipo": "API",
                "pasta": os.path.join("/mnt/Monitoramento/API Youmart", nome),
                "enabled": bool(cam["enabled"]),
            })
    except Exception:
        logging.getLogger("youmart_espaco").warning("Falha ao listar cameras API")

    return jsonify(resultado)


@app.route('/api/gerenciar_salvar', methods=['POST'])
def api_gerenciar_salvar():
    dados  = request.json or {}
    cam_id = dados.get("id", "")

    if cam_id.startswith("ftp:"):
        key     = cam_id[4:]
        cameras = _load_json(FTP_CAMERAS_FILE, {})
        if key not in cameras:
            return jsonify({"erro": "Câmera FTP não encontrada"}), 404
        cameras[key]["apelido"]    = dados.get("apelido", key)
        cameras[key]["condominio"] = dados.get("condominio", "")
        _save_json(FTP_CAMERAS_FILE, cameras)

    elif cam_id.startswith("api:"):
        if not _api_youmart_host_allowed():
            return jsonify({"erro": "Disponível somente pela rede local"}), 403
        from api_recording_collector import set_details_by_name
        nome = cam_id[4:]
        try:
            set_details_by_name(nome, str(dados["apelido"]) if "apelido" in dados else None,
                                str(dados.get("condominio", "")))
        except ValueError as error:
            return jsonify({"erro": str(error)}), 400

    elif cam_id.startswith("rtmp:"):
        from modules.adicionar_camera import salvar_camera, listar_cameras_salvas
        nome    = cam_id[5:]
        cameras = listar_cameras_salvas()
        encontrada = False
        for cam in cameras:
            if cam.get("nome") == nome:
                cam["pasta_destino"] = dados.get("pasta", cam.get("pasta_destino", ""))
                cam["condominio"]    = dados.get("condominio", "")
                cam["usar_ia"]       = bool(dados.get("usar_ia", cam.get("usar_ia", False)))
                salvar_camera(cam)
                encontrada = True
                break
        if not encontrada:
            return jsonify({"erro": "Câmera RTMP não encontrada"}), 404
    else:
        return jsonify({"erro": "Identificador de câmera inválido"}), 400

    return jsonify({"status": "sucesso"})


@app.route('/api/gerenciar_excluir', methods=['DELETE'])
def api_gerenciar_excluir():
    cam_id = request.args.get("id", "")

    if cam_id.startswith("api:"):
        if not _api_youmart_host_allowed():
            return jsonify({"erro": "Disponível somente pela rede local"}), 403
        from api_recording_events import connection
        with connection() as db:
            changed = db.execute("UPDATE api_recording_cameras SET enabled=0 WHERE name=?",
                                 (cam_id[4:],)).rowcount
        if not changed:
            return jsonify({"erro": "Câmera API não encontrada"}), 404

    elif cam_id.startswith("ftp:"):
        key     = cam_id[4:]
        cameras = _load_json(FTP_CAMERAS_FILE, {})
        if key not in cameras:
            return jsonify({"erro": "Câmera FTP não encontrada"}), 404
        cameras.pop(key, None)
        _save_json(FTP_CAMERAS_FILE, cameras)

    elif cam_id.startswith("rtmp:"):
        from modules.adicionar_camera import excluir_camera
        nome = cam_id[5:]
        from modules.adicionar_camera import listar_cameras_salvas
        if not any(cam.get("nome") == nome for cam in listar_cameras_salvas()):
            return jsonify({"erro": "Câmera RTMP não encontrada"}), 404
        excluir_camera(nome)
        try:
            from motor_central import reiniciar_camera
            reiniciar_camera(nome)
        except Exception:
            pass
    else:
        return jsonify({"erro": "Identificador de câmera inválido"}), 400

    return jsonify({"status": "sucesso"})


# ── Inicialização ──────────────────────────────────────────────────

# ── API externa (Firebase / apps) ─────────────────────────────────

@app.route('/api/externo/status')
def api_externo_status():
    """
    Endpoint público para apps externos (Firebase, mobile, etc).
    Requer header  X-API-Key: <chave>  ou  ?api_key=<chave>
    Retorna status de todas as câmeras agrupado por condomínio.
    """
    if not _verificar_api_key():
        return jsonify({"erro": "API key inválida ou ausente"}), 401

    agora = datetime.now()
    cameras_ftp  = _ftp_cameras_com_status()

    rtmp_list = []
    try:
        from modules.adicionar_camera import obter_gestao_cameras
        for c in obter_gestao_cameras():
            rtmp_list.append({
                "nome":           c.get("nome", ""),
                "apelido":        c.get("nome", ""),
                "tipo":           "rtmp",
                "online":         c.get("status") == "ON",
                "gravando":       c.get("gravando", False),
                "ultimo_contato": "",
                "condominio":     c.get("condominio", ""),
            })
    except Exception:
        pass

    # Busca condomínio das câmeras RTMP do cameras.json
    try:
        from modules.adicionar_camera import listar_cameras_salvas
        rtmp_salvas = {c.get("nome"): c for c in listar_cameras_salvas()}
        for c in rtmp_list:
            salva = rtmp_salvas.get(c["nome"], {})
            c["condominio"] = salva.get("condominio", "")
            c["apelido"]    = salva.get("apelido", c["nome"])
    except Exception:
        pass

    # Monta lista unificada
    todas = []
    for c in cameras_ftp:
        todas.append({
            "nome":           c["nome"],
            "apelido":        c["apelido"],
            "tipo":           "FTP",
            "online":         c["online"],
            "gravando":       False,
            "ultimo_contato": c.get("last_seen") or c.get("last_upload") or "",
            "condominio":     _load_json(FTP_CAMERAS_FILE, {}).get(c["nome"], {}).get("condominio", ""),
        })
    for c in rtmp_list:
        todas.append({
            "nome":           c["nome"],
            "apelido":        c["apelido"],
            "tipo":           "RTMP",
            "online":         c["online"],
            "gravando":       c["gravando"],
            "ultimo_contato": c["ultimo_contato"],
            "condominio":     c["condominio"],
        })

    # Agrupa por condomínio
    grupos = {}
    sem_cond = []
    for c in todas:
        cond = c["condominio"]
        if cond:
            if cond not in grupos:
                grupos[cond] = []
            grupos[cond].append(c)
        else:
            sem_cond.append(c)

    condominios = []
    for nome_cond, cams in sorted(grupos.items()):
        online  = sum(1 for c in cams if c["online"])
        condominios.append({
            "nome":    nome_cond,
            "total":   len(cams),
            "online":  online,
            "offline": len(cams) - online,
            "cameras": cams,
        })

    total_online  = sum(1 for c in todas if c["online"])
    total_offline = len(todas) - total_online

    return jsonify({
        "timestamp":     agora.isoformat(timespec="seconds"),
        "total":         len(todas),
        "total_online":  total_online,
        "total_offline": total_offline,
        "condominios":   condominios,
        "sem_condominio": sem_cond,
    })


@app.route('/api/externo/api_key')
def api_externo_mostrar_key():
    """Mostra a API key atual (só acessível localmente)."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify({"erro": "Acesso negado"}), 403
    return jsonify({"api_key": _get_api_key()})


# ── Gerenciador de espaco seguro (FTP + RTMP) ─────────────────────

from limpeza_segura import (
    LIMITE_AUTOMATICO_BYTES,
    ConfirmacaoInvalida,
    ErroExecucao,
    ErroSeguranca,
    PlanoAlterado,
    aprovar_autorizacao,
    cancelar_pendente_camera,
    enfileirar_autorizacao,
    executar_plano,
    listar_estado,
    planejar_limpeza,
    registrar_limpeza_automatica,
    rejeitar_autorizacao,
    validar_catalogo,
)

_gerenciador_ativo = False
_VERIFICAR_INTERVALO = 300  # 5 minutos

_logger_espaco = logging.getLogger("youmart_espaco")


def _catalogo_limpeza():
    limites = _carregar_limites()
    padrao = float(limites.get("__padrao__", LIMITE_PADRAO_GB))
    cameras = []

    for chave, dados in _load_json(FTP_CAMERAS_FILE, {}).items():
        cameras.append({
            "id": f"ftp:{chave}",
            "tipo": "FTP",
            "chave": chave,
            "nome": dados.get("apelido", chave),
            "condominio": dados.get("condominio", ""),
            "pasta": os.path.join(FTP_ROOT, chave),
            "limite_gb": float(limites.get(f"ftp:{chave}", padrao)),
        })

    try:
        from modules.adicionar_camera import listar_cameras_salvas
        for dados in listar_cameras_salvas():
            nome = dados.get("nome", "")
            cameras.append({
                "id": f"rtmp:{nome}",
                "tipo": "RTMP",
                "chave": nome,
                "nome": nome,
                "condominio": dados.get("condominio", ""),
                "pasta": dados.get("pasta_destino", os.path.join(RTMP_ROOT, nome)),
                "limite_gb": float(limites.get(f"rtmp:{nome}", padrao)),
            })
    except Exception as exc:
        _logger_espaco.error(f"[gerenciador] Erro ao carregar cameras RTMP: {exc}")
    return cameras


def _camera_limpeza_por_id(camera_id):
    return next((camera for camera in _catalogo_limpeza() if camera["id"] == camera_id), None)


def _camera_esta_em_exclusao(camera_id):
    with _cameras_em_exclusao_lock:
        return camera_id in _cameras_em_exclusao


def _reconciliar_camera_apos_exclusao(camera):
    """Descarta avisos obsoletos e só recria um plano usando o disco atual."""
    camera_id = camera["id"]
    _atualizar_cache_uso(camera.get("pasta"))
    try:
        plano = planejar_limpeza(camera)
    except ErroSeguranca as exc:
        cancelar_pendente_camera(LIMPEZA_ESTADO_FILE, camera_id, str(exc))
        return

    _atualizar_cache_uso(camera.get("pasta"), plano.get("uso_bytes", 0))
    if (
        plano.get("status") == "planejada"
        and plano.get("total_bytes", 0) > LIMITE_AUTOMATICO_BYTES
    ):
        enfileirar_autorizacao(LIMPEZA_ESTADO_FILE, plano)
    else:
        cancelar_pendente_camera(
            LIMPEZA_ESTADO_FILE,
            camera_id,
            plano.get("motivo", "Limpeza concluida; solicitacao anterior ficou obsoleta."),
        )


def _processar_camera_limpeza(camera, erro_catalogo=None):
    camera_id = camera["id"]
    if _camera_esta_em_exclusao(camera_id):
        return
    if erro_catalogo:
        cancelar_pendente_camera(LIMPEZA_ESTADO_FILE, camera_id, erro_catalogo)
        _logger_espaco.error(f"[{camera_id}] LIMPEZA BLOQUEADA: {erro_catalogo}")
        return

    try:
        plano = planejar_limpeza(camera)
    except ErroSeguranca as exc:
        cancelar_pendente_camera(LIMPEZA_ESTADO_FILE, camera_id, str(exc))
        _logger_espaco.error(f"[{camera_id}] LIMPEZA BLOQUEADA: {exc}")
        return

    if plano.get("status") != "planejada":
        cancelar_pendente_camera(
            LIMPEZA_ESTADO_FILE,
            camera_id,
            plano.get("motivo", "Limpeza nao e mais necessaria."),
        )
        return

    if plano["total_bytes"] <= LIMITE_AUTOMATICO_BYTES:
        # Reserva a câmera antes de executar. A mesma trava é usada pela API de
        # autorização, portanto os dois caminhos nunca apagam em paralelo.
        with _cameras_em_exclusao_lock:
            if camera_id in _cameras_em_exclusao:
                return
            _cameras_em_exclusao.add(camera_id)
        try:
            resultado = executar_plano(camera, plano)
            cancelar_pendente_camera(
                LIMPEZA_ESTADO_FILE,
                camera_id,
                "Executada automaticamente dentro do limite de 10 GB.",
            )
            registrar_limpeza_automatica(LIMPEZA_ESTADO_FILE, plano, resultado)
            _logger_espaco.info(
                f"[{camera_id}] Limpeza automatica segura: "
                f"{resultado['bytes_removidos'] / 1024**3:.2f} GB"
            )
        except ErroSeguranca as exc:
            _logger_espaco.error(f"[{camera_id}] Limpeza automatica bloqueada: {exc}")
        finally:
            _atualizar_cache_uso(camera.get("pasta"))
            with _cameras_em_exclusao_lock:
                _cameras_em_exclusao.discard(camera_id)
        return

    # O teste e a gravação do aviso ficam atômicos em relação ao início de uma
    # exclusão autorizada. Isso fecha a janela que recriava avisos obsoletos.
    with _cameras_em_exclusao_lock:
        if camera_id in _cameras_em_exclusao:
            return
        solicitacao = enfileirar_autorizacao(LIMPEZA_ESTADO_FILE, plano)
    if solicitacao.get("_nova"):
        _logger_espaco.warning(
            f"[{camera_id}] Autorizacao necessaria para remover "
            f"{plano['total_bytes'] / 1024**3:.2f} GB"
        )


def _executar_ciclo_limpeza():
    cameras = _catalogo_limpeza()
    erros = validar_catalogo(cameras)
    for camera in cameras:
        if not _gerenciador_ativo:
            break
        _processar_camera_limpeza(camera, erros.get(camera["id"]))


def _loop_gerenciador():
    global _gerenciador_ativo
    _logger_espaco.info("Gerenciador de espaco seguro iniciado (FTP + RTMP)")

    while _gerenciador_ativo:
        try:
            _executar_ciclo_limpeza()
        except Exception as exc:
            _logger_espaco.exception(f"[gerenciador] Erro geral: {exc}")

        # Aguarda o intervalo em fatias de 1s para responder ao stop
        for _ in range(_VERIFICAR_INTERVALO):
            if not _gerenciador_ativo:
                break
            time.sleep(1)


def iniciar_gerenciador():
    global _gerenciador_ativo
    if _gerenciador_ativo:
        return
    _gerenciador_ativo = True
    t = threading.Thread(target=_loop_gerenciador, daemon=True, name="gerenciador-espaco")
    t.start()


def parar_gerenciador():
    global _gerenciador_ativo
    _gerenciador_ativo = False


@app.route('/api/limpeza_solicitacoes')
def api_limpeza_solicitacoes():
    return jsonify(listar_estado(LIMPEZA_ESTADO_FILE))


@app.route('/api/limpeza_aprovar', methods=['POST'])
def api_limpeza_aprovar():
    dados = request.json or {}
    solicitacao_id = str(dados.get("id", ""))
    estado = listar_estado(LIMPEZA_ESTADO_FILE)
    pendente = next((p for p in estado["pendentes"] if p.get("id") == solicitacao_id), None)
    if not pendente:
        return jsonify({"erro": "Solicitacao nao encontrada."}), 404
    camera = _camera_limpeza_por_id(pendente.get("camera_id"))
    if not camera:
        return jsonify({"erro": "Camera nao encontrada."}), 404
    camera_id = camera["id"]

    with _cameras_em_exclusao_lock:
        if camera_id in _cameras_em_exclusao:
            return jsonify({"erro": "A exclusao desta camera ja esta em andamento."}), 409
        _cameras_em_exclusao.add(camera_id)

    task_id    = str(uuid.uuid4())
    solicitante = request.remote_addr or ""
    condominio  = dados.get("condominio", "")
    itens_total = len(pendente.get("itens", []))
    bytes_total = pendente.get("total_bytes", 0)

    with _tarefas_exclusao_lock:
        _tarefas_exclusao[task_id] = {
            "status":           "iniciando",
            "itens_total":      itens_total,
            "itens_concluidos": 0,
            "bytes_total":      bytes_total,
            "bytes_removidos":  0,
            "erro":             None,
        }

    def _executar():
        def _progresso(itens_concluidos, itens_total, bytes_removidos, bytes_total):
            with _tarefas_exclusao_lock:
                t = _tarefas_exclusao.get(task_id)
                if t:
                    t.update({
                        "status":           "em_progresso",
                        "itens_concluidos": itens_concluidos,
                        "itens_total":      itens_total,
                        "bytes_removidos":  bytes_removidos,
                        "bytes_total":      bytes_total,
                    })

        try:
            resultado = aprovar_autorizacao(
                LIMPEZA_ESTADO_FILE,
                solicitacao_id,
                camera,
                condominio_digitado=condominio,
                solicitante=solicitante,
                progresso_callback=_progresso,
            )
            _logger_espaco.warning(
                f"[{camera['id']}] Limpeza autorizada por {solicitante}: "
                f"{resultado['bytes_removidos'] / 1024**3:.2f} GB"
            )
            _reconciliar_camera_apos_exclusao(camera)
            with _tarefas_exclusao_lock:
                t = _tarefas_exclusao.get(task_id)
                if t:
                    t.update({"status": "concluido", "bytes_removidos": resultado["bytes_removidos"]})
        except PlanoAlterado as exc:
            _reconciliar_camera_apos_exclusao(camera)
            with _tarefas_exclusao_lock:
                t = _tarefas_exclusao.get(task_id)
                if t:
                    t.update({"status": "erro", "erro": str(exc)})
        except Exception as exc:
            try:
                _reconciliar_camera_apos_exclusao(camera)
            except Exception:
                _logger_espaco.exception(
                    f"[{camera_id}] Falha ao reconciliar estado depois da exclusao"
                )
            with _tarefas_exclusao_lock:
                t = _tarefas_exclusao.get(task_id)
                if t:
                    t.update({"status": "erro", "erro": str(exc)})
        finally:
            with _cameras_em_exclusao_lock:
                _cameras_em_exclusao.discard(camera_id)

    threading.Thread(target=_executar, daemon=True, name=f"limpeza-{task_id[:8]}").start()
    return jsonify({"task_id": task_id, "em_progresso": True}), 202


@app.route('/api/limpeza_progresso/<task_id>')
def api_limpeza_progresso(task_id):
    with _tarefas_exclusao_lock:
        tarefa = dict(_tarefas_exclusao.get(task_id) or {})
    if not tarefa:
        return jsonify({"erro": "Tarefa nao encontrada"}), 404
    return jsonify(tarefa)


@app.route('/api/limpeza_rejeitar', methods=['POST'])
def api_limpeza_rejeitar():
    dados = request.json or {}
    try:
        rejeitar_autorizacao(
            LIMPEZA_ESTADO_FILE,
            str(dados.get("id", "")),
            solicitante=request.remote_addr or "",
        )
        return jsonify({"status": "sucesso"})
    except ErroSeguranca as exc:
        return jsonify({"erro": str(exc)}), 404


# ── Inicialização ──────────────────────────────────────────────────

def _obter_status_para_firestore():
    """Reutiliza a lógica do endpoint /api/externo/status."""
    from flask import current_app
    with app.test_request_context():
        resp = api_externo_status.__wrapped__() if hasattr(api_externo_status, '__wrapped__') else api_externo_status()
    return resp.get_json()


def iniciar_web(porta=5000):
    iniciar_gerenciador()

    # Sync com Firestore — importa aqui para evitar circular
    try:
        from firestore_sync import iniciar_sync

        def _status():
            """Chama a lógica de status sem passar pela verificação de API key."""
            import sys
            sys.path.insert(0, BASE)
            from datetime import datetime as _dt
            cameras_ftp = _ftp_cameras_com_status()
            rtmp_list   = []
            try:
                from modules.adicionar_camera import obter_gestao_cameras, listar_cameras_salvas
                salvas = {c.get("nome"): c for c in listar_cameras_salvas()}
                for c in obter_gestao_cameras():
                    nome = c.get("nome", "")
                    salva = salvas.get(nome, {})
                    rtmp_list.append({
                        "nome": nome, "apelido": salva.get("apelido", nome),
                        "tipo": "RTMP", "online": c.get("status") == "ON",
                        "gravando": c.get("gravando", False),
                        "ultimo_contato": "",
                        "condominio": salva.get("condominio", ""),
                    })
            except Exception:
                pass

            cameras_json = _load_json(FTP_CAMERAS_FILE, {})
            todas = []
            for c in cameras_ftp:
                todas.append({
                    "nome": c["nome"], "apelido": c["apelido"], "tipo": "FTP",
                    "online": c["online"], "gravando": False,
                    "ultimo_contato": c.get("last_seen") or c.get("last_upload") or "",
                    "condominio": cameras_json.get(c["nome"], {}).get("condominio", ""),
                })
            todas += rtmp_list

            grupos = {}
            sem_cond = []
            for c in todas:
                if c["condominio"]:
                    grupos.setdefault(c["condominio"], []).append(c)
                else:
                    sem_cond.append(c)

            condominios = [
                {"nome": nome, "total": len(cams),
                 "online": sum(1 for c in cams if c["online"]),
                 "offline": sum(1 for c in cams if not c["online"]),
                 "cameras": cams}
                for nome, cams in sorted(grupos.items())
            ]

            total_online = sum(1 for c in todas if c["online"])
            return {
                "timestamp":     _dt.now().isoformat(timespec="seconds"),
                "total":         len(todas),
                "total_online":  total_online,
                "total_offline": len(todas) - total_online,
                "condominios":   condominios,
                "sem_condominio": sem_cond,
            }

        iniciar_sync(_status, intervalo=60)
        logging.getLogger("firestore_sync").info("[Firestore] Integração ativada")
    except Exception as e:
        logging.warning(f"[Firestore] Sync não iniciado: {e}")

    app.run(host='0.0.0.0', port=porta, debug=False, use_reloader=False, threaded=True)


if __name__ == '__main__':
    iniciar_web()
