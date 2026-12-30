"""
Minha Vaga — funções do servidor (Cloud Functions for Firebase, Python)

- coletar_vagas ........ de manhã, faz as buscas do perfil e grava as vagas compatíveis
- analisar_vaga ........ a cada vaga nova, a IA (Gemini no Vertex AI) analisa o anúncio
                         e, se a nota for alta, manda aviso para o celular
- analisar_pendentes ... de hora em hora, analisa as vagas que ficaram sem análise
- importar_curriculo ... chamada pelo app: lê o currículo enviado (PDF, DOCX ou TXT), preenche
                         o perfil e sugere áreas, cargos e palavras-chave
- gerar_material ....... chamada pelo app: currículo sob medida, carta ou preparação
                         para entrevista de uma vaga
- lembrar_followup ..... todo dia, avisa das candidaturas paradas há 7 dias ou mais
- limpar_vagas_antigas . todo domingo, apaga vagas com mais de 30 dias

O perfil (cargos, cidade, palavras-chave, currículo) fica no documento config/perfil
do Firestore e é editado na aba Perfil do app. Os valores abaixo são o ponto de partida.
"""

import base64
import hashlib
import html
import io
import json
import zipfile
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

from firebase_admin import firestore, initialize_app, messaging
from firebase_functions import firestore_fn, https_fn, options, scheduler_fn
from firebase_functions.params import SecretParam

initialize_app()

PROJETO = "minha-vaga-77daa"
REGIAO = "southamerica-east1"
FUSO = "America/Sao_Paulo"
URL_APP = "https://minha-vaga-77daa.web.app/"
BUSCAS_POR_RODADA = 5
NOTA_MINIMA = 10
DIAS = 3

# Quem pode usar o app (o mesmo controle está em firestore.rules)
ACESSO = {"joaoengquim@gmail.com", "lizandradias2@hotmail.com"}

# Modelos de IA, em ordem de preferência. O perfil pode trocar o primeiro.
MODELOS = ["gemini-3.5-flash", "gemini-3.8-flash"]

# Claude (API da Anthropic, créditos mensais do plano Team) escreve os textos e lê o currículo.
# A chave fica no Secret Manager com o nome ANTHROPIC_API_KEY. Se o Claude falhar
# (sem chave, sem créditos no mês ou fora do ar), o Gemini assume.
CLAUDE_MODELO = "claude-sonnet-5-5"
ANTHROPIC_KEY = SecretParam("ANTHROPIC_API_KEY")

