# Manual rapido: DeepStream no servidor Youmart

Este guia e para testar DeepStream sem mexer no motor original.

Estado local verificado em 2026-06-18:

- Ubuntu 24.04.4 LTS
- GPU: NVIDIA GeForce RTX 5060
- Driver: 595.71.05
- CUDA mostrado pelo driver: 13.2
- Docker instalado
- NVIDIA Container Toolkit instalado
- GStreamer local instalado
- Imagem baixada: `nvcr.io/nvidia/deepstream:9.0-triton-multiarch` (`16.4GB`)

Fontes oficiais:

- Instalacao DeepStream: https://docs.nvidia.com/metropolis/deepstream/dev-guide/text/DS_Installation.html
- Containers DeepStream: https://docs.nvidia.com/metropolis/deepstream/dev-guide/text/DS_docker_containers.html
- Performance DeepStream: https://docs.nvidia.com/metropolis/deepstream/dev-guide/text/DS_Performance.html
- Smart Video Record: https://docs.nvidia.com/metropolis/deepstream/dev-guide/text/DS_Smart_video.html

## 1. Ideia do teste

O objetivo nao e substituir o app agora. O objetivo e validar:

```text
RTSP/MediaMTX -> DeepStream/NVDEC -> detector pessoa -> evento -> gravacao por evento
```

O app atual continua rodando. O DeepStream deve ser testado em paralelo.

## 2. Verificacoes antes de instalar

```bash
nvidia-smi
docker --version
dpkg -l | grep nvidia-container-toolkit
```

Teste se Docker enxerga a GPU:

```bash
docker run --rm --gpus all nvidia/cuda:13.0.0-base-ubuntu24.04 nvidia-smi
```

Se esse comando falhar, o problema e Docker/GPU antes de ser DeepStream.

## 3. Baixar imagem oficial DeepStream

Para Ubuntu 24.04 e dGPU x86_64, usar container oficial da NVIDIA.

Imagem recomendada para desenvolvimento/teste:

```bash
docker pull nvcr.io/nvidia/deepstream:9.0-triton-multiarch
```

Imagem de samples/runtime, quando disponivel no NGC:

```bash
docker pull nvcr.io/nvidia/deepstream:9.0-samples-multiarch
```

Se a imagem `samples` nao existir ou pedir login, usar a `triton-multiarch`.

## 4. Rodar container DeepStream

A imagem `9.0-triton-multiarch` tem entrypoint proprio do Triton. Para usar como shell de testes,
sobrescrever o entrypoint:

```bash
docker run -it --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  -v "$PWD":/workspace/youmart \
  -v /mnt/Monitoramento:/mnt/Monitoramento \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch
```

Dentro do container:

```bash
nvidia-smi
deepstream-app --version-all
```

Validado localmente:

```text
deepstream-app version 9.0.0
DeepStreamSDK 9.0.0
CUDA Driver Version: 13.2
CUDA Runtime Version: 13.1
TensorRT Version: 10.14
cuDNN Version: 9.17
nvv4l2decoder_ok
nvstreammux_ok
```

Se a imagem pedir pacotes multimidia adicionais, a documentacao oficial orienta rodar scripts de instalacao adicionais dentro do container.

## 5. Teste basico com sample NVIDIA

Dentro do container, procurar os samples:

```bash
ls /opt/nvidia/deepstream/deepstream/samples/configs/deepstream-app
```

Rodar um teste basico:

No DeepStream 9.0 desta imagem, alguns nomes de samples mudaram. Existem configs em:

```bash
/opt/nvidia/deepstream/deepstream/samples/configs/deepstream-app
/opt/nvidia/deepstream/deepstream/samples/configs/deepstream-app-triton
```

Em servidor sem tela, prefira configs com sink falso ou edite o sink para nao renderizar.

## 6. Teste RTSP de uma camera do MediaMTX

Primeiro pegar a URL no cadastro:

```bash
python3 - <<'PY'
import json
for c in json.load(open('/workspace/youmart/RTMP/cameras.json')):
    if c['nome'] == 'Easy_Residence':
        print(c['url'])
PY
```

Dentro do container, testar se o GStreamer abre a camera:

```bash
gst-launch-1.0 -e \
  rtspsrc location='rtsp://127.0.0.1:8554/live/Easy_Residence' latency=200 protocols=tcp ! \
  rtph264depay ! h264parse ! nvv4l2decoder ! fakesink sync=false
```

Resultado local: funcionou. O pipeline abriu a camera e entrou em `PLAYING`.

Observacao: a camera tambem tem audio. O GStreamer/DeepStream pode avisar:

```text
No decoder available for type 'audio/mpeg...'
```

Para o nosso uso isso nao bloqueia video/inferencia.

## 7. Teste de detector de pessoa

Comecar com modelo sample da NVIDIA, nao com o nosso YOLO.

Objetivo do primeiro teste:

```text
1 camera RTSP
decode GPU
inferencia sample
sem render
medir CPU/GPU
```

Depois evoluir para:

```text
5 cameras
10 cameras
20 cameras
39 cameras
```

