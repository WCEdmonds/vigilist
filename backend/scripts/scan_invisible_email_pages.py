"""One-off, read-only: which imaged emails in a production set have text the
pre-#150 renderer drew invisibly (white on white / dark on dark).

Run by .github/workflows/scan-email-pages.yml. The repository is public, so
nothing about the matter is printed: results go to a JSON file that the
workflow encrypts before uploading. Reads VIGILIST_DATABASE_URL (a Neon URL)
over Neon's HTTPS SQL API with a read-only flag; writes nothing.

Usage: python scan_invisible_email_pages.py <production_set_id> <out.json>
"""
import json
import logging
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import email_pages as ep  # noqa: E402

logging.disable(logging.CRITICAL)
fitz.TOOLS.mupdf_display_errors(False)   # MuPDF echoes CSS fragments of the email
fitz.TOOLS.mupdf_display_warnings(False)

import os  # noqa: E402

_conn = re.sub(r"^postgresql\+asyncpg://", "postgresql://", os.environ["VIGILIST_DATABASE_URL"].strip())
_conn = re.sub(r"[?&](ssl|sslmode)=[^&]*", "", _conn)
_api = "https://api." + urlparse(_conn).hostname.split(".", 1)[1] + "/sql"


def q(sql, params=()):
    req = urllib.request.Request(_api, method="POST",
        data=json.dumps({"query": sql, "params": list(params)}).encode(),
        headers={"Content-Type": "application/json", "Neon-Connection-String": _conn,
                 "Neon-Raw-Text-Output": "true", "Neon-Array-Mode": "false",
                 "Neon-Batch-Read-Only": "true"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["rows"]


def dt(v):
    return datetime.fromisoformat(v.replace(" ", "T")) if v else None


def main(set_id: int, out: str) -> None:
    ps = q("select id, production_id, name from production_sets where id = $1", [set_id])[0]
    pid = int(ps["production_id"])
    rows = q("""select d.id, i.bates_begin produced, i.disposition, d.bates_begin control, d.family_id,
               jsonb_array_length(d.image_paths) pages
        from production_set_items i join documents d on d.id = i.document_id
        where i.production_set_id = $1 and d.file_type = 'email'
          and d.image_paths is not null and jsonb_array_length(d.image_paths) > 0""", [set_id])
    affected, scanned, errors = [], 0, 0
    for k in range(0, len(rows), 50):
        chunk = rows[k:k + 50]
        full = {r["id"]: r for r in q("""select id, family_id, email_from, email_to, email_cc, email_bcc,
            email_subject, date_sent, date_received, email_body_html, text_content
            from documents where id = any($1::uuid[])""", ["{" + ",".join(r["id"] for r in chunk) + "}"])}
        fams = sorted({r["family_id"] for r in chunk if r["family_id"]})
        names: dict = {}
        if fams:
            for f in q("""select family_id, id, file_name from documents where production_id = $1
                          and family_id = any($2::text[]) and file_name is not null order by bates_begin""",
                       [pid, "{" + ",".join(json.dumps(x) for x in fams) + "}"]):
                names.setdefault(f["family_id"], []).append((f["id"], f["file_name"]))
        for r in chunk:
            d = full[r["id"]]
            if not d["email_body_html"]:
                continue   # plain-text bodies never had this problem
            scanned += 1
            doc = SimpleNamespace(email_from=d["email_from"], email_to=d["email_to"], email_cc=d["email_cc"],
                email_bcc=d["email_bcc"], email_subject=d["email_subject"], date_sent=dt(d["date_sent"]),
                date_received=dt(d["date_received"]), email_body_html=d["email_body_html"],
                text_content=d["text_content"])
            att = [n for i, n in names.get(r["family_id"], []) if i != r["id"]]
            try:
                pdf, _pages, _ = ep._layout(ep.email_html(doc, att, plain=False))
                header = " ".join(ep._LABELS[f] + " " + (v or "") for f, v in ep._header_values(doc, att).items()
                                  if (v or "").strip() or f == "subject")
                if ep._missing_words(header + " " + ep._html_text(doc.email_body_html), pdf):
                    continue   # the old renderer fell back to plain text: not affected
                hidden = ep._invisible_words(pdf)
                if not hidden:
                    continue
                fixed = ep.render_email_pages(doc, att)
            except ValueError:
                continue       # over the page limit: was laid out as plain text
            except Exception:
                errors += 1
                continue
            affected.append({"produced": r["produced"], "control": r["control"], "disposition": r["disposition"],
                             "hidden_words": hidden, "pages_now": int(r["pages"]),
                             "pages_fixed": fixed.page_count, "document_id": r["id"]})
    Path(out).write_text(json.dumps({"set": ps["name"], "imaged_emails": len(rows), "html_emails_scanned": scanned,
                                     "errors": errors, "affected": affected}))
    print(f"done: scanned {scanned} html emails")   # counts only; details are encrypted


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2])