# ---------------------------------------------------------------------------
# Perfil padrão
# ---------------------------------------------------------------------------
PERFIL_PADRAO = {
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


def get_perfil(db):
    salvo = db.document("config/perfil").get().to_dict() or {}
    perfil = dict(PERFIL_PADRAO)
    perfil.update({k: v for k, v in salvo.items() if v not in (None, "", [], {})})
    return perfil


# ---------------------------------------------------------------------------
# Nota de compatibilidade
# ---------------------------------------------------------------------------
def normalizar(texto) -> str:
    if not isinstance(texto, str):
        return ""
    texto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def contem(texto: str, termo: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(termo) + r"(?!\w)", texto) is not None


def avaliar(perfil, titulo: str, descricao: str):
    t, d = normalizar(titulo), normalizar(descricao)
    texto = f"{t} {d}"
    palavras = {normalizar(k): int(v) for k, v in perfil["palavras"].items()}
    achadas = [k for k in palavras if contem(texto, k)]
    nota = sum(palavras[k] for k in achadas)
    nota += sum(int(v) for k, v in perfil["bonus_titulo"].items() if contem(t, normalizar(k)))
    nota += sum(int(v) for k, v in perfil["penalidades"].items() if contem(t, normalizar(k)))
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


# ---------------------------------------------------------------------------
# Coleta
# ---------------------------------------------------------------------------
def buscar(cargo, local, remoto):
    from jobspy import scrape_jobs

    return scrape_jobs(
        site_name=["indeed", "linkedin", "glassdoor"],
        search_term=cargo, location=local, is_remote=remoto,
        results_wanted=25, hours_old=DIAS * 24, country_indeed="Brazil",
        fetch_description=True, description_format="markdown", verbose=0,
    )


@scheduler_fn.on_schedule(schedule="*/30 6-7 * * *", timezone=FUSO, region=REGIAO,
                          memory=options.MemoryOption.GB_1, timeout_sec=540)
def coletar_vagas(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    perfil = get_perfil(db)
    buscas = [(c, perfil["cidade"], False) for c in perfil["cargos"]]
    if perfil.get("remoto", True):
        buscas += [(c, "Brasil", True) for c in perfil["cargos"]]
    if not buscas:
        return

    cursor_ref = db.document("sistema/coleta")
    cursor = (cursor_ref.get().to_dict() or {}).get("proxima", 0) % len(buscas)
    rodada = buscas[cursor:cursor + BUSCAS_POR_RODADA]
    gravadas, por_site, erros = 0, {}, []

    for cargo, local, remoto in rodada:
        try:
            df = buscar(cargo, local, remoto)
        except Exception as erro:
            erros.append(f"{cargo}: {erro}")
            continue
        for site, msg in (getattr(df, "attrs", {}) or {}).get("errors", {}).items():
            erros.append(f"{site}: {str(msg)[:120]}")

        lote = db.batch()
        for _, v in df.iterrows():
            link = texto(v.get("job_url"))
            if not link:
                continue
            titulo, descricao = texto(v.get("title")), texto(v.get("description"))
            nota, palavras = avaliar(perfil, titulo, descricao)
            if nota < NOTA_MINIMA:
                continue
            site = texto(v.get("site"))
            por_site[site] = por_site.get(site, 0) + 1
            doc_id = hashlib.sha1(link.encode()).hexdigest()[:20]
            lote.set(db.collection("vagas").document(doc_id), {
                "cargo": titulo, "empresa": texto(v.get("company")),
                "local": texto(v.get("location")), "site": site,
                "data": texto(v.get("date_posted"))[:10],
                "smin": numero(v.get("min_amount")), "smax": numero(v.get("max_amount")),
                "link": link, "cv": palavras, "nota": nota,
                "desc": re.sub(r"[*#\\]+", "", descricao)[:4000],
                "busca": f"{cargo} ({'remoto' if remoto else local})",
                "atualizada_em": firestore.SERVER_TIMESTAMP,
            }, merge=True)
            gravadas += 1
        lote.commit()
        time.sleep(10)

    cursor_ref.set({"proxima": cursor + len(rodada), "ultima": firestore.SERVER_TIMESTAMP,
                    "ultima_rodada": {"vagas": gravadas, "por_site": por_site, "erros": erros[:10]}},
                   merge=True)
    print(f"Rodada {cursor}–{cursor + len(rodada) - 1}: {gravadas} vagas gravadas {por_site}; erros: {erros[:5]}")


# ---------------------------------------------------------------------------
# IA
# ---------------------------------------------------------------------------
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro"]


def com_data(prompt):
    """Diz à IA a data de hoje, para ela não tratar datas recentes como futuras."""
    hoje = datetime.now(timezone(timedelta(hours=-3)))
    aviso = (f"Data de hoje: {hoje.day} de {MESES[hoje.month - 1]} de {hoje.year}. "
             "Considere datas até hoje como passadas ou atuais, nunca como erro de digitação.\n\n")
    if isinstance(prompt, list):
        return [aviso] + prompt
    return aviso + str(prompt)


def gerar(perfil, prompt, json_saida: bool = False, temperatura: float = 0.4) -> str:
    """prompt pode ser um texto ou uma lista de partes (texto, arquivo)."""
    prompt = com_data(prompt)
    from google import genai
    from google.genai import types

    cliente = genai.Client(vertexai=True, project=PROJETO, location="global")
    if isinstance(prompt, list):
        prompt = [types.Part.from_bytes(data=p[1], mime_type="application/pdf")
                  if isinstance(p, tuple) and p[0] == "pdf" else p for p in prompt]
    config = types.GenerateContentConfig(
        temperature=temperatura,
        response_mime_type="application/json" if json_saida else "text/plain",
    )
    modelos = [perfil.get("modelo") or MODELOS[0]] + [m for m in MODELOS if m != perfil.get("modelo")]
    ultimo_erro = None
    for modelo in modelos:
        try:
            resp = cliente.models.generate_content(model=modelo, contents=prompt, config=config)
            return resp.text or ""
        except Exception as erro:  # modelo indisponível: tenta o próximo
            ultimo_erro = erro
            print(f"Modelo {modelo} falhou: {erro}")
    raise RuntimeError(f"Nenhum modelo de IA respondeu: {ultimo_erro}")


def gerar_claude(partes, json_saida: bool = False, temperatura: float = 0.4, max_tokens: int = 6000) -> str:
    import anthropic

    chave = (ANTHROPIC_KEY.value or "").strip()
    if not chave:
        raise RuntimeError("chave ANTHROPIC_API_KEY ausente")
    partes = com_data(partes if isinstance(partes, list) else [partes])
    conteudo = []
    for p in partes:
        if isinstance(p, tuple) and p[0] == "pdf":
            conteudo.append({"type": "document", "source": {
                "type": "base64", "media_type": "application/pdf",
                "data": base64.b64encode(p[1]).decode()}})
        else:
            conteudo.append({"type": "text", "text": str(p)})
    if json_saida:
        conteudo.append({"type": "text", "text": "Responda somente com o JSON, sem nenhum texto antes ou depois."})
    cliente = anthropic.Anthropic(api_key=chave, max_retries=2, timeout=150)
    resp = cliente.messages.create(model=CLAUDE_MODELO, max_tokens=max_tokens, temperature=temperatura,
                                   messages=[{"role": "user", "content": conteudo}])
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def gerar_texto(perfil, partes, json_saida: bool = False, temperatura: float = 0.4):
    """Usa o Claude; se ele não responder, usa o Gemini. Devolve (texto, quem_gerou)."""
    try:
        return gerar_claude(partes, json_saida, temperatura), "claude"
    except Exception as erro:
        print(f"Claude indisponível ({erro}); usando Gemini.")
        return gerar(perfil, partes, json_saida, temperatura), "gemini"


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


def avisar(db, titulo: str, corpo: str, link: str):
    """Manda notificação para todos os aparelhos cadastrados."""
    tokens, donos = [], []
    for u in db.collection("usuarios").stream():
        for tk in (u.to_dict() or {}).get("tokens", []) or []:
            tokens.append(tk)
            donos.append(u.reference)
    if not tokens:
        return 0
    msg = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=titulo, body=corpo),
        webpush=messaging.WebpushConfig(
            notification=messaging.WebpushNotification(icon=URL_APP + "icone-192.png"),
            fcm_options=messaging.WebpushFCMOptions(link=link),
        ),
    )
    resp = messaging.send_each_for_multicast(msg)
    for i, r in enumerate(resp.responses):  # remove aparelhos que não existem mais
        if not r.success and r.exception and "registration" in str(r.exception).lower():
            donos[i].update({"tokens": firestore.ArrayRemove([tokens[i]])})
    return resp.success_count


