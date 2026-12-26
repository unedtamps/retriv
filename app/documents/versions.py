"""Document version grouping, suggestion detection and workspace version signals.

The implementation lives in focused sibling modules:

- :mod:`app.documents.version_types` -- dataclasses shared by all of them
- :mod:`app.documents.version_scoring` -- normalization and candidate scoring
- :mod:`app.documents.version_detection` -- suggestion detection for one document
- :mod:`app.documents.version_queries` -- read-only loaders
- :mod:`app.documents.version_mutations` -- group and suggestion writes

This module re-exports every name callers and tests import from it.
"""

from app.documents.version_detection import detect_version_suggestions_for_document
from app.documents.version_mutations import (
    _mark_group_suggestions_confirmed,
    _normalize_group_ranks,
    cleanup_document_versions_on_unlink,
    confirm_suggestion,
    dismiss_suggestion,
    link_document_versions,
    recompute_group_temporal_validity,
    refresh_document_version_validity,
    unlink_document_version,
    update_version_group,
)
from app.documents.version_queries import (
    _require_live_workspace_document,
    _suggestion_doc_summary,
    list_workspace_suggestions,
    load_document_version_detail,
    load_document_version_signals_for_workspace,
    load_pending_suggestion_counts,
    load_workspace_version_signals,
)
from app.documents.version_scoring import (
    _FILENAME_NOISE_RE,
    _MAX_SUGGESTIONS_PER_DOC,
    _MONTH_MAP,
    _PERIODIC_CATEGORIES,
    _STOPWORDS,
    _SUGGESTION_THRESHOLD,
    VERSION_RELATION_TYPES,
    _about_different_subjects,
    _classify_relation_kind,
    _entity_set,
    _normalize_identifier,
    _ordered_pair,
    _parse_period_key,
    _parse_version_key,
    _pick_newer_document,
    _score_candidate_pair,
    _stripped_filename_stem,
    _title_tokens,
    document_chronology_key,
)
from app.documents.version_temporal import (
    normalize_effective_date,
    parse_as_of_date,
    parse_effective_date,
    resolve_member_valid_from,
    temporal_status_at,
)
from app.documents.version_types import (
    DocumentVersionSignal,
    VersionGroupDetail,
    VersionMemberInfo,
    VersionSuggestionDetail,
    VersionSuggestionDocSummary,
    _CandidateDoc,
    _PairRelationSignal,
)

__all__ = [
    "DocumentVersionSignal",
    "VERSION_RELATION_TYPES",
    "VersionGroupDetail",
    "VersionMemberInfo",
    "VersionSuggestionDetail",
    "VersionSuggestionDocSummary",
    "_CandidateDoc",
    "_FILENAME_NOISE_RE",
    "_MAX_SUGGESTIONS_PER_DOC",
    "_MONTH_MAP",
    "_PERIODIC_CATEGORIES",
    "_PairRelationSignal",
    "_STOPWORDS",
    "_SUGGESTION_THRESHOLD",
    "_about_different_subjects",
    "_classify_relation_kind",
    "_entity_set",
    "_mark_group_suggestions_confirmed",
    "_normalize_group_ranks",
    "_normalize_identifier",
    "_ordered_pair",
    "_parse_period_key",
    "_parse_version_key",
    "_pick_newer_document",
    "_require_live_workspace_document",
    "_score_candidate_pair",
    "_stripped_filename_stem",
    "_suggestion_doc_summary",
    "_title_tokens",
    "cleanup_document_versions_on_unlink",
    "confirm_suggestion",
    "detect_version_suggestions_for_document",
    "dismiss_suggestion",
    "document_chronology_key",
    "link_document_versions",
    "list_workspace_suggestions",
    "load_document_version_detail",
    "load_document_version_signals_for_workspace",
    "load_pending_suggestion_counts",
    "load_workspace_version_signals",
    "normalize_effective_date",
    "parse_as_of_date",
    "parse_effective_date",
    "recompute_group_temporal_validity",
    "refresh_document_version_validity",
    "resolve_member_valid_from",
    "temporal_status_at",
    "unlink_document_version",
    "update_version_group",
]
