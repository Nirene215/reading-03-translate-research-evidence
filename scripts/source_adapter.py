#!/usr/bin/env python3
"""Convert real UTF-8 text or native PDF pages into reviewable source segments.

PDF extraction deliberately does not certify reading order or paragraph boundaries.
The translation workflow itself uses only the Python standard library.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


def digest(data):
    return hashlib.sha256(data).hexdigest()


def ingest(path, source_language, target_language, pages=None):
    path = Path(path).resolve()
    raw = path.read_bytes()
    result = {
        'source_id': path.name,
        'source_language': source_language,
        'target_language': target_language,
        'source_file': str(path),
        'source_file_sha256': digest(raw),
        'segments': [], 'uncertainties': [], 'changes': [],
    }
    if path.suffix.lower() == '.pdf':
        from pypdf import PdfReader
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError('Encrypted PDF: provide an authorized decrypted copy; no password logging.')
        selected = list(range(1, len(reader.pages) + 1)) if pages is None else pages
        if not selected or any(p < 1 or p > len(reader.pages) for p in selected):
            raise ValueError('Page selection is empty or outside physical page range.')
        result['scope'] = {'physical_pages': selected, 'total_pages': len(reader.pages)}
        for number in selected:
            text = reader.pages[number - 1].extract_text() or ''
            if not text.strip():
                result['uncertainties'].append({
                    'type': 'missing_text_layer', 'page': number,
                    'reason': 'No usable native text. Inspect image and use available OCR; no text was invented.'})
                continue
            sid = 'p%04d' % number
            result['segments'].append({
                'id': sid, 'kind': 'page_candidate', 'text': text,
                'locator': {'page': number, 'paragraph': None, 'method': 'pypdf-native-text',
                            'note': 'Physical PDF page; order and paragraph boundaries not verified.'}})
            result['uncertainties'].append({
                'type': 'layout_review_required', 'segment_id': sid, 'page': number,
                'reason': 'Inspect columns, captions, tables, formulas and cross-page joins before translation.'})
        result['extraction'] = {'method': 'pypdf', 'coverage': 'native-text-only',
                                'images_tables_formulas_verified': False}
    else:
        if pages is not None:
            raise ValueError('--pages applies only to PDF input.')
        if path.suffix.lower() not in ('.txt', '.md'):
            raise ValueError('Use .txt/.md UTF-8 text or .pdf; normalized JSON goes directly to prepare.')
        text = raw.decode('utf-8-sig')
        # Blank lines delimit explicit text blocks. Preserve each block verbatim.
        cursor = 0
        for match in re.finditer(r'\n\s*\n|\Z', text):
            block = text[cursor:match.start()]
            if block.strip():
                result['segments'].append({
                    'id': 's%04d' % (len(result['segments']) + 1), 'kind': 'paragraph',
                    'text': block, 'locator': {'paragraph': len(result['segments']) + 1,
                                              'char_start': cursor, 'char_end': match.start(),
                                              'offset_basis': 'UTF-8-decoded codepoints'}})
            cursor = match.end()
        result['scope'] = {'kind': 'entire_provided_text', 'characters': len(text)}
        if not result['segments']:
            result['uncertainties'].append({'type': 'empty_input', 'reason': 'Input contains no text blocks.'})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-language', required=True)
    parser.add_argument('--target-language', required=True)
    parser.add_argument('--pages', help='Comma-separated physical PDF page numbers; omitted means all pages.')
    args = parser.parse_args()
    try:
        selected = None if args.pages is None else list(dict.fromkeys(int(x) for x in args.pages.split(',')))
        data = ingest(args.input, args.source_language, args.target_language, selected)
        code = 2 if data['uncertainties'] else 0
    except Exception as exc:
        data = {'source_id': args.input.name, 'segments': [], 'status': 'unable_to_determine',
                'uncertainties': [{'type': 'input_failure', 'reason': str(exc)}], 'changes': []}
        code = 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'output': str(args.output), 'segment_count': len(data['segments']),
                      'uncertainty_count': len(data['uncertainties']), 'exit_code': code}, ensure_ascii=True))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
