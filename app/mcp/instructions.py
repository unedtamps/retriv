"""The instructions the MCP server hands to every client."""


def instructions(*, row_queries: bool) -> str:
    lead = (
        "This server answers questions about the documents in a workspace. "
        "It authenticates with an API key in the Authorization header; the "
        "key also decides which workspaces are visible, so a workspace_id "
        "argument can only narrow that set -- every read tool accepts one and "
        "omits it to search the whole scope.\n\n"
        "Route by the shape of the question. An exact string -- an identifier, "
        "an invoice or article number, a name -- or a keyword string whose words "
        "may not be contiguous goes to search_text, because an embedding returns "
        "near matches instead. A topic or a concept goes to search_context. "
        "Either way each source carries the ordinal to read on from, and "
        "get_document_outline names the ordinal a section starts at.\n\n"
        "Call find_documents when a question names a file, company/entity, "
        "document type, or period and you need its document_id and whether it "
        "is ready to search; omit the pattern to see everything you may read. "
        "Confirmed version signals (latest, superseded, periodic series) appear "
        "on find_documents, describe_document, and retrieved sources. "
        "search_context and search_text exclude superseded versions by default "
        "so answers come from the latest confirmed revision; pass "
        "include_superseded=true when asked about older versions or version "
        "comparisons. For a point-in-time question -- what was current or true "
        "on a given day -- pass as_of=YYYY-MM-DD to search_context, search_text, "
        "find_documents, or describe_document. Then use search_context for narrative "
        "documents. Pass the document_id find_documents returned to keep the "
        "search inside that one file; omit it to search every document in "
        "scope. It finds passages by meaning and returns each source's "
        "ordinal. When a source is marked kind=heading it is a title rather "
        "than text, and the wording it points at is further into the document: "
        "call read_document with that document_id and start_ordinal to read on "
        "from there. Use read_document from ordinal 0 to read a document "
        "straight through. For CSV, XLSX or JSON data files, call "
        "list_queryable_files as well: it gives the table and column names a "
        "query has to name."
    )
    extra = (
        "\n\nlist_workspaces names the workspaces this key can read. "
        "get_document_outline lists a "
        "document's sections with the ordinal each starts at, so a long "
        "document is entered at the right place instead of read from the top. "
        "describe_document reports extracted metadata (title, type, entities, "
        "period, summary), confirmed version siblings, and extraction health "
        "(pages, chunks, images, rows) -- which is how a document that is "
        "silent is told apart from one that was never extracted. "
        "find_related_documents traverses workspace-scoped canonical entities "
        "and cross-document relations (AMENDS, REFERENCES, SUPERSEDES, "
        "EXHIBITS_OF, RENEWS) up to 2 hops and returns exact document_ids and "
        "directed paths; hydrate those exact document_ids with read_document "
        "or search_context, and treat status=no_qualifying_evidence as a "
        "verified 0-path result. "
        "create_visual renders a bar, horizontal_bar, stacked_bar, line, area, "
        "pie, donut, scatter chart, KPI card grid, or formatted table as a "
        "high-DPI PNG image from numbers retrieved from the workspace documents."
    )
    tail = (
        "\n\nWhen you need a document's original file rather than a passage "
        "from it, call get_document_link. It returns two addresses: `link`, a "
        "signed URL at the file store that works for a few minutes with no "
        "header, and `url`, this API's own route, which needs the same "
        "Authorization header you use here. Offer `link` to the person who "
        "asked, and do not paste it where others will keep it: it cannot be "
        "revoked before it expires. You cannot upload, delete or inspect a "
        "document through this server; those are performed in the Retriv "
        "dashboard."
    )
    if not row_queries:
        return lead + extra + tail
    return (
        (
            lead + " Pass that document_id to query_rows, run one query per file:"
            " the cells are text inside the JSONB column `data`, so cast before"
            " comparing and guard the empty cell, `nullif(data->>'Amount','')::numeric`."
        )
        + extra
        + tail
    )
