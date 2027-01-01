"""
Minha Vaga — funções do servidor (Cloud Functions for Firebase, Python)

Cada pessoa tem uma conta (contas/{email}), um perfil (perfis/{email}) e as próprias vagas
(contas/{email}/vagas). O usuário master administra as contas pela área Admin do app.

- entrar ............... chamada pelo app a cada login: confere a conta e registra o acesso
- coletar_vagas ........ de manhã, faz as buscas de cada perfil e grava as vagas compatíveis
- analisar_vaga_conta .. a cada vaga nova, a IA (Gemini) analisa o anúncio e avisa se a nota for alta
- analisar_pendentes ... de hora em hora, analisa as vagas que ficaram sem análise
- importar_curriculo ... lê o currículo enviado (PDF, DOCX ou TXT), preenche o perfil e monta o currículo padrão
- registrar_certificado  lê o certificado de um curso concluído e acrescenta ao currículo padrão
- gerar_material ....... currículo sob medida, carta ou preparação para entrevista de uma vaga
- lembrar_followup ..... todo dia, avisa das candidaturas paradas há 7 dias ou mais
- limpar_vagas_antigas . todo domingo, apaga vagas com mais de 30 dias
"""

import base64
import hashlib

import fontes
import html
import io
import json
import re
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone

from firebase_admin import firestore, initialize_app, messaging
from firebase_functions import firestore_fn, https_fn, options, scheduler_fn
from firebase_functions.params import SecretParam

initialize_app()

PROJETO = "minha-vaga-77daa"
REGIAO = "southamerica-east1"
FUSO = "America/Sao_Paulo"
BR = timezone(timedelta(hours=-3))
URL_APP = "https://minha-vaga-77daa.web.app/"
BUSCAS_POR_RODADA = 5
NOTA_MINIMA = 10
DIAS = 3

# Contas criadas na primeira vez que alguém entra (depois, o master gerencia pela área Admin)
CONTAS_INICIAIS = {
    "joaoengquim@gmail.com": {"nome": "João Bosco", "papel": "master"},
    "lizandradias2@hotmail.com": {"nome": "Lizandra Suellen Dias", "papel": "usuario"},
}
# Dona dos dados que existiam antes do controle de usuários (perfil, vagas e candidaturas da Lizandra)
DONA_DADOS_ANTIGOS = "lizandradias2@hotmail.com"

MODELOS = ["gemini-3.5-flash", "gemini-3.8-flash"]
CLAUDE_MODELO = "claude-sonnet-5-5"      # textos longos: currículo, carta, entrevista
CLAUDE_ANALISE = "claude-haiku-5-5"      # análise das vagas: rápido e barato
ANTHROPIC_KEY = SecretParam("ANTHROPIC_API_KEY")

# Perfil base de quem ainda não aplicou as sugestões do currículo
PERFIL_BASE = {
    "cargos": [], "cidade": "", "remoto": True, "palavras": {}, "bonus_titulo": {},
    "penalidades": {"estágio": -25, "estagiário": -25, "jovem aprendiz": -25, "aprendiz": -20,
                    "trainee": -10, "diretor": -25},
    "nota_aviso": 50, "modelo": MODELOS[0], "curriculo": "", "certificados": [],
}

# Perfil de busca da Lizandra antes do controle de usuários (usado só na migração)
PERFIL_LIZANDRA = {
    "cargos": [
        "assistente administrativo", "analista administrativo",
        "assistente de departamento pessoal", "analista de departamento pessoal",
        "auxiliar de departamento pessoal", "assistente financeiro",
        "contas a pagar", "assistente de RH", "auxiliar administrativo", "administrador",
    ],
    "cidade": "Montes Claros, MG",
    "remoto": True,
    "palavras": {
        "departamento pessoal": 10, "folha de pagamento": 10, "folha": 5,
        "admissão": 6, "admissões": 6, "desligamento": 6, "rescisão": 5,
        "benefícios": 5, "férias": 5, "ponto": 3, "jornada": 4,
        "afastamento": 4, "esocial": 4,
        "contas a pagar": 8, "financeiro": 5, "lançamento": 4,
        "notas fiscais": 4, "nota fiscal": 4, "conciliação": 3,
        "administrativo": 6, "administração": 5, "contratos": 4,
        "documentos": 3, "relatórios": 3, "planilhas": 3, "excel": 4,
        "fornecedores": 4, "compras": 4, "atendimento": 2, "erp": 3,
        "sistema de gestão": 3, "rh": 4, "recursos humanos": 5,
        "superior completo": 3, "graduação em administração": 5, "ensino superior": 2,
    },
    "penalidades": {
        "estágio": -25, "estagiário": -25, "jovem aprendiz": -25, "aprendiz": -20,
        "trainee": -10, "gerente": -15, "coordenador": -12, "coordenadora": -12,
        "diretor": -25, "sênior": -8, "motorista": -30, "vendedor": -15,
        "televendas": -15, "operador de caixa": -20,
    },
    "bonus_titulo": {
        "departamento pessoal": 15, "dp": 8, "administrativo": 10, "administrativa": 10,
        "contas a pagar": 12, "financeiro": 6, "rh": 6, "recursos humanos": 6,
        "pleno": 4, "folha": 10,
    },
    "nota_aviso": 50,
    "modelo": MODELOS[0],
    # O currículo não fica no código: é colado na aba Perfil e salvo em config/perfil.
    "curriculo": "",
}



def agora_br():
    return datetime.now(BR)


def get_perfil(db, email):
    salvo = db.document(f"perfis/{email}").get().to_dict() or {}
    perfil = dict(PERFIL_BASE)
    perfil.update({k: v for k, v in salvo.items() if v not in (None, "", [], {})})
    return perfil


def contas_ativas(db):
    return [(c.id, c.to_dict() or {}) for c in db.collection("contas").stream() if (c.to_dict() or {}).get("ativo", True)]


def cv_completo(perfil) -> str:
    cv = perfil.get("curriculo") or ""
    certs = perfil.get("certificados") or []
    if certs:
        cv += "\n\nCursos e certificações concluídos (com certificado):\n" + "\n".join(
            f"- {c.get('curso', '')} — {c.get('instituicao', '')}"
            + (f", {c['carga_horaria']}" if c.get("carga_horaria") else "")
            + (f" ({c['conclusao']})" if c.get("conclusao") else "") for c in certs)
    return cv


def exigir(req, master=False):
    """Confere se quem chamou tem conta ativa (e se é master, quando pedido). Devolve o e-mail."""
    token = (req.auth.token if req.auth else {}) or {}
    email = str(token.get("email", "")).lower()
    if not email or not token.get("email_verified"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAUTHENTICATED, "Entre com um e-mail confirmado.")
    conta = firestore.client().document(f"contas/{email}").get().to_dict()
    if not conta or not conta.get("ativo", True):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "Sem acesso ao Minha Vaga.")
    if master and conta.get("papel") != "master":
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "Só o usuário master pode fazer isso.")
    return email


def alvo(req):
    """Conta em que a ação vale: a própria, ou outra quando o master está acessando o perfil dela."""
    email = exigir(req)
    outro = str((req.data or {}).get("conta", "")).lower()
    if outro and outro != email:
        exigir(req, master=True)
        if not firestore.client().document(f"contas/{outro}").get().exists:
            raise https_fn.HttpsError(https_fn.FunctionsErrorCode.NOT_FOUND, "Conta não encontrada.")
        return outro
    return email


# ---------------------------------------------------------------------------
# Nota de compatibilidade
# ---------------------------------------------------------------------------
def normalizar(texto) -> str:
    if not isinstance(texto, str):
        return ""
    texto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def contem(texto: str, termo: str) -> bool:
    return bool(termo) and re.search(r"(?<!\w)" + re.escape(termo) + r"(?!\w)", texto) is not None


