"""Default to verified extraction only. No downloads in any mode."""

import argparse

from app.retrieval.corpus import SOURCES, extract
from app.retrieval.embedding import local_encoder


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--validate", action="store_true")
    modes.add_argument("--encode", action="store_true", help="Also check local CPU embeddings without writes")
    modes.add_argument("--apply", action="store_true", help="Insert into the local migrated development database")
    args = parser.parse_args()
    ready = []
    failed = 0
    for source in SOURCES:
        if not source.enabled:
            print("disabled", source.source_id)
            continue
        try:
            sections = extract(source)
        except Exception as error:
            failed += 1
            print("failed", source.source_id, type(error).__name__,
                  str(error) if type(error) is ValueError else "Check approved file and extraction")
            continue
        ready.append((source, sections))
        print("enabled", source.source_id, source.sha256, len(sections), "sections")
        for item in sections:
            print(source.authority, source.source_id, source.version, item.locator)
    print(f"enabled={len(ready)} disabled={len(SOURCES)-len(ready)-failed} failed={failed}")
    if failed or not ready:
        return 1
    if args.apply or args.encode:
        import os
        os.environ["HF_HUB_OFFLINE"] = "1"
        from app.retrieval.storage import prepare, store
        from migrations.database import MIGRATOR, guarded_connection

        try:
            encoder = local_encoder()
            documents = [prepare(source, sections, encoder) for source, sections in ready]
            for doc in documents:
                print(doc.metadata["id"], len(doc.chunks), "chunks")
            if args.apply:
                with guarded_connection(MIGRATOR, test=False) as db:
                    inserted = store(db, documents, test=False)
                    db.commit()
                print("Added versions:", inserted)
        except Exception as error:
            print("Ingestion failed:", type(error).__name__, "Check pinned local artifacts and schema.")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
