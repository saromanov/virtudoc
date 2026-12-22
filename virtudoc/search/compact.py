from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass

from ..coverage import IdentifierChecker, assess
from ..db import fts_normalize
from ..notes import build_notes_payload, note_payload
from ..tokens import estimate_tokens
from . import engine


@dataclass
class Passage:
    path: str
    heading: str
    revision: int
    ref: str
    text: str
    chunk_id: int


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")
_BOUNDARY_RE = re.compile(r"[.!?…](?=\s)")


def payload_tokens(payload: dict) -> int:
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    return estimate_tokens(raw)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _chunk_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def encode_ref(
    library_id: str,
    document_uid: str,
    revision: int,
    chunk_id: int,
    chunk_text: str,
) -> str:
    data = [
        library_id,
        document_uid,
        int(revision),
        int(chunk_id),
        _chunk_hash(chunk_text),
    ]
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "v1." + _b64encode(raw)


def decode_ref(ref: str) -> tuple[str, str, int, int, str] | None:
    if not isinstance(ref, str) or not ref.startswith("v1."):
        return None
    try:
        raw = _b64decode(ref[3:])
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, list) or len(data) != 5:
        return None
    library_id, document_uid, revision, chunk_id, digest = data
    if not isinstance(library_id, str) or not library_id:
        return None
    if not isinstance(document_uid, str):
        return None
    if isinstance(revision, bool) or not isinstance(revision, int):
        return None
    if isinstance(chunk_id, bool) or not isinstance(chunk_id, int):
        return None
    if not isinstance(digest, str) or not digest:
        return None
    return library_id, document_uid, revision, chunk_id, digest


def encode_continuation(offset: int) -> str:
    raw = json.dumps({"offset": int(offset)}, separators=(",", ":")).encode("utf-8")
    return "c1." + _b64encode(raw)


def decode_continuation(token: str) -> int | None:
    if not isinstance(token, str) or not token.startswith("c1."):
        return None
    try:
        raw = _b64decode(token[3:])
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or set(data) != {"offset"}:
        return None
    offset = data["offset"]
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return None
    return offset


def _open_fence(prefix: str) -> str | None:
    opening: str | None = None
    for line in prefix.splitlines(keepends=True):
        match = engine._FENCE_RE.match(line)
        if opening is None:
            if match:
                opening = match.group(1)
        elif engine._fence_closes(line, opening):
            opening = None
    return opening


def _render_cut(text: str, cut_chars: int) -> str:
    prefix = text[:cut_chars]
    marker = _open_fence(prefix)
    core = prefix.rstrip()
    if marker is not None:
        core = f"{core}\n{marker}" if core else marker
    if not core:
        return "…"
    return core + "…"