def avaliar(perfil, titulo: str, descricao: str):
    t, d = normalizar(titulo), normalizar(descricao)
    texto = f"{t} {d}"
    palavras = {normalizar(k): int(v) for k, v in (perfil.get("palavras") or {}).items()}
    achadas = [k for k in palavras if contem(texto, k)]
    nota = sum(palavras[k] for k in achadas)
    nota += sum(int(v) for k, v in (perfil.get("bonus_titulo") or {}).items() if contem(t, normalizar(k)))
    if any(contem(t, normalizar(c)) for c in perfil.get("cargos") or []):
        nota += 15
    nota += sum(int(v) for k, v in (perfil.get("penalidades") or {}).items() if contem(t, normalizar(k)))
    return nota, ", ".join(achadas[:8])


REMOTO_RE = re.compile(r"remot|home[ -]?office|teletrabalho|trabalho a distancia|anywhere|work from home")
HIBRIDO_RE = re.compile(r"hibrid|hybrid|presencial|on[- ]?site")


def cidade_base(perfil) -> str:
    """'Montes Claros, MG' -> 'montes claros'."""
    return re.split(r"[,/(-]", normalizar(perfil.get("cidade") or ""))[0].strip()


def local_ok(perfil, titulo, local, descricao="", flag_remoto=None, certo=None) -> tuple[bool, bool]:
    """A vaga é na cidade do perfil ou é remota (se o perfil aceita remoto)? Devolve (aceita, remota).
    certo: a fonte garante a modalidade (True = remota, False = não remota)."""
    cid = cidade_base(perfil)
    t, l, d = normalizar(titulo), normalizar(local), normalizar(descricao)[:1500]
    if cid and cid in l:
        return True, bool(certo)
    if certo is True:
        return bool(perfil.get("remoto", True)), True
    if certo is False:
        return False, False
    # a marca de "remota" dos sites só vale quando a vaga não aponta uma cidade (Indeed e Glassdoor marcam errado)
    generico = not l.strip() or bool(re.fullmatch(r"\s*(brasil|brazil|br|remoto|remote|anywhere)\s*", l))
    remota = (bool(flag_remoto) and generico) or bool(REMOTO_RE.search(f"{t} {l}")) or bool(
        re.search(r"100% remot|modelo remoto|vaga remota|trabalho remoto|totalmente remot", d))
    # híbrida ou presencial em outra cidade não é remota, mesmo citando home office
    if remota and not REMOTO_RE.search(f"{t} {l}") and HIBRIDO_RE.search(f"{t} {l} {d}"):
        remota = False
    if remota and HIBRIDO_RE.search(f"{t} {l}"):
        remota = False
    if remota and perfil.get("remoto", True):
        return True, True
    return False, remota


def texto(valor) -> str:
    s = "" if valor is None or (isinstance(valor, float) and valor != valor) else str(valor)
    return "" if s in ("NaT", "nan", "None") else s


def numero(valor):
    try:
        v = float(valor)
        return None if v != v else round(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Entrada no app: confere a conta, registra o acesso e cria as contas na primeira vez
# ---------------------------------------------------------------------------
def migrar_dados_antigos(db):
    """Leva o perfil, as vagas e as candidaturas de antes do controle de usuários para a conta da dona."""
    marca = db.document("sistema/migracao")
    if (marca.get().to_dict() or {}).get("feita"):
        return
    dona = DONA_DADOS_ANTIGOS
    antigo = db.document("config/perfil").get().to_dict() or {}
    perfil = dict(PERFIL_LIZANDRA)
    perfil.update({k: v for k, v in antigo.items() if v not in (None, "", [], {})})
    perfil.pop("modelo", None)
    db.document(f"perfis/{dona}").set(perfil, merge=True)

    lote, n = db.batch(), 0
    for v in db.collection("vagas").stream():
        lote.set(db.document(f"contas/{dona}/vagas/{v.id}"), v.to_dict() or {})
        n += 1
        if n % 400 == 0:
            lote.commit()
            lote = db.batch()
    lote.commit()

    estado = {}
    for u in db.collection("usuarios").stream():
        d = u.to_dict() or {}
        for campo in ("st", "notes", "cur", "dt", "hist", "lemb"):
            if d.get(campo):
                estado.setdefault(campo, {}).update(d[campo])
        for m in u.reference.collection("materiais").stream():
            db.document(f"contas/{dona}/materiais/{m.id}").set(m.to_dict() or {})
    if estado:
        db.document(f"contas/{dona}").set(estado, merge=True)
    marca.set({"feita": True, "em": firestore.SERVER_TIMESTAMP, "vagas": n})
    print(f"Migração feita: {n} vagas para {dona}")


@https_fn.on_call(region=REGIAO, timeout_sec=300)
def entrar(req: https_fn.CallableRequest):
    token = (req.auth.token if req.auth else {}) or {}
    email = str(token.get("email", "")).lower()
    if not email or not token.get("email_verified"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAUTHENTICATED, "Entre com um e-mail confirmado.")
    db = firestore.client()
    if not list(db.collection("contas").limit(1).stream()):
        for e, dados in CONTAS_INICIAIS.items():
            db.document(f"contas/{e}").set({**dados, "email": e, "ativo": True, "acessos": 0,
                                             "criado_em": firestore.SERVER_TIMESTAMP})
    migrar_dados_antigos(db)

    ref = db.document(f"contas/{email}")
    conta = ref.get().to_dict()
    if not conta or not conta.get("ativo", True):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED,
                                  "Este e-mail ainda não tem acesso ao Minha Vaga. Peça ao administrador para incluí-lo.")
    hoje = agora_br().date().isoformat()
    dias = dict(conta.get("acessos_dia") or {})
    dias[hoje] = int(dias.get(hoje, 0)) + 1
    dias = dict(sorted(dias.items())[-90:])
    # IP e navegador do último acesso: a API da Careerjet pede os dados de quem recebe as vagas
    rq = req.raw_request
    ip = (rq.headers.get("X-Forwarded-For", "") or rq.remote_addr or "").split(",")[0].strip()
    ua = rq.headers.get("User-Agent", "")[:300]
    ref.update({"acessos": firestore.Increment(1), "ultimo_acesso": firestore.SERVER_TIMESTAMP,
                "acessos_dia": dias, "uid": req.auth.uid, "cliente": {"ip": ip, "ua": ua}})
    return {"email": email, "nome": conta.get("nome", ""), "papel": conta.get("papel", "usuario")}


# ---------------------------------------------------------------------------
# Coleta (todas as contas ativas com perfil de busca)
# ---------------------------------------------------------------------------
def limpar_fora_da_area(db, perfis):
    """Apaga as vagas já salvas que não são da cidade do perfil nem remotas (menos as que a pessoa acompanha)."""
    for email, perfil in perfis.items():
        acompanhadas = set(((db.document(f"contas/{email}").get().to_dict() or {}).get("st") or {}).keys())
        apagadas = 0
        vistas = set()
        lote, n = db.batch(), 0
        docs = list(db.collection(f"contas/{email}/vagas").stream())
        for doc in docs:
            if doc.id in acompanhadas:
                vv = doc.to_dict() or {}
                vistas.add((normalizar(vv.get("cargo", "")).strip(), normalizar(vv.get("empresa", "")).strip()))
        for doc in docs:
            v = doc.to_dict() or {}
            if doc.id in acompanhadas:
                continue
            ia = v.get("ia") or {}
            cid = cidade_base(perfil)
            fora_ia = ia.get("modalidade") in ("Híbrido", "Presencial") and cid and cid not in normalizar(
                f"{ia.get('cidade', '')} {v.get('local', '')}")
            chave = (normalizar(v.get("cargo", "")).strip(), normalizar(v.get("empresa", "")).strip())
            repetida = chave in vistas
            vistas.add(chave)
            comp = int((ia or {}).get("compatibilidade") or 0)
            if 0 < comp <= 100 and v.get("nota") != comp:
                lote.update(doc.reference, {"nota": comp, "nota_kw": v.get("nota_kw", v.get("nota", 0))}); n += 1
            if repetida or fora_ia or not local_ok(perfil, v.get("cargo", ""), v.get("local", ""), v.get("desc", ""), v.get("remota"))[0]:
                lote.delete(doc.reference); n += 1; apagadas += 1
                if n >= 400:
                    lote.commit(); lote, n = db.batch(), 0
        if n:
            lote.commit()
        print(f"Limpeza de local: {email[:2]}*** -> {apagadas} vagas fora da área ou repetidas apagadas")


