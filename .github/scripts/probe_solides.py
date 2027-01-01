import json, httpx
URL = "https://mcp.solides.com.br/ats/candidate"
H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "User-Agent": "MinhaVaga/1.0"}
def rpc(c, body, sid=None):
    h = dict(H); 
    if sid: h["Mcp-Session-Id"] = sid
    r = c.post(URL, headers=h, json=body, timeout=30)
    txt = r.text
    if "text/event-stream" in r.headers.get("content-type", ""):
        datas = [l[5:].strip() for l in txt.splitlines() if l.startswith("data:")]
        txt = datas[-1] if datas else ""
    return r, (json.loads(txt) if txt.strip() else None)
with httpx.Client() as c:
    r, j = rpc(c, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "minha-vaga", "version": "1.0"}}})
    sid = r.headers.get("mcp-session-id"); print("init", r.status_code, "sid?", bool(sid), str(j)[:300])
    c.post(URL, headers={**H, "Mcp-Session-Id": sid or ""}, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    r, j = rpc(c, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
    for t in (j or {}).get("result", {}).get("tools", []):
        print("TOOL", t["name"], list((t.get("inputSchema") or {}).get("properties", {}).keys()))
    r, j = rpc(c, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "buscar_vagas", "arguments": {"title": "assistente administrativo", "locations": ["Montes Claros - MG"]}}}, sid)
    print("CALL", r.status_code, json.dumps(j, ensure_ascii=False)[:1500])
    r, j = rpc(c, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "buscar_vagas", "arguments": {"title": "analista financeiro", "jobsType": ["remoto"]}}}, sid)
    t = json.loads(j["result"]["content"][0]["text"]); print("REMOTO total", t.get("total_vagas"), [ (v["titulo"], v["local"], v.get("modalidade")) for v in t["vagas"][:5]])
