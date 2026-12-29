"""
Minha Vaga — função de coleta (Cloud Functions for Firebase, Python)

Roda sozinha de manhã: a cada execução faz as próximas 5 buscas da lista
(4 execuções, das 6h às 7h30, cobrem as 20 buscas) e grava as vagas
compatíveis na coleção "vagas" do Firestore. O painel lê dessa coleção.
"""

import hashlib
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

from firebase_admin import firestore, initialize_app
from firebase_functions import options, scheduler_fn

initialize_app()

REGIAO = "southamerica-east1"
FUSO = "America/Sao_Paulo"
BUSCAS_POR_RODADA = 5
NOTA_MINIMA = 10
DIAS = 3  # idade máxima das vagas em cada coleta

# ---------------------------------------------------------------------------
# Perfil — mesmo conteúdo do script buscar_vagas_lizandra.py
# ---------------------------------------------------------------------------
CARGOS = [
    "assistente administrativo", "analista administrativo",
    "assistente de departamento pessoal", "analista de departamento pessoal",
    "auxiliar de departamento pessoal", "assistente financeiro",
    "contas a pagar", "assistente de RH", "auxiliar administrativo", "administrador",
]
CIDADE = "Montes Claros, MG"
BUSCAS = [(c, CIDADE, False) for c in CARGOS] + [(c, "Brasil", True) for c in CARGOS]

PALAVRAS_CHAVE = {
    "departamento pessoal": 10, "folha de pagamento": 10, "folha": 5,
    "admissao": 6, "admissoes": 6, "desligamento": 6, "rescisao": 5,
    "beneficios": 5, "ferias": 5, "ponto": 3, "jornada": 4,
    "afastamento": 4, "esocial": 4,
    "contas a pagar": 8, "financeiro": 5, "lancamento": 4,
    "notas fiscais": 4, "nota fiscal": 4, "conciliacao": 3,
    "administrativo": 6, "administracao": 5, "contratos": 4,
    "documentos": 3, "relatorios": 3, "planilhas": 3, "excel": 4,
    "fornecedores": 4, "compras": 4, "atendimento": 2, "erp": 3,
    "sistema de gestao": 3, "rh": 4, "recursos humanos": 5,
    "superior completo": 3, "graduacao em administracao": 5, "ensino superior": 2,
}
PENALIDADES = {
    "estagio": -25, "estagiario": -25, "jovem aprendiz": -25, "aprendiz": -20,
    "trainee": -10, "gerente": -15, "coordenador": -12, "coordenadora": -12,
    "diretor": -25, "senior": -8, "motorista": -30, "vendedor": -15,
    "televendas": -15, "operador de caixa": -20,
}
BONUS_TITULO = {
    "departamento pessoal": 15, "dp": 8, "administrativo": 10, "administrativa": 10,
    "contas a pagar": 12, "financeiro": 6, "rh": 6, "recursos humanos": 6,
    "pleno": 4, "folha": 10,
}


def normalizar(texto) -> str:
    if not isinstance(texto, str):
        return ""
    texto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def contem(texto: str, termo: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(termo) + r"(?!\w)", texto) is not None


def avaliar(titulo: str, descricao: str):
    t, d = normalizar(titulo), normalizar(descricao)
    texto = f"{t} {d}"
    achadas = [k for k in PALAVRAS_CHAVE if contem(texto, k)]
    nota = sum(PALAVRAS_CHAVE[k] for k in achadas)
    nota += sum(v for k, v in BONUS_TITULO.items() if contem(t, k))
    nota += sum(v for k, v in PENALIDADES.items() if contem(t, k))
    return nota, ", ".join(achadas[:8])


def texto(valor) -> str:
    s = "" if valor is None or (isinstance(valor, float) and valor != valor) else str(valor)
    return "" if s in ("NaT", "nan", "None") else s


def numero(valor):
    try:
        v = float(valor)
        return None if v != v else round(v)
    except (TypeError, ValueError):
        return None


def buscar(cargo, local, remoto):
    from jobspy import scrape_jobs  # importado aqui para a função iniciar mais rápido

    return scrape_jobs(
        site_name=["indeed", "linkedin", "glassdoor"],
        search_term=cargo,
        location=local,
        is_remote=remoto,
        results_wanted=25,
        hours_old=DIAS * 24,
        country_indeed="Brazil",
        fetch_description=True,
        description_format="markdown",
        verbose=0,
    )


@scheduler_fn.on_schedule(
    schedule="*/30 6-7 * * *",   # 6h00, 6h30, 7h00 e 7h30
    timezone=FUSO,
    region=REGIAO,
    memory=options.MemoryOption.GB_1,
    timeout_sec=540,
)
def coletar_vagas(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    cursor_ref = db.document("sistema/coleta")
    cursor = (cursor_ref.get().to_dict() or {}).get("proxima", 0) % len(BUSCAS)

    rodada = BUSCAS[cursor:cursor + BUSCAS_POR_RODADA]
    gravadas = 0
    for cargo, local, remoto in rodada:
        try:
            df = buscar(cargo, local, remoto)
        except Exception as erro:  # um site fora do ar não para a rodada
            print(f"Falha em '{cargo}' ({local}): {erro}")
            continue

        lote = db.batch()
        for _, v in df.iterrows():
            link = texto(v.get("job_url"))
            if not link:
                continue
            titulo, descricao = texto(v.get("title")), texto(v.get("description"))
            nota, palavras = avaliar(titulo, descricao)
            if nota < NOTA_MINIMA:
                continue
            doc_id = hashlib.sha1(link.encode()).hexdigest()[:20]
            lote.set(db.collection("vagas").document(doc_id), {
                "cargo": titulo,
                "empresa": texto(v.get("company")),
                "local": texto(v.get("location")),
                "site": texto(v.get("site")),
                "data": texto(v.get("date_posted"))[:10],
                "smin": numero(v.get("min_amount")),
                "smax": numero(v.get("max_amount")),
                "link": link,
                "cv": palavras,
                "nota": nota,
                "desc": re.sub(r"[*#\\]+", "", descricao)[:4000],
                "busca": f"{cargo} ({'remoto' if remoto else local})",
                "atualizada_em": firestore.SERVER_TIMESTAMP,
            }, merge=True)
            gravadas += 1
        lote.commit()
        time.sleep(10)  # pausa para os sites não bloquearem

    cursor_ref.set({"proxima": cursor + len(rodada), "ultima": firestore.SERVER_TIMESTAMP}, merge=True)
    print(f"Rodada {cursor}–{cursor + len(rodada) - 1}: {gravadas} vagas gravadas")


@scheduler_fn.on_schedule(schedule="0 3 * * 0", timezone=FUSO, region=REGIAO)
def limpar_vagas_antigas(event: scheduler_fn.ScheduledEvent) -> None:
    """Todo domingo apaga vagas publicadas há mais de 30 dias."""
    db = firestore.client()
    limite = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    antigas = db.collection("vagas").where("data", "<", limite).limit(400).stream()
    lote, n = db.batch(), 0
    for doc in antigas:
        lote.delete(doc.reference)
        n += 1
    if n:
        lote.commit()
    print(f"{n} vagas antigas apagadas")