Medir fora do container:

```bash
nvidia-smi dmon -s u -c 30
pidstat -p ALL 1 30
```

### 7.1 Resultado ja validado com uma camera

Arquivos criados no projeto:

```text
teste_nvdec/deepstream_test/easy_residence_app.txt
teste_nvdec/deepstream_test/easy_residence_infer.txt
teste_nvdec/deepstream_test/easy_residence_app_interval4.txt
teste_nvdec/deepstream_test/easy_residence_infer_interval4.txt
teste_nvdec/deepstream_test/five_cameras_app_interval4.txt
teste_nvdec/deepstream_test/five_cameras_infer_interval4.txt
```

Rodar o teste de uma camera:

```bash
docker run --name ds_easy_test --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 45 deepstream-app -c /workspace/youmart/teste_nvdec/deepstream_test/easy_residence_app.txt"
```

Comando de medicao enquanto roda:

```bash
docker stats ds_easy_test --no-stream
nvidia-smi dmon -s u -c 30
docker top ds_easy_test -eo pid,comm,pcpu,pmem,args
```

Resultado observado na primeira execucao:

```text
Camera: Easy_Residence
Fonte: rtsp://127.0.0.1:8554/live/Easy_Residence
Resolucao: 1920x1080
FPS da camera: 20
DeepStream: pipeline running
FPS observado pelo DeepStream: ~20 FPS
CPU container: ~100% durante inferencia em todo frame, cerca de 1 nucleo
RAM container: ~1.8GB a ~2.1GB
GPU compute: variou aproximadamente 8% a 18%
GPU decoder: baixo, 0% a 3%
```

Importante: esse teste roda inferencia em todo frame (`interval=0`) e em 1080p.
Nao e ainda a configuracao otimizada desejada.

### 7.1.1 Teste com inferencia reduzida

Arquivos:

```text
teste_nvdec/deepstream_test/easy_residence_app_interval4.txt
teste_nvdec/deepstream_test/easy_residence_infer_interval4.txt
```

Configuracao:

```text
interval=4
```

Isso significa inferir 1 frame e pular 4. Em uma camera de 20 FPS,
equivale a algo proximo de 4 inferencias por segundo.

Rodar:

```bash
docker run --name ds_easy_interval4 --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 60 deepstream-app -c /workspace/youmart/teste_nvdec/deepstream_test/easy_residence_app_interval4.txt"
```

Resultado observado:

```text
Startup: ~40s construindo engine TensorRT
Pipeline apos startup: ~20 FPS de entrada
CPU durante build/startup: perto de 100% do container
CPU em regime apos pipeline rodando: ~7% a ~8% na maior parte das amostras
RAM em regime: ~2.1GB
GPU decoder: baixo, 0% a 1% nas amostras visiveis
```

Conclusao parcial: reduzir a frequencia de inferencia derrubou bastante a CPU
em regime. O custo inicial ficou alto porque o engine TensorRT ainda esta sendo
reconstruido a cada container efemero; para benchmark mais limpo, persistir o
engine em volume ou manter container sem `--rm`.

### 7.1.2 Teste com 5 cameras simultaneas

Arquivos:

```text
teste_nvdec/deepstream_test/five_cameras_app_interval4.txt
teste_nvdec/deepstream_test/five_cameras_infer_interval4.txt
```

Cameras usadas:

```text
Easy_Residence  h264 1920x1080 20 FPS
garden          h264 1920x1080 12 FPS
gran_vista      h264 1280x960  15 FPS
praias_1        h264 1920x1080 15 FPS
mirante_1       hevc 1280x720  30 FPS
```

Configuracao:

```text
batch-size=5
interval=4
sink=fakesink
OSD desligado
sem gravacao
```

Rodar:

```bash
docker run --name ds_five_interval4 --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 110 deepstream-app -c /workspace/youmart/teste_nvdec/deepstream_test/five_cameras_app_interval4.txt"
```

Resultado observado:

```text
Startup/build TensorRT batch 5: ~63s
CPU durante build/startup: perto de 90% a 105% do container
RAM durante build/startup: ~1.8GB a ~1.9GB

Regime apos pipeline rodando:
CPU container: ~26% a ~30% na maior parte das amostras
RAM container: ~2.2GB
GPU compute: geralmente ~9% a ~19% nas amostras finais
GPU decoder: apareceu entre 0% e 9%, com varios pontos em 3%-8%
```

FPS por fonte em regime:

```text
FPS 0 Easy_Residence: ~18-22 FPS
FPS 1 garden:         ~24 FPS observado no pipeline
FPS 2 gran_vista:     ~29-31 FPS observado no pipeline
FPS 3 praias_1:       ~29-30 FPS observado no pipeline
FPS 4 mirante_1:      ~29-31 FPS observado no pipeline
```

Observacao: alguns FPS observados ficaram acima do `ffprobe` inicial de certas cameras.
Para conclusao final, medir novamente com app principal parado e checar se MediaMTX
esta entregando duplicacao/repeticao de frames ou se o `avg_frame_rate` do `ffprobe`
nao reflete o fluxo real.