def buscar(cargo, local, remoto):
    from jobspy import scrape_jobs

    df = scrape_jobs(
        site_name=["indeed", "linkedin", "glassdoor"],
        search_term=cargo, location=local, is_remote=remoto,
        results_wanted=25, hours_old=DIAS * 24, country_indeed="Brazil",
        fetch_description=True, description_format="markdown", verbose=0,
    )
    vagas = []
    for _, v in df.iterrows():
        link = texto(v.get("job_url"))
        if not link:
            continue
        fr = str(v.get("is_remote")).strip().lower() in ("true", "1") or "remote" in normalizar(texto(v.get("work_from_home_type")))
        vagas.append({"titulo": texto(v.get("title")), "empresa": texto(v.get("company")), "local": texto(v.get("location")),
                      "desc": texto(v.get("description")), "link": link, "data": texto(v.get("date_posted"))[:10],
                      "smin": numero(v.get("min_amount")), "smax": numero(v.get("max_amount")),
                      "site": texto(v.get("site")), "flag_remoto": fr, "remoto_certo": None})
    erros = {s: str(m)[:120] for s, m in ((getattr(df, "attrs", {}) or {}).get("errors", {}) or {}).items()}
    return vagas, erros


DIAS_FONTES = 21   # Sólides, Jooble, Careerjet e Adzuna listam vagas abertas: aceita até 3 semanas


def buscar_outras(db, email, cargo, local, remoto, chaves, uso, solides):
    """Fontes oficiais além do JobSpy. Devolve (vagas, erros)."""
    vagas, erros = [], {}

    def tentar(nome, fn):
        try:
            novas = [v for v in fn() if fontes.recente(v, DIAS_FONTES)]
            vagas.extend(novas)
        except Exception as erro:
            erros[nome] = str(erro)[:120]

    if chaves.get("solides", True) is not False:
        tentar("solides", lambda: solides.buscar(cargo, local, remoto))
    if chaves.get("jooble") and uso.get("jooble", 0) < 95:
        uso["jooble"] = uso.get("jooble", 0) + 1
        tentar("jooble", lambda: fontes.jooble(chaves["jooble"], cargo, local, remoto))
    if chaves.get("careerjet"):
        cli = (db.document(f"contas/{email}").get().to_dict() or {}).get("cliente") or {}
        if cli.get("ip") and cli.get("ua"):
            tentar("careerjet", lambda: fontes.careerjet(chaves["careerjet"], cargo, local, remoto, cli["ip"], cli["ua"]))
    if chaves.get("adzuna_id") and chaves.get("adzuna_key"):
        tentar("adzuna", lambda: fontes.adzuna(chaves["adzuna_id"], chaves["adzuna_key"], cargo, local, remoto, DIAS_FONTES))
    return vagas, erros


@scheduler_fn.on_schedule(schedule="*/30 6-9 * * *", timezone=FUSO, region=REGIAO,
                          memory=options.MemoryOption.GB_1, timeout_sec=540)
