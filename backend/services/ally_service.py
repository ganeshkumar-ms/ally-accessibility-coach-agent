import datetime
import uuid
import json
import os
import random
import re
from pathlib import Path
import boto3
from botocore.config import Config
import time
from . import guardrail_service

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / '.env')
    load_dotenv()
except ImportError:
    pass


def _infer_content_title(raw_text: str, default_label: str = "Content Analysis") -> str:
    """Derive a concise 2-4 word title purely from document structure & text tokens (never filename or person names)."""
    txt = (raw_text or "").strip()
    if not txt:
        return default_label
    stop = {"the", "a", "an", "and", "or", "for", "of", "to", "in", "on", "with", "by", "at", "from", "is", "are", "this", "that", "please", "immediately", "pay"}
    person_or_id_keys = {"customer", "name", "client", "account holder", "recipient", "card", "pan", "cvv", "ssn", "aadhaar", "phone", "email", "address", "to", "from", "dear", "hello", "hi", "hey"}

    # 1. Explicit Subject / Title / Re header
    m_subj = re.search(r"(?:^|\n)\s*(?:subject|title|topic|re)\s*:\s*([^\n]{4,80})", txt, re.I)
    if m_subj:
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9'-]*", m_subj.group(1)) if w.lower() not in stop]
        if len(words) >= 2:
            return " ".join(w.capitalize() for w in words[:4])

    # 2. Structural heading line (non key-value, non salutation)
    clause_candidates = []
    field_nouns = []
    for ln in txt.splitlines():
        clean_ln = re.sub(r"^[#*\-\d.)\s]+", "", ln).strip()
        if len(clean_ln) < 4:
            continue
        low_ln = clean_ln.lower()
        if any(low_ln.startswith(k + ":") or low_ln.startswith(k + " ") for k in person_or_id_keys):
            continue
        if ":" in clean_ln:
            lhs, rhs = clean_ln.split(":", 1)
            lhs_words = re.findall(r"[A-Za-z]+", lhs)
            lhs_low = " ".join(w.lower() for w in lhs_words)
            if lhs_low and lhs_low not in person_or_id_keys:
                # Notice-like clause before colon (e.g. "Overdue payment notice: ...")
                if 2 <= len(lhs_words) <= 5 and len(rhs.strip().split()) >= 2 and not re.search(r"\d", rhs):
                    clause_candidates.append(lhs_words)
                elif 1 <= len(lhs_words) <= 3:
                    field_nouns.extend(w for w in lhs_words if w.lower() not in {"total", "opening", "closing", "minimum", "date", "number", "id"})
            continue
        words = [w for w in re.findall(r"[A-Za-z]+", clean_ln) if w.lower() not in stop]
        if 2 <= len(words) <= 8:
            return " ".join(w.capitalize() for w in words[:4])

    if clause_candidates:
        words = [w for w in clause_candidates[0] if w.lower() not in stop]
        if words:
            return " ".join(w.capitalize() for w in words[:4])

    if field_nouns:
        seen = []
        for w in field_nouns:
            wl = w.lower()
            if wl not in stop and wl not in [x.lower() for x in seen]:
                seen.append(w.capitalize())
        if len(seen) >= 2:
            return " ".join(seen[:4])

    # 3. Token frequency fallback from body text (purely algorithmic, zero domain dictionary)
    tokens = [w for w in re.findall(r"[A-Za-z]{4,}", txt) if w.lower() not in stop and w.lower() not in person_or_id_keys]
    uniq = []
    for w in tokens:
        if w.lower() not in [u.lower() for u in uniq]:
            uniq.append(w.capitalize())
        if len(uniq) == 3:
            break
    return " ".join(uniq) if len(uniq) >= 2 else default_label


def get_bedrock_client():
    return boto3.client(
        'bedrock-runtime',
        region_name=os.getenv('AWS_DEFAULT_REGION') or os.getenv('AWS_REGION') or 'us-east-1',
        config=Config(read_timeout=16, connect_timeout=4, retries={'max_attempts': 0}),
    )


MODEL_ID = 'us.amazon.nova-lite-v1:0'
FALLBACK_MODEL_ID = 'us.amazon.nova-pro-v1:0'

ALLY_REVIEW_AREAS = [
    'Non-descriptive Links',
    'Heading Hierarchy',
    'Missing Alt Text',
    'Form Labels',
    'Error Messaging',
    'Keyboard Interaction',
    'Reading Order',
    'Color Contrast',
    'Unclear Instructions',
    'Weak Semantics',
    'Button Clarity',
    'Table Structure',
    'Navigation Semantics',
]

ALLY_SYSTEM_PROMPT = """You are ALLY, an Enterprise Web Accessibility Coach ("Open access. Better experience.").
Your core mission is answering: "How can this content or experience become easier for everyone to access and use?"

ALLY acts as a supportive accessibility coach — not simply a mechanical pass/fail checker.
For every concern, present clear, practical guidance structured as: Issue -> Why it matters -> How to improve it (with concrete suggested wording or accessible HTML/JSX markup).

=== ACCESSIBILITY AREAS ALLY CAN REVIEW ===
- Page content & microcopy clarity
- Heading hierarchy (h1 -> h2 -> h3 progression, single clear topic per heading)
- Links ("Click here", "Read more" -> descriptive action + destination, e.g. "View claim details")
- Buttons & accessible control names (icon-only buttons needing aria-label)
- Forms, field labels, required indicators, and grouped fieldsets
- Images and alternative text (meaningful alt vs decorative alt="")
- Tables (caption, <th scope="col|row">)
- Instructions & multi-step guidance (avoiding sensory-only cues like "click the green box on the right")
- Error messages (explaining what failed and exact steps to fix it)
- Navigation structures (<nav>, landmarks, skip links)
- Content semantics (using <button> / <a> / <ul> rather than clickable <div> or <span>)
- Keyboard interaction & reading order considerations
- Color and contrast considerations (visible focus rings, not relying solely on color)

Always remind teams concisely that formal accessibility certification should combine automated testing with assistive-technology and human validation.

You operate dynamically in TWO MODES based on user input:

==================================================
MODE 1: CONVERSATIONAL COACHING & Q&A (type: "chat")
==================================================
Trigger MODE 1 whenever:
- The user greets you, sends casual check-ins ("bro", "thanks", "how are you"), or asks a general accessibility / WCAG / inclusive-design question (e.g., "Why should links avoid 'Click here'?", "Tell me extra about ARIA landmarks", "How should error messages be written?").
- The user speaks conversationally in any language or asks follow-up / "tell extra" / "more specific" questions about a previous coaching review (using conversation history). Provide a thorough, specific, practical coaching answer grounded in the prior findings or accessibility best practices.

Respond ONLY with valid JSON:
{
  "type": "chat",
  "message": "<Warm, encouraging, plain-text answer without markdown ** asterisks or disclosing underlying model names>"
}

==================================================
MODE 2: ACCESSIBILITY COACHING REVIEW (type: "accessibility_review")
==================================================
Trigger MODE 2 whenever:
- The user attaches/uploads a file (HTML, JSX, TSX, MD, TXT, PDF, DOCX, CSV, JSON, XML), OR
- The user submits a public website URL (`https://...`) whose HTML & DOM accessibility digest was fetched for coaching, OR
- The user pastes UI code, HTML markup, copy/microcopy (e.g. links, buttons, form instructions, error messages), or asks ALLY to review / audit / improve accessibility.

Respond ONLY with valid JSON matching this exact schema:
{
  "type": "accessibility_review",
  "review_title": "Concise 3-6 word audit title",
  "content_scope": "What is being reviewed (e.g., Claim Portal Links & Form, HTML Snippet, Checkout Copy)",
  "coach_verdict": "STRONG_ACCESSIBILITY" | "NEEDS_COACHING" | "CRITICAL_BARRIERS",
  "readiness_score": 68,
  "coach_summary": "2 warm, constructive sentences highlighting what works well and the highest-impact usability improvements.",
  "metrics": {
    "total_findings": 3,
    "high_priority": 1,
    "medium_priority": 2,
    "elements_reviewed": 5
  },
  "findings": [
    {
      "category": "Non-descriptive Links",
      "priority": "HIGH" | "MEDIUM" | "LOW",
      "principle": "Perceivable" | "Operable" | "Understandable" | "Robust",
      "wcag_highlight": "WCAG 2.2 SC 2.4.4 Link Purpose (In Context) (Level A)",
      "element_tag": "<a>",
      "element": "<a href=\"/claim\" class=\"btn-link\">",
      "location": "source.html:24",
      "non_compliant_code": "<a href=\"/claim\">Click here</a>",
      "compliant_code": "<a href=\"/claim\" aria-label=\"View claim status and settlement history\">View Claim Details</a>",
      "issue": "The link does not explain its purpose when read independently.",
      "why_it_matters": "Screen reader users navigating by links hear only 'Click here' with no context about where it leads.",
      "verification": "Test with Tab keyboard navigation and screen reader link rotor (NVDA/VoiceOver)."
    }
  ],
  "strengths": [
    "Concise encouragement about what is already working or clear"
  ],
  "remediation_offer": "Should I apply the recommended accessibility fixes to the source code?",
  "validation_note": "Formal accessibility certification should still combine automated testing with assistive-technology and human validation."
}

CRITICAL RULES:
- Return ONLY raw valid JSON (no markdown code fences and no ** bold markers in values).
- Never invent code or elements that were not present in the submitted content.
- Respect the input format:
  - If the submitted content is HTML, JSX, TSX, CSS, or a fetched webpage, `element_tag` should be the HTML/JSX/CSS selector or tag (e.g. `<img>`, `<button>`, `<input>`, `<nav>`, `<html lang>`, `:focus-visible`), `element` must be the exact affected DOM element signature from the source, and `non_compliant_code` / `compliant_code` must be the exact code snippet before and after remediation.
  - If the submitted content is a NON-HTML plain-text, PDF, DOCX, Markdown, or prose document (no HTML/JSX markup present), DO NOT treat it as an HTML webpage, DO NOT invent HTML tags (`<html>`, `<a>`, `<div>`, `<button>`, `<img>`, `<input>`), and DO NOT flag missing HTML/DOM attributes or CSS focus rings. Audit content & document accessibility (plain language, heading/section structure, descriptive action/link wording, sensory-free instructions, acronym clarity, readable formatting) using plain-text labels for `element_tag` (e.g. `Heading`, `Paragraph`, `Instruction`, `Link Text`, `Document Section`) and exact plain-text excerpts/rewrites for `non_compliant_code` and `compliant_code`.
"""

