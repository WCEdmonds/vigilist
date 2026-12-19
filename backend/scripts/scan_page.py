"""One-off, read-only: lay out one email exactly as the deployed renderer did
and describe the page that looks blank. Encrypted output; prints nothing."""
import json, re, sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fitz  # noqa: E402
import scan_invisible_email_pages as s  # noqa: E402
import email_pages_produced as old  # noqa: E402  (renderer on main when the set was prepared)


def describe(pdf, page_no):
    page = fitz.open(stream=pdf, filetype="pdf")[page_no - 1]
    h = page.rect.height
    out = []
    for b in page.get_text("dict")["blocks"]:
        y0, y1 = round(100 * b["bbox"][1] / h), round(100 * b["bbox"][3] / h)
        if b["type"] == 1:
            out.append({"kind": "image", "top%": y0, "bottom%": y1})
        else:
            t = " ".join(sp["text"] for ln in b["lines"] for sp in ln["spans"]).strip()
            out.append({"kind": "text", "top%": y0, "bottom%": y1, "text": t[:80]})
    draws = page.get_drawings()
    out.append({"kind": "vector_shapes", "count": len(draws),
                "rects": [[round(100 * d["rect"].y0 / h), round(100 * d["rect"].y1 / h)] for d in draws[:15]]})
    return out


def main(set_id, page_bates, out):
    it = s.q("""select i.document_id, i.bates_begin, i.pages from production_set_items i
                where i.production_set_id = $1 and i.bates_begin <= $2 and i.bates_end >= $2""", [set_id, page_bates])[0]
    page_no = int(page_bates[-6:]) - int(it["bates_begin"][-6:]) + 1
    d = s.q("""select production_id, family_id, email_from, email_to, email_cc, email_bcc, email_subject, date_sent,
               date_received, email_body_html, text_content from documents where id = $1""", [it["document_id"]])[0]
    att = [r["file_name"] for r in s.q("""select file_name from documents where production_id = $1 and family_id = $2
             and id <> $3 and file_name is not null order by bates_begin""",
            [int(d["production_id"]), d["family_id"], it["document_id"]])] if d["family_id"] else []
    doc = SimpleNamespace(**{k: (s.dt(v) if k.startswith("date") else v) for k, v in d.items()
                             if k not in ("production_id", "family_id")})
    html = d["email_body_html"] or ""
    imgs = re.findall(r"<img\b[^>]*>", html, re.I)
    rep = {"page_no_in_doc": page_no, "produced_pages": it["pages"],
           "img_tags": [re.sub(r'src\s*=\s*"[^"]{40,}"', 'src="…"', t)[:200] for t in imgs[:13]]}
    for name, mod in (("html", False), ("plain", True)):
        try:
            pdf, pages, _ = old._layout(old.email_html(doc, att, plain=mod))
            rep[name] = {"pages": pages, "missing_words": old._missing_words(
                " ".join(old._LABELS[f] + " " + (v or "") for f, v in old._header_values(doc, att).items()
                         if (v or "").strip() or f == "subject") + " " +
                (old._plain_body(doc) if mod else old._html_text(html)), pdf)}
            if pages >= page_no:
                rep[name]["page"] = describe(pdf, page_no)
        except Exception as e:
            rep[name] = {"error": str(e)[:200]}
    final = old.render_email_pages(doc, att)
    rep["renderer_chose_pages"] = final.page_count
    Path(out).write_text(json.dumps(rep))
    print("done")


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2], sys.argv[3])