def coletar_vagas(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    fila, perfis = [], {}
    for email, _ in contas_ativas(db):
        perfil = get_perfil(db, email)
        if perfil.get("pausado") or not perfil.get("cargos") or not perfil.get("cidade"):
            continue
        perfis[email] = perfil
        fila += [(email, c, perfil["cidade"], False) for c in perfil["cargos"]]
        if perfil.get("remoto", True):
            fila += [(email, c, "Brasil", True) for c in perfil["cargos"]]
    if not fila:
        print("Nenhum perfil com cargos e cidade.")
        return

    cursor_ref = db.document("sistema/coleta")
    limpar_fora_da_area(db, perfis)
    cursor = (cursor_ref.get().to_dict() or {}).get("proxima", 0) % len(fila)
    rodada = fila[cursor:cursor + BUSCAS_POR_RODADA]
    resumo = {}
    chaves = db.document("segredos/fontes").get().to_dict() or {}
    hoje = agora_br().strftime("%Y-%m-%d")
    uso_ref = db.document("sistema/fontes_uso")
    uso = uso_ref.get().to_dict() or {}
    if uso.get("dia") != hoje:
        uso = {"dia": hoje}
    solides = fontes.Solides()
    for email, cargo, local, remoto in rodada:
        r = resumo.setdefault(email, {"vagas": 0, "por_site": {}, "erros": []})
        todas = []
        try:
            achadas, erros = buscar(cargo, local, remoto)
            todas += achadas
            r["erros"] += [f"{s}: {m}" for s, m in erros.items()]
        except Exception as erro:
            r["erros"].append(f"jobspy {cargo}: {str(erro)[:120]}")
        achadas, erros = buscar_outras(db, email, cargo, local, remoto, chaves, uso, solides)
        todas += achadas
        r["erros"] += [f"{s}: {m}" for s, m in erros.items()]
        lote = db.batch()
        for v in todas:
            link = v["link"]
            titulo, descricao = v["titulo"], v["desc"]
            aceita, eh_remota = local_ok(perfis[email], titulo, v["local"], descricao, v.get("flag_remoto"), v.get("remoto_certo"))
            if not aceita:
                r["fora_da_area"] = r.get("fora_da_area", 0) + 1
                continue
            nota, palavras = avaliar(perfis[email], titulo, descricao)
            if nota < NOTA_MINIMA:
                continue
            site = v["site"]
            r["por_site"][site] = r["por_site"].get(site, 0) + 1
            doc_id = hashlib.sha1(link.encode()).hexdigest()[:20]
            lote.set(db.document(f"contas/{email}/vagas/{doc_id}"), {
                "cargo": titulo, "empresa": v["empresa"],
                "local": v["local"], "site": site, "data": v["data"],
                "smin": numero(v.get("smin")), "smax": numero(v.get("smax")),
                "link": link, "cv": palavras, "nota": nota, "remota": eh_remota,
                "desc": re.sub(r"[*#\\]+", "", descricao)[:4000],
                "busca": f"{cargo} ({'remoto' if remoto else local})",
                "atualizada_em": firestore.SERVER_TIMESTAMP,
            }, merge=True)
            r["vagas"] += 1
        lote.commit()
        time.sleep(10)

    uso_ref.set(uso)
    cursor_ref.set({"proxima": cursor + len(rodada), "ultima": firestore.SERVER_TIMESTAMP}, merge=True)
    for email, r in resumo.items():
        db.document(f"contas/{email}").set({"coleta": {**r, "em": firestore.SERVER_TIMESTAMP}}, merge=True)
    print(f"Rodada {cursor}: {resumo}")


# ---------------------------------------------------------------------------
# IA
# ---------------------------------------------------------------------------
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro"]


def com_data(prompt):
    """Diz à IA a data de hoje, para ela não tratar datas recentes como futuras."""
    hoje = agora_br()
    aviso = (f"Data de hoje: {hoje.day} de {MESES[hoje.month - 1]} de {hoje.year}. "
             "Considere datas até hoje como passadas ou atuais, nunca como erro de digitação.\n\n")
    if isinstance(prompt, list):
        return [aviso] + prompt
    return aviso + str(prompt)


def gerar(perfil, prompt, json_saida: bool = False, temperatura: float = 0.4, max_saida: int = 8000) -> str:
    """Gemini no Vertex AI. prompt pode ser texto ou lista de partes; arquivos vão como ("arq", bytes, mime)."""
    from google import genai
    from google.genai import types

    prompt = com_data(prompt)
    prompt = [types.Part.from_bytes(data=p[1], mime_type=p[2]) if isinstance(p, tuple) else p for p in prompt] \
        if isinstance(prompt, list) else prompt
    cliente = genai.Client(vertexai=True, project=PROJETO, location="global")
    # o raciocínio ("thinking") dos modelos Gemini é cobrado como saída: fica no mínimo
    config = types.GenerateContentConfig(temperature=temperatura, max_output_tokens=max_saida,
                                         thinking_config=types.ThinkingConfig(thinking_level="minimal"),
                                         response_mime_type="application/json" if json_saida else "text/plain")
    modelos = [perfil.get("modelo") or MODELOS[0]] + [m for m in MODELOS if m != perfil.get("modelo")]
    ultimo_erro = None
    for modelo in modelos:
        try:
            return cliente.models.generate_content(model=modelo, contents=prompt, config=config).text or ""
        except Exception as erro:
            ultimo_erro = erro
            print(f"Modelo {modelo} falhou: {erro}")
    raise RuntimeError(f"Nenhum modelo de IA respondeu: {ultimo_erro}")


def gerar_claude(partes, json_saida: bool = False, temperatura: float = 0.4, max_tokens: int = 6000,
                 modelo: str = CLAUDE_MODELO) -> str:
    import anthropic

    chave = (ANTHROPIC_KEY.value or "").strip()
    if not chave:
        raise RuntimeError("chave ANTHROPIC_API_KEY ausente")
    conteudo = []
    for p in com_data(partes if isinstance(partes, list) else [partes]):
        if isinstance(p, tuple):
            dados64 = base64.b64encode(p[1]).decode()
            if p[2] == "application/pdf":
                conteudo.append({"type": "document", "source": {"type": "base64", "media_type": p[2], "data": dados64}})
            else:
                conteudo.append({"type": "image", "source": {"type": "base64", "media_type": p[2], "data": dados64}})
        else:
            conteudo.append({"type": "text", "text": str(p)})
    if json_saida:
        conteudo.append({"type": "text", "text": "Responda somente com o JSON, sem nenhum texto antes ou depois."})
    cliente = anthropic.Anthropic(api_key=chave, max_retries=2, timeout=150)
    # a biblioteca anthropic 2.x não aceita "temperature"; o raciocínio vem ligado por padrão e gastaria
    # o limite de tokens antes do texto, então pedimos sem raciocínio (ou esforço baixo, se o modelo exigir)
    msgs = [{"role": "user", "content": conteudo}]
    try:
        resp = cliente.messages.create(model=modelo, max_tokens=max_tokens, messages=msgs, thinking={"type": "disabled"})
    except anthropic.BadRequestError as erro:
        print(f"Claude sem 'thinking disabled' ({erro}); tentando com esforço baixo.")
        resp = cliente.messages.create(model=modelo, max_tokens=max_tokens * 3, messages=msgs,
                                       output_config={"effort": "low"})
    texto_resp = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    if not texto_resp.strip():
        raise RuntimeError(f"Claude não devolveu texto (stop_reason={resp.stop_reason}, "
                           f"blocos={[getattr(b, 'type', '?') for b in resp.content]})")
    return texto_resp


def gerar_texto(perfil, partes, json_saida: bool = False, temperatura: float = 0.4, max_tokens: int = 6000):
    """Usa o Claude; se ele não responder, usa o Gemini. Devolve (texto, quem_gerou)."""
    try:
        return gerar_claude(partes, json_saida, temperatura, max_tokens), "claude"
    except Exception as erro:
        print(f"Claude indisponível ({erro}); usando Gemini.")
        return gerar(perfil, partes, json_saida, temperatura), "gemini"


def ler_json(bruto: str) -> dict:
    return json.loads(bruto[bruto.find("{"):bruto.rfind("}") + 1])


PROMPT_ANALISE = """Você ajuda uma candidata a emprego no Brasil. Compare a vaga com o currículo dela e responda
SOMENTE com um JSON válido, em português, neste formato:
{{
  "modalidade": "Remoto" | "Híbrido" | "Presencial" | "A confirmar",
  "cidade": "cidade e UF onde se trabalha, ou vazio se remoto",
  "resumo": "uma frase dizendo o que a vaga é e por que combina ou não com ela",
  "compatibilidade": número de 0 a 100,
  "pontos_fortes": ["até 4 experiências dela que a vaga pede"],
  "faltando": ["até 4 requisitos da vaga que não aparecem no currículo"],
  "dicas": ["3 a 5 dicas práticas e específicas para esta candidatura, citando experiências reais dela"],
  "alerta": "algo que exige atenção (vaga exclusiva PCD, temporária, presencial longe de {cidade}, pede só WhatsApp) ou vazio"
}}
Não invente experiências que não estão no currículo. A cidade dela é {cidade}.

CURRÍCULO:
{curriculo}

VAGA: {cargo} — {empresa} — {local}
ANÚNCIO:
{desc}
"""



def avisar(db, email: str, titulo: str, corpo: str, link: str):
    """Manda notificação para os aparelhos cadastrados de uma conta."""
    ref = db.document(f"contas/{email}")
    tokens = (ref.get().to_dict() or {}).get("tokens", []) or []
    if not tokens:
        return 0
    msg = messaging.MulticastMessage(
        tokens=tokens, notification=messaging.Notification(title=titulo, body=corpo),
        webpush=messaging.WebpushConfig(
            notification=messaging.WebpushNotification(icon=URL_APP + "icone-192.png"),
            fcm_options=messaging.WebpushFCMOptions(link=link)))
    resp = messaging.send_each_for_multicast(msg)
    for i, r in enumerate(resp.responses):
        if not r.success and r.exception and "registration" in str(r.exception).lower():
            ref.update({"tokens": firestore.ArrayRemove([tokens[i]])})
    return resp.success_count


def cv_resumido(perfil) -> str:
    """Versão curta do currículo para a IA de reserva: cargos, resumo, palavras-chave e o começo do texto."""
    ex = perfil.get("extraido") or {}
    partes = [f"Cargos buscados: {', '.join(perfil.get('cargos') or [])}",
              f"Título: {ex.get('titulo', '')}", f"Resumo: {ex.get('resumo', '')}",
              f"Palavras-chave: {', '.join(perfil.get('palavras') or [])}", cv_completo(perfil)[:3000]]
    return "\n".join(p for p in partes if p.split(":")[-1].strip())


def analisar(perfil, ref, vaga):
    """Pede à IA a análise da vaga e grava no campo "ia". Devolve a análise ou None."""
    if not perfil.get("curriculo"):
        return None
    try:
        campos = dict(cidade=perfil.get("cidade", ""), cargo=vaga.get("cargo", ""), empresa=vaga.get("empresa", ""),
                      local=vaga.get("local", ""), desc=(vaga.get("desc") or "")[:3500])
        quem = "claude-haiku"
        try:
            bruto = gerar_claude(PROMPT_ANALISE.format(curriculo=cv_completo(perfil)[:12000], **campos),
                                 json_saida=True, temperatura=0.3, max_tokens=1500, modelo=CLAUDE_ANALISE)
        except Exception as erro_claude:
            print(f"Análise no Claude falhou ({erro_claude}); usando Gemini econômico.")
            quem = "gemini"
            bruto = gerar(perfil, PROMPT_ANALISE.format(curriculo=cv_resumido(perfil), **campos),
                          json_saida=True, temperatura=0.3, max_saida=1500)
        ia = ler_json(bruto)
        ia = {
            "modalidade": str(ia.get("modalidade", "A confirmar"))[:20],
            "cidade": str(ia.get("cidade", ""))[:80],
            "resumo": str(ia.get("resumo", ""))[:400],
            "compatibilidade": int(ia.get("compatibilidade") or 0),
            "pontos_fortes": [str(x)[:160] for x in ia.get("pontos_fortes", [])][:4],
            "faltando": [str(x)[:120] for x in ia.get("faltando", [])][:4],
            "dicas": [str(x)[:300] for x in ia.get("dicas", [])][:5],
            "alerta": str(ia.get("alerta", ""))[:200],
        }
        dados = {"ia": ia, "ia_em": firestore.SERVER_TIMESTAMP, "ia_por": quem}
        if 0 < ia["compatibilidade"] <= 100:
            # a nota da IA passa a ser a nota da vaga; a de palavras-chave fica guardada
            dados.update({"nota": ia["compatibilidade"], "nota_kw": vaga.get("nota_kw", vaga.get("nota", 0))})
            vaga["nota"] = ia["compatibilidade"]
        ref.update(dados)
        return ia
    except Exception as erro:
        print(f"Análise da vaga {ref.id} falhou: {erro}")
        return None


@firestore_fn.on_document_created(document="contas/{email}/vagas/{vaga_id}", region=REGIAO,
                                  memory=options.MemoryOption.MB_512, timeout_sec=120, secrets=[ANTHROPIC_KEY])
def analisar_vaga_conta(event: firestore_fn.Event[firestore_fn.DocumentSnapshot]) -> None:
    snap = event.data
    if snap is None:
        return
    vaga, email = snap.to_dict() or {}, event.params["email"]
    if vaga.get("ia"):  # vaga copiada já analisada (migração): não analisa nem avisa de novo
        return
    db = firestore.client()
    perfil = get_perfil(db, email)
    ia = analisar(perfil, snap.reference, vaga)
    cid = cidade_base(perfil)
    if ia and ia.get("modalidade") in ("Híbrido", "Presencial") and cid and cid not in normalizar(
            f"{ia.get('cidade', '')} {vaga.get('local', '')}"):
        st = (db.document(f"contas/{email}").get().to_dict() or {}).get("st") or {}
        if event.params["vaga_id"] not in st:
            snap.reference.delete()  # a IA viu que é presencial ou híbrida em outra cidade
            return
    if int(vaga.get("nota", 0)) >= int(perfil.get("nota_aviso", 50)):
        corpo = (ia or {}).get("resumo") or f"{vaga.get('empresa', '')} · {vaga.get('local', '')}"
        avisar(db, email, f"Vaga nova: {vaga.get('cargo', '')}", corpo[:180], URL_APP + "#vaga-" + event.params["vaga_id"])


@scheduler_fn.on_schedule(schedule="15 8-22 * * *", timezone=FUSO, region=REGIAO,
                          memory=options.MemoryOption.MB_512, timeout_sec=540, secrets=[ANTHROPIC_KEY])
def analisar_pendentes(event: scheduler_fn.ScheduledEvent) -> None:
    """De hora em hora, analisa até 25 vagas sem análise (somando todas as contas)."""
    db = firestore.client()
    feitas = 0
    for email, _ in contas_ativas(db):
        perfil = get_perfil(db, email)
        if perfil.get("pausado") or not perfil.get("curriculo"):
            continue
        for doc in db.collection(f"contas/{email}/vagas").order_by("nota", direction=firestore.Query.DESCENDING).limit(300).stream():
            if feitas >= 25:
                break
            vaga = doc.to_dict() or {}
            if not vaga.get("ia"):
                analisar(perfil, doc.reference, vaga)
                feitas += 1
    print(f"{feitas} vagas analisadas")


# ---------------------------------------------------------------------------
# Currículo sob medida, carta e entrevista
# ---------------------------------------------------------------------------
REGRAS_VERDADE = ("Use só fatos do currículo original: não invente cargos, empresas, datas, cursos, números, "
                  "resultados, ferramentas nem LinkedIn. Se algo não estiver no currículo, deixe o campo vazio.")

PROMPTS_MATERIAL = {
    "curriculo": """Monte um currículo sob medida para a vaga, em português, otimizado para robôs de recrutamento (ATS).
Responda SOMENTE com um JSON válido neste formato:
{
  "nome": "nome completo",
  "cidade": "Cidade/UF (sem endereço)",
  "telefone": "telefone como está no currículo",
  "email": "e-mail",
  "linkedin": "link do LinkedIn ou portfólio, só se existir no currículo",
  "objetivo": "cargo pretendido, em uma linha, alinhado ao título da vaga",
  "resumo": "parágrafo de 3 a 4 linhas com experiência, especialidades e resultados reais, usando palavras-chave verdadeiras da vaga",
  "experiencias": [{"cargo": "", "empresa": "", "periodo": "mm/aaaa – mm/aaaa ou mm/aaaa – atual",
                    "topicos": ["frases curtas que começam com verbo de ação no passado, em 1ª pessoa (ex.: Conferi, Organizei, Negociei)"]}],
  "formacao": [{"curso": "", "instituicao": "", "conclusao": "ano de conclusão ou previsão"}],
  "habilidades": ["ferramentas, sistemas, softwares e competências técnicas verdadeiras, priorizando as que a vaga pede"],
  "idiomas": ["idioma – nível, só se estiver no currículo"],
  "certificacoes": ["cursos e certificações, só se estiverem no currículo"]
}
Regras: ordem cronológica inversa (mais recente primeiro); 3 a 5 tópicos na experiência mais recente e relevante,
2 a 4 nas demais; destaque resultados concretos só quando o currículo trouxer; habilidades com 6 a 12 itens;
tudo deve caber em UMA página A4.""",
    "carta": """Escreva uma carta de apresentação curta (até 230 palavras), em português, da candidata para esta vaga.
Tom profissional e caloroso, sem exageros. Cite 2 ou 3 experiências reais que respondem ao que a vaga pede.
Responda SOMENTE com um JSON válido neste formato:
{
  "nome": "", "cidade": "Cidade/UF", "telefone": "", "email": "", "linkedin": "só se existir",
  "saudacao": "ex.: Prezada equipe de recrutamento da NOME DA EMPRESA,",
  "paragrafos": ["3 ou 4 parágrafos"],
  "despedida": "Atenciosamente,"
}""",
    "entrevista": """Prepare a candidata para a entrevista desta vaga, em português. Liste 8 perguntas prováveis
(técnicas e comportamentais). Para cada uma, dê uma sugestão de resposta curta usando experiências REAIS do currículo
(no formato situação, ação e resultado, sem inventar números). Depois, 3 perguntas que ela pode fazer ao entrevistador
e 3 cuidados finais. Formate em Markdown simples: ## para os títulos das partes, listas numeradas,
**negrito** só no início de cada pergunta ou cuidado. Não use tabelas.""",
}


def _lst(v, n=20, tam=300):
    return [str(x).strip()[:tam] for x in (v or []) if str(x).strip()][:n]


def limpar_doc(tipo, d, completo: bool = False):
    """Valida o JSON da IA e devolve (doc, texto simples). completo=True (currículo padrão) não corta listas."""
    L = (30, 12, 15, 40, 12, 40) if completo else (6, 6, 5, 14, 5, 8)
    base = {k: str(d.get(k, "")).strip()[:160] for k in ("nome", "cidade", "telefone", "email", "linkedin")}
    contato = " · ".join(x for x in (base["cidade"], base["telefone"], base["email"], base["linkedin"]) if x)
    if tipo == "carta":
        doc = {**base, "saudacao": str(d.get("saudacao", "")).strip()[:200],
               "paragrafos": _lst(d.get("paragrafos"), 5, 1200),
               "despedida": str(d.get("despedida", "Atenciosamente,")).strip()[:60] or "Atenciosamente,"}
        texto = "\n\n".join([doc["saudacao"], *doc["paragrafos"], doc["despedida"] + "\n" + doc["nome"] + "\n" + contato])
        return doc, texto.strip()
    exps = []
    for e in (d.get("experiencias") or [])[:L[0]]:
        if isinstance(e, dict):
            exps.append({"cargo": str(e.get("cargo", "")).strip()[:120], "empresa": str(e.get("empresa", "")).strip()[:120],
                         "periodo": str(e.get("periodo", "")).strip()[:60], "topicos": _lst(e.get("topicos"), L[1], 300)})
    form = [{"curso": str(f.get("curso", "")).strip()[:150], "instituicao": str(f.get("instituicao", "")).strip()[:150],
             "conclusao": str(f.get("conclusao", "")).strip()[:40]} for f in (d.get("formacao") or [])[:L[2]] if isinstance(f, dict)]
    doc = {**base, "objetivo": str(d.get("objetivo", "")).strip()[:160], "resumo": str(d.get("resumo", "")).strip()[:1500 if completo else 900],
           "experiencias": exps, "formacao": form, "habilidades": _lst(d.get("habilidades"), L[3], 120),
           "idiomas": _lst(d.get("idiomas"), L[4], 80), "certificacoes": _lst(d.get("certificacoes"), L[5], 200)}
    linhas = [doc["nome"].upper(), contato, ""]
    if doc["objetivo"]:
        linhas += ["OBJETIVO", doc["objetivo"], ""]
    if doc["resumo"]:
        linhas += ["RESUMO PROFISSIONAL", doc["resumo"], ""]
    if exps:
        linhas.append("EXPERIÊNCIA PROFISSIONAL")
        for e in exps:
            linhas.append(f"{e['cargo']} — {e['empresa']} ({e['periodo']})")
            linhas += [f"• {t}" for t in e["topicos"]]
            linhas.append("")
    if form:
        linhas.append("FORMAÇÃO ACADÊMICA")
        linhas += [f"• {f['curso']} — {f['instituicao']}" + (f" ({f['conclusao']})" if f["conclusao"] else "") for f in form]
        linhas.append("")
    if doc["habilidades"] or doc["idiomas"] or doc["certificacoes"]:
        linhas.append("HABILIDADES E IDIOMAS")
        if doc["habilidades"]:
            linhas.append("• " + " · ".join(doc["habilidades"]))
        if doc["certificacoes"]:
            linhas.append("• Certificações: " + " · ".join(doc["certificacoes"]))
        if doc["idiomas"]:
            linhas.append("• Idiomas: " + " · ".join(doc["idiomas"]))
    return doc, "\n".join(linhas).strip()



@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.MB_512, timeout_sec=180, secrets=[ANTHROPIC_KEY])
def gerar_material(req: https_fn.CallableRequest):
    email = alvo(req)
    tipo = (req.data or {}).get("tipo")
    vaga_id = str((req.data or {}).get("vagaId", ""))
    if tipo not in PROMPTS_MATERIAL or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", vaga_id):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Pedido inválido.")
    db = firestore.client()
    vaga = db.document(f"contas/{email}/vagas/{vaga_id}").get().to_dict()
    if not vaga:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.NOT_FOUND, "Vaga não encontrada.")
    perfil = get_perfil(db, email)
    if not perfil.get("curriculo"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.FAILED_PRECONDITION, "Envie o currículo na aba Perfil antes de usar a IA.")
    prompt = (f"{REGRAS_VERDADE}\n\n{PROMPTS_MATERIAL[tipo]}\n\nCURRÍCULO:\n{cv_completo(perfil)}\n\n"
              f"VAGA: {vaga.get('cargo', '')} — {vaga.get('empresa', '')} — {vaga.get('local', '')}\n"
              f"ANÚNCIO:\n{(vaga.get('desc') or '')[:3500]}")
    doc = None
    try:
        if tipo in ("curriculo", "carta"):
            bruto, quem = gerar_texto(perfil, prompt, json_saida=True, temperatura=0.4)
            doc, saida = limpar_doc(tipo, ler_json(bruto))
        else:
            saida, quem = gerar_texto(perfil, prompt, temperatura=0.5)
            saida = saida.strip()
    except Exception as erro:
        print(f"gerar_material falhou: {erro}")
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não respondeu. Tente de novo.")
    dados = {"texto": saida, "doc": doc, "tipo": tipo, "vaga": vaga_id, "cargo": vaga.get("cargo", ""),
             "empresa": vaga.get("empresa", ""), "ia": quem, "criado_em": firestore.SERVER_TIMESTAMP}
    db.document(f"contas/{email}/materiais/{vaga_id}_{tipo}").set(dados)
    dados.pop("criado_em")
    return dados