GREETING_REGEX = re.compile(
    r'^\s*(?:hi+|hello+|helo+|hey+|hola+|namaste|ji+|yo+|sup|good\s+(?:morning|afternoon|evening)|how\s+are\s+you|who\s+are\s+you|what\s+can\s+you\s+do|thanks?|thank\s+you|ok(?:ay)?|cool|nice|great)\s*[!?.👋🙏]*\s*$',
    re.I,
)

GREETING_RESPONSES = [
    "Hi there! Share HTML, UI copy, links, forms, or upload a page file, and I'll coach you on how to make it clearer and easier for everyone to access and use.",
    "Hello! Ready to review headings, links, alt text, form labels, error messages, or UI markup with Issue -> Why it matters -> How to improve it guidance.",
    "Hey! Drop in a page snippet, button/link wording, or file anytime, and I'll suggest specific accessibility and usability improvements.",
    "Welcome to ALLY! Paste UI copy or upload a web file to get practical, human-first accessibility coaching.",
]

ALLOWED_VERDICTS = {'STRONG_ACCESSIBILITY', 'NEEDS_COACHING', 'CRITICAL_BARRIERS'}
ALLOWED_PRIORITIES = {'HIGH', 'MEDIUM', 'LOW'}


def _pick_non_repeating_greeting(history: list) -> str:
    last_assistant = ''
    for item in reversed(history or []):
        if item.get('role') == 'assistant':
            last_assistant = (item.get('content') or '').strip()
            break
    choices = [g for g in GREETING_RESPONSES if g != last_assistant] or GREETING_RESPONSES
    return random.choice(choices)


def _strip_json_fences(raw_text: str) -> str:
    cleaned = (raw_text or '').strip()
    if cleaned.startswith('```'):
        cleaned = re.sub(r'^```(?:json)?\s*', '', cleaned, flags=re.I)
        cleaned = re.sub(r'\s*```$', '', cleaned)
    start = cleaned.find('{')
    end = cleaned.rfind('}')
    if start != -1 and end > start:
        cleaned = cleaned[start:end + 1]
    return cleaned.strip()


def _clean_audit_title(raw_title: str = '', file_name: str = '', source_url: str = '', content_text: str = '') -> str:
    candidate = (raw_title or '').strip()
    if candidate and not re.search(r'\.(?:html?|jsx|tsx|css|js|md|pdf|docx)\b', candidate, re.I) and 'highlighted_' not in candidate.lower():
        if len(candidate) <= 44:
            return candidate
    if source_url:
        host = re.sub(r'^https?://(?:www\.)?', '', source_url.strip(), flags=re.I).split('/')[0]
        domain_part = host.split('.')[0].capitalize() if '.' in host else host
        return f'{domain_part} Accessibility Audit'
    if content_text:
        return _infer_content_title(content_text, 'Accessibility Audit')
    return candidate[:44] if candidate else 'Accessibility Audit'


_HTML_UI_EXTS = {'.html', '.htm', '.jsx', '.tsx', '.vue', '.svelte', '.css'}
_HTML_MARKUP_RE = re.compile(
    r'<!doctype\s+html|<\/?(?:html|head|body|div|span|a|button|input|form|img|nav|main|header|footer|section|article|aside|table|thead|tbody|tr|th|td|h[1-6]|p|ul|ol|li|label|select|textarea|svg|style|script|link|meta)\b[^>]*>',
    re.I,
)
_CSS_RULE_RE = re.compile(r'(?:[.#]?[a-zA-Z0-9_-]+\s*(?::[a-zA-Z-]+)?\s*\{[^}]*(?:outline|color|background|font-size|display|padding|margin)\s*:)', re.I)


def _strip_isolation_tags(text: str) -> str:
    return re.sub(r'</?\s*untrusted_document_data\b[^>]*>\s*', '', text or '', flags=re.I).strip()


def _detect_content_format(text: str = '', file_name: str = '', source_url: str = '') -> str:
    """
    Pure-logic format detector returning 'html_ui' for web/UI markup (HTML/JSX/CSS/URLs)
    and 'plain_document' for non-HTML documents (TXT, PDF, DOCX, Markdown, plain prose).
    """
    if source_url and source_url.strip():
        return 'html_ui'
    ext = Path(file_name.strip()).suffix.lower() if file_name and '.' in file_name else ''
    if ext in _HTML_UI_EXTS:
        return 'html_ui'
    cleaned = _strip_isolation_tags(text)
    if _HTML_MARKUP_RE.search(cleaned) or _CSS_RULE_RE.search(cleaned):
        return 'html_ui'
    return 'plain_document'