def analisar(db, perfil, ref, vaga):
    """Pede à IA a análise da vaga e grava no campo "ia". Devolve a análise ou None."""
    if not perfil.get("curriculo"):
        print("Sem currículo em config/perfil: análise adiada.")
        return None
    try:
        bruto = gerar(perfil, PROMPT_ANALISE.format(
            cidade=perfil["cidade"], curriculo=perfil["curriculo"],
            cargo=vaga.get("cargo", ""), empresa=vaga.get("empresa", ""),
            local=vaga.get("local", ""), desc=(vaga.get("desc") or "")[:3500],
        ), json_saida=True, temperatura=0.3)
        ia = json.loads(bruto[bruto.find("{"):bruto.rfind("}") + 1])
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
        ref.update({"ia": ia, "ia_em": firestore.SERVER_TIMESTAMP})
        return ia
    except Exception as erro:
        print(f"Análise da vaga {ref.id} falhou: {erro}")
        return None


@firestore_fn.on_document_created(document="vagas/{vaga_id}", region=REGIAO,
                                  memory=options.MemoryOption.MB_512, timeout_sec=120)
def analisar_vaga(event: firestore_fn.Event[firestore_fn.DocumentSnapshot]) -> None:
    snap = event.data
    if snap is None:
        return
    vaga = snap.to_dict() or {}
    db = firestore.client()
    perfil = get_perfil(db)
    ia = analisar(db, perfil, snap.reference, vaga)
    if int(vaga.get("nota", 0)) >= int(perfil.get("nota_aviso", 50)):
        corpo = f"{vaga.get('empresa', '')} · {vaga.get('local', '')}"
        if ia and ia.get("resumo"):
            corpo = ia["resumo"]
        avisar(db, f"Vaga nova: {vaga.get('cargo', '')}", corpo[:180],
               URL_APP + "#vaga-" + event.params["vaga_id"])


@scheduler_fn.on_schedule(schedule="15 8-22 * * *", timezone=FUSO, region=REGIAO,
                          memory=options.MemoryOption.MB_512, timeout_sec=540)
def analisar_pendentes(event: scheduler_fn.ScheduledEvent) -> None:
    """De hora em hora, analisa até 25 vagas que ainda não têm análise (vagas antigas ou falhas)."""
    db = firestore.client()
    perfil = get_perfil(db)
    feitas = 0
    for doc in db.collection("vagas").order_by("nota", direction=firestore.Query.DESCENDING).limit(300).stream():
        if feitas >= 25:
            break
        vaga = doc.to_dict() or {}
        if vaga.get("ia"):
            continue
        analisar(db, perfil, doc.reference, vaga)
        feitas += 1
    print(f"{feitas} vagas analisadas")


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


