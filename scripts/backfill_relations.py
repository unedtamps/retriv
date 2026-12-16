"""Idempotently backfill workspace_entities, document_entities, and document_relations.

Usage:
    uv run python scripts/backfill_relations.py --workspace-id <uuid>
    uv run python scripts/backfill_relations.py --all [--re-enrich]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from uuid import UUID

from sqlalchemy import select

from app.db.models import Workspace
from app.db.session import session_factory
from app.documents.relations import backfill_workspace_relations


async def _run(workspace_ids: list[UUID], *, re_enrich: bool) -> None:
    async with session_factory() as session:
        targets = workspace_ids
        if not targets:
            targets = list(
                (await session.scalars(select(Workspace.id).order_by(Workspace.created_at))).all()
            )
        for ws_id in targets:
            stats = await backfill_workspace_relations(
                session, workspace_id=ws_id, re_enrich=re_enrich
            )
            print(
                f"workspace={stats.workspace_id} docs={stats.documents_processed} "
                f"entity_links={stats.entities_linked} relations={stats.relations_created}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill entity and cross-document relations.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--workspace-id", type=UUID, help="Single workspace UUID to backfill.")
    group.add_argument("--all", action="store_true", help="Backfill every workspace.")
    parser.add_argument(
        "--re-enrich",
        action="store_true",
        help="Re-run document intelligence enrichment before syncing relations.",
    )
    args = parser.parse_args()
    targets = [args.workspace_id] if args.workspace_id is not None else []
    asyncio.run(_run(targets, re_enrich=args.re_enrich))
    return 0


if __name__ == "__main__":
    sys.exit(main())