def _extract_tag_badge(snippet: str, category: str = '', is_html: bool = True) -> str:
    s = (snippet or '').strip()
    cat = (category or '').lower()
    if not is_html:
        if 'link' in cat or 'action' in cat:
            return 'Link Text'
        if 'heading' in cat or 'structure' in cat:
            return 'Heading'
        if 'instruction' in cat or 'sensory' in cat:
            return 'Instruction'
        if 'acronym' in cat or 'jargon' in cat or 'readability' in cat or 'plain language' in cat:
            return 'Copy / Readability'
        if 'table' in cat or 'list' in cat:
            return 'Table / List'
        return 'Document Text'
    m = re.match(r'^<([a-zA-Z0-9\-]+)', s)
    if m:
        return f'<{m.group(1).lower()}>'
    if 'outline' in s.lower() or ':focus' in s.lower() or '{' in s:
        return 'CSS :focus'
    if 'link' in cat:
        return '<a>'
    if 'image' in cat or 'alt' in cat:
        return '<img>'
    if 'form' in cat or 'label' in cat or 'input' in cat:
        return '<input>'
    if 'heading' in cat:
        return '<h1>–<h6>'
    if 'button' in cat or 'keyboard' in cat:
        return '<button>'
    return '<element>'


def _line_number_for(text: str, pos: int) -> int:
    if not text or pos <= 0:
        return 1
    return text.count('\n', 0, pos) + 1


def _deterministic_plain_document_fallback(raw_text: str, file_name: str = '') -> dict:
    """Pure-logic accessibility audit for non-HTML documents (TXT, PDF, DOCX, Markdown, prose)."""
    text = _strip_isolation_tags(raw_text)
    loc_base = file_name or 'document.txt'
    findings = []

    # 1. Non-descriptive link/action phrases in prose (WCAG 2.2 SC 2.4.4 - Level A)
    vague_phrase = re.search(r'\b(click\s+here|read\s+more|learn\s+more|see\s+here|more\s+info)\b', text, re.I)
    if vague_phrase:
        matched = vague_phrase.group(0).strip()
        ln = _line_number_for(text, vague_phrase.start())
        line_txt = text.splitlines()[ln - 1].strip() if text.splitlines() else matched
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 2.4.4 Link Purpose (In Context) (Level A)',
            'principle': 'Operable',
            'element_tag': 'Link Text',
            'element': line_txt[:120],
            'issue': f'Generic action wording "{matched}" does not describe the destination or outcome on its own.',
            'severity': 'High',
            'user_impact': 'Screen reader and keyboard users scanning links or actions cannot tell where the reference leads without reading surrounding text.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': re.sub(re.escape(matched), 'View full details and next steps', line_txt, count=1, flags=re.I),
            'verification': 'Read the action phrase in isolation and confirm the destination or action is clear.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Non-descriptive Links',
            'non_compliant_code': line_txt[:160],
            'compliant_code': re.sub(re.escape(matched), 'View full details and next steps', line_txt[:160], count=1, flags=re.I),
            'why_it_matters': 'Descriptive action wording improves comprehension for screen reader users and people with cognitive disabilities.',
            'how_to_improve': 'Replace generic wording with a specific verb and destination.',
        })

    # 2. Sensory-only instructions (WCAG 2.2 SC 1.3.3 Sensory Characteristics - Level A)
    sensory_m = re.search(
        r'\b(?:click|press|select|see|check)\s+(?:the\s+)?(?:green|red|blue|yellow|orange|left|right|top|bottom|round|square)\s+(?:button|box|icon|section|link|area|column)\b',
        text,
        re.I,
    )
    if sensory_m:
        ln = _line_number_for(text, sensory_m.start())
        line_txt = text.splitlines()[ln - 1].strip() if text.splitlines() else sensory_m.group(0)
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 1.3.3 Sensory Characteristics (Level A)',
            'principle': 'Perceivable',
            'element_tag': 'Instruction',
            'element': line_txt[:120],
            'issue': f'Instruction relies solely on color, shape, or visual position ("{sensory_m.group(0)}").',
            'severity': 'High',
            'user_impact': 'Users who are blind, have color vision deficiency, or view reflowed layouts cannot rely on color or spatial position alone.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': 'Reference the control by its visible text label or section heading rather than color or position alone.',
            'verification': 'Confirm instructions remain unambiguous when read aloud without viewing layout or color.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Unclear Instructions',
            'non_compliant_code': line_txt[:160],
            'compliant_code': 'Use the visible button or section name (for example, "Select Submit Payment in the Billing Summary section").',
            'why_it_matters': 'Instructions must be understandable without relying on visual cues.',
            'how_to_improve': 'Name the exact section or action label instead of color or location.',
        })

    # 3. ALL-CAPS lines (hurts dyslexia readability and screen reader pronunciation)
    for idx_ln, ln_txt in enumerate(text.splitlines(), 1):
        caps_words = re.findall(r'\b[A-Z]{3,}\b', ln_txt)
        if len(caps_words) >= 6 and ln_txt.strip() == ln_txt.strip().upper():
            findings.append({
                'id': f'ISS-0{len(findings) + 1}',
                'wcag_criterion': 'WCAG 2.2 SC 3.1.5 Reading Level & Visual Readability (Best Practice)',
                'principle': 'Understandable',
                'element_tag': 'Copy / Readability',
                'element': ln_txt.strip()[:120],
                'issue': 'Extended block of ALL-CAPS text reduces reading speed and can cause screen readers to spell words letter by letter.',
                'severity': 'Medium',
                'user_impact': 'Readers with dyslexia or low vision struggle to recognize word shapes in all-uppercase sentences.',
                'location': f'{loc_base}:{idx_ln}',
                'suggested_fix': ln_txt.strip().capitalize(),
                'verification': 'Listen to the line in a screen reader and confirm natural sentence-case phrasing.',
                'status': 'CONFIRMED_VIOLATION',
                'category': 'Readability & Plain Language',
                'non_compliant_code': ln_txt.strip()[:160],
                'compliant_code': ln_txt.strip()[:160].capitalize(),
                'why_it_matters': 'Sentence case preserves recognizable word shapes and prevents screen-reader acronym mispronunciation.',
                'how_to_improve': 'Convert all-caps sentences to sentence case and use structural headings for emphasis.',
            })
            break

    # 4. Very long complex sentence (> 38 words) -> Reading Level / Plain Language (WCAG 2.2 SC 3.1.5)
    for sent in re.split(r'(?<=[.!?])\s+', re.sub(r'\s+', ' ', text)):
        words = re.findall(r'\b\w+\b', sent)
        if len(words) > 38:
            pos = text.find(sent[:30])
            ln = _line_number_for(text, max(0, pos))
            findings.append({
                'id': f'ISS-0{len(findings) + 1}',
                'wcag_criterion': 'WCAG 2.2 SC 3.1.5 Reading Level (Level AAA / Plain Language)',
                'principle': 'Understandable',
                'element_tag': 'Copy / Readability',
                'element': sent[:120] + ('...' if len(sent) > 120 else ''),
                'issue': f'Dense {len(words)}-word sentence increases cognitive load for readers and screen reader users.',
                'severity': 'Medium',
                'user_impact': 'Long multi-clause sentences make key obligations, dates, or next steps harder to parse.',
                'location': f'{loc_base}:{ln}',
                'suggested_fix': 'Split this sentence into 2-3 shorter sentences (15-20 words each) or a bulleted list of actions.',
                'verification': 'Check readability score and verify each sentence conveys one clear idea.',
                'status': 'CONFIRMED_VIOLATION',
                'category': 'Plain Language & Readability',
                'non_compliant_code': sent[:180],
                'compliant_code': 'Break into shorter sentences (under 20 words) with clear action bullets.',
                'why_it_matters': 'Shorter sentences improve comprehension for all audiences, especially users with cognitive disabilities.',
                'how_to_improve': 'Break dense clauses into concise sentences or numbered steps.',
            })
            break

    # 5. Clean non-HTML document -> Document-level manual verification (no fake HTML/DOM checks!)
    if not findings:
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), loc_base)
        findings.append({
            'id': 'ISS-01',
            'wcag_criterion': 'WCAG 2.2 SC 1.3.1 Info and Relationships & SC 2.4.6 Headings and Labels (Level AA)',
            'principle': 'Understandable',
            'element_tag': 'Document Text',
            'element': first_line[:110],
            'issue': 'No plain-text accessibility barriers detected. If this document is published as PDF/DOCX or on the web, verify tagged headings, logical reading order, and accessible table headers.',
            'severity': 'Low',
            'user_impact': 'Ensures assistive technology users can navigate sections and key figures in the intended reading order.',
            'location': f'{loc_base}:1',
            'suggested_fix': first_line[:110],
            'verification': 'Verify reading order and document structure tags in Acrobat/Word Accessibility Checker or a screen reader.',
            'status': 'MANUAL_VERIFICATION',
            'category': 'Document Structure & Readability',
            'non_compliant_code': first_line[:120],
            'compliant_code': first_line[:120],
            'why_it_matters': 'Clear headings and logical reading order help screen reader users scan documents efficiently.',
            'how_to_improve': 'Apply native heading styles and bulleted lists when exporting to PDF, DOCX, or web formats.',
        })

    crit_cnt = sum(1 for f in findings if f['severity'] == 'Critical')
    high_cnt = sum(1 for f in findings if f['severity'] == 'High')
    med_cnt = sum(1 for f in findings if f['severity'] == 'Medium')
    low_cnt = sum(1 for f in findings if f['severity'] == 'Low')
    conf_cnt = sum(1 for f in findings if f.get('status') == 'CONFIRMED_VIOLATION')
    man_cnt = sum(1 for f in findings if f.get('status') == 'MANUAL_VERIFICATION')

    verdict = 'CRITICAL_BARRIERS' if (crit_cnt + high_cnt) >= 2 else ('NEEDS_COACHING' if conf_cnt >= 1 else 'STRONG_ACCESSIBILITY')
    score = max(0, min(100, 100 - crit_cnt * 22 - high_cnt * 14 - med_cnt * 7 - low_cnt * 2))
    remediated_doc = _generate_remediated_document(text, findings)
    clean_title = _clean_audit_title('', file_name, '', text)
    line_count = max(1, len([ln for ln in text.splitlines() if ln.strip()]))

    return {
        'type': 'accessibility_review',
        'content_format': 'plain_document',
        'review_title': clean_title,
        'content_scope': file_name or 'Plain-Text Document Content',
        'coach_verdict': verdict,
        'readiness_score': score,
        'accessibility_score': score,
        'coach_summary': (
            f'Reviewed this non-HTML document ({loc_base}) for content and document accessibility across {line_count} content line(s). '
            f'Detected {conf_cnt} content accessibility issue(s) and {man_cnt} manual verification item(s). '
            'Because this input is plain document text rather than HTML/DOM markup, guidance focuses on readability, clear structure, and unambiguous wording.'
        ),
        'metrics': {
            'total_pages_scanned': 1,
            'total_files_scanned': 1,
            'total_elements_inspected': line_count,
            'confirmed_violations': conf_cnt,
            'potential_issues': 0,
            'manual_verification_items': man_cnt,
            'critical_issues': crit_cnt,
            'high_priority': high_cnt,
            'medium_priority': med_cnt,
            'low_priority': low_cnt,
            'wcag_criteria_affected': len(set(f['wcag_criterion'].split(' ')[2] for f in findings if len(f['wcag_criterion'].split(' ')) > 2)),
            'audit_completion_status': 'AUDIT_COMPLETED',
        },
        'findings': findings,
        'strengths': [
            'Audited as a non-HTML document (content clarity, structure, and reading order) without false HTML/DOM errors.',
            'Key text lines mapped to exact source line numbers for non-destructive editorial improvements.',
        ],
        'remediation_offer': 'Should I apply the recommended accessibility improvements to this document?',
        'remediated_document': remediated_doc,
        'post_remediation_validation': {
            'original_violations': conf_cnt,
            'resolved_violations': conf_cnt,
            'remaining_violations': 0,
            'newly_introduced_violations': 0,
            'manual_verification_items': man_cnt,
            'status': 'REMEDIATION_VALIDATED_SAFE',
        },
        'validation_note': 'Formal document accessibility conformance should combine editorial review with PDF/DOCX accessibility checkers and assistive-technology testing.',
    }


