import sys, collections, httpx
sys.path.insert(0, "functions")
import main
from firebase_admin import firestore
db = firestore.client()
amostra = []
for email, _ in main.contas_ativas(db):
    for d in db.collection(f"contas/{email}/vagas").where("site", "==", "jooble").limit(6).stream():
        amostra.append(d.to_dict().get("link", ""))
print("links:", len(amostra))
for l in amostra[:6]:
    print("LINK", l[:160])
    try:
        r = httpx.get(l, follow_redirects=True, timeout=20, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/131 Mobile"})
        print("  ->", r.status_code, str(r.url)[:160], "| hist:", [str(h.url)[:80] for h in r.history][:4])
    except Exception as e:
        print("  erro", e)