# ---------------------------------------------------------------------------
# Currículo padrão: enviado pela pessoa e atualizado a cada curso concluído
# ---------------------------------------------------------------------------
PROMPT_CURRICULO = """Você recebeu o currículo de uma pessoa que procura emprego no Brasil. Leia tudo e responda
SOMENTE com um JSON válido, em português, neste formato:
{
  "nome": "nome completo",
  "titulo": "profissão ou cargo principal, curto (ex.: Administradora)",
  "cidade": "cidade e UF onde mora, no formato Cidade, UF",
  "curriculo_texto": "o currículo inteiro em texto limpo, sem perder nenhuma informação (contato, resumo, cada experiência com empresa, cargo, datas e atividades, formação, cursos, habilidades), organizado em seções",
  "resumo": "duas frases sobre o perfil profissional",
  "areas": [{"area": "nome da área de vagas", "motivo": "por que combina, citando experiências reais"}],
  "cargos": ["6 a 10 termos de busca de vagas, em minúsculas, no nível de experiência dela (ex.: assistente administrativo)"],
  "palavras": {"palavra-chave que aparece em anúncios compatíveis, em minúsculas": peso de 2 a 10},
  "penalidades": {"termo de título de vaga fora do nível ou da área (ex.: estágio, gerente)": peso de -30 a -5}
}
Regras: 2 a 4 áreas; 20 a 35 palavras-chave, com peso maior para as atividades centrais da experiência;
8 a 15 penalidades. Não invente nada que não esteja no currículo."""