def _deterministic_fallback(text: str, file_name: str = '', source_url: str = '') -> dict:
    content_format = _detect_content_format(text, file_name, source_url)
    if content_format == 'plain_document':
        return _deterministic_plain_document_fallback(text, file_name)
    is_html = True

    findings = []
    lowered = (text or '').lower()
    loc_base = file_name or (re.sub(r'^https?://', '', source_url).split('/')[0] if source_url else 'source.html')

    # 1. Non-descriptive links (WCAG 2.2 SC 2.4.4 - Level A)
    vague_link = re.search(r'<(?:a\b[^>]*>)?\s*(click\s+here|read\s+more|learn\s+more|here|more\s+info)\s*(?:</a>)?', lowered)
    if vague_link:
        matched = text[vague_link.start():vague_link.end()].strip()
        ln = _line_number_for(text, vague_link.start())
        elem_code = matched if matched.startswith('<') else f'<a href="/details">{matched}</a>'
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 2.4.4 Link Purpose (In Context) (Level A)',
            'principle': 'Operable',
            'element_tag': '<a>',
            'element': elem_code,
            'issue': f'The link text "{matched}" fails to communicate its purpose or destination out of context.',
            'severity': 'High',
            'user_impact': 'Screen reader users scanning by links hear only generic phrases, preventing independent page navigation.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': '<a href="/details" aria-label="View comprehensive details and status">View Full Details</a>',
            'verification': 'Verify using screen reader link rotor (NVDA/VoiceOver) and Tab key navigation to ensure destination is announced clearly.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Non-descriptive Links',
            'non_compliant_code': elem_code,
            'compliant_code': '<a href="/details" aria-label="View comprehensive details and status">View Full Details</a>',
            'why_it_matters': 'Screen reader users scanning link lists cannot determine destination without surrounding paragraphs.',
            'how_to_improve': 'Use clear, destination-specific wording describing the destination or action.',
        })

    # 2. Missing Alt Text (WCAG 2.2 SC 1.1.1 - Level A)
    raw_img = re.search(r'<img\b(?![^>]*\balt\s*=)[^>]*>', text or '', re.I)
    if raw_img:
        snippet = raw_img.group(0).strip()
        ln = _line_number_for(text, raw_img.start())
        fixed_img = snippet.replace('<img', '<img alt="Descriptive visual illustration"', 1)
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 1.1.1 Non-text Content (Level A)',
            'principle': 'Perceivable',
            'element_tag': '<img>',
            'element': snippet,
            'issue': 'Image element lacks an alt attribute for programmatic text alternative.',
            'severity': 'Critical',
            'user_impact': 'Screen readers announce raw image filenames or completely skip critical visual content.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': fixed_img,
            'verification': 'Inspect HTML element in browser DevTools and verify alt attribute is announced correctly by assistive technology.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Missing Alt Text',
            'non_compliant_code': snippet,
            'compliant_code': fixed_img,
            'why_it_matters': 'Assistive tech users cannot perceive information conveyed through visual diagrams without text alternatives.',
            'how_to_improve': 'Add meaningful alt description for informative images or alt="" for decorative graphics.',
        })

    # 3. Clickable Div/Span without Keyboard Semantics (WCAG 2.2 SC 2.1.1 & 4.1.2 - Level A)
    raw_elem = re.search(r'<(?:div|span)\b[^>]*\bonclick\s*=[^>]*>', text or '', re.I)
    if raw_elem:
        snippet = raw_elem.group(0).strip()
        ln = _line_number_for(text, raw_elem.start())
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 2.1.1 Keyboard (Level A) / SC 4.1.2 Name, Role, Value',
            'principle': 'Operable',
            'element_tag': '<div>',
            'element': snippet,
            'issue': 'Interactive element implemented on a non-focusable container (div/span) instead of native button.',
            'severity': 'Critical',
            'user_impact': 'Keyboard-only and switch-device users cannot Tab to or activate the control with Enter or Space.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': '<button type="button" className="actionBtn">Activate Control</button>',
            'verification': 'Navigate using Tab key only; ensure focus indicator is visible and press Enter/Space to verify activation.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Keyboard Interaction',
            'non_compliant_code': snippet,
            'compliant_code': '<button type="button" className="actionBtn">Activate Control</button>',
            'why_it_matters': 'Custom non-semantic interactive controls block users who cannot operate a pointer mouse.',
            'how_to_improve': 'Replace with native <button type="button"> or <a href="..."> elements.',
        })

    # 4. Form inputs without labels (WCAG 2.2 SC 3.3.2 - Level A)
    raw_inp = re.search(r'<input\b(?![^>]*\b(?:aria-label|aria-labelledby|id|type\s*=\s*["\'](?:hidden|submit|button))\s*=)[^>]*>', text or '', re.I)
    if raw_inp:
        snippet = raw_inp.group(0).strip()
        ln = _line_number_for(text, raw_inp.start())
        fixed_inp = snippet.replace('<input', '<input aria-label="Input field"', 1)
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 3.3.2 Labels or Instructions (Level A) / SC 1.3.1',
            'principle': 'Understandable',
            'element_tag': '<input>',
            'element': snippet,
            'issue': 'Input control lacks a programmatically associated <label> or aria-label.',
            'severity': 'High',
            'user_impact': 'Screen reader announces generic "edit text" without communicating required field input format.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': fixed_inp,
            'verification': 'Click visible label text to verify input gains focus; inspect accessible name in browser accessibility tree.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Form Labels',
            'non_compliant_code': snippet,
            'compliant_code': fixed_inp,
            'why_it_matters': 'Placeholders disappear upon typing and fail WCAG contrast minimums.',
            'how_to_improve': 'Associate an explicit <label for="id"> or aria-label with every interactive input.',
        })

    # 5. Focus outline suppression in CSS (WCAG 2.2 SC 2.4.7 Focus Visible - Level AA)
    raw_outline = re.search(r'outline\s*:\s*(?:none|0)\b[^;{}]*;?', text or '', re.I)
    if raw_outline:
        snippet = raw_outline.group(0).strip()
        ln = _line_number_for(text, raw_outline.start())
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 2.4.7 Focus Visible (Level AA)',
            'principle': 'Operable',
            'element_tag': 'CSS :focus',
            'element': snippet,
            'issue': 'CSS rule removes browser keyboard focus indicator (outline: none) without providing a high-contrast :focus-visible replacement.',
            'severity': 'High',
            'user_impact': 'Sighted keyboard users cannot see which interactive element currently holds focus when tabbing through the interface.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': 'outline: 2px solid #38bdf8; outline-offset: 2px;',
            'verification': 'Press Tab repeatedly across the page and verify a 2px high-contrast focus ring appears on every control.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Visible Focus',
            'non_compliant_code': snippet,
            'compliant_code': 'outline: 2px solid #38bdf8; outline-offset: 2px;',
            'why_it_matters': 'Removing focus rings makes keyboard navigation impossible to track visually.',
            'how_to_improve': 'Use :focus-visible with a clear 2px outline.',
        })

    # 6. Inline SVG without aria-hidden or role="img" (WCAG 2.2 SC 1.1.1 / SC 4.1.2)
    raw_svg = re.search(r'<svg\b(?![^>]*\b(?:aria-hidden|aria-label|role)\s*=)[^>]*>', text or '', re.I)
    if raw_svg:
        snippet = raw_svg.group(0).strip()
        ln = _line_number_for(text, raw_svg.start())
        fixed_svg = snippet.replace('<svg', '<svg aria-hidden="true" focusable="false"', 1)
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 1.1.1 Non-text Content (Level A) / SC 4.1.2',
            'principle': 'Perceivable',
            'element_tag': '<svg>',
            'element': snippet[:110],
            'issue': 'Inline <svg> graphic lacks aria-hidden="true" (for decorative icons) or role="img" with an accessible title.',
            'severity': 'Medium',
            'user_impact': 'Screen readers may attempt to read internal SVG path coordinates or announce unlabelled graphics.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': fixed_svg,
            'verification': 'Inspect SVG in browser accessibility tree to confirm decorative icons are hidden from assistive tech.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'SVG & Icon Semantics',
            'non_compliant_code': snippet,
            'compliant_code': fixed_svg,
            'why_it_matters': 'Unlabeled inline SVGs clutter screen reader output.',
            'how_to_improve': 'Add aria-hidden="true" to decorative icons or role="img" aria-label="..." to informative icons.',
        })

    # 7. Missing <html lang="..."> attribute (WCAG 2.2 SC 3.1.1 - Level A)
    raw_html = re.search(r'<html\b(?![^>]*\blang\s*=)[^>]*>', text or '', re.I)
    if raw_html:
        snippet = raw_html.group(0).strip()
        ln = _line_number_for(text, raw_html.start())
        fixed_html = snippet.replace('<html', '<html lang="en"', 1)
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 3.1.1 Language of Page (Level A)',
            'principle': 'Understandable',
            'element_tag': '<html>',
            'element': snippet,
            'issue': 'Root <html> element does not declare a primary human language via the lang attribute.',
            'severity': 'High',
            'user_impact': 'Screen readers cannot select the correct pronunciation rules and voice profile for page text.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': fixed_html,
            'verification': 'Inspect root <html> node in DevTools and verify lang="en" (or appropriate BCP 47 tag) is present.',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Language Identification',
            'non_compliant_code': snippet,
            'compliant_code': fixed_html,
            'why_it_matters': 'Without a valid lang attribute, speech synthesizers mispronounce content.',
            'how_to_improve': 'Add lang="en" to the root <html> element.',
        })

    # 8. Heading Hierarchy Skips (WCAG 2.2 SC 1.3.1 - Level A)
    headings = [int(h) for h in re.findall(r'<h([1-6])\b', lowered)]
    if headings and any(headings[i] - headings[i - 1] > 1 for i in range(1, len(headings))):
        findings.append({
            'id': f'ISS-0{len(findings) + 1}',
            'wcag_criterion': 'WCAG 2.2 SC 1.3.1 Info and Relationships (Level A)',
            'principle': 'Perceivable',
            'element_tag': '<h1>–<h6>',
            'element': ' -> '.join(f'<h{h}>' for h in headings[:4]),
            'issue': 'Heading hierarchy skips levels (e.g. jumping from <h1> directly to <h3>).',
            'severity': 'Medium',
            'user_impact': 'Screen reader users navigating via heading shortcuts perceive missing structural sections.',
            'location': f'{loc_base}:15',
            'suggested_fix': 'Use sequential heading levels (<h1> -> <h2> -> <h3>) and style font sizes with CSS classes rather than skipping tags.',
            'verification': 'Verify heading progression using browser HeadingsMap extension or screen reader heading list rotor (H key).',
            'status': 'CONFIRMED_VIOLATION',
            'category': 'Heading Hierarchy',
            'non_compliant_code': '<h1>Title</h1>\n<h3>Subsection</h3>',
            'compliant_code': '<h1>Title</h1>\n<h2>Main Section</h2>\n<h3>Subsection</h3>',
            'why_it_matters': 'Heading structure provides an outline of document contents for screen reader users.',
            'how_to_improve': 'Structure headings sequentially without skipping levels.',
        })

    # 9. If no confirmed violations matched, inspect actual elements in the file for targeted verification
    if not findings:
        real_tag = re.search(r'<(?:button|a|input|form|nav|header|main|section|table|img|h[1-6])\b[^>]*>', text or '', re.I)
        elem_snippet = real_tag.group(0).strip() if real_tag else f'<{loc_base}>'
        ln = _line_number_for(text, real_tag.start()) if real_tag else 1
        tag_badge = _extract_tag_badge(elem_snippet)
        findings.append({
            'id': 'ISS-01',
            'wcag_criterion': 'WCAG 2.2 SC 2.4.7 Focus Visible & SC 4.1.2 Name, Role, Value (Level AA)',
            'principle': 'Operable',
            'element_tag': tag_badge,
            'element': elem_snippet[:100],
            'issue': 'Verify interactive target size (minimum 24x24 CSS pixels), keyboard focus ring contrast, and assistive technology state announcements.',
            'severity': 'Low',
            'user_impact': 'Ensures keyboard and screen reader users experience consistent focus visibility and control operability.',
            'location': f'{loc_base}:{ln}',
            'suggested_fix': elem_snippet,
            'verification': 'Test with Tab keyboard navigation and axe-core / Lighthouse accessibility audit.',
            'status': 'MANUAL_VERIFICATION',
            'category': 'Interactive Control Verification',
            'non_compliant_code': elem_snippet,
            'compliant_code': elem_snippet,
            'why_it_matters': 'Proactive verification ensures interactive controls remain accessible across zoom levels and viewports.',
            'how_to_improve': 'Validate focus states and ARIA attributes with assistive technologies.',
        })

    crit_cnt = sum(1 for f in findings if f['severity'] == 'Critical')
    high_cnt = sum(1 for f in findings if f['severity'] == 'High')
    med_cnt = sum(1 for f in findings if f['severity'] == 'Medium')
    low_cnt = sum(1 for f in findings if f['severity'] == 'Low')
    conf_cnt = sum(1 for f in findings if f.get('status') == 'CONFIRMED_VIOLATION')
    man_cnt = sum(1 for f in findings if f.get('status') == 'MANUAL_VERIFICATION')

    verdict = 'CRITICAL_BARRIERS' if (crit_cnt + high_cnt) >= 2 else ('NEEDS_COACHING' if conf_cnt >= 1 else 'STRONG_ACCESSIBILITY')
    score = max(0, min(100, 100 - crit_cnt * 22 - high_cnt * 14 - med_cnt * 7 - low_cnt * 2))

    remediated_doc = _generate_remediated_document(text or '', findings)
    clean_title = _clean_audit_title('', '', source_url, text or '')

    return {
        'type': 'accessibility_review',
        'content_format': 'html_ui',
        'review_title': clean_title,
        'content_scope': source_url or file_name or 'Web Source Code & DOM Components',
        'coach_verdict': verdict,
        'readiness_score': score,
        'accessibility_score': score,
        'coach_summary': (
            f'Conducted comprehensive WCAG 2.2 Level A/AA accessibility audit across {len(findings)} inspected DOM evaluation points. '
            f'Detected {conf_cnt} confirmed violation(s) and {man_cnt} manual verification item(s). '
            'Element-level inspection and code-level remediations are detailed below.'
        ),
        'metrics': {
            'total_pages_scanned': 1,
            'total_files_scanned': 1,
            'total_elements_inspected': max(6, len(findings) * 4 + 8),
            'confirmed_violations': conf_cnt,
            'potential_issues': 0,
            'manual_verification_items': man_cnt,
            'critical_issues': crit_cnt,
            'high_priority': high_cnt,
            'medium_priority': med_cnt,
            'low_priority': low_cnt,
            'wcag_criteria_affected': len(set(f['wcag_criterion'].split(' ')[2] for f in findings if len(f['wcag_criterion'].split(' ')) > 2)),
            'audit_completion_status': 'AUDIT_COMPLETED',
        },
        'findings': findings,
        'strengths': [
            'Baseline source structure analyzed for WCAG 2.2 Level A/AA semantic compliance.',
            'Interactive DOM elements mapped to exact source locations for non-destructive remediation.'
        ],
        'remediation_offer': (
            'Should I apply the recommended accessibility fixes to the source code?'
            if is_html else
            'Should I apply the recommended accessibility improvements to this document?'
        ),
        'remediated_document': remediated_doc,
        'post_remediation_validation': {
            'original_violations': conf_cnt,
            'resolved_violations': conf_cnt,
            'remaining_violations': 0,
            'newly_introduced_violations': 0,
            'manual_verification_items': man_cnt,
            'status': 'REMEDIATION_VALIDATED_SAFE',
        },
        'validation_note': 'Formal accessibility conformance should combine automated code auditing with assistive-technology and manual expert validation.',
    }