def truncate_passage_text(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    raw_budget = max_tokens - 1
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= raw_budget:
            lo = mid
        else:
            hi = mid - 1
    cut = lo
    while cut > 0:
        rendered = _render_cut(text, cut)
        if estimate_tokens(rendered) <= max_tokens:
            break
        cut -= 1
    rendered = _render_cut(text, cut)
    if estimate_tokens(rendered) > max_tokens:
        return ""
    prefix = text[:cut]
    window_start = max(0, len(prefix) - 240)
    segment = prefix[window_start:]
    boundary = None
    for match in _BOUNDARY_RE.finditer(segment):
        boundary = window_start + match.end()
    newline = prefix.rfind("\n")
    if newline > window_start and (boundary is None or newline > boundary):
        boundary = newline
    if boundary is not None and 0 < boundary < cut:
        snapped = _render_cut(text, boundary)
        if snapped and estimate_tokens(snapped) <= max_tokens:
            rendered = snapped
    return rendered


def _norm(text: str) -> str:
    return " ".join(fts_normalize(text.lower()).split())


def _split_units(text: str) -> list[tuple[str, str]]:
    units: list[tuple[str, str]] = []
    cursor = 0

    def add_prose(chunk: str) -> None:
        for paragraph in _PARAGRAPH_SPLIT_RE.split(chunk):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            for sentence in _SENTENCE_SPLIT_RE.split(paragraph):
                sentence = sentence.strip()
                if sentence:
                    units.append(("prose", sentence))

    for start, end in engine._fenced_ranges(text):
        if start > cursor:
            add_prose(text[cursor:start])
        code = text[start:end].strip("\n")
        if code.strip():
            units.append(("code", code))
        cursor = max(cursor, end)
    if cursor < len(text):
        add_prose(text[cursor:])
    return units


def _query_forms(tokens: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    forms: list[tuple[str, tuple[str, ...]]] = []
    for token in tokens:
        parts = [token]
        stem = engine._stem(token)
        if stem and stem not in parts:
            parts.append(stem)
        alternative = engine._stem_alternative(token)
        if alternative and alternative not in parts:
            parts.append(alternative)
        forms.append((token, tuple(parts)))
    return forms


def _matched_tokens(normalized_text: str, forms) -> set[str]:
    matched: set[str] = set()
    for token, parts in forms:
        if any(part and part in normalized_text for part in parts):
            matched.add(token)
    return matched


def collect_passages(
    conn: sqlite3.Connection,
    library_id: str,
    query: str,
    *,
    language: str | None = None,
    section: str | None = None,
    max_candidates: int = 50,
    passage_tokens: int = 160,
) -> tuple[list[Passage], int]:
    result = engine.search(
        conn,
        query,
        library_id=library_id,
        token_budget=10**9,
        max_results=max_candidates,
        page=1,
        language=language,
        section=section,
        window_tokens=0,
    )
    tokens = engine.tokenize(query)
    forms = _query_forms(tokens)
    passages: list[Passage] = []
    if not forms:
        return passages, result.total_matches
    emitted_units: set[str] = set()
    emitted_passages: list[str] = []
    for snippet in result.snippets:
        if snippet.chunk_id is None:
            continue
        units = _split_units(snippet.text)
        candidates: dict[int, tuple[str, str, set[str]]] = {}
        local_seen: set[str] = set()
        for index, (kind, unit_text) in enumerate(units):
            normalized = _norm(unit_text)
            if not normalized or normalized in local_seen:
                continue
            local_seen.add(normalized)
            if normalized in emitted_units:
                continue
            if any(normalized in emitted for emitted in emitted_passages):
                continue
            matched = _matched_tokens(normalized, forms)
            if not matched:
                continue
            candidates[index] = (kind, unit_text, matched)
        topic_only = False
        if not candidates:
            topic_text = _norm(f"{snippet.heading_path or ''} {snippet.source}")
            if not _matched_tokens(topic_text, forms):
                continue
            fallback: tuple[int, str, str] | None = None
            for wanted in ("prose", "code"):
                for index, (unit_kind, unit_text) in enumerate(units):
                    if unit_kind != wanted:
                        continue
                    normalized = _norm(unit_text)
                    if not normalized or normalized in emitted_units:
                        continue
                    if any(normalized in emitted for emitted in emitted_passages):
                        continue
                    fallback = (index, unit_kind, unit_text)
                    break
                if fallback is not None:
                    break
            if fallback is None:
                continue
            best_index, kind, unit_text = fallback
            matched = set()
            chosen: list[tuple[int, str, str, set[str]]] = [(best_index, kind, unit_text, matched)]
            topic_only = True
        else:
            best_index = max(
                candidates,
                key=lambda index: (
                    len(candidates[index][2]),
                    1 if candidates[index][0] == "code" else 0,
                    -index,
                ),
            )
            kind, unit_text, matched = candidates[best_index]
            chosen = [(best_index, kind, unit_text, matched)]
        if not topic_only and kind == "prose":
            neighbors: list[tuple[int, int, str, set[str], str]] = []
            for neighbor_index in (best_index - 1, best_index + 1):
                item = candidates.get(neighbor_index)
                if item is None or item[0] != "prose":
                    continue
                _, neighbor_text, neighbor_matched = item
                extra = len(neighbor_matched - matched)
                if extra <= 0:
                    continue
                if neighbor_index < best_index:
                    combined = f"{neighbor_text} {unit_text}"
                else:
                    combined = f"{unit_text} {neighbor_text}"
                if estimate_tokens(combined) > passage_tokens:
                    continue
                neighbors.append((extra, neighbor_index, neighbor_text, neighbor_matched, combined))
            if neighbors:
                neighbors.sort(key=lambda item: (-item[0], item[1]))
                _, neighbor_index, neighbor_text, neighbor_matched, _ = neighbors[0]
                if neighbor_index < best_index:
                    chosen.insert(0, (neighbor_index, "prose", neighbor_text, neighbor_matched))
                else:
                    chosen.append((neighbor_index, "prose", neighbor_text, neighbor_matched))
        if kind == "code":
            text = unit_text
        else:
            text = " ".join(item[2] for item in chosen)
        normalized_text = _norm(text)
        if any(
            normalized_text == emitted or normalized_text in emitted for emitted in emitted_passages
        ):
            continue
        emitted_passages.append(normalized_text)
        for item in chosen:
            emitted_units.add(_norm(item[2]))
        ref = encode_ref(
            library_id,
            snippet.document_uid,
            snippet.revision,
            snippet.chunk_id,
            snippet.text,
        )
        passages.append(
            Passage(
                path=snippet.source,
                heading=snippet.heading_path or "",
                revision=int(snippet.revision),
                ref=ref,
                text=text,
                chunk_id=int(snippet.chunk_id),
            )
        )
    return passages, result.total_matches


def minimal_error(min_tokens: int) -> dict:
    return {
        "error": "budget_too_small",
        "min_tokens": int(min_tokens),
        "message": "token budget is too small for a compact response",
    }


def _error_or_minimal(payload: dict, budget: int) -> dict:
    tokens = payload_tokens(payload)
    if tokens > budget:
        return minimal_error(tokens)
    return payload


def _seal(base: dict) -> tuple[dict, int]:
    estimate = 0
    for _ in range(20):
        payload = dict(base)
        payload["estimated_tokens"] = estimate
        tokens = payload_tokens(payload)
        if tokens == estimate:
            return payload, tokens
        estimate = tokens
    payload = dict(base)
    payload["estimated_tokens"] = estimate
    return payload, payload_tokens(payload)


def _passage_dict(
    *,
    path: str,
    heading: str,
    revision: int,
    ref: str,
    text: str,
    truncated: bool = False,
) -> dict:
    passage = {
        "path": path,
        "heading": heading,
        "revision": int(revision),
        "ref": ref,
        "text": text,
    }
    if truncated:
        passage["truncated"] = True
    return passage


def _read_base(
    *,
    library_id: str,
    documentation_version: str | None,
    ref: str,
    path: str,
    heading: str,
    revision: int,
    text: str,
    truncated: bool,
) -> dict:
    payload = {
        "library_id": library_id,
        "documentation_version": documentation_version,
        "mode": "compact",
        "ref": ref,
        "passage": _passage_dict(
            path=path,
            heading=heading,
            revision=revision,
            ref=ref,
            text=text,
            truncated=truncated,
        ),
    }
    if truncated:
        payload["truncated"] = True
    return payload


def read_reference(
    conn: sqlite3.Connection,
    ref: str,
    *,
    library_id: str | None = None,
    budget: int,
    config=None,
) -> dict:
    decoded = decode_ref(ref)
    if decoded is None:
        return _error_or_minimal(
            {"error": "invalid_reference", "message": "malformed passage reference"}, budget
        )
    decoded_library, decoded_uid, decoded_revision, decoded_chunk, decoded_hash = decoded
    stale = {
        "error": "stale_reference",
        "stale_reference": True,
        "library_id": decoded_library,
        "message": (
            "passage reference is stale: the document changed or was deleted; "
            "run a new compact search"
        ),
    }
    row = conn.execute(
        """
        SELECT c.id, c.text, c.heading_path, c.library_id,
               d.rel_path, d.uid, d.revision, l.version
        FROM chunks c
        JOIN documents d ON d.id = c.document_id
        JOIN libraries l ON l.id = c.library_id
        WHERE c.id = ?
        """,
        (decoded_chunk,),
    ).fetchone()
    if row is None:
        return _error_or_minimal(stale, budget)
    if row["library_id"] != decoded_library:
        return _error_or_minimal(stale, budget)
    if (row["uid"] or "") != decoded_uid:
        return _error_or_minimal(stale, budget)
    if int(row["revision"] or 1) != decoded_revision:
        return _error_or_minimal(stale, budget)
    if int(row["id"]) != decoded_chunk:
        return _error_or_minimal(stale, budget)
    if _chunk_hash(row["text"]) != decoded_hash:
        return _error_or_minimal(stale, budget)
    if library_id is not None and (
        library_id != row["library_id"] or library_id != decoded_library
    ):
        return _error_or_minimal(stale, budget)
    version = row["version"]
    rel_path = row["rel_path"]
    heading = row["heading_path"] or ""
    revision = int(row["revision"] or 1)
    full_text = row["text"]
    base = _read_base(
        library_id=decoded_library,
        documentation_version=version,
        ref=ref,
        path=rel_path,
        heading=heading,
        revision=revision,
        text=full_text,
        truncated=False,
    )
    sealed, tokens = _seal(base)
    if tokens <= budget:
        return sealed
    full_tokens = estimate_tokens(full_text)
    best: dict | None = None
    if full_tokens >= 2:
        lo, hi = 1, full_tokens - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            trimmed_text = truncate_passage_text(full_text, mid)
            if trimmed_text:
                candidate = _read_base(
                    library_id=decoded_library,
                    documentation_version=version,
                    ref=ref,
                    path=rel_path,
                    heading=heading,
                    revision=revision,
                    text=trimmed_text,
                    truncated=True,
                )
                sealed_mid, tokens_mid = _seal(candidate)
                if tokens_mid <= budget:
                    best = sealed_mid
                    lo = mid + 1
                    continue
            hi = mid - 1
    if best is not None:
        return best
    minimal_text = truncate_passage_text(full_text, 1)
    minimal = _read_base(
        library_id=decoded_library,
        documentation_version=version,
        ref=ref,
        path=rel_path,
        heading=heading,
        revision=revision,
        text=minimal_text,
        truncated=minimal_text != full_text,
    )
    _, min_tokens = _seal(minimal)
    return minimal_error(min_tokens)


def _compact_base(
    *,
    extra: dict | None,
    include_extra: bool,
    library_id: str,
    documentation_version: str | None,
    query: str,
    coverage: str,
    missing: list[str],
    notes_list: list[dict],
    notes_warning: str | None,
    include_notes: bool,
    message: str | None,
    include_message: bool,
    passages: list[dict],
    truncated: bool,
    continuation: str | None,
) -> dict:
    payload: dict = {}
    if include_extra and extra:
        for key, value in extra.items():
            if value:
                payload[key] = value
    payload["library_id"] = library_id
    payload["documentation_version"] = documentation_version
    payload["mode"] = "compact"
    payload["query"] = query
    payload["coverage"] = coverage
    if missing:
        payload["missing_identifiers"] = list(missing)
    if include_notes:
        if notes_list:
            payload["notes"] = notes_list
        if notes_warning:
            payload["notes_warning"] = notes_warning
    if include_message and message:
        payload["message"] = message
    payload["passages"] = passages
    if truncated:
        payload["truncated"] = True
    if continuation:
        payload["continuation"] = continuation
    return payload


def build_compact_search(
    conn: sqlite3.Connection,
    *,
    config,
    library_id: str,
    query: str,
    budget: int,
    language: str | None = None,
    section: str | None = None,
    continuation: str | None = None,
    extra: dict | None = None,
) -> dict:
    offset = 0
    if continuation is not None:
        decoded_offset = decode_continuation(continuation)
        if decoded_offset is None:
            return _error_or_minimal(
                {"error": "invalid_continuation", "message": "malformed continuation token"},
                budget,
            )
        offset = decoded_offset
    passages, total_matches = collect_passages(
        conn,
        library_id,
        query,
        language=language,
        section=section,
        max_candidates=config.get_int("compact.max_candidates"),
        passage_tokens=config.get_int("compact.passage_tokens"),
    )
    library_row = conn.execute(
        "SELECT version FROM libraries WHERE id = ?", (library_id,)
    ).fetchone()
    documentation_version = library_row["version"] if library_row is not None else None
    checker = IdentifierChecker(conn, library_id)
    limit = config.get_int("coverage.max_identifiers")
    texts = [passage.text for passage in passages]
    coverage = assess(
        conn,
        library_id,
        query,
        texts,
        total_matches=total_matches,
        limit=limit,
        checker=checker,
    )
    notes_budget = min(config.get_int("notes.max_tokens"), max(0, budget // 4))
    pinned_budget = min(config.get_int("notes.pinned_max_tokens"), max(0, budget // 5))
    notes = build_notes_payload(
        conn,
        library_id,
        query,
        coverage=coverage,
        limit=limit,
        budget=notes_budget,
        pinned_budget=pinned_budget,
        checker=checker,
    )
    notes_list = [note_payload(note) for note in notes.notes]
    notes_warning = notes.warning
    missing = list(coverage.missing)
    sliced = passages[offset:] if offset < len(passages) else []
    message = (
        "no matching passages; rephrase the query or use mode='outline'"
        if offset == 0 and not passages
        else None
    )
    include_notes = bool(notes_list or notes_warning)
    include_extra = bool(extra)
    include_message = bool(message)

    def make(
        accepted: list[dict],
        truncated: bool,
        continuation_token: str | None,
        *,
        notes_flag: bool | None = None,
        extra_flag: bool | None = None,
        message_flag: bool | None = None,
    ) -> dict:
        return _compact_base(
            extra=extra,
            include_extra=include_extra if extra_flag is None else extra_flag,
            library_id=library_id,
            documentation_version=documentation_version,
            query=query,
            coverage=coverage.level,
            missing=missing,
            notes_list=notes_list,
            notes_warning=notes_warning,
            include_notes=include_notes if notes_flag is None else notes_flag,
            message=message,
            include_message=include_message if message_flag is None else message_flag,
            passages=accepted,
            truncated=truncated,
            continuation=continuation_token,
        )

    def min_tokens() -> int:
        first = sliced[0] if sliced else None
        if first is None:
            base = make(
                [],
                False,
                None,
                notes_flag=False,
                extra_flag=False,
                message_flag=False,
            )
            _, tokens = _seal(base)
            return tokens
        trimmed_text = truncate_passage_text(first.text, 1)
        trimmed = trimmed_text != first.text
        entry = _passage_dict(
            path=first.path,
            heading=first.heading,
            revision=first.revision,
            ref=first.ref,
            text=trimmed_text,
            truncated=trimmed,
        )
        remaining = offset + 1 < len(passages)
        continuation_token = encode_continuation(offset + 1) if remaining else None
        base = make(
            [entry],
            bool(trimmed or remaining),
            continuation_token,
            notes_flag=False,
            extra_flag=False,
            message_flag=False,
        )
        _, tokens = _seal(base)
        return tokens

    while True:
        base = make([], False, None)
        sealed, tokens = _seal(base)
        if tokens <= budget:
            break
        if include_notes:
            include_notes = False
            continue
        if include_extra:
            include_extra = False
            continue
        if include_message:
            include_message = False
            continue
        return minimal_error(min_tokens())

    accepted: list[dict] = []
    any_trimmed = False

    def attempt(passage: Passage) -> tuple[str, dict | None]:
        next_offset = offset + len(accepted) + 1
        remaining_after = next_offset < len(passages)
        continuation_candidate = encode_continuation(next_offset) if remaining_after else None
        candidate_truncated = any_trimmed or remaining_after
        entry = _passage_dict(
            path=passage.path,
            heading=passage.heading,
            revision=passage.revision,
            ref=passage.ref,
            text=passage.text,
        )
        base = make([*accepted, entry], candidate_truncated, continuation_candidate)
        _, tokens = _seal(base)
        if tokens <= budget:
            return "full", entry
        if include_notes or include_extra or include_message:
            return "retry", None
        full_tokens = estimate_tokens(passage.text)
        if full_tokens >= 2:
            lo, hi = 1, full_tokens - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                trimmed_text = truncate_passage_text(passage.text, mid)
                if trimmed_text and trimmed_text != passage.text:
                    trimmed_entry = _passage_dict(
                        path=passage.path,
                        heading=passage.heading,
                        revision=passage.revision,
                        ref=passage.ref,
                        text=trimmed_text,
                        truncated=True,
                    )
                    trimmed_base = make([*accepted, trimmed_entry], True, continuation_candidate)
                    _, trimmed_tokens = _seal(trimmed_base)
                    if trimmed_tokens <= budget:
                        entry = trimmed_entry
                        lo = mid + 1
                        continue
                hi = mid - 1
            if entry.get("truncated") and entry is not None and entry.get("text") != passage.text:
                return "trimmed", entry
        return "fail", None

    failed = False
    for passage in sliced:
        while True:
            outcome, entry = attempt(passage)
            if outcome == "full":
                accepted.append(entry)
                break
            if outcome == "trimmed":
                accepted.append(entry)
                any_trimmed = True
                break
            if outcome == "retry":
                if include_notes:
                    include_notes = False
                    continue
                if include_extra:
                    include_extra = False
                    continue
                if include_message:
                    include_message = False
                    continue
                outcome = "fail"
            break
        if outcome == "fail":
            failed = True
            break

    if sliced and not accepted:
        return minimal_error(min_tokens())
    if failed:
        next_offset = offset + len(accepted) + 1
    else:
        next_offset = offset + len(accepted)
    remaining = next_offset < len(passages)
    final_truncated = any_trimmed or remaining or failed
    final_continuation = encode_continuation(next_offset) if remaining else None
    final_base = make(accepted, final_truncated, final_continuation)
    sealed, tokens = _seal(final_base)
    if tokens > budget:
        return minimal_error(min_tokens())
    return sealed