Conclusao parcial: 5 cameras simultaneas com DeepStream, batch 5 e `interval=4`
rodaram sem travar. A CPU em regime ficou bem abaixo do startup e parece promissora
para escalar testes, mas ainda com o app principal rodando ao fundo.

### 7.1.3 Teste com eventos de deteccao

Arquivos:

```text
teste_nvdec/deepstream_test/five_cameras_app_interval4_events.txt
teste_nvdec/deepstream_test/five_cameras_infer_interval4_events.txt
teste_nvdec/deepstream_test/eventos_kitti/
```

Configuracao:

```text
5 cameras simultaneas
batch-size=5
interval=4
sink=fakesink
OSD desligado
saida de evento via gie-kitti-output-dir
```

Rodar:

```bash
rm -rf teste_nvdec/deepstream_test/eventos_kitti
mkdir -p teste_nvdec/deepstream_test/eventos_kitti

docker run --name ds_five_events --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 100 deepstream-app -c /workspace/youmart/teste_nvdec/deepstream_test/five_cameras_app_interval4_events.txt"
```

Resultado observado:

```text
Startup/build TensorRT batch 5: ~59s a ~63s
Arquivos de evento gerados: 4645
Arquivos com deteccao: 691
Arquivos vazios: 3954

Deteccoes por classe:
road_sign: 839
car:       633
person:    394

Arquivos com deteccao por fonte:
source0 Easy_Residence: 129
source1 garden:          60
source2 gran_vista:     169
source3 praias_1:       194
source4 mirante_1:      139
```

CPU/GPU observados:

```text
CPU durante build/startup: ~93% a ~102%
RAM durante build/startup: ~1.84GB a ~1.89GB

Regime apos pipeline rodando:
CPU container: caiu para ~20% a ~27%, depois varias amostras em ~10% a ~13%
RAM container: ~2.2GB
GPU compute: geralmente ~6% a ~17% nas amostras finais
GPU decoder: geralmente ~2% a ~5% nas amostras finais
```

FPS por fonte em regime:

```text
FPS 0 Easy_Residence: ~19-20 FPS
FPS 1 garden:         ~23-25 FPS
FPS 2 gran_vista:     ~24-31 FPS
FPS 3 praias_1:       ~29-30 FPS
FPS 4 mirante_1:      ~30-31 FPS
```

Conclusao parcial: o DeepStream conseguiu gerar eventos de deteccao com 5 cameras,
mantendo a inferencia reduzida. Isso valida o caminho tecnico para "detectar -> gerar
evento -> app reagir".

Importante: `gie-kitti-output-dir` cria muitos arquivos, inclusive vazios quando nao
ha objeto no frame. Serve para teste tecnico, mas nao deve ser o formato final do
produto. Para producao, o melhor caminho e gerar JSON somente quando houver `person`
acima do limiar escolhido, ou usar probe/plugin para enviar evento direto ao app.

### 7.2 Tentativas que nao viraram caminho principal

O sample `deepstream-app-triton/source1_primary_detector_peoplenet_transformer.txt`
subiu o pipeline, mas o repositorio de modelo da imagem tinha apenas `config.pbtxt`
para `peoplenet_transformer`, sem versao/modelo carregavel.

Erro observado:

```text
failed to load model 'Primary_Detector': at least one version must be available
```

Por isso, o primeiro teste valido usou `nvinfer` com ONNX local:

```text
/opt/nvidia/deepstream/deepstream/samples/models/Primary_Detector/resnet18_trafficcamnet_pruned.onnx
```

Esse modelo e sample da NVIDIA para teste tecnico. Nao e ainda o detector final ideal para nosso produto.

## 8. Smart Record

DeepStream tem Smart Video Record para gravacao por evento.

Conceito:

```text
pipeline analisa o video
evento de pessoa dispara gravacao
cache inclui segundos antes do evento
grava o feed original
encerra apos regra de tempo
```

Isso e mais adequado do que guardar video cru na VRAM.

Documentacao:

https://docs.nvidia.com/metropolis/deepstream/dev-guide/text/DS_Smart_video.html

### 8.1 Teste ao vivo com praias_1

Arquivos criados:

```text
teste_nvdec/deepstream_test/praias_1_smart_record_test5.txt
teste_nvdec/deepstream_test/praias_1_smart_record_infer.txt
teste_nvdec/smart_record/praias_1/
teste_nvdec/logs/praias_1_sr_kitti/
```

Fonte:

```text
rtsp://127.0.0.1:8554/live/praias_1
```

Rodar:

```bash
rm -rf teste_nvdec/smart_record/praias_1/* teste_nvdec/logs/praias_1_sr_kitti
mkdir -p teste_nvdec/smart_record/praias_1 teste_nvdec/logs/praias_1_sr_kitti

docker run --name ds_praias_sr --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 110 deepstream-test5-app -c /workspace/youmart/teste_nvdec/deepstream_test/praias_1_smart_record_test5.txt"
```

Como acompanhar durante o teste:

