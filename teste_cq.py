"""
teste_cq.py — Grava clipe com AV1 CQ somente quando há movimento.
Salva 2s antes do movimento + 15s após o movimento parar.
Uso: python3 teste_cq.py
"""

import subprocess
import threading
import time
import cv2
import numpy as np
from collections import deque
from datetime import datetime
from pathlib import Path

RTSP_URL     = "rtsp://127.0.0.1:8554/live/praias_1"
OUTPUT_DIR   = Path("/opt/servidor-cameras Final/teste_cq_saida")
CQ           = 32          # qualidade AV1 (menor = melhor qualidade, maior arquivo)
PRE_MOTION   = 2.0         # segundos antes do movimento a incluir
POST_MOTION  = 15.0        # segundos após o movimento parar
MOV_THRESH   = 25          # threshold de diferença de pixel para detectar movimento
MOV_MIN_AREA = 1500        # área mínima em pixels para contar como movimento

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def detectar_movimento(frame_anterior, frame_atual):
    diff = cv2.absdiff(frame_anterior, frame_atual)
    gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray, MOV_THRESH, 255, cv2.THRESH_BINARY)
    contornos, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return any(cv2.contourArea(c) > MOV_MIN_AREA for c in contornos)


def gravar_clip(frames_buffer, fps, largura, altura):
    nome = datetime.now().strftime("clip_%Y%m%d_%H%M%S.mp4")
    saida = str(OUTPUT_DIR / nome)

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{largura}x{altura}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-c:v", "av1_nvenc",
        "-rc:v", "vbr",
        "-cq", str(CQ),
        "-preset", "p4",
        "-pix_fmt", "yuv420p",
        saida
    ]

    print(f"[gravando] {saida}  ({len(frames_buffer)} frames)")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for f in frames_buffer:
        proc.stdin.write(f.tobytes())
    proc.stdin.close()
    proc.wait()
    print(f"[salvo]    {saida}")


def main():
    print(f"Conectando: {RTSP_URL}")
    cap = cv2.VideoCapture(RTSP_URL, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        print("Erro: não conseguiu abrir o stream RTSP")
        return

    fps      = cap.get(cv2.CAP_PROP_FPS) or 25
    largura  = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    altura   = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    pre_frames = int(fps * PRE_MOTION)

    print(f"Stream: {largura}x{altura} @ {fps:.1f} fps")
    print(f"Aguardando movimento... (Ctrl+C para parar)")

    buffer_pre   = deque(maxlen=pre_frames)   # janela deslizante pré-movimento
    buffer_clip  = []                          # frames do clipe atual
    frame_ant    = None
    em_movimento = False
    ultimo_mov   = 0.0
    gravando     = False

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                print("Stream perdido, tentando reconectar...")
                time.sleep(2)
                cap.release()
                cap = cv2.VideoCapture(RTSP_URL, cv2.CAP_FFMPEG)
                continue

            agora = time.time()

            if frame_ant is not None:
                mov = detectar_movimento(frame_ant, frame)
                if mov:
                    ultimo_mov = agora
                    if not gravando:
                        print(f"[movimento] detectado — iniciando clipe")
                        buffer_clip = list(buffer_pre)
                        gravando = True
                    em_movimento = True
                else:
                    em_movimento = False

            frame_ant = frame.copy()

            if gravando:
                buffer_clip.append(frame)
                tempo_parado = agora - ultimo_mov
                if tempo_parado >= POST_MOTION:
                    print(f"[movimento] parou há {POST_MOTION}s — finalizando clipe")
                    gravando = False
                    t = threading.Thread(
                        target=gravar_clip,
                        args=(list(buffer_clip), fps, largura, altura),
                        daemon=True
                    )
                    t.start()
                    buffer_clip = []
            else:
                buffer_pre.append(frame)

    except KeyboardInterrupt:
        print("\nInterrompido.")
        if gravando and buffer_clip:
            print("Salvando clipe parcial...")
            gravar_clip(buffer_clip, fps, largura, altura)
    finally:
        cap.release()


if __name__ == "__main__":
    main()
