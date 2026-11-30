"""Protecoes e autorizacoes para a limpeza de gravacoes."""

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from datetime import date, datetime


GB = 1024 ** 3
LIMITE_AUTOMATICO_BYTES = 20 * GB
LIMITE_CONDOMINIO_BYTES = 100 * GB
FTP_ROOT = "/mnt/Monitoramento/cameras"
RTMP_ROOT = "/mnt/Monitoramento/RTMP"
DATA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_HISTORICO = 500

_state_lock = threading.RLock()


class ErroSeguranca(Exception):
    pass


class PlanoAlterado(ErroSeguranca):
    pass


class ConfirmacaoInvalida(ErroSeguranca):
    pass


class ErroExecucao(ErroSeguranca):
    def __init__(self, mensagem, removidos=None, bytes_removidos=0):
        super().__init__(mensagem)
        self.removidos = removidos or []
        self.bytes_removidos = bytes_removidos


def _agora_iso():
    return datetime.now().isoformat(timespec="seconds")


def _normalizar(caminho):
    return os.path.abspath(os.path.normpath(str(caminho or "")))


def _raiz_e_chave(camera):
    tipo = str(camera.get("tipo", "")).upper()
    chave = str(camera.get("chave") or camera.get("nome") or "").strip()
    if tipo not in ("FTP", "RTMP"):
        raise ErroSeguranca("Tipo de camera invalido.")
    if not chave or chave in (".", "..") or os.path.basename(chave) != chave:
        raise ErroSeguranca("Identificador de camera invalido.")
    return (FTP_ROOT if tipo == "FTP" else RTMP_ROOT), chave


def validar_pasta_camera(camera, exigir_existencia=True):
    """Garante que a camera usa exclusivamente raiz/tipo/chave."""
    raiz, chave = _raiz_e_chave(camera)
    raiz = _normalizar(raiz)
    esperado = _normalizar(os.path.join(raiz, chave))
    configurado = _normalizar(camera.get("pasta"))

    if configurado in (raiz, _normalizar("/mnt/Monitoramento")):
        raise ErroSeguranca("Pasta raiz ou compartilhada nunca pode ser limpa.")
    if configurado != esperado:
        raise ErroSeguranca(
            f"Pasta fora do padrao seguro. Esperado: {esperado}"
        )
    try:
        if os.path.commonpath((raiz, configurado)) != raiz:
            raise ErroSeguranca("Pasta fora da raiz permitida.")
    except ValueError as exc:
        raise ErroSeguranca("Pasta fora da raiz permitida.") from exc

    if os.path.realpath(os.path.dirname(configurado)) != os.path.realpath(raiz):
        raise ErroSeguranca("A pasta da camera nao e filha direta da raiz permitida.")
    if os.path.lexists(configurado) and os.path.islink(configurado):
        raise ErroSeguranca("Links simbolicos nao podem ser usados como pasta de camera.")
    if exigir_existencia and not os.path.isdir(configurado):
        raise ErroSeguranca("Pasta da camera nao encontrada.")
    return configurado


def validar_catalogo(cameras):
    """Retorna erros por camera e detecta caminhos repetidos."""
    erros = {}
    caminhos = {}
    for camera in cameras:
        camera_id = camera.get("id", "")
        try:
            caminho = validar_pasta_camera(camera, exigir_existencia=False)
            real = os.path.realpath(caminho)
            if real in caminhos:
                outro = caminhos[real]
                erros[camera_id] = f"Pasta compartilhada com {outro}."
                erros[outro] = f"Pasta compartilhada com {camera_id}."
            else:
                caminhos[real] = camera_id
        except ErroSeguranca as exc:
            erros[camera_id] = str(exc)
    return erros


def calcular_tamanho(caminho):
    if os.path.ismount(caminho):
        raise ErroSeguranca("Pontos de montagem nao podem ser removidos.")
    total = 0
    for raiz, dirs, arquivos in os.walk(caminho, followlinks=False):
        for nome in dirs:
            subpasta = os.path.join(raiz, nome)
            if os.path.islink(subpasta):
                raise ErroSeguranca("Link simbolico encontrado dentro da gravacao.")
            if os.path.ismount(subpasta):
                raise ErroSeguranca("Ponto de montagem encontrado dentro da gravacao.")
        for nome in arquivos:
            arquivo = os.path.join(raiz, nome)
            if os.path.islink(arquivo):
                raise ErroSeguranca("Link simbolico encontrado dentro da gravacao.")
            try:
                total += os.path.getsize(arquivo)
            except FileNotFoundError:
                continue
    return total


def _adicionar_dia(itens, pasta_camera, caminho, nome_dia):
    if not DATA_RE.match(nome_dia):
        return
    if os.path.islink(caminho):
        raise ErroSeguranca("Link simbolico encontrado em uma pasta de data.")
    if not os.path.isdir(caminho):
        return
    relativo = os.path.relpath(caminho, pasta_camera)
    itens.append((nome_dia, relativo, caminho))


