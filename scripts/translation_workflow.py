#!/usr/bin/env python3
"""Prepare auditable translation batches and assemble Agent translations.

Python >=3.10, standard library only. No translation model or network call is
made here: an Agent translates protected_text and reviews semantic relations.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

VERSION = "1.0.0"
TOKEN_RE = re.compile(r"⟦[A-Z]\d{4,}⟧")
ANY_TOKEN_RE = re.compile(r"⟦[^⟦⟧]*⟧")
FORMULA_RE = re.compile(r"\$\$[\s\S]+?\$\$|(?<!\\)\$(?:\\.|[^$\n])+?(?<!\\)\$|\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\]")
CITATION_RE = re.compile(r"\[\s*\d+(?:\s*[-–,;]\s*\d+)*\s*\]|\((?:[^()\n]*?[A-Za-z][^()\n]*?[,;]\s*)(?:18|19|20)\d{2}[a-z]?(?:[^()\n]*)\)")
# A number is protected even if its unit is unknown. Common ASCII/SI units are
# bundled with the number, preventing both numeric and unit changes.
UNIT_ATOM = r"(?:mmol|µmol|μmol|nmol|pmol|mol|mmHg|MHz|kHz|GHz|Hz|MPa|kPa|Pa|bar|mM|µM|μM|nM|pM|fM|M|mL|ml|µL|μL|nL|L|kg|mg|µg|μg|ng|pg|g|nm|µm|μm|mm|cm|km|ms|µs|μs|ns|min|rpm|h|s|m|K|°\s*C|°\s*F|℃|℉|keV|MeV|eV|mV|V|mA|A|mW|kW|W|kJ|J|U|%|‰)(?:[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+|\^[-+−]?\d+)?"
UNIT_PATTERN = UNIT_ATOM + r"(?:\s*[/·]\s*" + UNIT_ATOM + r")*"
NUMBER_PATTERN = r"(?<![0-9.])[-+−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][-+−]?\d+)?"
MEASURE_RE = re.compile(NUMBER_PATTERN + r"(?:\s*" + UNIT_PATTERN + r"(?![A-Za-z0-9_]))?")
NUMERIC_RE = re.compile(NUMBER_PATTERN)


class InputError(ValueError):
    pass


def read_json(path: str | Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InputError(f"Cannot read JSON {path}: {exc}") from exc


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def issue(code: str, message: str, segment_id: str | None = None,
          severity: str = "error") -> dict:
    value = {"code": code, "severity": severity, "message": message}
    if segment_id is not None:
        value["segment_id"] = segment_id
    return value


def require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{name} must be a non-empty string")
    return value


def normalize_source(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise InputError("Source must be a JSON object")
    source = copy.deepcopy(raw)
    for name in ("source_id", "source_language", "target_language"):
        require_text(source.get(name), name)
    segments = source.get("segments")
    if not isinstance(segments, list) or not segments:
        raise InputError("Source segments must be a non-empty list")
    seen = set()
    for index, segment in enumerate(segments, 1):
        if not isinstance(segment, dict):
            raise InputError(f"Segment {index} must be an object")
        sid = segment.setdefault("id", f"S{index:04d}")
        require_text(sid, f"Segment {index} id")
        if sid in seen:
            raise InputError(f"Duplicate source segment id: {sid}")
        seen.add(sid)
        require_text(segment.get("text"), f"Segment {sid} text")
        if "⟦" in segment["text"] or "⟧" in segment["text"]:
            raise InputError(f"Segment {sid} contains reserved token brackets; escape or transcribe them first")
        segment.setdefault("kind", "paragraph")
        require_text(segment["kind"], f"Segment {sid} kind")
        if not isinstance(segment.get("locator", {}), dict):
            raise InputError(f"Segment {sid} locator must be an object")
        segment.setdefault("locator", {})
    for name in ("uncertainties", "changes"):
        source.setdefault(name, [])
        if not isinstance(source[name], list):
            raise InputError(f"Source {name} must be a list")
    return source


def normalize_glossary(raw: Any) -> list[dict]:
    if not isinstance(raw, dict) or not isinstance(raw.get("terms", []), list):
        raise InputError("Glossary must be an object containing a terms list")
    terms = copy.deepcopy(raw.get("terms", []))
    spellings: dict[str, tuple[str, bool]] = {}
    for index, term in enumerate(terms):
        if not isinstance(term, dict):
            raise InputError(f"Glossary term {index} must be an object")
        for field in ("source", "target"):
            require_text(term.get(field), f"Glossary term {index} {field}")
        if "⟦" in term["target"] or "⟧" in term["target"]:
            raise InputError("Glossary targets cannot contain reserved token brackets")
        term.setdefault("aliases", [])
        term.setdefault("case_sensitive", False)
        if not isinstance(term["case_sensitive"], bool):
            raise InputError("case_sensitive must be a boolean")
        if not isinstance(term["aliases"], list):
            raise InputError("Glossary aliases must be a list")
        for spelling in [term["source"], *term["aliases"]]:
            require_text(spelling, "Glossary spelling")
            key = spelling.casefold()
            previous = spellings.get(key)
            if previous and previous[0] != term["target"]:
                raise InputError(f"Ambiguous glossary spelling: {spelling}")
            spellings[key] = (term["target"], term["case_sensitive"])
    return terms


def spelling_regex(spelling: str, sensitive: bool) -> re.Pattern:
    # ASCII words need word boundaries; CJK spellings can occur without spaces.
    left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", spelling) else ""
    right = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_]$", spelling) else ""
    return re.compile(left + re.escape(spelling) + right, 0 if sensitive else re.IGNORECASE)


def protect_text(text: str, terms: list[dict], token_offset: int = 0) -> tuple[str, list[dict]]:
    # Priority: formula > citation > longest glossary match > numeric measure.
    # Do not run replacements inside previously protected regions.
    spans: list[dict] = []

    def available(start: int, end: int) -> bool:
        return all(end <= s["start"] or start >= s["end"] for s in spans)

    for kind, pattern in (("formula", FORMULA_RE), ("citation", CITATION_RE)):
        for match in pattern.finditer(text):
            if available(match.start(), match.end()):
                spans.append({"start": match.start(), "end": match.end(), "kind": kind,
                              "source": match.group(), "replacement": match.group()})
    candidates = []
    for term_index, term in enumerate(terms):
        for spelling in [term["source"], *term["aliases"]]:
            for match in spelling_regex(spelling, term["case_sensitive"]).finditer(text):
                candidates.append((match.start(), match.end(), term_index, match.group()))
    for start, end, term_index, original in sorted(candidates, key=lambda x: (-(x[1] - x[0]), x[0], x[2])):
        if available(start, end):
            term = terms[term_index]
            spans.append({"start": start, "end": end, "kind": "term", "source": original,
                          "replacement": term["target"], "glossary_source": term["source"]})
    for match in MEASURE_RE.finditer(text):
        if available(match.start(), match.end()):
            spans.append({"start": match.start(), "end": match.end(), "kind": "number_or_measure",
                          "source": match.group(), "replacement": match.group()})
    spans.sort(key=lambda x: x["start"])
    chunks = []
    cursor = 0
    for index, span in enumerate(spans, 1):
        span["token"] = f"⟦P{token_offset + index:04d}⟧"
        chunks.extend((text[cursor:span["start"]], span["token"]))
        cursor = span["end"]
    chunks.append(text[cursor:])
    return "".join(chunks), spans


def build_batches(segments: list[dict], max_chars: int) -> list[dict]:
    batches = []
    active: list[dict] = []
    size = 0
    for index, segment in enumerate(segments):
        # A paragraph is never silently cut. Oversized units get a dedicated
        # batch and warning; the Agent can make an evidenced sentence split.
        length = len(segment["protected_text"])
        if active and size + length > max_chars:
            batches.append(active)
            active = []
            size = 0
        active.append(segment)
        size += length
    if active:
        batches.append(active)
    result = []
    positions = {s["id"]: i for i, s in enumerate(segments)}
    for batch_no, units in enumerate(batches, 1):
        first, last = positions[units[0]["id"]], positions[units[-1]["id"]]
        context = []
        for pos in (first - 1, last + 1):
            if 0 <= pos < len(segments):
                neighbor = segments[pos]
                context.append({"id": neighbor["id"], "text": neighbor["text"],
                                "role": "context_only_do_not_translate"})
        result.append({"batch_id": f"B{batch_no:04d}", "translation_unit_ids": [s["id"] for s in units],
                       "units": [{"id": s["id"], "kind": s["kind"], "locator": s["locator"],
                                  "protected_text": s["protected_text"], "tokens": s["tokens"]} for s in units],
                       "context_only": context,
                       "over_budget": sum(len(s["protected_text"]) for s in units) > max_chars})
    return result


def prepare(source_path: Path, glossary_path: Path | None, output_dir: Path,
            max_chars: int = 5000) -> dict:
    if max_chars < 100:
        raise InputError("max-chars must be at least 100")
    original = read_json(source_path)
    source = normalize_source(original)
    terms = normalize_glossary(read_json(glossary_path) if glossary_path else {"terms": []})
    segments = []
    token_offset = 0
    for unit in source["segments"]:
        protected, tokens = protect_text(unit["text"], terms, token_offset)
        token_offset += len(tokens)
        segments.append({**copy.deepcopy(unit), "source_sha256": canonical_hash(unit["text"]),
                         "protected_text": protected, "tokens": tokens})
    prepared = {"schema_version": 1, "tool_version": VERSION,
                "source_file": str(source_path.resolve()),
                "source_file_sha256": canonical_hash(original),
                "source_snapshot": source, "source_sha256": canonical_hash(source),
                "glossary": terms, "glossary_sha256": canonical_hash(terms),
                "segments": segments, "max_chars": max_chars}
    # Include all decision-bearing data in the integrity envelope.
    prepared["prepared_sha256"] = canonical_hash(prepared)
    batches = build_batches(segments, max_chars)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "prepared.json", prepared)
    write_json(output_dir / "batches.json", {"source_sha256": prepared["source_sha256"],
                                           "prepared_sha256": prepared["prepared_sha256"], "batches": batches})
    write_json(output_dir / "translations.template.json", {
        "source_sha256": prepared["source_sha256"], "prepared_sha256": prepared["prepared_sha256"],
        "translations": [{"id": s["id"], "target": "", "review": {"status": "needs_review", "notes": [], "relations": []}}
                         for s in segments], "changes": []})
    return {"status": "prepared", "source_sha256": prepared["source_sha256"],
            "segments": len(segments), "batches": len(batches),
            "oversized_batches": [b["batch_id"] for b in batches if b["over_budget"]],
            "semantic_review": "not_performed"}


def verify_prepared(prepared: Any) -> None:
    if not isinstance(prepared, dict) or prepared.get("schema_version") != 1:
        raise InputError("Unsupported or missing prepared schema_version")
    expected = prepared.get("prepared_sha256")
    envelope = {k: v for k, v in prepared.items() if k != "prepared_sha256"}
    if not expected or canonical_hash(envelope) != expected:
        raise InputError("Prepared content changed: prepared_sha256 mismatch; prepare again")
    source = normalize_source(prepared.get("source_snapshot"))
    if canonical_hash(source) != prepared.get("source_sha256"):
        raise InputError("Source snapshot hash mismatch")
    if canonical_hash(prepared.get("glossary")) != prepared.get("glossary_sha256"):
        raise InputError("Glossary hash mismatch")
    rebuilt = []
    token_offset = 0
    for unit in source["segments"]:
        text, tokens = protect_text(unit["text"], prepared["glossary"], token_offset)
        token_offset += len(tokens)
        rebuilt.append({**copy.deepcopy(unit), "source_sha256": canonical_hash(unit["text"]),
                        "protected_text": text, "tokens": tokens})
    if rebuilt != prepared.get("segments"):
        raise InputError("Prepared segments do not match immutable source/glossary; prepare again")
    origin = Path(prepared.get("source_file", ""))
    if origin.is_file() and canonical_hash(read_json(origin)) != prepared.get("source_file_sha256"):
        raise InputError("Original source file changed since prepare; prepare again")
    # The adapter may also identify the actual paper/text behind normalized
    # JSON. Check it when still available, while permitting archived snapshots.
    actual_path = source.get("source_file")
    actual_digest = source.get("source_file_sha256")
    if isinstance(actual_path, str) and isinstance(actual_digest, str) and re.fullmatch(r"[0-9a-f]{64}", actual_digest):
        actual_file = Path(actual_path)
        if actual_file.is_file() and hashlib.sha256(actual_file.read_bytes()).hexdigest() != actual_digest:
            raise InputError("Actual material file changed since source extraction; extract and prepare again")


def reviewed_semantics(review: Any, source: str, target: str, sid: str) -> list[dict]:
    problems = []
    if not isinstance(review, dict) or review.get("status") != "reviewed":
        return [issue("semantic_review_pending", "Agent must review negation, limits, causal relations and referents against source", sid, "manual")]
    if not isinstance(review.get("notes", []), list):
        problems.append(issue("invalid_review_notes", "review.notes must be a list", sid))
    relations = review.get("relations", [])
    if not isinstance(relations, list):
        return problems + [issue("invalid_review_relations", "review.relations must be a list", sid)]
    for relation in relations:
        if not isinstance(relation, dict):
            problems.append(issue("invalid_relation", "Relation must be an object", sid))
            continue
        sq, tq = relation.get("source_quote"), relation.get("target_quote")
        if not isinstance(sq, str) or not sq or sq not in source:
            problems.append(issue("source_review_quote_not_found", "Relation source_quote is missing from original source", sid))
        if not isinstance(tq, str) or not tq or tq not in target:
            problems.append(issue("target_review_quote_not_found", "Relation target_quote is missing from restored target", sid))
        if not isinstance(relation.get("kind"), str) or not relation["kind"].strip():
            problems.append(issue("relation_kind_missing", "Relation must name its kind", sid))
    return problems


def validate_translation(segment: dict, response: dict | None,
                         translation_required: bool = True) -> tuple[dict, list[dict]]:
    sid = segment["id"]
    row = {"id": sid, "kind": segment["kind"], "source": segment["text"],
           "target": None, "locator": segment["locator"],
           "source_sha256": segment["source_sha256"], "review": None,
           "status": "untranslated"}
    if response is None:
        return row, [issue("missing_translation", "No translation supplied for required source segment", sid)]
    attempted = response.get("target")
    row["review"] = response.get("review")
    if not isinstance(attempted, str) or not attempted.strip():
        return row, [issue("empty_translation", "Target must contain a non-empty translation", sid)]
    problems = []
    expected = Counter(t["token"] for t in segment["tokens"])
    actual = Counter(ANY_TOKEN_RE.findall(attempted))
    if expected != actual:
        missing = list((expected - actual).elements())
        extra = list((actual - expected).elements())
        problems.append(issue("protected_token_mismatch", f"Missing tokens={missing}; extra/repeated tokens={extra}", sid))
    residue = ANY_TOKEN_RE.sub("", attempted)
    if "⟦" in residue or "⟧" in residue:
        problems.append(issue("malformed_protected_token", "Target contains unmatched token brackets", sid))
    # Any numeric content outside protected tokens is newly introduced. Numeric
    # words (e.g. 'one' -> '一') still need Agent review, never regex inference.
    numeric_additions = NUMERIC_RE.findall(residue)
    if numeric_additions:
        problems.append(issue("unprotected_numeric_addition", f"New/unprotected numbers in target: {numeric_additions}", sid))
    new_formulas = FORMULA_RE.findall(residue)
    new_citations = CITATION_RE.findall(residue)
    if new_formulas or new_citations:
        problems.append(issue("unprotected_formula_or_citation", "Formula or citation was added outside protected tokens", sid))
    if any(p["severity"] == "error" for p in problems):
        row["attempted_target"] = attempted
        row["status"] = "invalid_translation"
        return row, problems
    replacements = {t["token"]: t["replacement"] for t in segment["tokens"]}
    restored = TOKEN_RE.sub(lambda m: replacements[m.group()], attempted).strip()
    row["target"] = restored
    row["status"] = "translated"
    problems.extend(reviewed_semantics(row["review"], segment["text"], restored, sid))
    if translation_required and restored == segment["text"] and re.search(r"[A-Za-z]{2,}", TOKEN_RE.sub("", segment["protected_text"])):
        problems.append(issue("possible_untranslated_copy", "Target equals source; verify whether translation was required", sid, "manual"))
    # Enforce occurrence counts for term tokens; warn if a source spelling leaks
    # into free target prose. No blind replacement of ordinary words is made.
    for token in segment["tokens"]:
        if token["kind"] == "term" and token["source"].casefold() != token["replacement"].casefold():
            if spelling_regex(token["source"], False).search(residue):
                problems.append(issue("untranslated_glossary_spelling", f"Glossary source spelling remains outside token: {token['source']}", sid, "manual"))
    if problems:
        row["status"] = "needs_review"
    else:
        row["status"] = "agent_reviewed"
    return row, problems


def markdown_text(text: Any) -> str:
    # Blockquotes keep original paragraph boundaries. Escape Markdown so paper
    # text cannot create links, headings, images or an executable HTML block.
    value = str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    value = re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", value)
    return "\n".join("> " + line for line in value.splitlines())


def render_outputs(result: dict, output_dir: Path) -> None:
    rows = result["main_result"]["bilingual"]
    md = ["# Bilingual translation", "", f"Status: **{result['status']}**", "",
          "Semantic review is an Agent declaration, not a machine proof of factual accuracy.", ""]
    cards = []
    for row in rows:
        locator = json.dumps(row["locator"], ensure_ascii=False)
        md.extend([f"## {markdown_text(row['id'])[2:]}", "", f"Locator: `{locator.replace('`', '')}`", "",
                   f"Segment status: {row['status']}", "", "Source", "", markdown_text(row["source"]), "",
                   "Translation", "", markdown_text(row["target"] if row["target"] is not None else "[UNTRANSLATED / INVALID: see qa.json]"), ""])
        esc = lambda v: html.escape(str(v), quote=True)
        cards.append(f'<article><h2>{esc(row["id"])}</h2><p class="meta">{esc(locator)} · {esc(row["status"])}</p>'
                     f'<div class="pair"><section><h3>Source</h3><p>{esc(row["source"])}</p></section>'
                     f'<section lang="{esc(result["input"]["target_language"])}"><h3>Translation</h3>'
                     f'<p>{esc(row["target"] if row["target"] is not None else "[UNTRANSLATED / INVALID: see qa.json]")}</p></section></div></article>')
    (output_dir / "bilingual.md").write_text("\n".join(md), encoding="utf-8")
    css = """body{font:16px/1.65 system-ui,'Microsoft YaHei',sans-serif;max-width:1200px;margin:2rem auto;padding:0 1.5rem;color:#182b37;background:#f6f8f9}h1{font-size:2rem}article{background:white;border:1px solid #d6e0e5;border-radius:10px;padding:1.3rem;margin:1.5rem 0;break-inside:avoid}h2,h3{margin:.2rem 0 .6rem}h3{font-size:1rem;color:#34576c}.meta{color:#526877;font-size:.85rem;overflow-wrap:anywhere}.pair{display:grid;grid-template-columns:1fr 1fr;gap:2rem}.pair p{white-space:pre-wrap;overflow-wrap:anywhere}section+section{border-left:1px solid #dae3e8;padding-left:1.5rem}@media(max-width:720px){.pair{grid-template-columns:1fr}section+section{border-left:0;border-top:1px solid #dae3e8;padding:1rem 0 0}}@media print{body{background:#fff;margin:0;max-width:none}article{border-radius:0;box-shadow:none}}"""
    document = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    document += '<title>Bilingual translation</title><style>' + css + '</style><body><h1>Bilingual translation</h1>'
    document += '<p>Status: <strong>' + html.escape(result["status"]) + '</strong></p><p>Semantic review: Agent-declared; machine checks cover structure and protected content.</p>'
    document += "".join(cards) + '</body></html>'
    (output_dir / "bilingual.html").write_text(document, encoding="utf-8")


def finalize(prepared_path: Path, translations_path: Path, output_dir: Path,
             case_path: Path | None = None) -> dict:
    prepared = read_json(prepared_path)
    verify_prepared(prepared)
    response = read_json(translations_path)
    if not isinstance(response, dict) or not isinstance(response.get("translations"), list):
        raise InputError("Translations must be an object with a translations list")
    source = prepared["source_snapshot"]
    problems = []
    if response.get("source_sha256") != prepared["source_sha256"]:
        problems.append(issue("response_source_hash_missing_or_mismatch", "Copy source_sha256 from prepared.json into translations.json"))
    if response.get("prepared_sha256") != prepared["prepared_sha256"]:
        problems.append(issue("response_prepared_hash_missing_or_mismatch", "Translation must reference prepared_sha256 so glossary/token changes invalidate old responses"))
    known = {s["id"] for s in prepared["segments"]}
    entries = {}
    duplicates = set()
    for entry in response["translations"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            problems.append(issue("invalid_translation_entry", "Each translation requires an object with string id"))
            continue
        sid = entry["id"]
        if sid not in known:
            problems.append(issue("unknown_translation_id", "Unexpected id is not a translation unit", sid))
            continue
        if sid in entries:
            duplicates.add(sid)
            problems.append(issue("duplicate_translation_id", "Duplicate id cannot be aligned unambiguously; withheld", sid))
        else:
            entries[sid] = entry
    rows = []
    for segment in prepared["segments"]:
        sid = segment["id"]
        row, failures = validate_translation(segment, None if sid in duplicates else entries.get(sid),
                                             source["source_language"].casefold() != source["target_language"].casefold())
        rows.append(row)
        problems.extend(failures)
        if not segment["locator"]:
            problems.append(issue("missing_source_locator", "No source page/paragraph/field locator provided", sid, "manual"))
    for uncertainty in source["uncertainties"]:
        problems.append(issue("source_uncertainty_unresolved", str(uncertainty), severity="manual"))
    case = read_json(case_path) if case_path else {}
    if not isinstance(case, dict):
        raise InputError("Case must be an object")
    if "output_contract" in case:
        problems.append(issue("output_contract_pending", "Agent must adapt result to all original output_contract fields and validate the actual contract; canonical artifacts are retained", severity="manual"))
    translated = sum(row["target"] is not None for row in rows)
    status = "success" if not problems else ("partial" if translated else "unable_to_determine")
    changes = copy.deepcopy(source["changes"])
    if isinstance(response.get("changes", []), list):
        changes.extend(response.get("changes", []))
    else:
        problems.append(issue("invalid_changes", "Translation changes must be a list"))
        status = "partial" if translated else "unable_to_determine"
    changes.append({"action": "assemble_bilingual", "tool_version": VERSION,
                    "source_sha256": prepared["source_sha256"],
                    "translations_sha256": canonical_hash(response),
                    "note": "Protected formulas/citations/numbers restored exactly; glossary targets restored from locked terms. No semantic corrections made by script."})
    qa = {"schema_version": 1, "tool_version": VERSION, "status": status,
          "machine_scope": ["source_integrity", "id_alignment", "coverage", "protected_token_counts",
                            "numeric_additions", "formula_and_citation_additions", "review_quote_presence"],
          "semantic_review": "agent_declared" if all(isinstance(r["review"], dict) and r["review"].get("status") == "reviewed" for r in rows) else "pending",
          "semantic_accuracy_machine_verified": False,
          "counts": {"required_segments": len(rows), "translated_segments": translated,
                     "agent_reviewed_segments": sum(r["status"] == "agent_reviewed" for r in rows),
                     "issues": len(problems)},
          "coverage_fraction": translated / len(rows),
          "issues": problems,
          "glossary_enforcement": {"method": "longest-nonoverlapping protected-token restoration",
                                   "locked_occurrences": sum(t["kind"] == "term" for s in prepared["segments"] for t in s["tokens"]),
                                   "limits": "Only recognized glossary spellings are constrained. Context and semantic appropriateness require Agent review."}}
    result = {"schema_version": 1, "case_id": case.get("case_id", source["source_id"]),
              "status": status,
              "input": {"source_id": source["source_id"], "source_language": source["source_language"],
                        "target_language": source["target_language"], "source_sha256": prepared["source_sha256"]},
              "main_result": {"bilingual": rows, "glossary": prepared["glossary"]},
              "sources": [{"source_id": source["source_id"], "segment_id": row["id"],
                           "locator": row["locator"], "source_sha256": row["source_sha256"]} for row in rows],
              "uncertainties": problems,
              "changes": changes,
              "quality_summary": {"coverage_fraction": qa["coverage_fraction"], "semantic_review": qa["semantic_review"],
                                  "semantic_accuracy_machine_verified": False},
              "artifacts": {"bilingual_markdown": "bilingual.md", "bilingual_html": "bilingual.html", "qa": "qa.json"}}
    for field in ("source_file", "source_file_sha256", "scope", "extraction"):
        if field in source:
            result["input"][field] = copy.deepcopy(source[field])
    if "output_contract" in case:
        result["output_contract"] = copy.deepcopy(case["output_contract"])
        result["contract_status"] = "pending_agent_mapping"
    else:
        result["contract_status"] = "no_external_contract_supplied"
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "result.json", result)
    write_json(output_dir / "qa.json", qa)
    render_outputs(result, output_dir)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prep = subparsers.add_parser("prepare", help="Freeze source, lock terms and protected spans, build batches")
    prep.add_argument("--source", type=Path, required=True)
    prep.add_argument("--glossary", type=Path)
    prep.add_argument("--output-dir", type=Path, required=True)
    prep.add_argument("--max-chars", type=int, default=5000)
    final = subparsers.add_parser("finalize", help="Validate Agent translations and create bilingual artifacts")
    final.add_argument("--prepared", type=Path, required=True)
    final.add_argument("--translations", type=Path, required=True)
    final.add_argument("--output-dir", type=Path, required=True)
    final.add_argument("--case", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(args.source, args.glossary, args.output_dir, args.max_chars)
            code = 0
        else:
            result = finalize(args.prepared, args.translations, args.output_dir, args.case)
            code = 0 if result["status"] == "success" else 2
        print(json.dumps({k: result[k] for k in ("status",) if k in result}, ensure_ascii=True))
        return code
    except (InputError, OSError, TypeError, KeyError) as exc:
        diagnostic = {"status": "unable_to_determine", "error": type(exc).__name__, "reason": str(exc),
                      "next_action": "Correct the input or regenerate prepared data; do not treat stale outputs as current.",
                      "stale_artifacts": ["bilingual.md", "bilingual.html"]}
        case_path = getattr(args, "case", None)
        if case_path:
            try:
                failed_case = read_json(case_path)
                if isinstance(failed_case, dict):
                    if "case_id" in failed_case:
                        diagnostic["case_id"] = failed_case["case_id"]
                    if "output_contract" in failed_case:
                        diagnostic["output_contract"] = failed_case["output_contract"]
                        diagnostic["contract_status"] = "pending_agent_mapping"
            except InputError:
                pass
        try:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            write_json(args.output_dir / "diagnostic.json", diagnostic)
            # Prevent a prior success JSON from appearing to belong to this
            # failed attempt. Other artifacts remain explicitly stale.
            if args.command == "finalize":
                write_json(args.output_dir / "result.json", diagnostic)
                write_json(args.output_dir / "qa.json", diagnostic)
        except OSError:
            pass
        print(json.dumps(diagnostic, ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
