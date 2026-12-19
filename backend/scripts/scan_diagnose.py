"""One-off, read-only diagnostics behind scan_invisible_email_pages.py.
Output is encrypted by the workflow (public repository); prints nothing.

1. For each flagged email: the words judged invisible, with their contrast,
   size and colours, so false positives can be told from real hidden text.
2. The document that produced page LOOKON001002, and why that page looks empty.
"""
import json, os, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np  # noqa: E402
import fitz  # noqa: E402
import scan_invisible_email_pages as s  # noqa: E402  (shares q(), dt(), ep)

ep = s.ep


def word_report(pdf):
    out = []
    scale = ep._CONTRAST_DPI / 72
    for pno, page in enumerate(fitz.open(stream=pdf, filetype="pdf"), start=1):
        words = page.get_text("words")
        if not words:
            continue
        pix = page.get_pixmap(dpi=ep._CONTRAST_DPI, colorspace=fitz.csGRAY, alpha=False)
        g = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, :pix.width]
        for x0, y0, x1, y1, w, *_ in words:
            if not re.search(r"\w", w):
                continue
            b = g[max(0, int(y0 * scale)):int(y1 * scale) + 1, max(0, int(x0 * scale)):int(x1 * scale) + 1]
            if b.size and int(b.max()) - int(b.min()) < ep.MIN_WORD_CONTRAST:
                out.append({"page": pno, "word": w[:60], "min": int(b.min()), "max": int(b.max()),
                            "h_pt": round(y1 - y0, 1), "w_pt": round(x1 - x0, 1), "y_pt": round(y0)})
    return out


def load_doc(doc_id):
    d = s.q("""select id, production_id, family_id, file_type, imaged_from, bates_begin, email_from, email_to,
               email_cc, email_bcc, email_subject, date_sent, date_received, email_body_html, text_content,
               native_path, jsonb_array_length(image_paths) pages
               from documents where id = $1""", [doc_id])[0]
    return d


def as_ns(d):
    from types import SimpleNamespace
    return SimpleNamespace(email_from=d["email_from"], email_to=d["email_to"], email_cc=d["email_cc"],
                           email_bcc=d["email_bcc"], email_subject=d["email_subject"], date_sent=s.dt(d["date_sent"]),
                           date_received=s.dt(d["date_received"]), email_body_html=d["email_body_html"],
                           text_content=d["text_content"])


def main(set_id, flagged_ids, page_bates, out):
    report = {"flagged": [], "page": None}
    for did in flagged_ids:
        d = load_doc(did)
        pdf, _, _ = ep._layout(ep.email_html(as_ns(d), [], plain=False))
        report["flagged"].append({"control": d["bates_begin"], "invisible": word_report(pdf)[:12]})
    item = s.q("""select i.document_id, i.bates_begin, i.bates_end, i.disposition, i.pages from production_set_items i
                  where i.production_set_id = $1 and i.bates_begin <= $2 and i.bates_end >= $2""", [set_id, page_bates])
    if item:
        it = item[0]
        d = load_doc(it["document_id"])
        html = d["email_body_html"] or ""
        info = {"produced": [it["bates_begin"], it["bates_end"]], "disposition": it["disposition"],
                "item_pages": it["pages"], "control": d["bates_begin"], "file_type": d["file_type"],
                "imaged_from": d["imaged_from"], "doc_pages": d["pages"], "has_html": bool(html),
                "html_len": len(html), "img_tags": len(re.findall(r"<img\b", html, re.I)),
                "img_remote": len(re.findall(r"<img\b[^>]*\bsrc\s*=\s*[\"']?https?:", html, re.I)),
                "img_cid": len(re.findall(r"<img\b[^>]*\bsrc\s*=\s*[\"']?cid:", html, re.I)),
                "text_len": len(d["text_content"] or ""), "native_ext": os.path.splitext(d["native_path"] or "")[1]}
        if html:
            pdf, pages, _ = ep._layout(ep.email_html(as_ns(d), [], plain=False))
            info["html_layout_pages"] = pages
            info["page_text"] = [p.get_text()[:400] for p in fitz.open(stream=pdf, filetype="pdf")][:4]
            info["invisible"] = word_report(pdf)[:12]
        info["text_head"] = (d["text_content"] or "")[:600]
        report["page"] = info
    Path(out).write_text(json.dumps(report))
    print("done")


if __name__ == "__main__":
    main(int(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()), sys.argv[3], sys.argv[4])
