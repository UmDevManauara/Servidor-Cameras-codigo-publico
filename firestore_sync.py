"""
firestore_sync.py — Sincroniza status das câmeras com o Firestore
Roda em thread daemon junto com o web.py
Atualiza a cada 60 segundos via REST API (sem service account)
"""

import threading
import time
import logging
import requests
from datetime import datetime
from urllib.parse import quote

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)-7s | %(message)s')
logger = logging.getLogger("firestore_sync")

FIREBASE_PROJECT = "webyoumart"
FIRESTORE_BASE   = f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT}/databases/(default)/documents"

_sync_ativo = False
COLECAO_CONDOMINIOS = "youmart_condominios"
DOCUMENTO_SEM_CONDOMINIO = "Sem_condominio"
ORFAO_CARENCIA_SEGUNDOS = 600


def _valor_firestore(v):
    """Converte valor Python para formato Firestore REST."""
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [_valor_firestore(i) for i in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: _valor_firestore(vv) for k, vv in v.items()}}}
    if v is None:
        return {"nullValue": None}
    return {"stringValue": str(v)}


def _doc_firestore(dados: dict) -> dict:
    return {"fields": {k: _valor_firestore(v) for k, v in dados.items()}}


def _patch(colecao: str, documento: str, dados: dict):
    """Escreve/atualiza um documento no Firestore."""
    url = f"{FIRESTORE_BASE}/{quote(colecao, safe='')}/{quote(documento, safe='')}"
    res = requests.patch(url, json=_doc_firestore(dados), timeout=10)
    res.raise_for_status()


def _listar_documentos(colecao: str) -> list[dict]:
    """Lista todos os documentos de uma colecao, incluindo paginacao."""
    url = f"{FIRESTORE_BASE}/{quote(colecao, safe='')}"
    documentos = []
    token = None
    while True:
        params = {"pageSize": 300}
        if token:
            params["pageToken"] = token
        res = requests.get(url, params=params, timeout=10)
        res.raise_for_status()
        payload = res.json()
        documentos.extend(payload.get("documents", []))
        token = payload.get("nextPageToken")
        if not token:
            return documentos


def _excluir_documento(colecao: str, documento: str):
    url = f"{FIRESTORE_BASE}/{quote(colecao, safe='')}/{quote(documento, safe='')}"
    res = requests.delete(url, timeout=10)
    if res.status_code != 404:
        res.raise_for_status()


def _remover_documentos_orfaos(documentos_atuais: set[str]) -> list[str]:
    """Remove somente documentos com o formato gerado por este sincronizador."""
    removidos = []
    for documento in _listar_documentos(COLECAO_CONDOMINIOS):
        nome_completo = documento.get("name", "")
        nome_doc = nome_completo.rsplit("/", 1)[-1]
        campos = documento.get("fields", {})
        # Protege qualquer documento estranho que eventualmente compartilhe a
        # colecao. Registros nossos sempre possuem este conjunto de campos.
        gerenciado = {"nome", "total", "online", "offline", "cameras"}.issubset(campos)
        atualizado = campos.get("atualizado_em", {}).get("stringValue", "")
        try:
            idade = (datetime.now() - datetime.fromisoformat(atualizado)).total_seconds()
        except (TypeError, ValueError):
            idade = ORFAO_CARENCIA_SEGUNDOS
        # A carencia impede que uma leitura transitoriamente incompleta do
        # catalogo apague um condominio que acabou de ser sincronizado.
        if (
            gerenciado
            and nome_doc not in documentos_atuais
            and idade >= ORFAO_CARENCIA_SEGUNDOS
        ):
            _excluir_documento(COLECAO_CONDOMINIOS, nome_doc)
            removidos.append(nome_doc)
    return removidos


def _sincronizar(obter_status_fn):
    """Busca o status das câmeras e envia para o Firestore."""
    dados = obter_status_fn()

    # Documento de resumo geral
    _patch("youmart_status", "resumo", {
        "timestamp":     dados["timestamp"],
        "total":         dados["total"],
        "total_online":  dados["total_online"],
        "total_offline": dados["total_offline"],
        "atualizado_em": datetime.now().isoformat(),
    })

    documentos_atuais = set()

    # Um documento por condomínio
    for cond in dados.get("condominios", []):
        nome_doc = cond["nome"].replace("/", "_").replace(" ", "_")
        documentos_atuais.add(nome_doc)
        _patch(COLECAO_CONDOMINIOS, nome_doc, {
            "nome":       cond["nome"],
            "total":      cond["total"],
            "online":     cond["online"],
            "offline":    cond["offline"],
            "cameras":    cond["cameras"],
            "atualizado_em": datetime.now().isoformat(),
        })

    # Câmeras sem condomínio
    sem_cond = dados.get("sem_condominio", [])
    if sem_cond:
        documentos_atuais.add(DOCUMENTO_SEM_CONDOMINIO)
        _patch(COLECAO_CONDOMINIOS, DOCUMENTO_SEM_CONDOMINIO, {
            "nome":    "Sem condomínio",
            "total":   len(sem_cond),
            "online":  sum(1 for c in sem_cond if c.get("online")),
            "offline": sum(1 for c in sem_cond if not c.get("online")),
            "cameras": sem_cond,
            "atualizado_em": datetime.now().isoformat(),
        })

    # O Firestore nao remove documentos que deixaram de ser publicados. Apos
    # todas as escritas terminarem com sucesso, elimina os registros antigos
    # para que a lista remota seja um espelho do catalogo atual.
    removidos = _remover_documentos_orfaos(documentos_atuais)
    if removidos:
        logger.info(f"[Firestore] Documentos antigos removidos: {', '.join(removidos)}")

    logger.info(
        f"[Firestore] Sync OK — {dados['total_online']}/{dados['total']} online"
        f" | {len(dados.get('condominios', []))} condomínios"
    )


def _loop(obter_status_fn, intervalo):
    global _sync_ativo
    logger.info("[Firestore] Sync automático iniciado")
    while _sync_ativo:
        try:
            _sincronizar(obter_status_fn)
        except Exception as e:
            logger.warning(f"[Firestore] Erro no sync: {e}")
        for _ in range(intervalo):
            if not _sync_ativo:
                break
            time.sleep(1)


def iniciar_sync(obter_status_fn, intervalo=60):
    """
    Inicia o sync em thread daemon.
    obter_status_fn: função que retorna o dict de status (mesmo formato do /api/externo/status)
    """
    global _sync_ativo
    if _sync_ativo:
        return
    _sync_ativo = True
    t = threading.Thread(
        target=_loop,
        args=(obter_status_fn, intervalo),
        daemon=True,
        name="firestore-sync"
    )
    t.start()


def parar_sync():
    global _sync_ativo
    _sync_ativo = False
