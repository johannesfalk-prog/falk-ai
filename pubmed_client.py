import os
import re
from typing import Any, Dict, List, Optional
import requests

ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

RESEARCH_TRIGGER_KEYWORDS = (
    "pubmed",
    "studie",
    "studier",
    "forskning",
    "forsknings",
    "evidens",
    "vetenskap",
    "vetenskaplig",
    "metaanalys",
    "meta-analys",
    "klinisk",
    "kliniska",
    "artikel",
    "artiklar",
    "källa",
    "källor",
    "referens",
    "referenser",
    "study",
    "studies",
    "research",
    "evidence",
    "trial",
    "trials",
)


def should_fetch_pubmed(
    user_message: str,
    safety_flags: Optional[Dict[str, Any]] = None,
    focus_sliders: Optional[Dict[str, Any]] = None,
) -> bool:
    msg = (user_message or "").strip()
    if not msg:
        return False

    flags = safety_flags or {}
    safety_text = str(flags.get("safety_instructions") or "")
    if (
        bool(flags.get("is_crisis"))
        or flags.get("risk_level") == "high"
        or "PROFESSIONELL GRÄNSDRAGNING" in safety_text
    ):
        return False

    msg_lower = msg.lower()
    if any(kw in msg_lower for kw in RESEARCH_TRIGGER_KEYWORDS):
        return True

    if isinstance(focus_sliders, dict):
        for key, val in focus_sliders.items():
            key_l = str(key).lower()
            if any(token in key_l for token in ("evidens", "forskning", "kunskap", "vetenskap")):
                try:
                    if float(val) >= 50:
                        return True
                except (TypeError, ValueError):
                    pass

    return False


def _clean_query(user_message: str) -> str:
    cleaned = re.sub(r"[^\w\s\-]", " ", user_message or "", flags=re.UNICODE)
    tokens = [t.strip() for t in cleaned.split() if len(t.strip()) > 2]
    return " ".join(tokens[:8]).strip()


def _extract_doi(article_ids: Any, elocation_id: str = "") -> Optional[str]:
    if isinstance(article_ids, list):
        for item in article_ids:
            if isinstance(item, dict) and str(item.get("idtype", "")).lower() == "doi":
                doi_val = str(item.get("value") or "").strip()
                if doi_val:
                    return doi_val
    doi_match = re.search(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", elocation_id or "")
    return doi_match.group(0) if doi_match else None


def fetch_pubmed_sources(
    user_message: str,
    max_results: int = 3,
    timeout_sec: float = 4.5,
) -> List[Dict[str, Any]]:
    query = _clean_query(user_message)
    if not query:
        return []

    common_params: Dict[str, Any] = {
        "db": "pubmed",
        "retmode": "json",
    }
    api_key = (os.environ.get("NCBI_API_KEY") or "").strip()
    email = (os.environ.get("NCBI_EMAIL") or "").strip()
    if api_key:
        common_params["api_key"] = api_key
    if email:
        common_params["email"] = email

    search_params = dict(common_params)
    search_params.update({
        "term": query,
        "retmax": max(1, min(int(max_results), 5)),
        "sort": "relevance",
    })

    try:
        s_resp = requests.get(ESEARCH_URL, params=search_params, timeout=timeout_sec)
        s_resp.raise_for_status()
        s_json = s_resp.json()
        raw_ids = ((s_json.get("esearchresult") or {}).get("idlist")) or []
        pmids = [str(pid).strip() for pid in raw_ids if re.fullmatch(r"\d+", str(pid).strip())]
        if not pmids:
            return []

        sum_params = dict(common_params)
        sum_params["id"] = ",".join(pmids)

        m_resp = requests.get(ESUMMARY_URL, params=sum_params, timeout=timeout_sec)
        m_resp.raise_for_status()
        m_json = m_resp.json()
        result_map = m_json.get("result") or {}

        verified_sources: List[Dict[str, Any]] = []
        for pmid in pmids:
            item = result_map.get(pmid)
            if not isinstance(item, dict):
                continue

            # Strikt validering: kräver numeriskt PMID och icke-tom titel
            valid_pmid = str(item.get("uid") or pmid).strip()
            if not re.fullmatch(r"\d+", valid_pmid):
                continue
            title = re.sub(r"\s+", " ", str(item.get("title") or "").strip()).rstrip(".")
            if not title:
                continue

            authors_raw = item.get("authors") or []
            authors: List[str] = []
            if isinstance(authors_raw, list):
                for a in authors_raw[:3]:
                    if isinstance(a, dict) and str(a.get("name") or "").strip():
                        authors.append(str(a["name"]).strip())

            pubdate = str(item.get("pubdate") or "").strip()
            year_match = re.search(r"\b(19|20)\d{2}\b", pubdate)
            year = year_match.group(0) if year_match else (pubdate[:4] if pubdate else "")

            journal = str(item.get("source") or "").strip()
            doi = _extract_doi(item.get("articleids"), str(item.get("elocationid") or ""))
            url = f"https://pubmed.ncbi.nlm.nih.gov/{valid_pmid}/"

            verified_sources.append({
                "pmid": valid_pmid,
                "title": title,
                "authors": authors,
                "year": year,
                "journal": journal,
                "doi": doi,
                "url": url,
            })

        return verified_sources
    except Exception as exc:
        print("⚠️ PubMed fetch skipped/failed:", exc)
        return []
