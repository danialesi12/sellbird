"""python -m mailer [--host 127.0.0.1] [--port 8025] [--import file.csv[.gz]]"""
import argparse
import gzip
import logging

import uvicorn

from .app import create_app
from .db import DB


def main() -> None:
    ap = argparse.ArgumentParser(prog="mailer")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8025)
    ap.add_argument("--db", default=None, help="percorso del database SQLite")
    ap.add_argument("--import", dest="import_file", help="importa un CSV (anche .gz) e termina")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = DB(args.db) if args.db else DB()
    if args.import_file:
        raw = open(args.import_file, "rb").read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        res = db.import_csv(raw.decode("utf-8-sig", errors="replace"))
        print(f"Righe: {res['rows']}  nuovi: {res['created']}  aggiornati: {res['updated']}  "
              f"non validi: {res['invalid']}  campi creati: {len(res['created_fields'])}")
        for e in res["errors"]:
            print("  ", e)
        return
    print(f"Mailer su http://{args.host}:{args.port}")
    uvicorn.run(create_app(db), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
