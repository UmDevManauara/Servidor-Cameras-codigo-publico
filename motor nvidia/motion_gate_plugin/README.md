# Motion Gate Plugin

Teste isolado de um elemento GStreamer `youmotiongate` colocado depois do
`nvof`. Ele conta quantos frames seriam aprovados pelo motion gate por camera.

Fluxo motion-only:

```text
3 RTSP -> nvv4l2decoder/NVDEC -> nvstreammux -> nvof -> youmotiongate -> fakesink
```

Fluxo com YOLO11n TensorRT:

```text
3 RTSP
  -> nvv4l2decoder/NVDEC
  -> nvstreammux batch=3 width=1280 height=720
  -> nvof
  -> youmotiongate drop-quiet=true
  -> nvinfer YOLO11n TensorRT
  -> youpersoncounter
  -> fakesink
```

O `youmotiongate` decide se o frame/batch e suspeito por movimento. O
`youpersoncounter` conta deteccoes de pessoa depois do `nvinfer`.

O YOLO usado e o `RTMP/yolo11n.pt`, exportado para:

- `models/yolo11n_b3_640.onnx`
- `models/yolo11n_b3_640_fp16.engine`

O parser customizado fica em:

- `yolo11_person_parser.cpp`
- `libnvds_yolo11_person_parser.so`

Rodar:

```bash
./teste_nvdec/motion_gate_plugin/run_motion_gate_3cams.py
./teste_nvdec/motion_gate_plugin/run_yolo_person_3cams.py
./teste_nvdec/motion_gate_plugin/monitor_window_3cams.py
```

Saidas:

- `logs/motion_gate_3cams.log`
- `logs/resource_samples.csv`
- `logs/summary.json`
- `logs/motion_person_3cams.log`
- `logs/motion_person_resource_samples.csv`
- `logs/motion_person_summary.json`
- `logs/monitor_window_3cams_events.log`
- `logs/monitor_window_3cams.pid`

Janela visual:

```text
praias_1 | gran_vista | garden
```

Estados:

- `AGUARDANDO MOVIMENTO`
- `ANALISANDO...`
- `PESSOA DETECTADA - Ns`

Quando `PERSON_GATE_DETECTED` chega, a camera fica em `PESSOA DETECTADA` por
30 segundos. Nova deteccao dentro desses 30 segundos reseta o contador.

## Gravacao e AV1

O runner Triton mantem um cache H.264 comprimido de 13 segundos por camera e
solicita ate 8 segundos anteriores ao evento. Como o Smart Record precisa
comecar em um keyframe, isso preserva pelo menos cerca de 5 segundos nas
cameras testadas, cujo GOP e de aproximadamente 2 segundos.

Ao encerrar o evento, o MP4 H.264 completo entra numa fila de no maximo duas
transcodificacoes simultaneas no processo da janela. O FFmpeg usa NVDEC e
`av1_nvenc` para gerar AV1 VBR de 1 Mbps, com pico de 2 Mbps e keyframe a cada
2 segundos. O arquivo e escrito como `.part.mp4`; codec, duracao e quantidade
de keyframes sao validados antes do rename atomico para `_av1.mp4`. Durante os
testes, o H.264 original nunca e apagado.

Ultimo auto-teste aquecido de pre-buffer e AV1:

- 8 segundos depois do gatilho e aproximadamente 6,5 segundos anteriores
- H.264: 7,87 MB; AV1: 1,86 MB
- duracao validada: 14,47 segundos nos dois formatos
- transcodificacao AV1: 0,57 segundo

Ultimo teste YOLO limpo:

- retorno: `0`
- resolucao do pipeline: `1280x720`
- threshold de pessoa: `0.15`
- engine carregado de `models/yolo11n_b3_640_fp16.engine`
- CPU Docker media: `21.439%`
- GPU media: `14.095%`
- decoder media: `1.905%`