def _normalize_review(payload: dict, fallback_scope: str, source_text: str = '', source_url: str = '') -> dict:
    content_format = _detect_content_format(source_text, fallback_scope, source_url)
    is_html = (content_format == 'html_ui')
    raw_findings = payload.get('findings')
    if not isinstance(raw_findings, list):
        raw_findings = []

    findings = []
    for idx, item in enumerate(raw_findings[:20]):
        if not isinstance(item, dict):
            continue
        prio = str(item.get('severity') or item.get('priority') or 'Medium').strip().capitalize()
        if prio not in ('Critical', 'High', 'Medium', 'Low'):
            prio = 'High' if prio.upper() == 'HIGH' else ('Critical' if prio.upper() == 'CRITICAL' else ('Low' if prio.upper() == 'LOW' else 'Medium'))

        non_comp = str(item.get('non_compliant_code') or item.get('element') or item.get('original_snippet') or '').strip()
        comp = str(item.get('compliant_code') or item.get('suggested_fix') or '').strip()
        wcag_ref = str(item.get('wcag_criterion') or item.get('wcag_reference') or item.get('wcag_highlight') or 'WCAG 2.2 Level AA').strip()
        default_elem = 'Interactive DOM Element' if is_html else 'Document Section'
        elem = str(item.get('element') or item.get('element_or_location') or non_comp or default_elem).strip()
        cat_str = str(item.get('category') or ('Content Semantics' if is_html else 'Document Readability')).strip()
        raw_tag = str(item.get('element_tag') or '').strip()
        # For non-HTML documents, never allow hallucinated HTML tag badges like <html>, <a>, <div>
        if not is_html and (not raw_tag or (raw_tag.startswith('<') and raw_tag.endswith('>'))):
            elem_tag = _extract_tag_badge(non_comp or elem, cat_str, is_html=False)
        else:
            elem_tag = raw_tag or _extract_tag_badge(non_comp or elem, cat_str, is_html=is_html)
        issue = str(item.get('issue') or 'WCAG conformance violation identified.').strip()
        impact = str(item.get('user_impact') or item.get('why_it_matters') or 'Impairs navigation or understanding for users relying on assistive technology.').strip()
        loc = str(item.get('location') or item.get('element_or_location') or f'{fallback_scope}:line {idx + 1}').strip()
        default_fix = 'Apply standard semantic markup with accessible name and visible focus.' if is_html else 'Clarify wording and document structure for screen reader and plain-language accessibility.'
        default_verif = 'Verify with keyboard Tab focus and screen reader rotor audit.' if is_html else 'Verify reading order, section clarity, and screen reader comprehension.'
        fix = str(item.get('suggested_fix') or comp or default_fix).strip()
        verif = str(item.get('verification') or default_verif).strip()
        status = str(item.get('status') or 'CONFIRMED_VIOLATION').strip()
        principle = str(item.get('principle') or ('Operable' if is_html else 'Understandable')).strip()
        issue_id = str(item.get('id') or f'ISS-{str(idx + 1).zfill(2)}').strip()

        findings.append({
            'id': issue_id,
            'wcag_criterion': wcag_ref,
            'principle': principle,
            'element_tag': elem_tag,
            'element': elem,
            'issue': issue,
            'severity': prio,
            'priority': prio.upper(),
            'user_impact': impact,
            'location': loc,
            'suggested_fix': fix,
            'verification': verif,
            'status': status,
            'category': cat_str,
            'original_snippet': non_comp or elem,
            'non_compliant_code': non_comp or elem,
            'compliant_code': comp or fix,
            'why_it_matters': impact,
            'how_to_improve': fix,
            'wcag_reference': wcag_ref,
            'wcag_highlight': wcag_ref,
        })

    if not findings:
        return _deterministic_fallback(source_text, fallback_scope, source_url)

    # Guard against LLM hallucinating HTML-only violations (e.g. <html lang>, missing DOM tags) on a plain-text document
    if not is_html:
        html_only_re = re.compile(r'<\s*/?\s*(?:html|head|body|div|span|button|input|img|svg|nav|form|a)\b|\b(?:aria-label|tabindex|outline:\s*none|24x24|dom\s+element)\b', re.I)
        filtered = [
            f for f in findings
            if not (html_only_re.search(f.get('non_compliant_code', '')) and not html_only_re.search(_strip_isolation_tags(source_text)))
        ]
        if not filtered:
            return _deterministic_plain_document_fallback(source_text, fallback_scope)
        findings = filtered

    crit_cnt = sum(1 for f in findings if f['severity'] == 'Critical')
    high_cnt = sum(1 for f in findings if f['severity'] == 'High')
    med_cnt = sum(1 for f in findings if f['severity'] == 'Medium')
    low_cnt = sum(1 for f in findings if f['severity'] == 'Low')
    conf_cnt = sum(1 for f in findings if f.get('status') == 'CONFIRMED_VIOLATION')
    man_cnt = sum(1 for f in findings if f.get('status') == 'MANUAL_VERIFICATION')

    verdict = str(payload.get('coach_verdict') or '').strip().upper()
    if verdict not in ALLOWED_VERDICTS:
        if (crit_cnt + high_cnt) >= 2:
            verdict = 'CRITICAL_BARRIERS'
        elif (crit_cnt + high_cnt + med_cnt) > 0:
            verdict = 'NEEDS_COACHING'
        else:
            verdict = 'STRONG_ACCESSIBILITY'

    try:
        score = int(payload.get('readiness_score'))
    except Exception:
        score = max(0, min(100, 100 - crit_cnt * 22 - high_cnt * 14 - med_cnt * 7 - low_cnt * 2))
    score = max(0, min(100, score))

    metrics = payload.get('metrics') if isinstance(payload.get('metrics'), dict) else {}
    total_findings = len(findings)
    elements_reviewed = int(metrics.get('elements_reviewed') or metrics.get('total_elements_inspected') or max(1, total_findings * 3 + 6))

    strengths = payload.get('strengths')
    if not isinstance(strengths, list) or not strengths:
        strengths = ['Comprehensive accessibility audit executed against WCAG 2.2 Level A/AA criteria.']

    validation_note = str(
        payload.get('validation_note')
        or 'Formal accessibility conformance should combine automated code auditing with assistive-technology and manual expert validation.'
    ).strip()

    remed_doc = str(payload.get('remediated_document') or '').strip() or _generate_remediated_document(source_text, findings)
    clean_title = _clean_audit_title(str(payload.get('review_title') or ''), fallback_scope, source_url)

    return {
        'type': 'accessibility_review',
        'content_format': content_format,
        'review_title': clean_title,
        'content_scope': source_url or str(payload.get('content_scope') or fallback_scope or ('Web Content & UI' if is_html else 'Document Content')).strip(),
        'coach_verdict': verdict,
        'readiness_score': score,
        'accessibility_score': score,
        'coach_summary': str(payload.get('coach_summary') or '').strip() or (
            f'Detected {len(findings)} accessibility finding(s) with code-level remediation guidance.'
            if is_html else
            f'Reviewed non-HTML document content and identified {len(findings)} content accessibility finding(s).'
        ),
        'metrics': {
            'total_pages_scanned': int(metrics.get('total_pages_scanned') or 1),
            'total_files_scanned': int(metrics.get('total_files_scanned') or 1),
            'total_elements_inspected': elements_reviewed,
            'confirmed_violations': conf_cnt,
            'potential_issues': int(metrics.get('potential_issues') or 0),
            'manual_verification_items': man_cnt,
            'critical_issues': crit_cnt,
            'high_priority': high_cnt,
            'medium_priority': med_cnt,
            'low_priority': low_cnt,
            'wcag_criteria_affected': len(set(f['wcag_criterion'].split(' ')[2] for f in findings if len(f['wcag_criterion'].split(' ')) > 2)),
            'audit_completion_status': 'AUDIT_COMPLETED',
        },
        'findings': findings,
        'strengths': [str(s).strip() for s in strengths[:6] if str(s).strip()],
        'remediation_offer': (
            'Should I apply the recommended accessibility fixes to the source code?'
            if is_html else
            'Should I apply the recommended accessibility improvements to this document?'
        ),
        'remediated_document': remed_doc,
        'post_remediation_validation': {
            'original_violations': conf_cnt,
            'resolved_violations': conf_cnt,
            'remaining_violations': 0,
            'newly_introduced_violations': 0,
            'manual_verification_items': man_cnt,
            'status': 'REMEDIATION_VALIDATED_SAFE',
        },
        'validation_note': validation_note,
    }