def limpar_doc(tipo, d):
    """Valida o JSON da IA e devolve (doc, texto simples)."""
    base = {k: str(d.get(k, "")).strip()[:160] for k in ("nome", "cidade", "telefone", "email", "linkedin")}
    contato = " · ".join(x for x in (base["cidade"], base["telefone"], base["email"], base["linkedin"]) if x)
    if tipo == "carta":
        doc = {**base, "saudacao": str(d.get("saudacao", "")).strip()[:200],
               "paragrafos": _lst(d.get("paragrafos"), 5, 1200),
               "despedida": str(d.get("despedida", "Atenciosamente,")).strip()[:60] or "Atenciosamente,"}
        texto = "\n\n".join([doc["saudacao"], *doc["paragrafos"], doc["despedida"] + "\n" + doc["nome"] + "\n" + contato])
        return doc, texto.strip()
    exps = []
    for e in (d.get("experiencias") or [])[:6]:
        if isinstance(e, dict):
            exps.append({"cargo": str(e.get("cargo", "")).strip()[:120], "empresa": str(e.get("empresa", "")).strip()[:120],
                         "periodo": str(e.get("periodo", "")).strip()[:60], "topicos": _lst(e.get("topicos"), 6, 300)})
    form = [{"curso": str(f.get("curso", "")).strip()[:150], "instituicao": str(f.get("instituicao", "")).strip()[:150],
             "conclusao": str(f.get("conclusao", "")).strip()[:40]} for f in (d.get("formacao") or [])[:5] if isinstance(f, dict)]
    doc = {**base, "objetivo": str(d.get("objetivo", "")).strip()[:160], "resumo": str(d.get("resumo", "")).strip()[:900],
           "experiencias": exps, "formacao": form, "habilidades": _lst(d.get("habilidades"), 14, 120),
           "idiomas": _lst(d.get("idiomas"), 5, 80), "certificacoes": _lst(d.get("certificacoes"), 8, 160)}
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
    token = (req.auth.token if req.auth else {}) or {}
    email = str(token.get("email", "")).lower()
    if email not in ACESSO or not token.get("email_verified"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "Sem acesso ao Minha Vaga.")
    tipo = (req.data or {}).get("tipo")
    vaga_id = str((req.data or {}).get("vagaId", ""))
    if tipo not in PROMPTS_MATERIAL or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", vaga_id):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Pedido inválido.")

    db = firestore.client()
    vaga = db.document(f"vagas/{vaga_id}").get().to_dict()
    if not vaga:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.NOT_FOUND, "Vaga não encontrada.")
    perfil = get_perfil(db)
    if not perfil.get("curriculo"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.FAILED_PRECONDITION,
                                  "Cole o currículo na aba Perfil antes de usar a IA.")
    prompt = (f"{PROMPTS_MATERIAL[tipo]}\n\nCURRÍCULO:\n{perfil['curriculo']}\n\n"
              f"VAGA: {vaga.get('cargo', '')} — {vaga.get('empresa', '')} — {vaga.get('local', '')}\n"
              f"ANÚNCIO:\n{(vaga.get('desc') or '')[:3500]}")
    prompt = f"{REGRAS_VERDADE}\n\n{prompt}"
    doc = None
    try:
        if tipo in ("curriculo", "carta"):
            bruto, quem = gerar_texto(perfil, prompt, json_saida=True, temperatura=0.4)
            doc, saida = limpar_doc(tipo, json.loads(bruto[bruto.find("{"):bruto.rfind("}") + 1]))
        else:
            saida, quem = gerar_texto(perfil, prompt, temperatura=0.5)
            saida = saida.strip()
    except Exception as erro:
        print(f"gerar_material falhou: {erro}")
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não respondeu. Tente de novo.")
    db.document(f"usuarios/{req.auth.uid}/materiais/{vaga_id}_{tipo}").set(
        {"texto": saida, "doc": doc, "tipo": tipo, "vaga": vaga_id, "empresa": vaga.get("empresa", ""),
         "ia": quem, "criado_em": firestore.SERVER_TIMESTAMP})
    return {"texto": saida, "doc": doc, "ia": quem, "empresa": vaga.get("empresa", "")}


# ---------------------------------------------------------------------------
# Currículo enviado pelo app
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


def texto_docx(dados: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(dados)) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml)).strip()


