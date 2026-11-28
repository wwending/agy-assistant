"""Deduplicate overnight_failures.json, retry archiving with updated scraper, and enrich rescued articles."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings
from app.storage import ArticleStorage, canonicalize_url
from scripts.overnight_import import run_overnight_import


def main() -> None:
    os.chdir(ROOT_DIR)
    settings = get_settings()
    storage = ArticleStorage(settings.data_dir)
    storage.init_db()

    failures_path = settings.data_dir / "overnight_failures.json"
    if not failures_path.is_file():
        print("No overnight_failures.json found.")
        return

    raw_failures = json.loads(failures_path.read_text(encoding="utf-8"))
    seen: set[str] = set()
    to_retry: list[dict] = []
    for item in raw_failures:
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        canon = canonicalize_url(url)
        if canon in seen:
            continue
        seen.add(canon)
        if storage.get_article_by_url(canon) is not None:
            continue
        to_retry.append(
            {
                "title": item.get("title", ""),
                "url": url,
                "official_account": item.get("official_account", ""),
                "sent_at": item.get("sent_at", ""),
                "note": "",
            }
        )

    retry_batch_path = settings.data_dir / "import_batches" / "retry_failures_batch.json"
    retry_batch_path.parent.mkdir(parents=True, exist_ok=True)
    retry_batch_path.write_text(
        json.dumps(to_retry, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # Archive old failures file before retrying so new failures reflect accurate post-fix reasons
    backup_path = settings.data_dir / "overnight_failures.prev.json"
    failures_path.replace(backup_path)
    print(
        f"Prepared {len(to_retry)} unique unarchived articles for retry -> {retry_batch_path}",
        flush=True,
    )

    if not to_retry:
        return

    asyncio.run(
        run_overnight_import(
            retry_batch_path,
            archive_delay_min=3.0,
            archive_delay_max=4.5,
            enrich_delay=4.0,
            enrich_limit=0,
            quota_wait_minutes=125,
            max_quota_waits=6,
        )
    )


if __name__ == "__main__":
    main()