```bash
find teste_nvdec/smart_record/praias_1 -type f -printf '%f %s bytes\n'
find teste_nvdec/logs/praias_1_sr_kitti -type f | wc -l
docker stats ds_praias_sr --no-stream
nvidia-smi dmon -s u -c 30
```

Resultado observado:

```text
Pipeline ao vivo: rodando perto de 30 FPS
Smart Record gerou 2 MP4s
Deteccoes totais em arquivo KITTI: 1940
Deteccoes person: 269

Arquivo 1:
praias_1_sr_0_00000_20260618-150743_32.mp4
h264 1920x1080
duracao: 17.462s
tamanho: 9.1MB

Arquivo 2:
praias_1_sr_0_00001_20260618-150823_32.mp4
h264 1920x1080
duracao: 23.349s
tamanho: 12.1MB
```

CPU/GPU observados:

```text
CPU durante build/startup: ~92% a ~101%
CPU em regime: ~10% a ~14%
RAM em regime: ~2.1GB
GPU compute: geralmente ~9% a ~17%
GPU decoder: apareceu em ~1% a ~2% no fim das amostras
```

Conclusao parcial: o Smart Record funcionou com RTSP ao vivo e gravou arquivos
MP4 reproduziveis em H264 1920x1080. A deteccao de pessoa tambem funcionou em
paralelo.

Importante: este teste ainda nao ligou `person` diretamente ao inicio/fim da gravacao.
O `deepstream-test5-app` demonstra Smart Record por eventos locais temporizados.
Portanto, este teste valida a camada "DeepStream consegue gravar por Smart Record",
mas ainda falta a camada "deteccao de pessoa controla Smart Record".

Aviso observado:

```text
Invalid PTS found in stream. Stream recorded by Smart Record might have issues
```

Os arquivos foram gerados e o `ffprobe` conseguiu ler duracao/codec/resolucao, mas
esse aviso precisa ser acompanhado nos proximos testes, principalmente quando o
gatilho for `person` e a gravacao depender de timestamps corretos.

## 8.2 Motion detection leve com Optical Flow

Objetivo:

```text
praias_1 ao vivo
  -> decode GPU
  -> resize para 320x180
  -> Optical Flow NVIDIA
  -> motion_score por segundo
```

O plugin local existe:

```text
nvof
Gstreamer NV Optical Flow Plugin
Device Supports Optical Flow Functionality
```

Primeira tentativa direta com `gst-launch` sem `nvstreammux` falhou:

```text
nvopticalflow: Received invalid batch_size i.e. 0
streaming stopped, reason not-negotiated
```

Conclusao: `nvof` precisa receber metadata de batch do DeepStream, entao o pipeline
correto passa por `nvstreammux`.

Baseline sem Optical Flow, apenas decode e resize para 320x180:

```bash
docker run --name ds_flow_baseline --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 70 gst-launch-1.0 -q rtspsrc location='rtsp://127.0.0.1:8554/live/praias_1' latency=200 protocols=tcp ! rtph264depay ! h264parse ! nvv4l2decoder ! nvvideoconvert ! 'video/x-raw(memory:NVMM),format=NV12,width=320,height=180' ! fakesink sync=false"
```

Resultado baseline:

```text
CPU container: ~6.7% a ~7.8%
RAM container: ~253MB a ~255MB
GPU decoder: geralmente ~1% a ~3%
```

Teste com Optical Flow em 320x180:

```bash
docker run --name ds_flow_nvof --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "timeout 70 gst-launch-1.0 -q nvstreammux name=mux batch-size=1 width=320 height=180 live-source=1 batched-push-timeout=40000 nvbuf-memory-type=0 ! nvof gpu-id=0 preset-level=0 grid-size=0 pool-size=7 ! fakesink sync=false rtspsrc location='rtsp://127.0.0.1:8554/live/praias_1' latency=200 protocols=tcp ! rtph264depay ! h264parse ! nvv4l2decoder ! queue ! mux.sink_0"
```

Resultado com `nvof`:

```text
CPU container: ~8.5% a ~10.0%
RAM container: ~266MB a ~268MB
GPU decoder: geralmente ~0% a ~1%
GPU OFA no nvidia-smi dmon: 0% nas amostras, mas o contexto foi criado
```

Log importante:

```text
Device name: NVIDIA GeForce RTX 5060
Device Supports Optical Flow Functionality
gst_ds_optical_flow_set_caps: Creating OpticalFlow Context for Source = 0
libnvds_opticalflow_dgpu: Setting GPU_ID = 0
```

Para extrair um score real, foi criado um mini app C baseado na metadata do `nvof`:

```text
teste_nvdec/flow/nvof_motion_score.c
teste_nvdec/flow/nvof_motion_score
teste_nvdec/logs/praias_1_flow_score.log
```

Compilar dentro do container:

