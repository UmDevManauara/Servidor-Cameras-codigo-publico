import os
import importlib
import json
import signal
import subprocess
import sys
import threading


BASE = os.path.dirname(os.path.abspath(__file__))
FTP_DIR = os.path.join(BASE, "FTP")
RTMP_DIR = os.path.join(BASE, "RTMP")

sys.path.insert(0, FTP_DIR)
sys.path.insert(0, RTMP_DIR)

from ftp_server import start_ftp_server, stop_ftp_server


def _carregar_motor():
    """Carrega o motor principal; preserva o motor anterior como legado."""
    mode_path = os.path.join(RTMP_DIR, "motor_mode.json")
    mode = "principal"
    try:
        with open(mode_path, encoding="utf-8") as handle:
            mode = str(json.load(handle).get("motor", mode)).strip().lower()
    except (OSError, ValueError):
        pass
    aliases_principal = {"principal", "plano_b"}
    aliases_plano_c = {"plano_c"}
    aliases_legado = {"legado", "plano_a"}
    if mode in aliases_principal:
        module_name = "motor_plano_b"
        mode_name = "principal"
    elif mode in aliases_plano_c:
        module_name = "motor_plano_b"
        mode_name = "plano_c"
    elif mode in aliases_legado:
        module_name = "motor_central"
        mode_name = "legado"
    else:
        # Configuracao desconhecida nunca ativa silenciosamente o legado.
        module_name = "motor_plano_b"
        mode_name = "principal"
    module = importlib.import_module(module_name)
    # A API historica importa motor_central; o alias mantem compatibilidade.
    sys.modules["motor_central"] = module
    print(f"[RTMP] Motor selecionado: {mode_name} ({module_name})", flush=True)
    return module


motor_central = _carregar_motor()
from web import iniciar_web
import api_recording_collector


_shutdown_lock = threading.Lock()
_shutdown_started = False
_api_analysis_process = None


def shutdown(reason="solicitação externa"):
    global _shutdown_started
    with _shutdown_lock:
        if _shutdown_started:
            return
        _shutdown_started = True
    print(f"[SHUTDOWN] Iniciando encerramento seguro: {reason}", flush=True)
    api_recording_collector.stop()
    if _api_analysis_process and _api_analysis_process.poll() is None:
        try:
            os.killpg(_api_analysis_process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            _api_analysis_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(_api_analysis_process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    # Bloqueia novos uploads primeiro; a gravação RTMP pode fechar em paralelo
    # com o restante do serviço sem receber novos trabalhos.
    ftp_thread = threading.Thread(
        target=stop_ftp_server, kwargs={"timeout": 30}, name="ftp-shutdown"
    )
    ftp_thread.start()
    try:
        motor_central.parar_motor()
    finally:
        ftp_thread.join(timeout=35)
    print("[SHUTDOWN] FTP, RTMP e conversões encerrados", flush=True)


def _signal_handler(signum, _frame):
    shutdown(signal.Signals(signum).name)
    raise SystemExit(0)


def main():
    global _api_analysis_process
    print("[BOOT] Iniciando Youmart headless", flush=True)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    start_ftp_server()
    print("[FTP] Motor iniciado", flush=True)

    motor_central.iniciar_motor()
    print("[RTMP] Motor iniciado", flush=True)
    try:
        with open(os.path.join(RTMP_DIR, "motor_mode.json"), encoding="utf-8") as handle:
            api_motor_mode = json.load(handle).get("motor")
        if api_motor_mode == "plano_c":
            api_recording_collector.start()
            print("[API] Coletor de cartoes iniciado (somente cameras habilitadas)", flush=True)
            _api_analysis_process = subprocess.Popen(
                ["nice", "-n", "10", sys.executable,
                 os.path.join(BASE, "api_recording_analysis.py")],
                cwd=BASE,
                start_new_session=True,
            )
            print("[API] Analise offline iniciada em processo separado", flush=True)
    except (OSError, ValueError) as error:
        print(f"[API] Coletor nao iniciado: {type(error).__name__}", flush=True)

    try:
        iniciar_web()
    finally:
        shutdown("saída do servidor web")


if __name__ == "__main__":
    main()