PROMPT_PADRAO = """Monte a versão padrão (geral, não ligada a uma vaga) do currículo abaixo, em português,
otimizada para robôs de recrutamento (ATS) e voltada aos cargos: {cargos}.
Responda SOMENTE com um JSON válido no mesmo formato de um currículo sob medida:
{{"nome": "", "cidade": "", "telefone": "", "email": "", "linkedin": "", "objetivo": "", "resumo": "",
  "experiencias": [{{"cargo": "", "empresa": "", "periodo": "", "topicos": []}}],
  "formacao": [{{"curso": "", "instituicao": "", "conclusao": ""}}],
  "habilidades": [], "idiomas": [], "certificacoes": []}}
Esta é a versão COMPLETA: inclua TODAS as experiências (inclusive estágios e as mais antigas), TODAS as formações
(graduação, pós, MBA, mestrado, técnicos) e TODOS os cursos e certificações do currículo, sem resumir nem cortar nada.
Mantenha todos os tópicos de cada experiência, só padronizando a escrita (verbo de ação no início).
Ordem cronológica inversa. Não limite o tamanho: pode ter mais de uma página.
Inclua em "certificacoes" todos os cursos e certificações do currículo."""


def texto_docx(dados: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(dados)) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml)).strip()



def arquivo_partes(nome: str, dados: bytes, prompt: str):
    if nome.endswith(".pdf"):
        return [("arq", dados, "application/pdf"), prompt]
    if nome.endswith(".docx"):
        return [f"DOCUMENTO:\n{texto_docx(dados)[:20000]}", prompt]
    if nome.endswith(".txt"):
        try:
            conteudo = dados.decode("utf-8")
        except UnicodeDecodeError:
            conteudo = dados.decode("latin-1")
        return [f"DOCUMENTO:\n{conteudo[:20000]}", prompt]
    for ext, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
        if nome.endswith(ext):
            return [("arq", dados, mime), prompt]
    return None


def receber_arquivo(req, tipos="PDF, DOCX ou TXT"):
    nome = str((req.data or {}).get("nome", "")).lower()[:120]
    try:
        dados = base64.b64decode((req.data or {}).get("dados", ""), validate=True)
    except Exception:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Arquivo inválido.")
    if not dados or len(dados) > 5 * 1024 * 1024:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "O arquivo precisa ter até 5 MB.")
    return nome, dados


def salvar_padrao(db, email, perfil, motivo: str, cv_texto: str = None):
    """Monta o currículo padrão estruturado e guarda uma versão no histórico."""
    try:
        bruto, quem = gerar_texto(perfil, f"{REGRAS_VERDADE}\n\n{PROMPT_PADRAO.format(cargos=', '.join(perfil.get('cargos') or []) or 'os da experiência dela')}"
                                         f"\n\nCURRÍCULO:\n{cv_texto or cv_completo(perfil)}", json_saida=True, temperatura=0.2,
                                         max_tokens=16000)
        doc, txt = limpar_doc("curriculo", ler_json(bruto), completo=True)
    except Exception as erro:
        print(f"Currículo padrão não montado: {erro}")
        return None
    db.document(f"perfis/{email}").set({"padrao_doc": doc, "padrao_texto": txt, "padrao_em": firestore.SERVER_TIMESTAMP}, merge=True)
    db.collection(f"contas/{email}/curriculos").add({"doc": doc, "texto": txt, "motivo": motivo, "ia": quem,
                                                     "criado_em": firestore.SERVER_TIMESTAMP})
    return {"doc": doc, "texto": txt}


