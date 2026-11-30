import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import TimedRotatingFileHandler

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

BASE = os.path.dirname(os.path.abspath(__file__))
DASHBOARD_URL = "http://127.0.0.1:5000"
SERVER_SCRIPT = os.path.join(BASE, "start_headless.py")
LOG_DIR = os.path.expanduser("~/.local/state/youmart/logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "server.log")
RESTART_DELAY = 5
OFFLINE_RESTART_INTERVAL = 3600
MOTOR_UNHEALTHY_RESTART_DELAY = 120
SHUTDOWN_TIMEOUT = 120
LOG_RETENTION_DAYS = 15


def _http_json(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _porta_ativa(porta):
    try:
        r = subprocess.run(
            ["ss", "-ltn"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return f":{porta} " in r.stdout or f":{porta}\n" in r.stdout
    except Exception:
        return False


class JanelaStatus(QWidget):
    def __init__(self):
        super().__init__()
        self.server_proc = None
        self.server_logger = logging.getLogger("youmart_server_console")
        self.server_logger.setLevel(logging.INFO)
        self.server_logger.propagate = False
        self.server_log_handler = TimedRotatingFileHandler(
            LOG_FILE, when="midnight", interval=1,
            backupCount=LOG_RETENTION_DAYS, encoding="utf-8",
        )
        self.server_log_handler.suffix = "%Y-%m-%d"
        self.server_log_handler.setFormatter(logging.Formatter("%(message)s"))
        self.server_logger.handlers.clear()
        self.server_logger.addHandler(self.server_log_handler)
        self.restart_count = 0
        self.last_exit_code = None
        self.next_restart = None
        self.offline_restart_at = None
        self.offline_scheduled = False
        self.shutdown_in_progress = False
        self.shutdown_complete = False
        self.shutdown_deadline = None
        self.motor_unhealthy_since = None

        self._montar_ui()
        self._iniciar_servidor()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._atualizar)
        self.timer.start(2000)

    def _log(self, message):
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.server_logger.info(f"{timestamp} {message}")

    def _drenar_saida_servidor(self, proc):
        """Encaminha a saída do servidor ao arquivo diário rotativo."""
        try:
            if proc.stdout is None:
                return
            for linha in proc.stdout:
                self.server_logger.info(linha.rstrip("\r\n"))
        except Exception as exc:
            self._log(f"Falha ao coletar saída do servidor: {exc}")
        finally:
            if proc.stdout is not None:
                proc.stdout.close()

    def _montar_ui(self):
        self.setWindowTitle("Youmart Servidor")
        self.setFixedSize(460, 300)
        self.setStyleSheet("background:#0d0f14;")

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(28, 20, 28, 20)

        titulo = QLabel("Youmart Servidor")
        titulo.setFont(QFont("DM Sans", 16, QFont.Weight.Bold))
        titulo.setStyleSheet("color:#e8ecf8;")
        layout.addWidget(titulo)

        self.lbl_server = QLabel()
        self.lbl_web = QLabel()
        self.lbl_ftp = QLabel()
        self.lbl_rtmp = QLabel()
        for lbl in (self.lbl_server, self.lbl_web, self.lbl_ftp, self.lbl_rtmp):
            lbl.setFont(QFont("DM Sans", 11))
            lbl.setTextFormat(Qt.TextFormat.RichText)
            layout.addWidget(lbl)

        layout.addSpacing(8)

        btn = QPushButton("Abrir Dashboard")
        btn.setFixedHeight(38)
        btn.setStyleSheet("""
            QPushButton {
                background: #3d6cff; color: #fff;
                border: none; border-radius: 6px; font-size: 13px;
            }
            QPushButton:hover { background: #5580ff; }
        """)
        btn.clicked.connect(lambda: webbrowser.open(DASHBOARD_URL))
        layout.addWidget(btn)

        self._atualizar_labels()

    def _linha(self, nome, ativo, info=""):
        cor = "#4ade80" if ativo else "#f87171"
        tag = "Ativo" if ativo else "Offline"
        extra = f' <span style="color:#64748b; font-size:10px;">{info}</span>' if info else ""
        return (
            f'<span style="color:{cor}">●</span> '
            f'<span style="color:#e8ecf8">{nome}: <b>{tag}</b></span>{extra}'
        )

    def _atualizar_labels(self):
        server_ok = self.server_proc is not None and self.server_proc.poll() is None
        info = f"Reinícios: {self.restart_count}"
        if self.last_exit_code is not None:
            info += f" · Último exit: {self.last_exit_code}"
        if self.next_restart is not None:
            tempo = max(0, int(self.next_restart - time.time()))
            info += f" · Reiniciando em {tempo}s"
        if self.offline_scheduled and self.offline_restart_at is not None:
            tempo = max(0, int(self.offline_restart_at - time.time()))
            info += f" · Reinício offline em {tempo}s"

        self.lbl_server.setText(self._linha("Servidor", server_ok, info))

        web_ok = _porta_ativa(5000)
        ftp_ok = _porta_ativa(2121)

        motor = _http_json(f"{DASHBOARD_URL}/api/status-motor") or {}
        motor_ok = (
            motor.get("motor_ativo") is True and
            motor.get("heartbeat_ok", True) is not False
        )

        cameras = _http_json(f"{DASHBOARD_URL}/api/cameras_todas") or {}
        rtmp = cameras.get("rtmp", [])
        ftp = cameras.get("ftp", [])
        rtmp_info = ""
        ftp_info = ""
        if rtmp:
            online = sum(1 for c in rtmp if c.get("online"))
            rtmp_info = f"{online}/{len(rtmp)} online"
        if ftp:
            online = sum(1 for c in ftp if c.get("online"))
            ftp_info = f"{online}/{len(ftp)} online"

        self.lbl_web.setText(self._linha("WEB", web_ok, DASHBOARD_URL))
        self.lbl_ftp.setText(self._linha("FTP", ftp_ok, ftp_info))
        self.lbl_rtmp.setText(self._linha("RTMP (Motor NVIDIA)", motor_ok, rtmp_info))

    def _iniciar_servidor(self):
        if self.server_proc is not None and self.server_proc.poll() is None:
            return

        cmd = [sys.executable, SERVER_SCRIPT]
        try:
            self.server_proc = subprocess.Popen(
                cmd,
                cwd=BASE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            threading.Thread(
                target=self._drenar_saida_servidor,
                args=(self.server_proc,),
                daemon=True,
                name="server-log-drain",
            ).start()
            self.next_restart = None
            self._log(f"Servidor iniciado: {cmd}")
            self._atualizar_labels()
        except Exception as e:
            self.last_exit_code = f"erro: {e}"
            self.next_restart = time.time() + RESTART_DELAY
            self._log(f"Falha ao iniciar servidor: {e}")
            self._atualizar_labels()

    def _reiniciar_servidor(self, motivo):
        self._log(f"Reiniciando servidor: {motivo}")
        try:
            if self.server_proc is not None and self.server_proc.poll() is None:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=SHUTDOWN_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._log("Timeout no shutdown seguro durante reinício; forçando processo após 120s.")
            self.server_proc.kill()
            self.server_proc.wait(timeout=10)
        except Exception as exc:
            self._log(f"Falha ao aguardar shutdown durante reinício: {exc}")
        self.server_proc = None
        self.offline_scheduled = False
        self.offline_restart_at = None
        self.next_restart = None
        self._iniciar_servidor()

    def _atualizar(self):
        if self.shutdown_in_progress:
            return
        server_alive = self.server_proc is not None and self.server_proc.poll() is None
        if server_alive:
            self.last_exit_code = None
        else:
            if self.server_proc is not None:
                self.last_exit_code = self.server_proc.poll()
            self.server_proc = None
            if self.next_restart is None:
                self.next_restart = time.time() + RESTART_DELAY

        if self.next_restart is not None and time.time() >= self.next_restart:
            self.restart_count += 1
            self._log("Servidor caiu; reiniciando imediatamente.")
            self._iniciar_servidor()

        web_ok = _porta_ativa(5000)
        if server_alive and not web_ok:
            if not self.offline_scheduled:
                self.offline_restart_at = time.time() + OFFLINE_RESTART_INTERVAL
                self.offline_scheduled = True
                self._log("Servidor aberto, mas offline detectado. Agendando reinício em 1h.")
        else:
            if web_ok:
                self.offline_scheduled = False
                self.offline_restart_at = None

        if self.offline_scheduled and self.offline_restart_at is not None and time.time() >= self.offline_restart_at:
            self.restart_count += 1
            self._reiniciar_servidor("reinício agendado após servidor offline por 1 hora")

        # Última camada, fora do processo DeepStream e do gerente do motor.
        # Só reinicia o servidor inteiro se ambos não restaurarem o heartbeat
        # por dois minutos, evitando reagir a uma subida normal do container.
        motor = _http_json(f"{DASHBOARD_URL}/api/status-motor") if web_ok else None
        motor_sem_heartbeat = bool(
            motor and motor.get("motor_ativo") is True and
            motor.get("heartbeat_ok") is False and
            (motor.get("heartbeat_age_sec") is not None or
             (motor.get("container_uptime_sec") or 0) > 240)
        )
        if server_alive and motor_sem_heartbeat:
            if self.motor_unhealthy_since is None:
                self.motor_unhealthy_since = time.time()
                self._log("Motor NVIDIA sem heartbeat; aguardando autorrecuperação local.")
            elif time.time() - self.motor_unhealthy_since >= MOTOR_UNHEALTHY_RESTART_DELAY:
                self.restart_count += 1
                self.motor_unhealthy_since = None
                self._reiniciar_servidor(
                    "motor NVIDIA permaneceu sem heartbeat após autorrecuperação"
                )
                return
        else:
            self.motor_unhealthy_since = None

        self._atualizar_labels()

    def closeEvent(self, event):
        if self.shutdown_complete:
            self.server_log_handler.flush()
            self.server_log_handler.close()
            event.accept()
            return
        event.ignore()
        if self.shutdown_in_progress:
            return

        self.shutdown_in_progress = True
        self.timer.stop()
        self.shutdown_deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        self.lbl_server.setText(self._linha("Servidor", True, "Encerrando com segurança…"))
        self.lbl_ftp.setText(self._linha("FTP", True, "Drenando uploads…"))
        self.lbl_rtmp.setText(self._linha("RTMP (Motor NVIDIA)", True, "Finalizando gravações…"))
        self._log("Janela fechada: solicitando shutdown coordenado ao servidor.")
        if self.server_proc is not None and self.server_proc.poll() is None:
            self.server_proc.terminate()
        self.shutdown_timer = QTimer(self)
        self.shutdown_timer.timeout.connect(self._poll_shutdown)
        self.shutdown_timer.start(250)

    def _poll_shutdown(self):
        if self.server_proc is None or self.server_proc.poll() is not None:
            self.shutdown_timer.stop()
            self.shutdown_complete = True
            self._log("Shutdown coordenado concluído.")
            self.close()
            return
        restante = max(0, int(self.shutdown_deadline - time.monotonic()))
        self.lbl_server.setText(self._linha("Servidor", True, f"Encerrando com segurança · {restante}s"))
        if time.monotonic() >= self.shutdown_deadline:
            self._log("Shutdown excedeu 120s; forçando processo. Temporários identificáveis serão recuperados no próximo boot.")
            self.server_proc.kill()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    janela = JanelaStatus()
    janela.show()
    sys.exit(app.exec())