```bash
docker run --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "cd /workspace/youmart && gcc -Wall -Wextra -O2 -o teste_nvdec/flow/nvof_motion_score teste_nvdec/flow/nvof_motion_score.c -I/opt/nvidia/deepstream/deepstream/sources/includes -L/opt/nvidia/deepstream/deepstream/lib -Wl,-rpath,/opt/nvidia/deepstream/deepstream/lib -lnvds_meta -lnvdsgst_meta \$(pkg-config --cflags --libs gstreamer-1.0 gstreamer-video-1.0 glib-2.0) -lm"
```

Rodar:

```bash
docker run --name ds_flow_score --rm \
  --entrypoint /bin/bash \
  --gpus all \
  --network=host \
  -v "$PWD":/workspace/youmart \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
  nvcr.io/nvidia/deepstream:9.0-triton-multiarch \
  -lc "cd /workspace/youmart && timeout 35 ./teste_nvdec/flow/nvof_motion_score rtsp://127.0.0.1:8554/live/praias_1 | tee teste_nvdec/logs/praias_1_flow_score.log"
```

Resultado do score:

```text
Linhas de score: 32
motion_score medio: ~1.155
maior media por janela: ~1.288
maior vetor bruto observado: ~472.474
frames por janela: ~29 a ~31
vetores por janela: ~104400 a ~111600
```

Resultado do consumo com score:

```text
CPU container: ~8.5% a ~10.0%, com uma amostra final de encerramento em ~17%
RAM container: ~263MB a ~264MB
GPU decoder: geralmente ~1%
GPU OFA no dmon: 0% nas amostras, possivelmente por custo baixo/arredondamento
```

Conclusao parcial: Optical Flow em 320x180 funcionou e gerou `motion_score` real
por segundo. O custo adicional sobre o baseline foi pequeno, cerca de 1.5 a 2.5
pontos percentuais de CPU no container neste teste. Isso parece viavel como filtro
leve antes do detector de pessoa.

Ainda falta calibrar limiar:

```text
motion_score baixo/parado
motion_score com pessoa andando
motion_score com carro/sombra/chuva
```

So depois disso vale ligar:

```text
motion_score acima do limiar -> roda detector de pessoa -> Smart Record
```

## 8.3 Teste final isolado: motion -> person -> gravacao

Objetivo pedido:

```text
4 cameras ao vivo
  -> motion detection leve em baixa resolucao
  -> se tiver movimento, promover para detector de pessoa em imagem melhor
  -> se detectar pessoa, gravar video
  -> parar o teste no primeiro video salvo
```

Arquivo criado:

```text
teste_nvdec/final_test_motion_person_record.py
```

Cameras usadas:

```text
praias_1
garden
gran_vista
Easy_Residence
```

Fluxo implementado neste teste:

```text
4 processos nvof_motion_score em 320x180
  -> primeiro motion_score acima do limiar vence
  -> sobe deepstream-app full-res 1920x1080 nessa camera
  -> monitora eventos KITTI procurando person
  -> ao detectar person, grava RTSP original com ffmpeg -c copy por 30s
  -> encerra detector e finaliza o teste
```

Rodar:

```bash
chmod +x teste_nvdec/final_test_motion_person_record.py
./teste_nvdec/final_test_motion_person_record.py
```

Parametros opcionais:

```bash
YOUMART_MOTION_THRESHOLD=1.20
YOUMART_PERSON_TIMEOUT_SEC=90
YOUMART_RECORD_SECONDS=30
```

Resultado observado:

```text
Inicio: 2026-06-18 12:31:13
Motion trigger: garden
motion_score garden: avg=2.926 max=864.521
Promocao full-res: 2026-06-18 12:31:22
Person detectado: 2026-06-18 12:32:13
Gravacao iniciada: 2026-06-18 12:32:13
Gravacao finalizada: 2026-06-18 12:32:43
```

Arquivo salvo:

```text
teste_nvdec/final_test/output/garden_20260618-123213_person_trigger.mp4
```

Validacao do arquivo:

```text
codec: h264
resolucao: 1920x1080
duracao: 29.550333s
tamanho: 7949205 bytes
```

Log principal:

```text
teste_nvdec/final_test/logs/final_test.log
```

Resumo JSON:

```text
teste_nvdec/final_test/logs/final_test_summary.json
```

Conclusao parcial: o encadeamento de decisao funcionou no teste isolado:

```text
motion baixo-res -> detector full-res -> person -> video salvo -> encerra
```

Limitacao importante: esta versao ainda nao e o Smart Record interno do DeepStream
controlado diretamente por `person`. A gravacao foi feita com `ffmpeg -c copy` do
RTSP original depois que o detector confirmou pessoa. Isso valida o comportamento
de alto nivel, mas ainda falta transformar em pipeline unico:

```text
motion_score -> nvinfer person -> NvDsSRStart/NvDsSRStop -> bridge JSON
```

## 8.4 Runner preparado para todas as cameras

Estado: codigo preparado, ainda nao executado.

Arquivo:

```text
teste_nvdec/all_cameras_motion_person_record.py
```

Objetivo:

