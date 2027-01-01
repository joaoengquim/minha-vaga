"""Diagnóstico das vagas fora da área. Mostra só contagens (o repositório é público)."""
import os, sys, collections
sys.path.insert(0, "functions")

from firebase_admin import firestore

import main

db = firestore.client()
sis = (db.document("sistema/coleta").get().to_dict() or {})
print("limpeza_local_v1 feita:", bool(sis.get("limpeza_local_v1")), "| ultima rodada:", sis.get("ultima"))
limpar = os.environ.get("LIMPAR") == "1"
for i, (email, _) in enumerate(main.contas_ativas(db), 1):
    perfil = main.get_perfil(db, email)
    conta = db.document(f"contas/{email}").get().to_dict() or {}
    st = set((conta.get("st") or {}).keys())
    c = collections.Counter(); motivos = collections.Counter()
    fora = []
    for doc in db.collection(f"contas/{email}/vagas").stream():
        v = doc.to_dict() or {}
        ok, rem = main.local_ok(perfil, v.get("cargo", ""), v.get("local", ""), v.get("desc", ""), v.get("remota"))
        c["total"] += 1
        c["site:" + str(v.get("site"))] += 1
        c["ia:" + str(v.get("ia_por") or ("antiga" if v.get("ia") else "sem"))] += 1
        c["acompanhada" if doc.id in st else ("ok" if ok else "fora")] += 1
        if not ok and doc.id not in st:
            fora.append(doc.reference)
            motivos["sem local" if not (v.get("local") or "").strip() else "outra cidade"] += 1
    print(f"conta {i}: cidade no perfil? {bool(main.cidade_base(perfil))} | remoto aceito: {perfil.get('remoto', True)} | "
          f"pausado: {bool(perfil.get('pausado'))} | cargos: {len(perfil.get('cargos') or [])} | vagas: {dict(c)} | fora: {dict(motivos)} | "
          f"coleta: {(conta.get('coleta') or {}).get('vagas')} novas, fora_da_area={(conta.get('coleta') or {}).get('fora_da_area')} | "
          f"por site: {(conta.get('coleta') or {}).get('por_site')} | erros: {[e[:80] for e in (conta.get('coleta') or {}).get('erros', [])][:6]}")
    if limpar:
        main.limpar_fora_da_area(db, {email: perfil})
    if conta.get("cliente"):
        db.document(f"contas/{email}").update({"cliente": firestore.DELETE_FIELD})
        print(f"conta {i}: IP e navegador guardados apagados")
    if os.environ.get("REANALISAR") == "1":
        for doc in db.collection(f"contas/{email}/vagas").order_by("nota", direction=firestore.Query.DESCENDING).limit(1).stream():
            doc.reference.update({"ia": firestore.DELETE_FIELD, "ia_por": firestore.DELETE_FIELD})
            print(f"conta {i}: 1 vaga marcada para nova análise")