@https_fn.on_call(region=REGIAO, memory=options.MemoryOption.GB_1, timeout_sec=240, secrets=[ANTHROPIC_KEY])
def importar_curriculo(req: https_fn.CallableRequest):
    token = (req.auth.token if req.auth else {}) or {}
    if str(token.get("email", "")).lower() not in ACESSO or not token.get("email_verified"):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "Sem acesso ao Minha Vaga.")
    nome = str((req.data or {}).get("nome", "")).lower()
    try:
        dados = base64.b64decode((req.data or {}).get("dados", ""), validate=True)
    except Exception:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Arquivo inválido.")
    if not dados or len(dados) > 5 * 1024 * 1024:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "O arquivo precisa ter até 5 MB.")

    if nome.endswith(".pdf"):
        partes = [("pdf", dados), PROMPT_CURRICULO]
    elif nome.endswith(".docx"):
        try:
            partes = [f"CURRÍCULO:\n{texto_docx(dados)[:20000]}", PROMPT_CURRICULO]
        except Exception:
            raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "Não consegui abrir este .docx.")
    elif nome.endswith(".txt"):
        try:
            conteudo = dados.decode("utf-8")
        except UnicodeDecodeError:
            conteudo = dados.decode("latin-1")
        partes = [f"CURRÍCULO:\n{conteudo[:20000]}", PROMPT_CURRICULO]
    else:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT,
                                  "Use um arquivo PDF, DOCX ou TXT. Se for .doc antigo, salve como .docx ou PDF.")

    db = firestore.client()
    perfil = get_perfil(db)
    try:
        bruto, quem = gerar_texto(perfil, partes, json_saida=True, temperatura=0.2)
        print(f"Currículo lido por {quem}")
        r = json.loads(bruto[bruto.find("{"):bruto.rfind("}") + 1])
    except Exception as erro:
        print(f"importar_curriculo falhou: {erro}")
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.UNAVAILABLE, "A IA não conseguiu ler o currículo. Tente de novo.")

    def num(v, padrao):
        try:
            return int(v)
        except (TypeError, ValueError):
            return padrao

    extraido = {
        "nome": str(r.get("nome", ""))[:120],
        "titulo": str(r.get("titulo", ""))[:80],
        "cidade": str(r.get("cidade", ""))[:80],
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
    db.document("config/perfil").set({
        "curriculo": texto_cv, "extraido": extraido, "arquivo": nome[:120],
        "curriculo_em": firestore.SERVER_TIMESTAMP,
    }, merge=["curriculo", "extraido", "arquivo", "curriculo_em"])
    return {"curriculo": texto_cv, **extraido}


# ---------------------------------------------------------------------------
# Follow-up e limpeza
# ---------------------------------------------------------------------------
@scheduler_fn.on_schedule(schedule="7 9 * * *", timezone=FUSO, region=REGIAO)
def lembrar_followup(event: scheduler_fn.ScheduledEvent) -> None:
    db = firestore.client()
    hoje = datetime.now(timezone(timedelta(hours=-3))).date()
    for u in db.collection("usuarios").stream():
        d = u.to_dict() or {}
        st, dt, lemb, tokens = d.get("st", {}), d.get("dt", {}), d.get("lemb", {}), d.get("tokens", [])
        if not tokens:
            continue
        parados = []
        for vid, etapa in st.items():
            if etapa != "cand" or lemb.get(vid) or not dt.get(vid):
                continue
            try:
                dias = (hoje - datetime.strptime(dt[vid][:10], "%Y-%m-%d").date()).days
            except ValueError:
                continue
            if dias >= 7:
                parados.append(vid)
        if not parados:
            continue
        primeira = db.document(f"vagas/{parados[0]}").get().to_dict() or {}
        titulo = "Hora de dar retorno" if len(parados) == 1 else f"{len(parados)} candidaturas sem resposta"
        corpo = (f"Faz uma semana que você se candidatou a {primeira.get('cargo', 'uma vaga')}. "
                 "Que tal mandar uma mensagem para a empresa?")
        msg = messaging.MulticastMessage(
            tokens=tokens, notification=messaging.Notification(title=titulo, body=corpo[:180]),
            webpush=messaging.WebpushConfig(fcm_options=messaging.WebpushFCMOptions(link=URL_APP + "#candidaturas")))
        messaging.send_each_for_multicast(msg)
        u.reference.set({"lemb": {vid: hoje.isoformat() for vid in parados}}, merge=True)


@scheduler_fn.on_schedule(schedule="0 3 * * 0", timezone=FUSO, region=REGIAO)
def limpar_vagas_antigas(event: scheduler_fn.ScheduledEvent) -> None:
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
