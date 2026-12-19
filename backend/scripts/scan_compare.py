"""One-off, read-only: re-lay-out every prepared email in a production set
with the current renderer and compare with what was produced. Encrypted
output (public repository); prints nothing about the matter."""
import json, sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_invisible_email_pages as s  # noqa: E402

ep = s.ep


def main(set_id, out):
    pid = int(s.q("select production_id from production_sets where id = $1", [set_id])[0]["production_id"])
    rows = s.q("""select d.id, i.bates_begin produced, i.bates_end produced_end, i.disposition, d.bates_begin control,
               d.family_id, jsonb_array_length(d.image_paths) pages
        from production_set_items i join documents d on d.id = i.document_id
        where i.production_set_id = $1 and d.file_type = 'email'
          and d.image_paths is not null and jsonb_array_length(d.image_paths) > 0""", [set_id])
    changed, same, errors = [], 0, 0
    used = []
    orig = ep.email_html
    ep.email_html = lambda d, n, plain=False: (used.append(plain), orig(d, n, plain=plain))[1]
    for k in range(0, len(rows), 50):
        chunk = rows[k:k + 50]
        full = {r["id"]: r for r in s.q("""select id, email_from, email_to, email_cc, email_bcc, email_subject,
            date_sent, date_received, email_body_html, text_content from documents where id = any($1::uuid[])""",
            ["{" + ",".join(r["id"] for r in chunk) + "}"])}
        fams = sorted({r["family_id"] for r in chunk if r["family_id"]})
        names = {}
        if fams:
            for f in s.q("""select family_id, id, file_name from documents where production_id = $1
                            and family_id = any($2::text[]) and file_name is not null order by bates_begin""",
                         [pid, "{" + ",".join(json.dumps(x) for x in fams) + "}"]):
                names.setdefault(f["family_id"], []).append((f["id"], f["file_name"]))
        for r in chunk:
            d = full[r["id"]]
            doc = SimpleNamespace(email_from=d["email_from"], email_to=d["email_to"], email_cc=d["email_cc"],
                email_bcc=d["email_bcc"], email_subject=d["email_subject"], date_sent=s.dt(d["date_sent"]),
                date_received=s.dt(d["date_received"]), email_body_html=d["email_body_html"],
                text_content=d["text_content"])
            att = [n for i, n in names.get(r["family_id"], []) if i != r["id"]]
            used.clear()
            try:
                new = ep.render_email_pages(doc, att)
            except Exception as e:
                errors += 1
                changed.append({"produced": r["produced"], "control": r["control"], "error": str(e)[:120]})
                continue
            if new.page_count == int(r["pages"]):
                same += 1
                continue
            changed.append({"produced": r["produced"], "produced_end": r["produced_end"], "control": r["control"],
                            "disposition": r["disposition"], "pages_produced": int(r["pages"]),
                            "pages_now": new.page_count, "layout_now": "plain" if used and used[-1] else "html",
                            "has_html": bool(d["email_body_html"]), "document_id": r["id"]})
    Path(out).write_text(json.dumps({"imaged_emails": len(rows), "same": same, "errors": errors, "changed": changed}))
    print("done")


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2])