def listar_pastas_de_data(camera, pasta_camera):
    """Lista somente datas no formato permitido para RTMP e FTP."""
    itens = []
    tipo = str(camera.get("tipo", "")).upper()
    for item in os.scandir(pasta_camera):
        if item.is_symlink():
            raise ErroSeguranca("Link simbolico encontrado na pasta da camera.")
        if not item.is_dir(follow_symlinks=False):
            continue
        if DATA_RE.match(item.name):
            _adicionar_dia(itens, pasta_camera, item.path, item.name)
            continue
        if tipo != "FTP":
            continue
        # FTP aceita apenas camera/serial/YYYY-MM-DD.
        for sub in os.scandir(item.path):
            if sub.is_symlink():
                raise ErroSeguranca("Link simbolico encontrado na estrutura FTP.")
            if sub.is_dir(follow_symlinks=False) and DATA_RE.match(sub.name):
                _adicionar_dia(itens, pasta_camera, sub.path, sub.name)
    itens.sort(key=lambda valor: (valor[0], valor[1]))
    return itens


def _fingerprint(camera, limite_bytes, itens):
    dados = {
        "camera_id": camera.get("id"),
        "pasta": camera.get("pasta"),
        "limite_bytes": limite_bytes,
        "itens": [(i["relativo"], i["tamanho_bytes"]) for i in itens],
    }
    bruto = json.dumps(dados, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(bruto).hexdigest()


def planejar_limpeza(camera):
    pasta = validar_pasta_camera(camera)
    limite_bytes = max(0, int(float(camera.get("limite_gb", 0)) * GB))
    uso_bytes = calcular_tamanho(pasta)
    if uso_bytes <= limite_bytes:
        return {"status": "sem_limpeza", "uso_bytes": uso_bytes}

    dias = listar_pastas_de_data(camera, pasta)
    if not dias:
        return {
            "status": "bloqueada",
            "motivo": "Nenhuma pasta de data segura foi encontrada.",
            "uso_bytes": uso_bytes,
        }

    hoje = date.today().isoformat()
    data_mais_recente = max(item[0] for item in dias)
    uso_projetado = uso_bytes
    candidatos = []

    for nome_dia, relativo, caminho in dias:
        if uso_projetado <= limite_bytes:
            break
        # Nunca remove o dia atual nem a data mais recente da camera.
        if nome_dia == hoje or nome_dia == data_mais_recente:
            continue
        tamanho = calcular_tamanho(caminho)
        candidatos.append({
            "data": nome_dia,
            "relativo": relativo,
            "tamanho_bytes": tamanho,
        })
        uso_projetado -= tamanho

    total_bytes = sum(item["tamanho_bytes"] for item in candidatos)
    if not candidatos or total_bytes <= 0:
        return {
            "status": "bloqueada",
            "motivo": "Somente a data atual/mais recente esta disponivel; limpeza bloqueada.",
            "uso_bytes": uso_bytes,
        }

    plano = {
        "status": "planejada",
        "camera_id": camera.get("id"),
        "nome": camera.get("nome"),
        "tipo": camera.get("tipo"),
        "pasta": pasta,
        "condominio": str(camera.get("condominio") or "").strip(),
        "limite_gb": float(camera.get("limite_gb", 0)),
        "limite_bytes": limite_bytes,
        "uso_bytes": uso_bytes,
        "total_bytes": total_bytes,
        "atinge_limite": uso_projetado <= limite_bytes,
        "itens": candidatos,
        "criado_em": _agora_iso(),
    }
    plano["fingerprint"] = _fingerprint(camera, limite_bytes, candidatos)
    return plano


def _validar_item_para_exclusao(camera, pasta_camera, item, data_mais_recente):
    relativo = str(item.get("relativo", ""))
    partes = relativo.split(os.sep)
    tipo = str(camera.get("tipo", "")).upper()
    if tipo == "RTMP":
        valido = len(partes) == 1 and DATA_RE.match(partes[0])
        nome_dia = partes[0] if partes else ""
    else:
        valido = (
            (len(partes) == 1 and DATA_RE.match(partes[0]))
            or (len(partes) == 2 and partes[0] not in ("", ".", "..") and DATA_RE.match(partes[1]))
        )
        nome_dia = partes[-1] if partes else ""
    if not valido or nome_dia != item.get("data"):
        raise ErroSeguranca("Caminho de data invalido no plano de limpeza.")
    if nome_dia in (date.today().isoformat(), data_mais_recente):
        raise ErroSeguranca("A data atual ou mais recente nao pode ser removida.")

    caminho = _normalizar(os.path.join(pasta_camera, relativo))
    if os.path.commonpath((pasta_camera, caminho)) != pasta_camera:
        raise ErroSeguranca("Tentativa de sair da pasta exclusiva da camera.")
    if len(partes) == 1:
        pasta_pai = pasta_camera
    else:
        pasta_pai = os.path.join(pasta_camera, partes[0])
        if os.path.islink(pasta_pai) or not os.path.isdir(pasta_pai):
            raise ErroSeguranca("Pasta intermediaria FTP invalida.")
        if os.path.realpath(os.path.dirname(pasta_pai)) != os.path.realpath(pasta_camera):
            raise ErroSeguranca("Pasta intermediaria fora da camera.")
    if os.path.realpath(os.path.dirname(caminho)) != os.path.realpath(pasta_pai):
        raise ErroSeguranca("Caminho alterado por link simbolico.")
    if os.path.islink(caminho) or not os.path.isdir(caminho):
        raise PlanoAlterado("Uma pasta aprovada nao existe mais ou foi alterada.")
    if os.path.ismount(caminho):
        raise ErroSeguranca("Pontos de montagem nao podem ser removidos.")
    return caminho


def executar_plano(camera, plano, progresso_callback=None):
    pasta = validar_pasta_camera(camera)
    dias = listar_pastas_de_data(camera, pasta)
    data_mais_recente = max((item[0] for item in dias), default="")
    preparados = []
    for item in plano.get("itens", []):
        caminho = _validar_item_para_exclusao(camera, pasta, item, data_mais_recente)
        tamanho = calcular_tamanho(caminho)
        if tamanho != int(item.get("tamanho_bytes", -1)):
            raise PlanoAlterado("O conteudo mudou depois da solicitacao; gere uma nova autorizacao.")
        stat = os.lstat(caminho)
        preparados.append((item, caminho, tamanho, (stat.st_dev, stat.st_ino)))

    removidos = []
    bytes_removidos = 0
    bytes_total = sum(t for _, _, t, _ in preparados)
    total = len(preparados)
    for idx, (item, caminho, tamanho, identidade) in enumerate(preparados):
        try:
            # Ultima verificacao imediatamente antes da remocao.
            _validar_item_para_exclusao(camera, pasta, item, data_mais_recente)
            stat = os.lstat(caminho)
            if (stat.st_dev, stat.st_ino) != identidade:
                raise PlanoAlterado("A pasta foi substituida depois da validacao.")
            shutil.rmtree(caminho)
            removidos.append(item["relativo"])
            bytes_removidos += tamanho
            if progresso_callback:
                try:
                    progresso_callback(
                        itens_concluidos=idx + 1,
                        itens_total=total,
                        bytes_removidos=bytes_removidos,
                        bytes_total=bytes_total,
                    )
                except Exception:
                    pass
        except Exception as exc:
            raise ErroExecucao(str(exc), removidos, bytes_removidos) from exc
    return {"removidos": removidos, "bytes_removidos": bytes_removidos}


def _estado_vazio():
    return {"versao": 1, "pendentes": [], "historico": []}


def _carregar_estado_sem_lock(caminho_estado):
    try:
        with open(caminho_estado, encoding="utf-8") as arquivo:
            estado = json.load(arquivo)
        if not isinstance(estado, dict):
            return _estado_vazio()
        estado.setdefault("pendentes", [])
        estado.setdefault("historico", [])
        return estado
    except Exception:
        return _estado_vazio()


def _salvar_estado_sem_lock(caminho_estado, estado):
    os.makedirs(os.path.dirname(os.path.abspath(caminho_estado)), exist_ok=True)
    temporario = f"{caminho_estado}.tmp"
    with open(temporario, "w", encoding="utf-8") as arquivo:
        json.dump(estado, arquivo, indent=2, ensure_ascii=False)
        arquivo.flush()
        os.fsync(arquivo.fileno())
    os.replace(temporario, caminho_estado)


def _para_historico(estado, solicitacao, status, **extras):
    registro = dict(solicitacao)
    registro.update(extras)
    registro["status"] = status
    registro["finalizado_em"] = _agora_iso()
    estado["historico"].insert(0, registro)
    estado["historico"] = estado["historico"][:MAX_HISTORICO]


def enfileirar_autorizacao(caminho_estado, plano):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)
        existente = next(
            (p for p in estado["pendentes"] if p.get("camera_id") == plano.get("camera_id")),
            None,
        )
        if existente and existente.get("fingerprint") == plano.get("fingerprint"):
            existente["atualizado_em"] = _agora_iso()
            _salvar_estado_sem_lock(caminho_estado, estado)
            retorno = dict(existente)
            retorno["_nova"] = False
            return retorno
        if existente:
            estado["pendentes"].remove(existente)
            _para_historico(estado, existente, "substituida")

        solicitacao = dict(plano)
        solicitacao["id"] = uuid.uuid4().hex
        solicitacao["status"] = "pendente"
        solicitacao["requer_condominio"] = plano["total_bytes"] > LIMITE_CONDOMINIO_BYTES
        estado["pendentes"].append(solicitacao)
        _salvar_estado_sem_lock(caminho_estado, estado)
        retorno = dict(solicitacao)
        retorno["_nova"] = True
        return retorno