```text
todas as cameras RTMP cadastradas em RTMP/cameras.json
  -> motion detection leve 320x180 via Optical Flow
  -> se motion_score passar do limiar, sobe detector de pessoa full-res
  -> se detectar person, inicia gravacao do RTSP original com ffmpeg -c copy
  -> enquanto person continuar aparecendo, reseta o contador de 30s
  -> 30s sem person: encerra o MP4
  -> 5min maximo: encerra o MP4 de qualquer jeito
  -> salva por condominio
```

Pasta de saida:

```text
teste_nvdec/gravacoes teste/<nome do condominio>/<camera>_<data>_person.mp4
```

Exemplo:

```text
teste_nvdec/gravacoes teste/Reserva das Praias/praias_1_20260618-123456_person.mp4
```

Rodar somente quando for testar:

```bash
./teste_nvdec/all_cameras_motion_person_record.py
```

Parametros opcionais:

```bash
YOUMART_MOTION_THRESHOLD=1.20
YOUMART_NO_PERSON_STOP_SEC=30
YOUMART_MAX_RECORD_SEC=300
YOUMART_PERSON_TIMEOUT_SEC=90
YOUMART_DETECTOR_INTERVAL=4
YOUMART_MAX_ACTIVE_DETECTORS=4
```

Logs:

```text
teste_nvdec/all_cameras_test/logs/all_cameras.log
teste_nvdec/all_cameras_test/logs/motion_<camera>.log
teste_nvdec/all_cameras_test/logs/detector_<camera>.log
```

Comportamento importante:

```text
motion roda em todas as cameras
detector full-res so sobe quando ha movimento
o numero de detectores simultaneos e limitado por YOUMART_MAX_ACTIVE_DETECTORS
se uma camera nao detecta person apos YOUMART_PERSON_TIMEOUT_SEC, o detector dela fecha
se o processo de motion cair, ele tenta reiniciar
```

Limitacao desta versao: ainda nao e um pipeline DeepStream unico com
`NvDsSRStart/NvDsSRStop`. A gravacao ainda e `ffmpeg -c copy` do RTSP original,
mas agora com a regra profissional de:

```text
person reseta 30s
maximo 5min
saida por condominio
```

## 9. Como integrar depois com o app atual

Arquitetura sugerida:

```text
MediaMTX
  -> DeepStream detecta pessoa
  -> DeepStream/servico gera evento JSON
  -> Python/app atual recebe evento
  -> app registra log, dashboard, armazenamento
  -> gravacao por evento fica no DeepStream/FFmpeg
```

O app atual continuaria responsavel por:

- cadastro de cameras
- dashboard
- logs
- regras de armazenamento
- auditoria
- permissoes de limpeza

DeepStream ficaria responsavel por:

- decode GPU
- inferencia
- tracking/motion, se usado
- evento de pessoa
- smart recording, se aprovado

## 10. Plano seguro de prototipo

Status atual:

1. Docker com GPU: validado.
2. Container DeepStream 9.0: validado.
3. RTSP da Easy Residence via MediaMTX: validado.
4. Decode/inferencia DeepStream em uma camera: validado.
5. Decode/inferencia DeepStream com 5 cameras: validado.
6. Evento de deteccao em 5 cameras via saida KITTI: validado para teste.
7. Smart Record ao vivo com praias_1 por evento local temporizado: validado para teste.
8. Motion detection leve via Optical Flow em 320x180: validado para teste.
9. Teste isolado 4 cameras motion -> person -> gravacao -> parar no primeiro video: validado.
10. Batch dinamico TensorRT 1-16 com duas instancias Triton preparadas: validado
    ponta a ponta com 3 cameras; carga batch 8/16 ainda nao validada.

Proximos passos:

1. Criar configuracao otimizada para 1 camera:
   - sem OSD
   - sem tela
   - sem audio
   - `interval` para reduzir inferencia para 2-5 FPS
   - possivelmente `streammux` menor para analise
2. Medir 1 camera com app atual parado, para benchmark limpo.
3. Calibrar limiar do `motion_score` em cenas parada/movimento real.
4. Trocar saida KITTI por evento JSON enxuto, somente quando detectar `person`.
5. Ligar `motion_score` -> `person` -> `NvDsSRStart/NvDsSRStop` em app DeepStream unico.
6. Criar bridge JSON para o app.
7. So depois pensar em integracao com o app.

Nao substituir o motor atual ate o DeepStream provar estabilidade por horas/dias.

## 11. Fluxo alvo combinado

Ainda nao implementado. Fluxo desejado:

```text
RTSP / MediaMTX
  -> DeepStream / NVDEC
  -> motion detection ou inferencia reduzida na GPU em baixa resolucao
  -> mudou frame / candidato de movimento?
  -> detector de pessoa na GPU
  -> detectou pessoa?
  -> Smart Record comeca a gravar stream original comprimido
  -> continua verificando pessoa durante a gravacao
  -> 30s sem pessoa ou 5min maximo
  -> fecha arquivo
  -> Python/app recebe evento e registra
```

O teste atual esta apenas neste trecho:

```text
RTSP / MediaMTX
  -> DeepStream
  -> inferencia GPU
  -> evento de deteccao em arquivo
  -> metricas FPS/CPU/GPU
```