@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.MB_512, timeout_sec=300, secrets=[ANTHROPIC_KEY])
def refazer_padrao(req: https_fn.CallableRequest):
    email = alvo(req)
    db = firestore.client()
    perfil = get_perfil(db, email)
    if not str(perfil.get("curriculo", "")).strip():
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.FAILED_PRECONDITION, "Envie o currículo no Perfil primeiro.")
    r = salvar_padrao(db, email, perfil, "Refeito com todas as informações do currículo", cv_completo(perfil))
    if not r:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não conseguiu montar agora. Tente de novo.")
    return r


@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.GB_1, timeout_sec=300, secrets=[ANTHROPIC_KEY])
def importar_curriculo(req: https_fn.CallableRequest):
    email = alvo(req)
    nome, dados = receber_arquivo(req)
    partes = arquivo_partes(nome, dados, PROMPT_CURRICULO) if not re.search(r"\.(jpe?g|png|webp)$", nome) else None
    if not partes:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT,
                                  "Use um arquivo PDF, DOCX ou TXT. Se for .doc antigo, salve como .docx ou PDF.")
    db = firestore.client()
    perfil = get_perfil(db, email)
    try:
        bruto, quem = gerar_texto(perfil, partes, json_saida=True, temperatura=0.2)
        r = ler_json(bruto)
        print(f"Currículo de {email} lido por {quem}")
    except Exception as erro:
        print(f"importar_curriculo falhou: {erro}")
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não conseguiu ler o currículo. Tente de novo.")

    def num(v, padrao):
        try:
            return int(v)
        except (TypeError, ValueError):
            return padrao

    extraido = {
        "titulo": str(r.get("titulo", ""))[:80], "cidade": str(r.get("cidade", ""))[:80],
        "resumo": str(r.get("resumo", ""))[:500],
        "areas": [{"area": str(a.get("area", ""))[:60], "motivo": str(a.get("motivo", ""))[:300]}
                  for a in r.get("areas", []) if isinstance(a, dict)][:4],
        "cargos": [str(c).strip().lower()[:60] for c in r.get("cargos", []) if str(c).strip()][:10],
        "palavras": {str(k).lower()[:50]: max(1, min(15, num(v, 3))) for k, v in (r.get("palavras") or {}).items()},
        "penalidades": {str(k).lower()[:50]: max(-40, min(-1, num(v, -10))) for k, v in (r.get("penalidades") or {}).items()},
    }
    texto_cv = str(r.get("curriculo_texto", "")).strip()[:20000]
    if not texto_cv:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "Não encontrei texto no currículo.")
    db.document(f"perfis/{email}").set({"curriculo": texto_cv, "extraido": extraido, "arquivo": nome,
                                        "curriculo_em": firestore.SERVER_TIMESTAMP, "cursos_sug": firestore.DELETE_FIELD,
                                        "pausado": firestore.DELETE_FIELD},
                                       merge=["curriculo", "extraido", "arquivo", "curriculo_em", "cursos_sug", "pausado"])
    perfil.update({"curriculo": texto_cv})
    padrao = salvar_padrao(db, email, perfil, f"Currículo enviado ({nome})")
    return {"curriculo": texto_cv, **extraido, "padrao": padrao}


# ---------------------------------------------------------------------------
# Cursos gratuitos sugeridos a partir do currículo
# ---------------------------------------------------------------------------
INSTITUICOES = {
    "Fundação Bradesco": ("Fundação Bradesco (Escola Virtual)", "https://www.ev.org.br"),
    "Enap": ("Escola Virtual de Governo (Enap)", "https://www.escolavirtual.gov.br"),
    "FGV": ("FGV Educação Executiva", "https://educacao-executiva.fgv.br/cursos/gratuitos"),
    "Sebrae": ("Sebrae", "https://sebrae.com.br/sites/PortalSebrae/cursosonline"),
    "Cursa": ("Cursa", "https://cursa.app/pt"),
    "Harvard": ("Harvard (cursos grátis)", "https://pll.harvard.edu/catalog/free"),
}

PROMPT_CURSOS = """Você é orientador de carreira no Brasil. Com base no currículo e no perfil abaixo, sugira cursos ONLINE e GRATUITOS
que fortaleçam o que a pessoa já faz e cubram lacunas para os cargos que ela busca.
Use SOMENTE estas instituições (escreva exatamente a chave): Fundação Bradesco, Enap, FGV, Sebrae, Cursa, Harvard.
Sugira apenas cursos que essas instituições de fato costumam oferecer de graça; se não tiver certeza do nome exato,
use um nome genérico do assunto (ex.: "Excel intermediário"). Harvard só para temas de carreira ou gestão, em inglês.
Responda SOMENTE com um JSON válido:
{"intro": "2 frases, em segunda pessoa (você), dizendo o foco das sugestões",
 "grupos": [{"id": "curto-sem-espaco", "nome": "Nome do grupo"}],   (3 ou 4 grupos ligados à área da pessoa; o último pode ser "Carreira")
 "habilidades": [{"nome": "Assunto", "termos": ["palavra", "outra palavra"]}],  (5 a 7 assuntos que as vagas da área costumam pedir; termos em minúsculas, sem acento)
 "cursos": [{"grupo": "id do grupo", "titulo": "...", "instituicao": "uma das chaves", "carga": "ex.: 16h ou vazio",
             "certificado": "Certificado grátis | Declaração de conclusão | Certificado pago | vazio", "idioma": "vazio ou Em inglês",
             "porque": "1 frase dizendo por que ajuda esta pessoa", "termos": ["palavras", "das vagas", "ligadas ao curso"]}]}
Entre 12 e 18 cursos.

Perfil: {perfil}

Currículo:
{cv}"""


def _slug(t):
    return re.sub(r"[^a-z0-9]+", "-", normalizar(t)).strip("-")[:50] or "curso"


@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.MB_512, timeout_sec=180, secrets=[ANTHROPIC_KEY])
def sugerir_cursos(req: https_fn.CallableRequest):
    email = alvo(req)
    db = firestore.client()
    perfil = get_perfil(db, email)
    if not str(perfil.get("curriculo", "")).strip():
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.FAILED_PRECONDITION, "Envie o currículo no Perfil primeiro.")
    resumo = {k: perfil.get(k) for k in ("cargos", "cidade")}
    resumo["extraido"] = {k: (perfil.get("extraido") or {}).get(k) for k in ("titulo", "resumo", "areas")}
    prompt = com_data(PROMPT_CURSOS.replace("{perfil}", json.dumps(resumo, ensure_ascii=False, default=str))
                      .replace("{cv}", cv_completo(perfil)[:12000]))
    bruto, quem = gerar_texto(perfil, [prompt], json_saida=True, temperatura=0.3)
    r = ler_json(bruto)
    grupos = [{"id": _slug(g.get("id") or g.get("nome", "")), "nome": texto(g.get("nome"))[:60]}
              for g in (r.get("grupos") or [])[:5] if g.get("nome")]
    ids_g = {g["id"] for g in grupos}
    cursos, vistos = [], set()
    for c in (r.get("cursos") or [])[:24]:
        chave = next((k for k in INSTITUICOES if normalizar(k) in normalizar(texto(c.get("instituicao")))), None)
        titulo = texto(c.get("titulo"))[:120]
        if not chave or not titulo:
            continue
        cid = _slug(chave + " " + titulo)
        if cid in vistos:
            continue
        vistos.add(cid)
        g = _slug(texto(c.get("grupo")))
        nome_i, url = INSTITUICOES[chave]
        cursos.append({"id": cid, "a": g if g in ids_g else (grupos[0]["id"] if grupos else "geral"), "t": titulo,
                       "i": nome_i, "u": url, "h": texto(c.get("carga"))[:20], "c": texto(c.get("certificado"))[:40],
                       "l": texto(c.get("idioma"))[:20], "w": texto(c.get("porque"))[:300],
                       "termos": [normalizar(x) for x in (c.get("termos") or [])[:6] if texto(x)]})
    if not grupos:
        grupos = [{"id": "geral", "nome": "Sugestões"}]
    hab = [{"nome": texto(h.get("nome"))[:40], "termos": [normalizar(x) for x in (h.get("termos") or [])[:6] if texto(x)]}
           for h in (r.get("habilidades") or [])[:8] if h.get("nome")]
    sug = {"intro": texto(r.get("intro"))[:400], "grupos": grupos, "habilidades": hab, "cursos": cursos,
           "ia": quem, "em": firestore.SERVER_TIMESTAMP}
    db.document(f"perfis/{email}").set({"cursos_sug": sug}, merge=True)
    sug["em"] = agora_br().isoformat()
    return sug


