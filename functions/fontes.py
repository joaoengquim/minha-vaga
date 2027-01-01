"""Fontes de vagas além do JobSpy (Indeed, LinkedIn, Glassdoor).

Cada função devolve uma lista de vagas no mesmo formato:
  {titulo, empresa, local, desc, link, data (AAAA-MM-DD), smin, smax, site, remoto_certo}
remoto_certo: True = a fonte garante que é remota; False = garante que não é; None = não informa.

- Sólides: servidor MCP público e oficial (sem chave).
- Jooble, Careerjet e Adzuna: APIs oficiais e gratuitas; só rodam se a chave estiver em
  Firestore > segredos/fontes (coleção fechada para o app; só o servidor lê).
"""
import base64
import json
import re
from datetime import date, datetime, timedelta

import httpx

UA = "MinhaVaga/1.0 (+https://minha-vaga-77daa.web.app)"
TIMEOUT = 20


def _limpa(t) -> str:
    t = re.sub(r"<[^>]+>", " ", str(t or ""))
    return re.sub(r"\s+", " ", t).strip()


def _data(valor) -> str:
    s = str(valor or "")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def recente(v, dias: int) -> bool:
    d = v.get("data")
    if not d:
        return True
    try:
        return datetime.strptime(d, "%Y-%m-%d").date() >= date.today() - timedelta(days=dias)
    except ValueError:
        return True


def cidade_uf(cidade: str) -> tuple[str, str]:
    """'Montes Claros, MG' / 'Montes Claros - MG' / 'Montes Claros/MG' -> ('Montes Claros', 'MG')."""
    partes = [p.strip() for p in re.split(r"[,/]| - ", cidade or "") if p.strip()]
    nome = partes[0] if partes else ""
    uf = next((p.upper() for p in partes[1:] if re.fullmatch(r"[A-Za-z]{2}", p)), "")
    return nome, uf


# ---------------------------------------------------------------------------
# Sólides (MCP oficial)
# ---------------------------------------------------------------------------
class Solides:
    URL = "https://mcp.solides.com.br/ats/candidate"

    def __init__(self):
        self.c = httpx.Client(timeout=TIMEOUT, headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "User-Agent": UA})
        self.sid = None
        self.n = 0

    def _rpc(self, metodo, params=None, notif=False):
        corpo = {"jsonrpc": "2.0", "method": metodo}
        if params is not None:
            corpo["params"] = params
        if not notif:
            self.n += 1
            corpo["id"] = self.n
        h = {"Mcp-Session-Id": self.sid} if self.sid else {}
        r = self.c.post(self.URL, json=corpo, headers=h)
        r.raise_for_status()
        if metodo == "initialize":
            self.sid = r.headers.get("mcp-session-id")
        if notif:
            return None
        txt = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            dados = [l[5:].strip() for l in txt.splitlines() if l.startswith("data:")]
            txt = dados[-1] if dados else "{}"
        j = json.loads(txt or "{}")
        if "error" in j:
            raise RuntimeError(str(j["error"])[:200])
        return j.get("result") or {}

    def _abrir(self):
        if not self.sid:
            self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "minha-vaga", "version": "1.0"}})
            self._rpc("notifications/initialized", notif=True)

    def buscar(self, cargo, cidade, remoto, paginas=2):
        self._abrir()
        args = {"title": cargo, "take": 20}
        if remoto:
            args["jobsType"] = ["remoto"]
        else:
            nome, uf = cidade_uf(cidade)
            args["locations"] = [f"{nome} - {uf}" if uf else nome]
        saida = []
        for pagina in range(1, paginas + 1):
            res = self._rpc("tools/call", {"name": "buscar_vagas", "arguments": {**args, "page": pagina}})
            bloco = next((c.get("text") for c in res.get("content", []) if c.get("type") == "text"), "{}")
            dados = json.loads(bloco or "{}")
            for v in dados.get("vagas", []):
                link = v.get("link_candidatura") or ""
                if not link:
                    continue
                mod = str(v.get("modalidade") or "").lower()
                saida.append({
                    "titulo": _limpa(v.get("titulo")), "empresa": _limpa(v.get("empresa")),
                    "local": _limpa(v.get("local")).replace("/", " - "),
                    "desc": _limpa(" ".join(str(v.get(k) or "") for k in ("descricao", "habilidades", "beneficios"))),
                    "link": link, "data": _data(v.get("publicado_em")), "smin": None, "smax": None,
                    "site": "solides", "remoto_certo": True if mod == "remoto" else (False if mod in ("presencial", "hibrido") else None),
                    "salario_txt": _limpa(v.get("salario")),
                })
            if pagina >= int(dados.get("total_paginas") or 1):
                break
        return saida


