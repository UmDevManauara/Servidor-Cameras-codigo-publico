import json
import subprocess
import sys
import urllib.request
import webbrowser

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget


DASHBOARD_URL = "http://127.0.0.1:5000"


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
        self._montar_ui()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._atualizar)
        self.timer.start(2000)
        self._atualizar()

    def _montar_ui(self):
        self.setWindowTitle("Youmart Servidor")
        self.setFixedSize(420, 245)
        self.setStyleSheet("background:#0d0f14;")

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(28, 24, 28, 24)

        titulo = QLabel("Youmart Servidor")
        titulo.setFont(QFont("DM Sans", 16, QFont.Weight.Bold))
        titulo.setStyleSheet("color:#e8ecf8;")
        layout.addWidget(titulo)

        self.lbl_web = QLabel()
        self.lbl_ftp = QLabel()
        self.lbl_rtmp = QLabel()
        for lbl in (self.lbl_web, self.lbl_ftp, self.lbl_rtmp):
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

    def _linha(self, nome, ativo, info=""):
        cor = "#4ade80" if ativo else "#f87171"
        tag = "Ativo" if ativo else "Offline"
        extra = f' <span style="color:#64748b; font-size:10px;">{info}</span>' if info else ""
        return (
            f'<span style="color:{cor}">●</span> '
            f'<span style="color:#e8ecf8">{nome}: <b>{tag}</b></span>{extra}'
        )

    def _atualizar(self):
        web_ok = _porta_ativa(5000)
        ftp_ok = _porta_ativa(2121)

        motor = _http_json(f"{DASHBOARD_URL}/api/status-motor") or {}
        motor_ok = motor.get("motor_ativo") is True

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


if __name__ == "__main__":
    app = QApplication(sys.argv)
    janela = JanelaStatus()
    janela.show()
    sys.exit(app.exec())
