import os
import re
from typing import List, Dict, Any, Optional
from openai import OpenAI
from supabase import create_client
from dotenv import load_dotenv

load_dotenv()

openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
supabase_url = os.getenv("SUPABASE_URL", "")
supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

supabase = None
if supabase_url.startswith("http") and supabase_key:
    try:
        supabase = create_client(supabase_url, supabase_key)
    except Exception as e:
        print(f"[Varning] Supabase vector client kunde inte starta: {e}")

DEVELOPMENT_AREAS: List[str] = [
    "Hälsa & Träning",
    "Jobb & Karriär",
    "Finans",
    "Spiritualitet",
    "Intim relation",
    "Personlig utveckling",
    "Ägodelar",
    "Familj",
]

LIFE_DIMENSIONS: List[str] = [
    "Värderingar",
    "Övertygelser",
    "Personlighet",
    "Intressen och hobby",
    "Drivkrafter",
    "Behov",
    "Erfarenheter",
    "Relationer",
    "Identitet",
    "Känsloliv",
    "Tankemönster",
    "Beteenden",
    "Drömmar och ambitioner",
    "Livsåskådning",
    "Förmågor",
]

_AREA_KEYWORDS: Dict[str, List[str]] = {
    "Jobb & Karriär": ["jobb", "jobbet", "karriär", "arbete", "chef", "team", "roll", "kollega", "projekt", "ledarskap", "kontor", "anställd"],
    "Hälsa & Träning": ["hälsa", "träning", "träna", "sömn", "sova", "energi", "återhämtning", "kost", "kondition", "styrka", "kropp", "ork"],
    "Finans": ["finans", "ekonomi", "pengar", "budget", "spara", "sparande", "investera", "lön", "skuld", "inkomst", "utgift"],
    "Spiritualitet": ["spiritualitet", "andlighet", "själ", "mening", "tystnad", "meditation", "bön", "närvaro", "tro", "existens"],
    "Intim relation": ["intim", "partner", "relation", "närhet", "kärlek", "dejta", "förhållande", "tillit", "kommunikation"],
    "Personlig utveckling": ["personlig utveckling", "självinsikt", "vana", "vanor", "gräns", "gränser", "mod", "självförtroende", "växa", "utveckling"],
    "Ägodelar": ["ägodelar", "boende", "hus", "lägenhet", "bil", "prylar", "saker", "hem", "äga", "rensa"],
    "Familj": ["familj", "mamma", "pappa", "förälder", "föräldrar", "syskon", "barn", "släkt", "mormor", "morfar", "farmor", "farfar"],
}

_DIMENSION_KEYWORDS: Dict[str, List[str]] = {
    "Värderingar": ["värdering", "värderingar", "viktigt i livet", "viktigt för mig", "principer", "nordstjärna", "hedlighet", "rättvisa"],
    "Övertygelser": ["övertygelse", "övertygelser", "tror på", "tror om mig", "tror om världen", "trosföreställning", "antagande"],
    "Personlighet": ["personlighet", "personlighetsdrag", "introvert", "extrovert", "temperament", "läggning", "natur"],
    "Intressen och hobby": ["intresse", "intressen", "hobby", "hobbys", "fritid", "fascineras", "nyfiken på", "spelar", "målar", "musik", "läser"],
    "Drivkrafter": ["drivkraft", "drivkrafter", "motiverar", "motivation", "driver mig", "får mig att agera", "eldar på"],
    "Behov": ["behov", "behöver", "trygghet", "mening", "tillfredsställelse", "uppskattning", "frihet", "tillhörighet"],
    "Erfarenheter": ["erfarenhet", "erfarenheter", "minne", "minnen", "uppväxt", "barndom", "trauma", "trauman", "händelse", "upplevelse", "upplevelser"],
    "Relationer": ["relation", "relationer", "anknytning", "partner", "vän", "vänner", "familj", "kollega", "tillit", "närhet"],
    "Identitet": ["identitet", "vem jag är", "ser på mig själv", "självbild", "roll", "självkänsla", "självförtroende"],
    "Känsloliv": ["känsla", "känslor", "känsloliv", "rädd", "arg", "ledsen", "glad", "oro", "ångest", "tacksam"],
    "Tankemönster": ["tankemönster", "tänker", "tolkar", "bearbetar", "ältar", "grubblar", "överanalyserar", "perspektiv"],
    "Beteenden": ["beteende", "beteenden", "agerar", "reagerar", "vana", "vanor", "gör när", "fastnar"],
    "Drömmar och ambitioner": ["dröm", "drömmar", "ambition", "ambitioner", "strävar", "uppnå", "vision", "framtid", "mål"],
    "Livsåskådning": ["livsåskådning", "existens", "livet", "meningen med livet", "plats i världen", "andlighet", "tro"],
    "Förmågor": ["förmåga", "förmågor", "styrka", "styrkor", "kunskap", "kunskaper", "färdighet", "färdigheter", "bra på", "talang", "utvecklingspotential"],
}