# ---------------------------------------------------------------------------
# Jooble (API oficial, chave do Brasil: br.jooble.org/api/about)
# ---------------------------------------------------------------------------
def jooble(chave, cargo, cidade, remoto):
    corpo = {"keywords": f"{cargo} remoto" if remoto else cargo,
             "location": "Brasil" if remoto else cidade_uf(cidade)[0], "page": 1, "ResultOnPage": 30}
    r = httpx.post(f"https://br.jooble.org/api/{chave}", json=corpo, timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    saida = []
    for v in r.json().get("jobs", []):
        if not v.get("link"):
            continue
        saida.append({"titulo": _limpa(v.get("title")), "empresa": _limpa(v.get("company")),
                      "local": _limpa(v.get("location")), "desc": _limpa(v.get("snippet")),
                      "link": v["link"], "data": _data(v.get("updated")), "smin": None, "smax": None,
                      "site": "jooble", "remoto_certo": None, "salario_txt": _limpa(v.get("salary"))})
    return saida


# ---------------------------------------------------------------------------
# Careerjet (API v4 oficial; exige IP e navegador do usuário para quem a busca é feita)
# ---------------------------------------------------------------------------
def careerjet(chave, cargo, cidade, remoto, user_ip, user_agent):
    params = {"locale_code": "pt_BR", "keywords": f"{cargo} remoto" if remoto else cargo, "sort": "date",
              "page_size": 50, "fragment_size": 400, "user_ip": user_ip, "user_agent": user_agent}
    if not remoto:
        params["location"] = cidade_uf(cidade)[0]
    auth = base64.b64encode(f"{chave}:".encode()).decode()
    r = httpx.get("https://search.api.careerjet.net/v4/query", params=params, timeout=TIMEOUT,
                  headers={"Authorization": f"Basic {auth}", "User-Agent": UA})
    r.raise_for_status()
    j = r.json()
    saida = []
    for v in j.get("jobs", []) if j.get("type") != "LOCATIONS" else []:
        if not v.get("url"):
            continue
        mensal = str(v.get("salary_type") or "") == "M"
        saida.append({"titulo": _limpa(v.get("title")), "empresa": _limpa(v.get("company")),
                      "local": _limpa(v.get("locations")), "desc": _limpa(v.get("description")),
                      "link": v["url"], "data": _data(v.get("date")),
                      "smin": v.get("salary_min") if mensal else None, "smax": v.get("salary_max") if mensal else None,
                      "site": "careerjet", "remoto_certo": None, "salario_txt": _limpa(v.get("salary"))})
    return saida


# ---------------------------------------------------------------------------
# Adzuna (API oficial: developer.adzuna.com)
# ---------------------------------------------------------------------------
def adzuna(app_id, app_key, cargo, cidade, remoto, dias):
    params = {"app_id": app_id, "app_key": app_key, "what": f"{cargo} remoto" if remoto else cargo,
              "results_per_page": 50, "max_days_old": dias, "sort_by": "date", "content-type": "application/json"}
    if not remoto:
        params["where"] = cidade_uf(cidade)[0]
    r = httpx.get("https://api.adzuna.com/v1/api/jobs/br/search/1", params=params, timeout=TIMEOUT,
                  headers={"User-Agent": UA})
    r.raise_for_status()
    saida = []
    for v in r.json().get("results", []):
        if not v.get("redirect_url"):
            continue
        saida.append({"titulo": _limpa(v.get("title")), "empresa": _limpa((v.get("company") or {}).get("display_name")),
                      "local": _limpa((v.get("location") or {}).get("display_name")), "desc": _limpa(v.get("description")),
                      "link": v["redirect_url"], "data": _data(v.get("created")),
                      "smin": None, "smax": None,  # a Adzuna estima salários anuais: melhor não mostrar
                      "site": "adzuna", "remoto_certo": None, "salario_txt": ""})
    return saida