## 12. Triton com batch dinamico 1-16

Implementacao isolada em:

```text
teste_nvdec/motion_gate_plugin/triton_dynamic/
```

Fluxo validado:

```text
Optical Flow 320x180
  -> plugin mantem fontes ativas por camera
  -> personmux monta batch parcial, maximo 16
  -> youdynamicbatchmonitor registra tamanho e fontes
  -> nvinferserver / Triton
  -> YOLO11n TensorRT FP16, perfil batch 1/8/16
  -> duas instancias TensorRT pre-carregadas
  -> parser anexa metadata person ao DeepStream
```

Arquivos principais:

```text
triton_dynamic/run_dynamic_triton_3cams.c
triton_dynamic/config_yolo11_dynamic.txt
motion_gate_plugin/yolo11_person_parser.cpp
triton_dynamic/model_repository/yolo11_person_dynamic/config.pbtxt
triton_dynamic/model_repository/yolo11_person_dynamic/1/model.plan
```

O engine foi gerado com:

```text
min batch: 1
opt batch: 8
max batch: 16
FP16
duas instancias no instance_group do Triton
```

Teste forcando as tres cameras ativas:

```text
batches observados: 2 e 3
media registrada: ~2,55 frames por batch
CPU container: ~21,6% de um nucleo
RAM container: ~892 MiB
VRAM do processo: ~1.257 MiB
GPU do processo nas amostras: ~1% a 5%
erros do pipeline/Triton: 0
```

O `interval=4` limita inferencia a aproximadamente um de cada cinco batches.
Os avisos do `gst-plugin-scanner` sobre plugins opcionais de audio/DVD nao afetam
este pipeline.

Correcao de 19/06/2026: o primeiro prototipo usava
`triton_dynamic/yolo11_triton_process.cpp` para interpretar manualmente
`output0`. Ele executava a inferencia, mas nao publicava as pessoas encontradas.
O pipeline ativo usa o parser `NvDsInferParseYolo11Person`, ja validado pelo
DeepStream, configurado no bloco `postprocess.detection` do nvinferserver. No
teste forcado apos a troca, foram encontrados 103 frames com pessoa em
`praias_1`; antes da troca, o contador permanecia zerado.

Correcao adicional de 19/06/2026: a normalizacao RGB de `0..255` para `0..1`
passou a fazer parte do proprio ONNX/engine TensorRT. O nvinferserver entrega a
entrada bruta e o primeiro operador do engine multiplica por `1/255`. Isso evita
que uma diferenca de configuracao do preprocessamento transforme uma loja vazia
em falso positivo. Na validacao offline, a maior confianca de pessoa foi
`0,114` na captura vazia de `praias_1` e `0,906` na captura de `gran_vista` com
pessoas.

Com `interval=4`, frames pulados pelo detector nao zeram mais a confirmacao de
pessoa. O contador so e zerado quando `bInferDone` confirma que aquele frame foi
realmente analisado e nao contem pessoa. A sondagem periodica de fontes quietas
foi desativada neste teste: o YOLO recebe frames somente depois de movimento ou
enquanto uma pessoa ja confirmada mantem a camera ativa.

A janela de monitoramento permanece com o RTSP ao vivo limpo, sem congelar ou
desenhar caixas. Quando ha uma pessoa, o proprio pipeline DeepStream separa o
frame exato e salva um JPEG silenciosamente em
`motion_gate_plugin/logs/yolo_frames/`. As coordenadas e confiancas ficam em
`logs/yolo_audit.csv` e no log de eventos. Sao mantidos os 600 positivos mais
recentes por camera para impedir crescimento ilimitado. As coordenadas usam o
tamanho de saida do `personmux` (`1280x720`), que e o mesmo plano em que o
detector publicou as caixas; usar a resolucao original deslocava o track.

Limite do teste: com somente tres fontes, foi validado o perfil dinamico e a
execucao com duas instancias carregadas, mas nao foi criada fila suficiente para
demonstrar ganho da segunda instancia nem batches 8/16. Essa medicao exige pelo
menos 8 fontes ativas e deve ser feita sem a janela OpenCV duplicando decode.

## 13. Smart Record controlado pelo plugin

Implementado em 19/06/2026 no runner dinamico de tres cameras:

```text
H.264 original -> tee -> h264parse -> Smart Record -> MP4
                  |
                  -> NVDEC -> Optical Flow -> motion gate
                     -> TensorRT -> youpersoncounter
```

O `youpersoncounter` e o dono da maquina de estados de gravacao. Depois de tres
confirmacoes consecutivas, ele emite `record-start`, renova o instante da ultima
pessoa e emite `record-stop` depois de 30 segundos sem pessoa ou no limite de 5
minutos. O runner nao reavalia movimento, classe ou confianca; apenas executa
`NvDsSRStart/NvDsSRStop` quando recebe a ordem pronta do plugin.

A gravacao nao usa NVENC: o H.264 original ja comprimido e copiado para o MP4,
com cache de ate 5 segundos anteriores ao evento. Isso evita uma segunda
decodificacao e reencodificacao. NVDEC, Optical Flow, resize/batch e TensorRT
continuam na GPU no ramo de analise.