def cancelar_pendente_camera(caminho_estado, camera_id, motivo):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)
        solicitacao = next(
            (p for p in estado["pendentes"] if p.get("camera_id") == camera_id),
            None,
        )
        if not solicitacao:
            return False
        estado["pendentes"].remove(solicitacao)
        _para_historico(estado, solicitacao, "cancelada", motivo=motivo)
        _salvar_estado_sem_lock(caminho_estado, estado)
        return True


def registrar_limpeza_automatica(caminho_estado, plano, resultado):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)
        registro = dict(plano)
        registro["id"] = uuid.uuid4().hex
        _para_historico(
            estado,
            registro,
            "automatica",
            removidos=resultado["removidos"],
            bytes_removidos=resultado["bytes_removidos"],
        )
        _salvar_estado_sem_lock(caminho_estado, estado)


def listar_estado(caminho_estado):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)

    def publico(item):
        dados = dict(item)
        dados.pop("condominio", None)
        dados["total_gb"] = round(dados.get("total_bytes", 0) / GB, 2)
        dados["bytes_removidos_gb"] = round(dados.get("bytes_removidos", 0) / GB, 2)
        dados["datas"] = [c.get("data") for c in dados.get("itens", [])]
        dados["condominio_configurado"] = bool(item.get("condominio"))
        dados.pop("itens", None)
        return dados

    return {
        "pendentes": [publico(item) for item in estado["pendentes"]],
        "historico": [publico(item) for item in estado["historico"][:100]],
        "limite_automatico_gb": LIMITE_AUTOMATICO_BYTES // GB,
        "limite_condominio_gb": LIMITE_CONDOMINIO_BYTES // GB,
    }