# ---------------------------------------------------------------------------
# Apagar os dados de uma conta (o acesso continua; a busca para até um novo currículo)
# ---------------------------------------------------------------------------
@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.MB_512, timeout_sec=300)
def apagar_dados(req: https_fn.CallableRequest):
    email = alvo(req)
    if str((req.data or {}).get("confirmacao", "")).strip().upper() != "APAGAR":
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Digite APAGAR para confirmar.")
    db = firestore.client()
    conta = db.document(f"contas/{email}")
    apagados = {}
    for sub in ("vagas", "materiais", "curriculos"):
        ref = conta.collection(sub)
        apagados[sub] = sum(1 for _ in ref.select([]).stream())
        db.recursive_delete(ref)
    # o perfil volta ao zero, marcado como pausado: a coleta e a IA ignoram a conta até um novo currículo
    db.document(f"perfis/{email}").set({"pausado": True, "pausado_em": firestore.SERVER_TIMESTAMP})
    # na conta ficam só o nome, o papel, o acesso e as estatísticas de entrada
    conta.update({k: firestore.DELETE_FIELD for k in ("st", "notes", "cur", "dt", "hist", "tokens", "coleta")})
    print(f"Dados apagados de {email} por {req.auth.token.get('email')}: {apagados}")
    return {"ok": True, "apagados": apagados}


PROMPT_CERTIFICADO = """Este é um certificado ou declaração de conclusão de curso. Leia e responda SOMENTE com um JSON válido:
{"valido": true se for mesmo um certificado de conclusão, "aluno": "nome de quem concluiu",
 "curso": "nome do curso", "instituicao": "instituição", "carga_horaria": "ex.: 16 horas, ou vazio",
 "conclusao": "mês/ano de conclusão (mm/aaaa) ou vazio", "observacao": "algo estranho, ou vazio"}
Curso que a pessoa diz ter concluído: {curso} — {instituicao}."""


@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.GB_1, timeout_sec=300, secrets=[ANTHROPIC_KEY])
def registrar_certificado(req: https_fn.CallableRequest):
    email = alvo(req)
    nome, dados = receber_arquivo(req)
    curso_app = str((req.data or {}).get("curso", ""))[:160]
    inst_app = str((req.data or {}).get("instituicao", ""))[:120]
    id_app = str((req.data or {}).get("cursoId", ""))[:10]
    partes = arquivo_partes(nome, dados, PROMPT_CERTIFICADO.replace("{curso}", curso_app).replace("{instituicao}", inst_app))
    if not partes:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Envie o certificado em PDF ou foto (JPG ou PNG).")
    db = firestore.client()
    perfil = get_perfil(db, email)
    try:
        bruto, _ = gerar_texto(perfil, partes, json_saida=True, temperatura=0)
        c = ler_json(bruto)
    except Exception as erro:
        print(f"registrar_certificado falhou: {erro}")
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não conseguiu ler o certificado. Tente de novo.")
    if not c.get("valido"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT,
                                  "Não parece um certificado de conclusão. " + str(c.get("observacao", ""))[:200])
    cert = {"curso": str(c.get("curso") or curso_app)[:160], "instituicao": str(c.get("instituicao") or inst_app)[:120],
            "carga_horaria": str(c.get("carga_horaria", ""))[:40], "conclusao": str(c.get("conclusao", ""))[:20],
            "aluno": str(c.get("aluno", ""))[:120], "curso_app": id_app, "arquivo": nome,
            "registrado_em": agora_br().isoformat(timespec="minutes")}
    certs = [x for x in perfil.get("certificados") or [] if normalizar(x.get("curso", "")) != normalizar(cert["curso"])] + [cert]
    db.document(f"perfis/{email}").set({"certificados": certs}, merge=True)
    perfil["certificados"] = certs

    # Nova versão do currículo padrão: acrescenta a certificação sem refazer o resto
    padrao = perfil.get("padrao_doc")
    linha = f"{cert['curso']} — {cert['instituicao']}" + (f", {cert['carga_horaria']}" if cert["carga_horaria"] else "") \
        + (f" ({cert['conclusao']})" if cert["conclusao"] else "")
    if padrao:
        padrao = dict(padrao)
        lista = [x for x in padrao.get("certificacoes") or [] if normalizar(cert["curso"]) not in normalizar(x)]
        padrao["certificacoes"] = (lista + [linha])[-10:]
        doc, txt = limpar_doc("curriculo", padrao, completo=True)
        db.document(f"perfis/{email}").set({"padrao_doc": doc, "padrao_texto": txt, "padrao_em": firestore.SERVER_TIMESTAMP}, merge=True)
        db.collection(f"contas/{email}/curriculos").add({"doc": doc, "texto": txt, "motivo": f"Curso concluído: {cert['curso']}",
                                                         "criado_em": firestore.SERVER_TIMESTAMP})
        nova = {"doc": doc, "texto": txt}
    else:
        nova = salvar_padrao(db, email, perfil, f"Curso concluído: {cert['curso']}")
    return {"certificado": cert, "padrao": nova}


# ---------------------------------------------------------------------------
# Follow-up e limpeza
# ---------------------------------------------------------------------------
@scheduler_fn.on_schedule(schedule="7 9 * * *", timezone=FUSO, region=REGIAO)
def lembrar_followup(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    hoje = agora_br().date()
    for email, d in contas_ativas(db):
        st, dt, lemb, tokens = d.get("st", {}), d.get("dt", {}), d.get("lemb", {}), d.get("tokens", [])
        if not tokens:
            continue
        parados = []
        for vid, etapa in st.items():
            if etapa != "cand" or lemb.get(vid) or not dt.get(vid):
                continue
            try:
                if (hoje - datetime.strptime(dt[vid][:10], "%Y-%m-%d").date()).days >= 7:
                    parados.append(vid)
            except ValueError:
                continue
        if not parados:
            continue
        primeira = db.document(f"contas/{email}/vagas/{parados[0]}").get().to_dict() or {}
        titulo = "Hora de dar retorno" if len(parados) == 1 else f"{len(parados)} candidaturas sem resposta"
        corpo = (f"Faz uma semana que você se candidatou a {primeira.get('cargo', 'uma vaga')}. "
                 "Que tal mandar uma mensagem para a empresa?")
        avisar(db, email, titulo, corpo[:180], URL_APP + "#candidaturas")
        db.document(f"contas/{email}").set({"lemb": {vid: hoje.isoformat() for vid in parados}}, merge=True)


@scheduler_fn.on_schedule(schedule="0 3 * * 0", timezone=FUSO, region=REGIAO)
def limpar_vagas_antigas(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    limite = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    n = 0
    for email, d in contas_ativas(db):
        acompanhadas = set((d.get("st") or {}).keys())
        lote = db.batch()
        for doc in db.collection(f"contas/{email}/vagas").where("data", "<", limite).limit(400).stream():
            if doc.id in acompanhadas:  # mantém as vagas que a pessoa está acompanhando
                continue
            lote.delete(doc.reference)
            n += 1
        lote.commit()
    print(f"{n} vagas antigas apagadas")