Saida:

```text
teste_nvdec/gravacoes teste/praias_1/
teste_nvdec/gravacoes teste/gran_vista/
teste_nvdec/gravacoes teste/garden/
```

Autoteste do ramo Smart Record: aprovado. Um evento temporario de 10 segundos
gerou MP4 H.264 valido, `1920x1080`, duracao reportada de `8,566667s` e tamanho
de `4.359.193` bytes. O servico normal foi reaberto sem o autoteste; nesse modo,
somente o plugin inicia gravacoes reais.

Validacao com evento real: o plugin confirmou pessoa na `garden`, iniciou a
sessao, resetou o contador quando a pessoa reapareceu e encerrou naturalmente
apos `30,078s` sem pessoa. O callback fechou um MP4 H.264 valido, `1920x1080`,
com `111,516667s` e `29.404.742` bytes. O tempo inclui o cache anterior ao
evento. O servico permaneceu ativo depois do fechamento.

A janela de teste nao abre mais leitores RTSP/OpenCV. Ela mostra somente os
estados `AGUARDANDO MOVIMENTO`, `IDENTIFICANDO PESSOA` e
`PESSOA DETECTADA (GRAVANDO)`, junto do ultimo numero de frame analisado pelo
YOLO e do contador de 30 segundos sem pessoa.

## 14. Estado atual — 23/06/2026

### Pipeline em producao com 39 cameras

O pipeline foi validado com todas as 39 cameras cadastradas em `RTMP/cameras.json`.
No teste de 23/06, 35 cameras passaram no precheck RTSP (200 OK) e entraram no
pipeline. As 4 restantes receberam 404 do MediaMTX e foram puladas automaticamente.

Resultado do teste completo:

```text
RECORD_START:         360
RECORD_DONE:          324
AV1_TRANSCODE_DONE:   316  (97.5% de sucesso)
AV1_TRANSCODE_FAILED:   8  (original H.264 preservado em todos)
```

### Estrutura de arquivos atual

```text
motion_gate_plugin/
    monitor_window_3cams.py       <- entry point (lanca tudo)
    gstyoumotiongate.c            <- plugin GStreamer youmotiongate
    run_motion_gate_3cams.c       <- compilado pelo build (legado)
    run_motion_person_3cams.c     <- compilado pelo build (fallback --legacy-nvinfer)
    build_motion_gate.sh
    triton_dynamic/
        run_dynamic_triton_3cams.c   <- pipeline principal (C/GStreamer)
        build_dynamic_triton.sh
        config_yolo11_dynamic.txt
        runtime_cameras.tsv          <- gerado automaticamente pelo monitor
        model_repository/
            yolo11_person_dynamic/1/model.plan

_arquivo/                         <- testes antigos preservados
```

### Como rodar

```bash
cd "/opt/servidor-cameras"
python3 teste_nvdec/motion_gate_plugin/monitor_window_3cams.py
```

O monitor faz automaticamente:

1. Le `RTMP/cameras.json` e gera `runtime_cameras.tsv`
2. Compila os binarios dentro do container DeepStream
3. Faz precheck RTSP de cada camera antes de abrir o pipeline
4. Sobe o container `ds_monitor_window_allcams` com o pipeline C
5. Exibe janela Tkinter com status de cada camera em tempo real

Opcoes uteis:

```bash
# Rodar sem janela grafica
python3 ... --headless

# Usar runner legado nvinfer em vez do Triton
python3 ... --legacy-nvinfer

# Ajustar limiares
python3 ... --motion-threshold 5.0 --person-threshold 0.50

# Duracao limitada (em segundos)
python3 ... --duration-sec 300
```

### AV1 pos-gravacao

Apos cada `RECORD_DONE`, o monitor transcodifica o H.264 para AV1 via `ffmpeg av1_nvenc`
com 2 workers em paralelo. O original H.264 e sempre preservado.

Limitacao identificada: a RTX 5060 (consumer) tem limite de 3 sessoes NVENC simultaneas.
O desktop (gnome-shell/Firefox) ocupa 1 slot permanentemente, deixando 2 livres para o
AV1. Quando o sistema disputa o terceiro slot, o worker detecta `incompatible client key`
e aguarda 30s antes de retentar, sem contar como falha de transcode.

### Consumo de recursos observado (39 cameras, regime)

```text
CPU sistema:       moderado (decode e gravacao na GPU, nao na CPU)
GPU compute:       baixo em regime (inferencia batched eficiente)
GPU decoder NVDEC: ativo (decode de todos os streams na GPU)
GPU encoder NVENC: ativo apenas durante transcodificacao AV1 pos-evento
VRAM:              ~1.3 GB (modelo + streams ativos)
```

### Proximos passos

- Substituir `motor_central.py` do app principal pelo pipeline DeepStream
- Bridgear eventos DeepStream com o banco de dados, dashboard e FTP do app atual
- Medir consumo com app principal parado para benchmark limpo sem concorrencia
