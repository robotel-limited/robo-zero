#!/usr/bin/env python3
"""Map extracted Liliana documents onto robo-med /intake schema via nemotron-bolt local.

Standalone script (httpx + stdlib + pyyaml only). No imports from r0 internals.

Usage:
    python3 scripts/liliana_intake_map.py [--input PATH] [--output PATH]
        [--post] [--only RELPATH] [--skip-llm-cache] [--dry-run] [--limit N]
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
_cfg = yaml.safe_load((ROOT / "conf/settings.yaml").read_text())
ROBO_MED_BASE = _cfg["robo_med"]["base_url"]
EMAIL = _cfg["robo_med"]["default_patient_email"]

LLM_ENDPOINT = "http://10.22.22.3:8097/v1/chat/completions"
LLM_MODEL = "nemotron-bolt"
LLM_TIMEOUT = 120.0

DEFAULT_INPUT = ROOT / "workdir/liliana_intake/extracted.json"
DEFAULT_OUTPUT = ROOT / "workdir/liliana_intake/mapped_episodes.json"

SYSTEM_PROMPT = (
    "Ești un extractor de date medicale. Din documentul medical românesc primit, extrage date structurate.\n"
    "Întoarce STRICT JSON valid (fără text extra, fără markdown code blocks), cu câmpurile:\n"
    '- episode_date: "YYYY-MM-DD" — data reală a documentului (data recoltării/examinării explicită din text, '
    "NU data din metadate); dacă nu găsești o dată explicită în text, pune null\n"
    '- symptoms: array de {"text": string, "since": string optional} — simptome menționate\n'
    '- labs: array de {"name": string, "value": number optional, "value_text": string optional, '
    '"unit": string optional, "date": "YYYY-MM-DD" optional} — analize cu valori concrete\n'
    '- treatment: array de {"kind": "medication" sau "procedure", "name": string, "details": string optional}\n'
    "- conditions: array de string — afecțiuni cronice/diagnostice menționate\n"
    "- allergies: array de string\n"
    "- skip_reason: string sau null — dacă documentul e o listă de analize prescrise (fără rezultate/valori), "
    'pune "prescription_list_no_values"; altfel null\n'
    "\nReguli:\n"
    "- labs: include NUMAI analize cu valori numerice sau text-rezultat explicit. O listă de nume de analize "
    'fără rezultate (ex: "GLICEMIE BAZALĂ; INSULINĂ BAZALĂ;") → labs=[] și skip_reason="prescription_list_no_values".\n'
    "- Valori cu virgulă românească (ex: \"3,25\") → float cu punct (3.25).\n"
    '- Date românești (ex: "29.02.2024", "29 feb.2024", "29 februarie 2024") → "YYYY-MM-DD".\n'
    "- Dacă există mai multe date în document, folosește data recoltării/examinării (nu data rezultatelor sau printului)."
)

_MEDICAL_UNITS = re.compile(
    r"\d[\d,\.]*\s*(?:mg|µg|g|U/L|UI|mmol|µmol|mEq|mIU|µIU|IU|ng|pg|nmol|pmol|%|mOsm|fl|fL|g/L|mg/dL|mg/L|mmHg)",
    re.IGNORECASE,
)


def _has_medical_numbers(text: str) -> bool:
    return bool(_MEDICAL_UNITS.search(text))


def _strip_code_block(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s.rstrip())
    return s.strip()


def _call_llm(text: str, _api_key: str = "") -> dict:
    body = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "temperature": 0,
    }
    with httpx.Client(timeout=LLM_TIMEOUT) as client:
        resp = client.post(LLM_ENDPOINT, json=body)
    resp.raise_for_status()
    raw = resp.json()["choices"][0]["message"]["content"]
    return json.loads(_strip_code_block(raw))


def _normalize_labs(labs) -> list:
    """robo-med requires labs[N].unit; the LLM sometimes omits it. Default to ""."""
    out = []
    for lab in labs or []:
        if isinstance(lab, dict):
            lab = dict(lab)
            if lab.get("unit") is None:
                lab["unit"] = ""
        out.append(lab)
    return out


def _build_intake(parsed: dict, mtime: str, email: str) -> dict:
    episode_date = parsed.get("episode_date") or mtime[:10]
    return {
        "email": email,
        "synthetic": True,
        "birth_year": 1957,
        "sex": "F",
        "pregnant": False,
        "episode_date": episode_date,
        "symptoms": parsed.get("symptoms") or [],
        "labs": _normalize_labs(parsed.get("labs")),
        "treatment": parsed.get("treatment") or [],
        "conditions": parsed.get("conditions") or [],
        "allergies": parsed.get("allergies") or [],
    }


def _post_intake(payload: dict) -> str:
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(f"{ROBO_MED_BASE}/intake", json=payload)
    if not resp.is_success:
        return f"error HTTP {resp.status_code}: {resp.text[:200]}"
    return resp.json()


def _process(doc: dict) -> dict:
    relpath = doc["relpath"]
    mtime = doc["mtime"]
    text = doc.get("text", "")
    char_count = doc.get("char_count", len(text))

    entry = {
        "source_file": relpath,
        "mtime": mtime,
        "episode_date": mtime[:10],
        "valid": False,
        "skip_reason": None,
        "pillars_count": 0,
        "intake_payload": None,
        "robo_med_response": None,
    }

    if char_count < 100 and not _has_medical_numbers(text):
        entry["skip_reason"] = "no_extractable_data"
        return entry

    try:
        parsed = _call_llm(text)
    except Exception as exc:
        entry["skip_reason"] = f"error: {str(exc)[:120]}"
        return entry

    if not isinstance(parsed, dict):
        entry["skip_reason"] = "llm_parse_error"
        return entry

    if parsed.get("skip_reason"):
        entry["skip_reason"] = parsed["skip_reason"]
        return entry

    intake = _build_intake(parsed, mtime, EMAIL)
    entry["episode_date"] = intake["episode_date"]
    entry["intake_payload"] = intake

    pillars = sum([bool(intake["symptoms"]), bool(intake["labs"]), bool(intake["treatment"])])
    entry["pillars_count"] = pillars

    if pillars >= 1:
        entry["valid"] = True

    return entry


def _load_existing(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if isinstance(data, list):
            return {e["source_file"]: e for e in data if isinstance(e, dict) and "source_file" in e}
    except Exception:
        pass
    return {}


def main():
    import datetime

    p = argparse.ArgumentParser(description="Map extracted docs to robo-med /intake")
    p.add_argument("--input", default=str(DEFAULT_INPUT))
    p.add_argument("--output", default=str(DEFAULT_OUTPUT))
    p.add_argument("--post", action="store_true", help="POST valid episodes to robo-med")
    p.add_argument("--dry-run", action="store_true", help="alias for no --post (default safe)")
    p.add_argument("--only", default=None, help="process only doc with this relpath")
    p.add_argument("--limit", type=int, default=None, help="process at most N docs")
    p.add_argument("--skip-llm-cache", action="store_true")
    args = p.parse_args()

    # --dry-run is the inverse of --post; either flag is fine
    do_post = args.post and not args.dry_run

    docs = json.loads(Path(args.input).read_text())
    docs = [d for d in docs if d.get("status") == "extracted"]

    output_path = Path(args.output)
    cache = {} if args.skip_llm_cache else _load_existing(output_path)

    if args.only:
        docs = [d for d in docs if d["relpath"] == args.only]
    if args.limit is not None:
        docs = docs[: max(0, args.limit)]

    results_map = dict(cache)
    valid_count = skipped_count = 0

    for i, doc in enumerate(docs, 1):
        relpath = doc["relpath"]
        cached = cache.get(relpath)
        # Use cache only if entry was already processed (has skip_reason or valid flag set)
        if cached and not args.skip_llm_cache and (cached.get("valid") or cached.get("skip_reason")):
            entry = cached
        else:
            entry = _process(doc)

        if do_post and entry["valid"] and entry.get("robo_med_response") is None:
            entry["robo_med_response"] = _post_intake(entry["intake_payload"])

        results_map[relpath] = entry
        status = "valid" if entry["valid"] else f"skipped({entry.get('skip_reason','')})"
        print(f"[{i}/{len(docs)}] {relpath} -> {status}", flush=True)
        if entry["valid"]:
            valid_count += 1
        else:
            skipped_count += 1

    # Preserve order: all extracted docs, in original order
    all_docs = json.loads(Path(args.input).read_text())
    all_relpath = [d["relpath"] for d in all_docs if d.get("status") == "extracted"]
    ordered = [results_map[r] for r in all_relpath if r in results_map]

    total = valid_count + skipped_count
    summary = {
        "run_date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "dry_run": not do_post,
        "total_processed": total,
        "valid": valid_count,
        "skipped": skipped_count,
        "results": ordered,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))

    print(f"Output: {output_path}")
    print(f"Summary: valid={valid_count} skipped={skipped_count} total={total} dry_run={not do_post}")


if __name__ == "__main__":
    main()