_LOCK_KEYWORDS: List[str] = [
    "fastnar", "låser sig", "låsning", "kommer inte vidare", "vet inte hur",
    "svårt att bestämma", "känns övermäktigt", "krockar", "motstånd",
]


def _match_keywords(text_lower: str, keyword_map: Dict[str, List[str]]) -> List[str]:
    matched: List[str] = []
    for label, keywords in keyword_map.items():
        for kw in keywords:
            if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                matched.append(label)
                break
    return matched


def classify_memory_content(
    content: str,
    development_area: Optional[str] = None,
    life_dimension: Optional[str] = None,
    has_lock: Optional[bool] = None,
) -> Dict[str, Any]:
    text = (content or "").strip()
    lowered = text.lower()

    matched_areas = _match_keywords(lowered, _AREA_KEYWORDS)
    matched_dimensions = _match_keywords(lowered, _DIMENSION_KEYWORDS)

    resolved_area: Optional[str] = None
    if development_area:
        area_match = next((a for a in DEVELOPMENT_AREAS if a.lower() == str(development_area).strip().lower()), None)
        resolved_area = area_match or str(development_area).strip()
    elif matched_areas:
        resolved_area = matched_areas[0]

    resolved_dimension: Optional[str] = None
    if life_dimension:
        dim_match = next((d for d in LIFE_DIMENSIONS if d.lower() == str(life_dimension).strip().lower()), None)
        resolved_dimension = dim_match or str(life_dimension).strip()
    elif matched_dimensions:
        resolved_dimension = matched_dimensions[0]

    detected_lock = bool(has_lock) if has_lock is not None else any(
        re.search(r"\b" + re.escape(kw) + r"\b", lowered) for kw in _LOCK_KEYWORDS
    )

    is_sensitive = resolved_dimension == "Trauman" or resolved_area == "Intim relation"
    readiness_stage = "gradual_contextual" if is_sensitive else ("active_context" if (resolved_area or resolved_dimension) else "gradual_discovery")

    return {
        "development_area": resolved_area,
        "development_areas": matched_areas,
        "life_dimension": resolved_dimension,
        "life_dimensions": matched_dimensions,
        "progression": {
            "mode": "gradual_process",
            "readiness": readiness_stage,
            "sensitive_topic": is_sensitive,
        },
        "metaphor_support": {
            "lock_detected": detected_lock,
            "strategy": "relatable_analogy_on_lock" if detected_lock else "available_when_stuck",
        },
    }


def generate_embedding(text: str) -> List[float]:
    res = openai_client.embeddings.create(
        model="text-embedding-3-small",
        input=text,
        timeout=8.0,
    )
    return res.data[0].embedding


def store_memory_vector(
    user_id: str,
    session_id: str,
    content: str,
    memory_layer: str = "LONG_TERM",
    development_area: Optional[str] = None,
    life_dimension: Optional[str] = None,
    progression_stage: Optional[str] = None,
    metaphor_hint: Optional[str] = None,
    has_lock: Optional[bool] = None,
    extra_metadata: Optional[Dict[str, Any]] = None,
):
    if not supabase or user_id.startswith("beta_guest") or user_id == "11111111-1111-1111-1111-111111111111":
        return
    try:
        embedding = generate_embedding(content)
        classification = classify_memory_content(
            content=content,
            development_area=development_area,
            life_dimension=life_dimension,
            has_lock=has_lock,
        )
        metadata: Dict[str, Any] = {
            "source": "falk_hybrid_calibration",
            "development_area": classification["development_area"],
            "development_areas": classification["development_areas"],
            "life_dimension": classification["life_dimension"],
            "life_dimensions": classification["life_dimensions"],
            "progression": {
                **classification["progression"],
                "stage": progression_stage or classification["progression"]["readiness"],
            },
            "metaphor_support": {
                **classification["metaphor_support"],
                "hint": metaphor_hint,
            },
        }
        if isinstance(extra_metadata, dict) and extra_metadata:
            metadata["extra"] = extra_metadata

        supabase.table("user_memory_vectors").insert({
            "user_id": user_id,
            "session_id": session_id,
            "memory_layer": memory_layer,
            "content": content,
            "embedding": embedding,
            "metadata": metadata,
        }).execute()
    except Exception as e:
        print(f"[Varning] Kunde inte spara minnesvektor: {e}")


def retrieve_rag_memories(user_id: str, query_text: str, limit: int = 3) -> str:
    if not supabase or user_id.startswith("beta_guest"):
        return ""
    try:
        query_embedding = generate_embedding(query_text)
        res = supabase.rpc(
            "match_user_memories_hybrid",
            {
                "query_embedding": query_embedding,
                "match_threshold": 0.30,
                "match_count": limit,
                "p_user_id": user_id
            }
        ).execute()

        if res.data and len(res.data) > 0:
            memories = [f"• [{m['memory_layer']}] {m['content']}" for m in res.data]
            return "\nRELEVANTA HISTORISKA MINNEN (HYBRID RAG):\n" + "\n".join(memories)
    except Exception as e:
        print(f"[Varning] Hybrid RAG-sökning misslyckades: {e}")
    return ""