def rejeitar_autorizacao(caminho_estado, solicitacao_id, solicitante=""):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)
        solicitacao = next(
            (p for p in estado["pendentes"] if p.get("id") == solicitacao_id),
            None,
        )
        if not solicitacao:
            raise ErroSeguranca("Solicitacao nao encontrada.")
        estado["pendentes"].remove(solicitacao)
        _para_historico(estado, solicitacao, "rejeitada", solicitante=solicitante)
        _salvar_estado_sem_lock(caminho_estado, estado)


def aprovar_autorizacao(caminho_estado, solicitacao_id, camera, condominio_digitado="", solicitante="", progresso_callback=None):
    with _state_lock:
        estado = _carregar_estado_sem_lock(caminho_estado)
        solicitacao = next(
            (p for p in estado["pendentes"] if p.get("id") == solicitacao_id),
            None,
        )
        if not solicitacao:
            raise ErroSeguranca("Solicitacao nao encontrada.")
        if solicitacao.get("camera_id") != camera.get("id"):
            raise ErroSeguranca("A camera da solicitacao nao confere.")

        plano_atual = planejar_limpeza(camera)
        if plano_atual.get("status") != "planejada":
            raise PlanoAlterado("A limpeza nao e mais necessaria ou esta bloqueada.")
        if plano_atual.get("fingerprint") != solicitacao.get("fingerprint"):
            raise PlanoAlterado("O plano mudou; atualize a pagina e autorize a nova solicitacao.")

        if plano_atual["total_bytes"] > LIMITE_CONDOMINIO_BYTES:
            esperado = str(camera.get("condominio") or "").strip()
            informado = str(condominio_digitado or "").strip()
            if not esperado:
                raise ConfirmacaoInvalida(
                    "A camera nao possui condominio cadastrado; a limpeza permanece bloqueada."
                )
            if informado != esperado:
                raise ConfirmacaoInvalida("Nome do condominio incorreto.")

        try:
            resultado = executar_plano(camera, plano_atual, progresso_callback=progresso_callback)
        except ErroExecucao as exc:
            estado["pendentes"].remove(solicitacao)
            _para_historico(
                estado,
                solicitacao,
                "erro_parcial",
                solicitante=solicitante,
                erro=str(exc),
                removidos=exc.removidos,
                bytes_removidos=exc.bytes_removidos,
            )
            _salvar_estado_sem_lock(caminho_estado, estado)
            raise

        estado["pendentes"].remove(solicitacao)
        _para_historico(
            estado,
            solicitacao,
            "aprovada",
            solicitante=solicitante,
            removidos=resultado["removidos"],
            bytes_removidos=resultado["bytes_removidos"],
        )
        _salvar_estado_sem_lock(caminho_estado, estado)
        return resultado