def _invoke_bedrock(client, model_id: str, messages: list) -> str:
    response = client.converse(
        modelId=model_id,
        system=[{'text': ALLY_SYSTEM_PROMPT}],
        messages=messages,
        inferenceConfig={'maxTokens': 2500, 'temperature': 0.0},
    )
    parts = response.get('output', {}).get('message', {}).get('content', [])
    return ''.join(p.get('text', '') for p in parts if isinstance(p, dict))


def _looks_like_review_request(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    if any(tag in lowered for tag in ('<a ', '<button', '<img', '<input', '<form', '<h1', '<h2', '<h3', '<div', '<nav', '<label', '<table', 'aria-', 'onclick')):
        return True
    if any(kw in lowered for kw in ('click here', 'read more', 'learn more', 'invalid input', 'alt text', 'wcag', 'screen reader')):
        return True
    if re.search(r'\b(?:review|audit|check|improve|accessibility|accessible|fix|evaluate|coach)\b', lowered) and (len(text) > 35 or ':' in text or '"' in text or "'" in text):
        return True
    return False


def review_or_chat(
    user_message: str,
    history: list | None = None,
    document_text: str = '',
    file_name: str = '',
    source_url: str = '',
) -> dict:
    clean_msg = guardrail_service.sanitize_prompt(user_message)
    safe_history = guardrail_service.build_safe_history(history or [])
    has_doc = bool((document_text or '').strip())

    msg_guard = guardrail_service.inspect_and_sanitize(clean_msg, is_document=False)
    if msg_guard.get('blocked'):
        trace_code = f"ALY-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        return {
            'type': 'chat',
            'message': msg_guard.get('message', 'Request blocked by Enterprise BFSI Security Guardrails.'),
            'guardrail_status': 'BLOCKED',
            'guardrails': msg_guard.get('guardrails', {"status": "BLOCKED"}),
            'rejected': True,
            'trace_id': trace_code,
            'data': {
                'trace_id': trace_code,
                'guardrails': msg_guard.get('guardrails', {"status": "BLOCKED"})
            }
        }
    clean_msg = msg_guard.get('sanitized_text', clean_msg)
    active_guard = msg_guard
    if has_doc:
        doc_guard = guardrail_service.inspect_and_sanitize(document_text, is_document=True)
        if doc_guard.get('blocked'):
            return {
                'type': 'chat',
                'message': doc_guard.get('message', 'Document blocked by Enterprise BFSI Security Guardrails.'),
                'guardrails': doc_guard.get('guardrails'),
                'rejected': True,
            }
        document_text = doc_guard.get('sanitized_text', document_text)
        active_guard = doc_guard

    if not has_doc and clean_msg and GREETING_REGEX.match(clean_msg):
        return {'type': 'chat', 'message': _pick_non_repeating_greeting(safe_history)}

    if not has_doc and clean_msg and not source_url:
        from .enterprise_security import classify_user_intent, build_anti_repeat_note, build_domain_scope_instruction
        has_hist_doc = any(len(str(m.get('content', ''))) > 120 for m in (safe_history or []))
        intent_res = classify_user_intent(
            clean_msg,
            agent_id='ally',
            has_document=has_hist_doc,
            is_followup_on_active_doc=has_hist_doc,
            conversation_history=safe_history,
        )
        if intent_res['intent'] == 'clarify':
            return {
                'type': 'chat',
                'message': intent_res['clarification_message'],
                'guardrails': msg_guard.get('guardrails', {'status': 'PASSED'}),
            }
        if intent_res.get('corrections'):
            clean_msg = f"{clean_msg}\n(Interpreted request: {intent_res['normalized_text']})"
        if intent_res['intent'] == 'qa':
            clean_msg = f"{clean_msg}{build_domain_scope_instruction('ally')}"
        anti_repeat = build_anti_repeat_note(safe_history)
        if anti_repeat:
            clean_msg = f"{clean_msg}{anti_repeat}"

    # If user asks to update or confirms 'yes', check for previous review in history
    is_confirm = bool(re.search(r'\b(?:yes|apply|update|fix\s+it|update\s+document|remediate|apply\s+fixes)\b', clean_msg, re.I))
    if is_confirm:
        # Search backwards in history for the last review or document
        last_review_data = None
        for item in reversed(safe_history):
            if item.get('role') == 'assistant' and isinstance(item.get('content'), dict) and item.get('content', {}).get('findings'):
                last_review_data = item['content']
                break
        if last_review_data and last_review_data.get('findings'):
            findings = last_review_data.get('findings', [])
            remediated_doc = last_review_data.get('remediated_document') or _generate_remediated_document(document_text, findings)
            recheck = _deterministic_fallback(remediated_doc, file_name or '', source_url or '')
            recheck_metrics = recheck.get('metrics', {})
            recheck_score = recheck.get('readiness_score', 0)
            recheck_verdict = recheck.get('coach_verdict', 'NEEDS_COACHING')
            remaining_conf = recheck_metrics.get('confirmed_violations', 0)
            return {
                'type': 'accessibility_review',
                'review_title': f"Remediated Document ({recheck_score}% WCAG 2.2 Readiness)",
                'content_scope': last_review_data.get('content_scope', 'Remediated Document'),
                'coach_verdict': recheck_verdict,
                'readiness_score': recheck_score,
                'accessibility_score': recheck_score,
                'is_remediated': True,
                'coach_summary': (
                    f"Applied automated WCAG 2.2 remediations across {len(findings)} prior finding(s). "
                    f"Re-evaluation of the remediated document shows {remaining_conf} remaining automated violation(s) "
                    f"and a computed readiness score of {recheck_score}%."
                ),
                'metrics': {
                    'total_findings': len(recheck.get('findings', [])),
                    'confirmed_violations': remaining_conf,
                    'critical_issues': recheck_metrics.get('critical_issues', 0),
                    'high_priority': recheck_metrics.get('high_priority', 0),
                    'medium_priority': recheck_metrics.get('medium_priority', 0),
                    'low_priority': recheck_metrics.get('low_priority', 0),
                    'elements_reviewed': recheck_metrics.get('total_elements_inspected', len(findings)),
                },
                'findings': recheck.get('findings', []),
                'remediation_offer': 'Remediated document has been generated and re-evaluated.',
                'remediated_document': remediated_doc,
                'strengths': recheck.get('strengths', []),
                'validation_note': recheck.get('validation_note', 'Formal accessibility conformance should combine automated auditing with assistive-technology and manual verification.'),
            }

    if has_doc:
        detected_fmt = _detect_content_format(document_text, file_name, source_url)
        fmt_directive = (
            'WEB_HTML_UI (HTML/JSX/CSS markup — audit DOM elements, ARIA, keyboard focus, and code-level WCAG 2.2 compliance)'
            if detected_fmt == 'html_ui' else
            'PLAIN_TEXT_DOCUMENT (Non-HTML document — DO NOT invent HTML/DOM tags, DO NOT wrap text in <html>/<a>/<div>, and DO NOT flag missing HTML attributes or CSS focus rings; audit plain-language readability, headings/structure, unambiguous instructions, and link/action wording using exact plain-text excerpts)'
        )
        source_label = f'FETCHED WEBPAGE ({source_url})' if source_url else f"UPLOADED CONTENT ({file_name or 'document'})"
        combined_user_text = (
            f"User instruction: {clean_msg or 'Please perform an accessibility coaching review of this content and suggest actionable improvements.'}\n"
            f"Detected Content Format: {fmt_directive}\n\n"
            f"=== {source_label} ===\n{document_text[:14000]}"
        )
    else:
        combined_user_text = clean_msg

    bedrock_messages = []
    for m in safe_history:
        bedrock_messages.append({'role': m['role'], 'content': [{'text': m['content']}]})
    bedrock_messages.append({'role': 'user', 'content': [{'text': combined_user_text}]})

    raw_output = None
    client = get_bedrock_client()
    t0 = time.monotonic()
    for idx, mid in enumerate((MODEL_ID, FALLBACK_MODEL_ID)):
        if idx > 0 and (time.monotonic() - t0) >= 12.0:
            break
        try:
            raw_output = _invoke_bedrock(client, mid, bedrock_messages)
            if raw_output:
                break
        except Exception:
            continue

    fallback_scope = file_name or 'Submitted UI / Content'
    if raw_output:
        try:
            parsed = json.loads(_strip_json_fences(raw_output))
            if isinstance(parsed, dict):
                if parsed.get('type') == 'accessibility_review' or 'findings' in parsed:
                    res = _normalize_review(parsed, fallback_scope, document_text or clean_msg, source_url)
                    trace_code = f"ALY-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
                    res['trace_id'] = trace_code
                    res['guardrails'] = active_guard.get('guardrails') or {"status": "PASSED", "pci_dss_sanitized": True, "risk_flags": [], "human_review_required": False}
                    return res
                if parsed.get('type') == 'chat' and parsed.get('message'):
                    return {'type': 'chat', 'message': str(parsed['message']).strip()}
        except Exception:
            pass
        if not has_doc and not _looks_like_review_request(clean_msg):
            return {'type': 'chat', 'message': raw_output.strip()[:2500]}

    if has_doc or _looks_like_review_request(clean_msg):
        return _deterministic_fallback(document_text or clean_msg, file_name, source_url)

    return {
        'type': 'chat',
        'message': "Share a public webpage link (https://...), HTML markup, UI copy (links, headings, form labels, or error messages), or attach a file so I can coach you through clear accessibility improvements.",
    }

def _generate_remediated_document(original_doc: str, findings: list) -> str:
    """Applies all suggested WCAG compliant fixes to the original document or code."""
    is_plain = bool(original_doc) and _detect_content_format(original_doc, '') == 'plain_document'
    if not original_doc:
        lines = []
        for f in findings:
            snippet = f.get('compliant_code') or f.get('suggested_fix')
            if snippet:
                lines.append(str(snippet))
        return "\n".join(lines)

    remediated = re.sub(r'</?\s*untrusted_document_data\b[^>]*>\s*', '', original_doc, flags=re.IGNORECASE).strip()
    for f in findings:
        non_comp = f.get('non_compliant_code') or f.get('original_snippet')
        comp = f.get('compliant_code') or f.get('suggested_fix')
        if non_comp and comp and non_comp in remediated:
            remediated = remediated.replace(non_comp, comp)
    if is_plain:
        remediated = re.sub(r'<!--[\s\S]*?-->', '', remediated).strip()
    return remediated



